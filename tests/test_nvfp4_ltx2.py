from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import torch
from safetensors.torch import save_file

from invokeai.backend.ltx2 import component_configs
from invokeai.backend.ltx2.nvfp4_attention import NVFP4LTX2PerturbedAttnProcessor
from invokeai.backend.model_manager.load.load_base import LoadedModel
from invokeai.backend.model_manager.load.model_cache.model_cache import ModelCache
from invokeai.backend.quantization.nvfp4 import NVFP4Linear
from invokeai.backend.util.devices import TorchDevice
from scripts.nvfp4_ltx2 import capture_predictions, expected_hits, make_denoiser, resident_transformer
from tests.backend.model_manager.load.ltx2_transformer_fixture import TINY_TRANSFORMER, official_name, tiny_transformer

CPU = torch.device("cpu")


@pytest.fixture
def checkpoint(tmp_path, monkeypatch):
    # Align both streams for native packing. The production loader still builds and converts the entire block.
    geometry = {**TINY_TRANSFORMER, "audio_attention_head_dim": 64, "audio_cross_attention_dim": 128}
    monkeypatch.setattr(component_configs, "LTX2_5_TRANSFORMER_CONFIG", geometry)
    with torch.random.fork_rng(devices=[]):
        state = {official_name(k): v.bfloat16() for k, v in tiny_transformer(geometry).state_dict().items()}
    state["model.diffusion_model.video_embeddings_connector.learnable_registers"] = torch.ones(1)
    return tmp_path, state


def test_loads_dev_in_native_storage_and_releases_the_model_on_interruption(checkpoint):
    tmp_path, state = checkpoint
    path = tmp_path / "ltx-2.5-22b-dev_diffusion_model.safetensors"
    save_file(state, path)
    prior = TorchDevice.get_session_device()
    with pytest.raises(KeyboardInterrupt), resident_transformer(path, CPU) as model:
        assert not model.training
        block = model.transformer_blocks[0]
        assert isinstance(block.audio_attn1.processor, NVFP4LTX2PerturbedAttnProcessor)
        assert isinstance(block.audio_ff.net[0].proj, NVFP4Linear)
        assert isinstance(block.audio_to_video_attn.to_k, NVFP4Linear)
        assert block.video_to_audio_attn.to_v.weight.dtype == torch.uint8
        assert model.proj_in.weight.dtype == torch.bfloat16
        raise KeyboardInterrupt
    assert TorchDevice.get_session_device() == prior


@pytest.mark.parametrize(
    "fault, match",
    [
        ("patch", "unpatched"),
        ("offloaded", "resident"),
        ("static_scale", "calibration mode"),
        ("decoded", "native NVFP4"),
        ("missing", "native NVFP4"),
        ("fp32", "BF16-compute"),
        ("extra_block", "BF16-compute"),
    ],
)
def test_rejects_invalid_residency_before_the_first_forward(checkpoint, monkeypatch, fault, match):
    tmp_path, state = checkpoint
    path = tmp_path / "ltx-2.5-dev.safetensors"
    save_file(state, path)
    original = LoadedModel.model_on_device

    @contextmanager
    def corrupt(loaded, *args, **kwargs):
        with original(loaded, *args, **kwargs) as (weights, model):
            block = model.transformer_blocks[0]
            layer = block.audio_ff.net[0].proj
            if fault == "patch":
                layer._patches_and_weights = [(object(), 0.5)]
            elif fault == "offloaded":
                layer.weight = layer.weight.to("meta")
            elif fault == "static_scale":
                layer.input_scale = torch.tensor(0.75)
            elif fault == "decoded":
                layer.native_ineligibility_reason = "static_hint"
            elif fault == "missing":
                block.audio_ff.net[0].proj = torch.nn.Identity()
            elif fault == "extra_block":
                model.transformer_blocks.append(block)
            elif fault == "fp32":
                model.proj_in.float()
            yield weights, model

    with monkeypatch.context() as patches:
        patches.setattr(LoadedModel, "model_on_device", corrupt)
        with pytest.raises(RuntimeError, match=match), resident_transformer(path, CPU):
            pytest.fail("exposed an invalid model to the benchmark")
    with resident_transformer(path, CPU) as model:
        assert isinstance(model.transformer_blocks[0].audio_ff.net[0].proj, NVFP4Linear)


@pytest.mark.parametrize("variant, match", [("dev-distilled", "Dev"), ("unspecified", "Dev"), ("dev", "BF16")])
def test_refuses_distilled_unidentified_and_mixed_precision_before_loading(checkpoint, monkeypatch, variant, match):
    tmp_path, state = checkpoint
    if variant == "dev":
        key = official_name("transformer_blocks.0.attn1.to_q.weight")
        state[key] = state[key].float()
    path = tmp_path / f"ltx-2.5-{variant}.safetensors"
    save_file(state, path)
    monkeypatch.setattr(ModelCache, "__init__", lambda *a, **kw: pytest.fail("created a cache for invalid input"))
    with pytest.raises(ValueError, match=match), resident_transformer(path, CPU):
        pytest.fail("admitted an incompatible checkpoint")


class _Transformer(torch.nn.Module):
    config = SimpleNamespace(timestep_scale_multiplier=1000, cross_attention_dim=4096, audio_cross_attention_dim=2048)
    rope = SimpleNamespace(prepare_video_coords=lambda *args, **kwargs: None)
    audio_rope = SimpleNamespace(prepare_audio_coords=lambda *args: None)

    def __init__(self):
        super().__init__()
        self.transformer_blocks = torch.nn.ModuleList()
        self.calls = []

    def forward(self, **kwargs):
        self.calls.append(kwargs)
        return tuple(
            kwargs[f"{prefix}hidden_states"] * kwargs[f"{prefix}encoder_hidden_states"][0, 0, 0]
            for prefix in ("", "audio_")
        )


@pytest.mark.parametrize("frames, video_rows, audio_rows", [(9, 320, 9), (17, 480, 18), (33, 1920, 34)])
def test_dev_loop_replays_both_streams_and_counts_only_active_guidance_routes(frames, video_rows, audio_rows):
    model = _Transformer()
    run = make_denoiser(model, CPU, frames=frames, seed=42, steps=2)
    with capture_predictions(model, 2) as predictions:
        video, audio = run()
    assert video.shape == (1, video_rows, 128) and audio.shape == (1, audio_rows, 128)
    assert video.dtype == audio.dtype == torch.float32
    assert len(model.calls) == 8 and len(predictions) == 16
    positive, negative, stg, isolated = model.calls[:4]
    assert positive["fps"] == 24
    assert stg["spatio_temporal_guidance_blocks"] == [28]
    assert [call["isolate_modalities"] for call in model.calls[:4]] == [False, False, False, True]
    for key, dim in (("encoder_hidden_states", 4096), ("audio_encoder_hidden_states", 2048)):
        assert positive[key].shape == (1, 1024, dim) and positive[key].dtype == torch.bfloat16
        assert not torch.equal(positive[key], negative[key])
        assert torch.equal(positive[key], stg[key]) and torch.equal(positive[key], isolated[key])

    assert all(torch.equal(a, b) for a, b in zip((video, audio), run(), strict=True))
    assert len(predictions) == 16
    with capture_predictions(model, 2) as replay:
        make_denoiser(model, CPU, frames=frames, seed=42, steps=2)()
    assert predictions == replay

    hits = expected_hits(frames, steps=2)
    if frames == 17:
        assert hits == {}
    else:
        cross_passes = sum(not call["isolate_modalities"] for call in model.calls[:8])
        skipped = sum(len(call["spatio_temporal_guidance_blocks"] or []) for call in model.calls[:8])
        assert hits == {
            f"ltx-{frames}-video-av-cross-perturbed": 48 * cross_passes,
            f"ltx-{frames}-audio-av-cross-perturbed": 48 * cross_passes,
            f"ltx-{frames}-audio-ff-in": 48 * 8,
            **(
                {"ltx-9-video-text-cross-perturbed": 48 * 8} if frames == 9 else {"ltx-33-audio-self": 48 * 8 - skipped}
            ),
        }


@pytest.mark.parametrize("stream", [0, 1], ids=["video", "audio"])
def test_prediction_capture_detects_single_bit_drift_and_rejects_incomplete_or_nonfinite_passes(stream):
    model = torch.nn.Identity()
    pair = (torch.ones(1, 2, dtype=torch.bfloat16), torch.ones(1, 2, dtype=torch.bfloat16))
    with pytest.raises(RuntimeError, match="four video/audio"), capture_predictions(model, 1):
        model(pair)
    with capture_predictions(model, 1) as digests:
        model(pair)
        pair[stream].view(torch.uint8)[0, 0] ^= 1
        model(pair)
        model(pair)
        model(pair)
    assert [digests[i] != digests[i + 2] for i in range(2)] == [stream == 0, stream == 1]
    with pytest.raises(RuntimeError, match="Empty"), capture_predictions(model, 1):
        model((pair[0], pair[1][:, :0]))
    pair[stream][0, 0] = float("inf")
    with pytest.raises(RuntimeError, match="nonfinite"), capture_predictions(model, 1):
        model(pair)
    model(pair)  # No stale capture after failure.

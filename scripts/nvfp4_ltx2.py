"""Repeatable LTX-2.5 Dev denoising on a resident BF16-to-NVFP4 transformer."""

import hashlib
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from logging import getLogger
from pathlib import Path

import torch

from invokeai.backend.ltx2 import component_configs
from invokeai.backend.ltx2.constants import LTX2_DEFAULT_FPS, LTX2_MAX_SEQUENCE_LENGTH
from invokeai.backend.ltx2.denoise import build_denoise_state, denoise
from invokeai.backend.ltx2.guidance import LTX2Guidance
from invokeai.backend.model_manager.configs.default_settings import MainModelDefaultSettings
from invokeai.backend.model_manager.configs.factory import ModelConfigFactory
from invokeai.backend.model_manager.configs.main import Main_Checkpoint_LTX2_Config
from invokeai.backend.model_manager.load.model_loaders.ltx2 import LTX2CheckpointModel
from invokeai.backend.model_manager.taxonomy import LTX2VariantType
from invokeai.backend.quantization.nvfp4 import NVFP4Linear
from invokeai.backend.stable_diffusion.diffusion.conditioning_data import LTX2ConditioningInfo
from scripts.nvfp4_resident import resident_nvfp4

SIZES = {9: (512, 320), 17: (512, 320), 33: (768, 512)}


@contextmanager
def resident_transformer(checkpoint: Path, device: torch.device) -> Iterator[torch.nn.Module]:
    """Load the original Dev transformer once. Distilled has identical tensor geometry."""
    checkpoint = checkpoint.absolute()
    if not checkpoint.is_file() or checkpoint.suffix != ".safetensors":
        raise ValueError("Expected a local single-file LTX-2.5 Dev .safetensors checkpoint")
    config = ModelConfigFactory.from_model_on_disk(checkpoint, hash_algo="random", allow_unknown=False).config
    if (
        not isinstance(config, Main_Checkpoint_LTX2_Config)
        or config.generation != "2.5"
        or config.variant is not LTX2VariantType.Dev
        or "dev" not in re.split("[^a-z0-9]+", checkpoint.stem.lower())
    ):
        raise ValueError("Expected the original LTX-2.5 Dev transformer with Dev in the filename")
    # The production loader otherwise falls back to loading a non-convertible file as published.
    LTX2CheckpointModel.dense_weights_recipe(config, checkpoint, getLogger(__name__))
    config = config.model_copy(update={"default_settings": MainModelDefaultSettings(weight_storage="nvfp4")})
    with resident_nvfp4(LTX2CheckpointModel, config, device, calibrated=False) as model:
        if (
            len(model.transformer_blocks) != component_configs.LTX2_5_TRANSFORMER_CONFIG["num_layers"]
            or model.proj_in.weight.dtype != torch.bfloat16
        ):
            raise RuntimeError("Expected a BF16-compute LTX-2.5 Dev transformer")
        for block in model.transformer_blocks:
            packed = [module for module in block.modules() if isinstance(module, NVFP4Linear)]
            # Six attention modules (Q/K/V/out) and two feed-forward pairs. Gates stay dense.
            if len(packed) != 6 * 4 + 2 * 2 or any(module.native_ineligibility_reason for module in packed):
                raise RuntimeError("Expected every eligible LTX-2.5 block projection packed for native NVFP4")
        yield model


def expected_hits(frames: int, steps: int) -> dict[str, int]:
    """Published candidate stages, counting a group or cross projection as one call."""
    if frames not in SIZES or steps < 1:
        raise ValueError("Expected 9, 17 or 33 frames and a positive step count")
    if frames == 17:
        return {}
    guidance = LTX2Guidance()
    blocks = component_configs.LTX2_5_TRANSFORMER_CONFIG["num_layers"]
    all_passes = blocks * len(guidance.passes) * steps
    # Modality isolation skips both cross-modal directions. STG skips Q/K only in its selected blocks.
    cross = all_passes - blocks * steps
    hits = {
        f"ltx-{frames}-video-av-cross-perturbed": cross,
        f"ltx-{frames}-audio-av-cross-perturbed": cross,
        f"ltx-{frames}-audio-ff-in": all_passes,
    }
    if frames == 9:
        hits["ltx-9-video-text-cross-perturbed"] = all_passes
    else:
        hits["ltx-33-audio-self"] = all_passes - len(guidance.stg_blocks) * steps
    return hits


def make_denoiser(
    model: torch.nn.Module, device: torch.device, *, frames: int, seed: int, steps: int
) -> Callable[[], tuple[torch.Tensor, ...]]:
    """Reuse the same noise and synthetic post-connector embeddings for each four-pass Dev run."""
    width, height = SIZES[frames]
    state = build_denoise_state(
        num_frames=frames, width=width, height=height, fps=LTX2_DEFAULT_FPS, seed=seed, distilled=False, num_steps=steps
    )
    generator = torch.Generator(device=device).manual_seed(seed)

    def conditioning() -> LTX2ConditioningInfo:
        def embeddings(dim: int) -> torch.Tensor:
            return torch.randn(
                1, LTX2_MAX_SEQUENCE_LENGTH, dim, generator=generator, device=device, dtype=torch.bfloat16
            )

        return LTX2ConditioningInfo(
            video_embeds=embeddings(model.config.cross_attention_dim),
            audio_embeds=embeddings(model.config.audio_cross_attention_dim),
            attention_mask=torch.ones(1, LTX2_MAX_SEQUENCE_LENGTH, device=device, dtype=torch.long),
        )

    return partial(
        denoise,
        transformer=model,
        state=state,
        positive=conditioning(),
        negative=conditioning(),
        guidance=LTX2Guidance(),
        fps=LTX2_DEFAULT_FPS,
        dtype=torch.bfloat16,
        device=device,
    )


@contextmanager
def capture_predictions(model: torch.nn.Module, steps: int) -> Iterator[list[str]]:
    """Hash video then audio for every untimed forward, leaving projection eligibility untouched."""
    digests: list[str] = []

    def capture(_module, _args, output):
        video, audio = output
        for stream, tensor in (("video", video), ("audio", audio)):
            value = tensor.detach().cpu().contiguous()
            if not value.numel() or not torch.isfinite(value).all():
                raise RuntimeError(f"Empty or nonfinite LTX-2.5 {stream} prediction at pass {len(digests) // 2 + 1}")
            digest = hashlib.sha256(f"{value.dtype} {tuple(value.shape)}".encode("ascii"))
            digest.update(value.view(torch.uint8).numpy())
            digests.append(digest.hexdigest())

    with model.register_forward_hook(capture):
        yield digests
    if len(digests) != steps * 4 * 2:
        raise RuntimeError(f"Expected four video/audio guidance passes per step, got {len(digests) // 2} total")

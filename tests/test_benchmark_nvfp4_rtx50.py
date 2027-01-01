"""CPU integration checks for the real-weight RTX 50 benchmark command."""

import json
import weakref
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest
import torch
from diffusers.models.transformers.transformer_z_image import ZImageTransformer2DModel

from invokeai.backend.quantization.nvfp4_tuning import StackFingerprint
from scripts import benchmark_nvfp4_rtx50 as bench

_CONTEXT = "z-image-context-refiner-text512-qkv"
_JOINT = "z-image-1024-joint-text512-w1-w3"
_FF = "ltx-9-audio-ff-in"
_TEXT = "ltx-9-video-text-cross-perturbed"


@pytest.fixture
def run(tmp_path, monkeypatch):
    output = tmp_path / "run.zip"
    ltx = tmp_path / "private-dev.safetensors"
    z = tmp_path / "private-turbo.safetensors"
    ltx.touch()
    z.touch()
    stack = StackFingerprint(
        "Linux",
        "x86_64",
        "NVIDIA GeForce RTX 5080",
        (12, 0),
        "620.70.06",
        "13.0",
        "2.14.1+cu130",
        "5c4886908584029761b579af026dcfb627c84070",
        "triton",
        "3.8.0",
        1,
    )
    calls = []
    models = []
    forwards = []

    def qualify(device):
        assert device == torch.device("cuda:0") and torch.is_inference_mode_enabled()
        assert bench.nvfp4_matmul.is_nvfp4_compute_enabled()
        assert not models
        return stack

    @contextmanager
    def load(path, device, **kwargs):
        assert all(ref() is None for ref in models)
        model = torch.nn.Module()
        models.append(weakref.ref(model))
        if path == ltx:
            yield model
        else:
            assert path == z and kwargs["dense_only"]
            model.layers, model.noise_refiner, model.context_refiner = range(30), range(2), range(3)
            yield model, False

    def denoiser(model, device, **kwargs):
        assert all(ref() is None for ref in forwards)

        def forward():
            return kwargs

        forwards.append(weakref.ref(forward))
        return forward

    def compare(forward, device, measured_stack, *, capture, **kwargs):
        assert stack == measured_stack
        config = forward()
        if "frames" in config:
            with capture() as steps:
                assert steps == config["steps"]
        else:
            assert capture is None
        calls.append((config, kwargs))
        return {"correctness": {"bitwise_equal": True}}

    monkeypatch.setattr(torch.cuda, "_lazy_init", lambda: pytest.fail("initialized real CUDA"))
    monkeypatch.setattr(torch.cuda, "device_count", lambda: 1)
    monkeypatch.setattr(torch.cuda, "device", nullcontext)
    for name in ("synchronize", "reset_peak_memory_stats"):
        monkeypatch.setattr(torch.cuda, name, lambda device: None)
    for name in ("max_memory_allocated", "max_memory_reserved"):
        monkeypatch.setattr(torch.cuda, name, lambda device: 321)
    monkeypatch.setattr(bench, "require_stack", qualify)
    monkeypatch.setattr(bench, "compare", compare)
    monkeypatch.setattr(bench.ltx, "capture_predictions", lambda model, steps: nullcontext(steps))
    for module in (bench.ltx, bench.z_image):
        monkeypatch.setattr(module, "resident_transformer", load)
        monkeypatch.setattr(module, "make_denoiser", denoiser)
    return SimpleNamespace(
        output=output,
        reports=tmp_path / "run.reports",
        calls=calls,
        models=models,
        ltx=["--ltx-checkpoint", str(ltx)],
        z=["--z-image-checkpoint", str(z)],
        args=["--output", str(output)],
    )


def _read(run):
    with ZipFile(run.output) as archive:
        for name in archive.namelist():
            raw = archive.read(name)
            assert raw == (run.reports / name).read_bytes()
            assert b"private" not in raw and b"run.zip" not in raw
        return json.loads(archive.read("summary.json"))


def test_combined_reuses_one_model_per_family_and_keeps_shipping_z_profiles(run):
    bench.main(run.args + run.ltx + run.z)
    assert len(run.models) == 2 and all(ref() is None for ref in run.models)
    assert [config for config, _ in run.calls] == [
        {"frames": 9, "steps": 30, "seed": 42},
        {"frames": 33, "steps": 30, "seed": 42},
        {"size": 1024, "tokens": 512, "seed": 10728},
        {"size": 2048, "tokens": 512, "seed": 10728},
    ]
    assert all(options["pairs"] == 8 for _, options in run.calls)
    nine, long, small, large = [options for _, options in run.calls]
    assert nine["baseline"] == long["baseline"] == {}
    assert len(nine["additions"]) == len(long["additions"]) == 4
    assert _FF in nine["additions"] and "ltx-33-audio-self" in long["additions"]
    assert small["baseline"] == {_JOINT: 240}
    assert large["baseline"] == {"z-image-2048-joint-text512-w1-w3": 240, "z-image-2048-image-refiner-w1-w3": 16}
    assert small["additions"] == large["additions"] == {_CONTEXT: 24}
    summary = _read(run)
    assert summary["status"] == "complete" and len(summary["completed"]) == 4
    assert summary["stack"]["gpu"] == "NVIDIA GeForce RTX 5080"
    assert summary["load"]["ltx"]["peak_allocated_bytes"] == 321


def test_individual_subset_uses_only_matching_workloads(run):
    bench.main(
        run.args
        + run.ltx
        + run.z
        + [
            "--mode",
            "individual",
            "--case",
            _TEXT,
            "--case",
            _FF,
            "--alternate",
            "--reverse",
            "--steps",
            "1",
            "--seed",
            "0",
            "--pairs",
            "1",
        ]
    )
    assert len(run.models) == 1 and len(run.calls) == 2
    assert {tuple(opts["additions"]) for _, opts in run.calls} == {(_TEXT,), (_FF,)}
    for config, opts in run.calls:
        assert config == {"frames": 9, "seed": 0, "steps": 1}
        assert opts["alternate"] and opts["reverse"] and opts["pairs"] == 1
    assert _read(run)["skipped"]


def test_noise_uses_only_shipping_profiles(run):
    bench.main(run.args + run.z + ["--mode", "noise"])
    assert len(run.calls) == 2
    assert all(opts["baseline"] and not opts["additions"] for _, opts in run.calls)


@pytest.mark.parametrize("checkpoints", ["ltx", "z", "both"])
def test_selector_measures_all_workloads_supplied_in_one_run(run, checkpoints):
    families = run.ltx + run.z if checkpoints == "both" else getattr(run, checkpoints)
    bench.main(run.args + families + ["--mode", "selector", "--reverse", "--steps", "1", "--pairs", "4"])
    summary = _read(run)
    expected = ["ltx-9", "ltx-33"] if checkpoints != "z" else []
    if checkpoints != "ltx":
        expected += ["z-image-1024-text512", "z-image-2048-text512"]
    assert summary["planned"] == summary["completed"] == expected
    assert len(summary["installed_candidate_profiles"]) == 9
    assert bool(summary["skipped"]) == (checkpoints != "both")
    assert all("installed plan" in reason for reason in summary["skipped"].values())
    for config, options in run.calls:
        assert options["selector"] and options["reverse"] and options["pairs"] == 4
        assert len(options["additions"]) == (4 if "frames" in config else 1)


def test_selector_rejects_partial_candidate_table(run, monkeypatch):
    monkeypatch.setattr(torch.cuda, "device_count", lambda: pytest.fail("CUDA probe ran"))
    with pytest.raises(SystemExit):
        bench.main(run.args + run.ltx + ["--mode", "selector", "--case", _FF])
    assert not run.output.exists() and not run.reports.exists()


def test_control_dispatch_matches_diffusers_caption_padding(run):
    bench.main(run.args + run.ltx + run.z + ["--mode", "control"])
    (clip, ltx), *images = run.calls
    assert clip["frames"] == 17 and len(ltx["additions"]) == 8 and set(ltx["additions"].values()) == {0}
    assert [config["tokens"] for config, _ in images] == [480, 481, 513]
    model = ZImageTransformer2DModel(
        dim=8, n_heads=1, n_kv_heads=1, axes_dims=[2, 2, 4], n_layers=0, n_refiner_layers=0
    )
    for config, options in images:
        assert config["size"] == 1024
        _, captions, *_ = model.patchify_and_embed(
            [torch.empty(2, 1, 128, 128)], [torch.empty(config["tokens"], 8)], patch_size=2, f_patch_size=1
        )
        match = len(captions[0]) == 512
        assert options["baseline"] == ({_JOINT: 240} if match else {})
        assert options["additions"] == {_CONTEXT: 24 if match else 0}


def test_failure_preserves_first_report_and_excludes_exception_text(run, monkeypatch):
    original = bench.compare

    def fail_second(*args, **kwargs):
        if run.calls:
            assert list(run.reports.glob("*.json"))
            raise KeyboardInterrupt("private checkpoint name")
        return original(*args, **kwargs)

    monkeypatch.setattr(bench, "compare", fail_second)
    with pytest.raises(KeyboardInterrupt, match="private"):
        bench.main(run.args + run.ltx + run.z)
    summary = _read(run)
    assert summary["status"] == "failed" and summary["error"] == "KeyboardInterrupt"
    assert len(summary["completed"]) == 1 and len(run.models) == 1
    assert summary["failed_at"] == "ltx-33"


@pytest.mark.parametrize("target", ["output", "reports", "case", "no-model", "seed", "pairs", "steps"])
def test_rejects_invalid_run_before_cuda(run, monkeypatch, target):
    monkeypatch.setattr(torch.cuda, "device_count", lambda: pytest.fail("CUDA probe ran"))
    args = [] if target == "no-model" else run.ltx
    if target in {"output", "reports"}:
        getattr(run, target).write_bytes(b"occupied")
    elif target == "case":
        args += ["--case", _CONTEXT]
    elif target != "no-model":
        args += ["--" + target, "-1"]
    with pytest.raises(SystemExit):
        bench.main(run.args + args)
    for name in ("output", "reports"):
        path = getattr(run, name)
        if target == name:
            assert path.read_bytes() == b"occupied"
        else:
            assert not path.exists()


def test_competing_zip_survives_after_preflight(run, monkeypatch):
    mkdir = Path.mkdir

    def race(path, *args, **kwargs):
        mkdir(path, *args, **kwargs)
        if path == run.reports:
            run.output.write_bytes(b"competing writer")

    monkeypatch.setattr(Path, "mkdir", race)
    with pytest.raises(FileExistsError):
        bench.main(run.args + run.z)
    assert run.output.read_bytes() == b"competing writer" and not run.models


@pytest.mark.parametrize("failure", ["device", "stack", "empty-context"])
def test_failed_admission_cannot_publish_a_measurement(run, monkeypatch, failure):
    if failure == "device":
        monkeypatch.setattr(torch.cuda, "device_count", lambda: 2)
        monkeypatch.setattr(bench, "require_stack", lambda device: pytest.fail("ran stack probe"))
    elif failure == "stack":

        def reject(device):
            raise RuntimeError("private unsupported stack")

        monkeypatch.setattr(bench, "require_stack", reject)
    else:
        original = bench.z_image.resident_transformer

        @contextmanager
        def incomplete(*args, **kwargs):
            with original(*args, **kwargs) as (model, calibrated):
                model.context_refiner = []
                yield model, calibrated

        monkeypatch.setattr(bench.z_image, "resident_transformer", incomplete)
    with pytest.raises(RuntimeError):
        bench.main(run.args + run.z)
    summary = _read(run)
    assert summary["status"] == "failed" and not summary["completed"] and not run.calls
    if failure != "empty-context":
        assert summary["failed_at"] == "stack" and not run.models


@pytest.mark.parametrize("failure", ["collision", "zip-close"])
def test_reporting_errors_preserve_original_failure(run, monkeypatch, failure):
    if failure == "zip-close":
        close = ZipFile.close

        def close_error(archive):
            if archive.fp is not None:
                close(archive)
                raise OSError("disk full")

        monkeypatch.setattr(ZipFile, "close", close_error)

    def fail(device):
        if failure == "collision":
            (run.reports / "summary.json").write_bytes(b"competing data")
        raise RuntimeError("unsupported stack")

    monkeypatch.setattr(bench, "require_stack", fail)
    with pytest.raises(RuntimeError, match="unsupported stack") as caught:
        bench.main(run.args + run.z)
    if failure == "collision":
        assert (run.reports / "summary.json").read_bytes() == b"competing data"
    assert "Could not write failure summary" in caught.value.__notes__[0]

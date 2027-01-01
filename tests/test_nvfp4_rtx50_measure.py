"""CPU denoise fixtures for the real-weight desktop comparison."""

import json
from collections import Counter
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
import torch

from invokeai.backend.quantization import nvfp4_matmul, nvfp4_tuning
from invokeai.backend.quantization.nvfp4_health import NVFP4MatmulHealth
from invokeai.backend.quantization.nvfp4_tuning import ProjectionShape, StackFingerprint
from scripts import nvfp4_rtx50_measure
from scripts.nvfp4_rtx50_profiles import STAGES
from tests.test_benchmark_nvfp4_z_image import _report, _row

_STACK = StackFingerprint(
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
_AUDIO = "ltx-9-audio-ff-in"
_CONTEXT = "z-image-context-refiner-text512-qkv"
_JOINT = "z-image-1024-joint-text512-w1-w3"
_CONTEXT_STAGE = ("group", (ProjectionShape(512, 3840, 3840, 512, False, False),) * 3, ())
_STAGE = ("single", (ProjectionShape(9, 8192, 2048, 9, True, False),), ())


@pytest.fixture
def run(monkeypatch):
    device = torch.device("cuda:0")
    monkeypatch.setattr(torch.cuda, "_lazy_init", lambda: pytest.fail("CUDA initialization"))
    profiles = {"single": {_STACK: {}}, "group": {_STACK: {}}}
    monkeypatch.setattr(nvfp4_tuning, "_PROFILES", profiles)
    monkeypatch.setattr(nvfp4_tuning, "_RELEASE_PROFILES", profiles)
    health = NVFP4MatmulHealth()
    monkeypatch.setattr(nvfp4_rtx50_measure, "matmul_health", health)
    clock = 0
    tracing = False
    predictions = None
    calls = Counter()
    stages = []

    def synchronize(device):
        nonlocal clock
        clock += 1

    monkeypatch.setattr(nvfp4_rtx50_measure, "time", SimpleNamespace(perf_counter=lambda: clock))
    monkeypatch.setattr(torch.cuda, "synchronize", synchronize)
    monkeypatch.setattr(torch.cuda, "reset_peak_memory_stats", lambda device: None)
    for name in ("memory_allocated", "memory_reserved", "max_memory_allocated", "max_memory_reserved"):
        monkeypatch.setattr(torch.cuda, name, lambda device: 100)

    @contextmanager
    def capture():
        nonlocal predictions
        predictions = []
        try:
            yield predictions
        finally:
            predictions = None

    @contextmanager
    def trace(device):
        nonlocal tracing
        tracing = True
        stages.clear()
        try:
            yield SimpleNamespace(report=lambda: _report(stages))
        finally:
            tracing = False

    monkeypatch.setattr(nvfp4_rtx50_measure, "trace_nvfp4", trace)

    def compare(*, fault=None, reverse=False, noise=False, z_image=False, control=False):
        name, stage = (_CONTEXT, _CONTEXT_STAGE) if z_image else (_AUDIO, _STAGE)

        def forward():
            nonlocal clock
            custom = stage in nvfp4_tuning._PROFILES[stage[0]][_STACK]
            arm = "reference" if nvfp4_matmul._force_reference.get() else "candidate" if custom else "baseline"
            calls[arm, tracing] += 1
            outputs = [torch.zeros(2) for _ in range(9 if z_image else 2)]
            if tracing:
                assert (predictions is None) == z_image
                if predictions is not None:
                    predictions.extend("abcdefgh")
                    if fault == "trajectory" and custom:
                        predictions[3] = "x"
                    if fault == "missing-guidance" and custom:
                        predictions.pop()
                if z_image:
                    stages.append(_row(STAGES[_JOINT], "reference_fused" if arm == "reference" else "triton", 1))
                if control or (fault == "logical" and arm == "baseline"):
                    stages.append(
                        _row(("single", (ProjectionShape(8, 8192, 2048, 8, True, False),), ()), "reference_fused", 1)
                    )
                else:
                    stages.append(_row(stage, "triton" if custom else "reference_fused", 1))
            else:
                assert predictions is None
                clock += 1 if custom else 3
                if custom and calls[arm, False] == 3:
                    if fault == "fallback":
                        health.count_fallback("triton_backend_failure")
                    elif fault == "video":
                        outputs[0][0] = -0.0
                    elif fault == "audio":
                        outputs[-1][1] = float("inf")
                    elif fault == "prediction":
                        outputs[3][0] = 1.0
                    elif fault == "missing":
                        outputs.pop()
                    elif fault == "dtype":
                        outputs[1] = outputs[1].view(torch.int32)
                    elif fault == "shape":
                        outputs[1] = outputs[1].reshape(1, 2)
            return tuple(outputs)

        return nvfp4_rtx50_measure.compare(
            forward,
            device,
            _STACK,
            baseline={_JOINT: 1} if z_image else {},
            additions={} if noise else {name: 0 if control else 1},
            pairs=2,
            alternate=False,
            reverse=reverse,
            capture=None if z_image else capture,
        )

    yield compare, calls
    assert nvfp4_tuning._PROFILES is profiles
    assert not nvfp4_matmul._force_reference.get()
    assert predictions is None and not tracing


@pytest.mark.parametrize("reverse", [False, True])
def test_warm_pairs_exclude_tracing_and_include_completion(run, reverse):
    compare, calls = run
    report = json.loads(json.dumps(compare(reverse=reverse), allow_nan=False))
    orders = [["baseline", "candidate"], ["candidate", "baseline"]]
    assert [pair["order"] for pair in report["warm_pairs"]] == (orders[::-1] if reverse else orders)
    assert report["candidate_wins"] == 2
    assert report["median_candidate_to_baseline_wall_ratio"] == 0.5
    assert report["warm_pairs"][0]["baseline"]["peak_allocated_bytes"] == 100
    assert report["dispatch"]["candidate"]["cases"][_AUDIO]["calls"] == 1
    assert calls == {
        (arm, traced): 1 if traced else (2 if arm == "reference" else 4)
        for arm in ("reference", "baseline", "candidate")
        for traced in (False, True)
    }


def test_z_image_addition_preserves_shipping_dispatch(run):
    compare, _ = run
    report = compare(z_image=True)
    assert set(report["dispatch"]["baseline"]["cases"]) == {_JOINT}
    assert set(report["dispatch"]["candidate"]["cases"]) == {_JOINT, _CONTEXT}
    assert report["correctness"]["timed_outputs_per_run"] == 9


def test_nearby_shape_installs_the_plan_but_expects_no_hits(run):
    compare, calls = run
    report = compare(control=True)
    assert calls["candidate", True] == 1
    assert report["dispatch"]["candidate"]["cases"] == {}


def test_noise_measures_two_unmodified_shipping_arms(run):
    compare, calls = run
    report = compare(noise=True)
    assert report["candidate_wins"] == 0
    assert report["median_candidate_to_baseline_wall_ratio"] == 1
    assert calls["baseline", False] == 8
    assert calls["candidate", False] == 0


@pytest.mark.parametrize(
    ("fault", "message"),
    [
        ("trajectory", "step 1, guidance pass uncond, audio"),
        ("missing-guidance", "incomplete LTX guidance"),
        ("logical", "logical"),
        ("fallback", "triton_backend_failure"),
        ("video", "bitwise"),
        ("audio", "non-finite"),
        ("missing", "expected 2"),
        ("dtype", "bitwise.*audio latent"),
        ("shape", "bitwise.*audio latent"),
        ("prediction", "bitwise.*step 4"),
    ],
)
def test_matching_trace_or_final_latent_cannot_hide_a_failed_run(run, fault, message):
    compare, _ = run
    with pytest.raises(RuntimeError, match=message):
        compare(fault=fault, z_image=fault == "prediction")

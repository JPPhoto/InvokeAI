"""CPU checks for the benchmark-only desktop profile table and cross-attention traces."""

import platform
from collections import Counter
from dataclasses import replace

import pytest
import torch

from invokeai.backend.quantization import nvfp4_tuning as tuning
from invokeai.backend.quantization.nvfp4_capability import _CapabilityKey
from invokeai.backend.quantization.nvfp4_tuning import ProjectionShape
from scripts.benchmark_nvfp4 import _RTX50_TARGETS, _cases, _shared_cases
from scripts.nvfp4_rtx50_candidates import candidate_scope, case_tiles, validate_dispatch
from scripts.nvfp4_rtx50_profiles import STAGES

_FIRST = (
    "ltx-9-video-text-cross-perturbed",
    "ltx-9-video-av-cross-perturbed",
    "ltx-9-audio-av-cross-perturbed",
    "ltx-33-video-av-cross-perturbed",
    "ltx-33-audio-av-cross-perturbed",
    "z-image-context-refiner-text512-qkv",
)
_SECOND = ("ltx-9-audio-ff-in", "ltx-33-audio-self", "ltx-33-audio-ff-in")
_EXCLUDED = tuple(name for name in _RTX50_TARGETS if name.endswith("-cross"))
_CROSS = "ltx-33-audio-av-cross-perturbed"


@pytest.fixture
def desktop(monkeypatch):
    monkeypatch.setattr(torch.cuda, "_lazy_init", lambda: pytest.fail("initialized CUDA"))
    monkeypatch.setattr(platform, "system", lambda: "Linux")
    monkeypatch.setattr(platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(platform, "release", lambda: "6.8.0-generic")
    monkeypatch.setattr(torch, "__version__", "2.14.1+cu130")
    monkeypatch.setattr(torch.version, "cuda", "13.0")
    monkeypatch.setattr(torch.version, "hip", None)
    monkeypatch.setattr(torch.version, "git_version", "5c4886908584029761b579af026dcfb627c84070")
    monkeypatch.setattr(tuning, "version", {"triton": "3.8.0"}.__getitem__)
    profiles = tuning._release_profiles()
    monkeypatch.setattr(tuning, "_RELEASE_PROFILES", profiles)
    monkeypatch.setattr(tuning, "_PROFILES", profiles)
    monkeypatch.setattr(tuning, "_PROFILE_INDEX", tuning._build_profile_index(profiles))
    context = _CapabilityKey(
        torch.__version__,
        torch.device("cuda:0"),
        torch.bfloat16,
        "single-device default stream",
        "13.0",
        ("NVIDIA GeForce RTX 5090", "test"),
        (12, 0),
        "620.85.02",
    )
    tuning.stack_fingerprint.cache_clear()
    yield context
    tuning.stack_fingerprint.cache_clear()


def _select(context, stage):
    kind, shapes, order = stage
    return tuning.select_triton_tiles(context, kind, shapes, order=order)


@pytest.mark.parametrize("alternate", [False, True], ids=["first", "alternate"])
def test_candidates_preserve_shipping_profiles_and_other_gpus_even_on_interruption(desktop, alternate):
    stack = tuning.stack_fingerprint(desktop)
    other = replace(desktop, identity=("NVIDIA GeForce RTX 5080", "other"))
    cases = _cases() | _shared_cases()
    shipping = {stage: _select(desktop, stage) for stage in STAGES.values()}
    index = tuning._PROFILE_INDEX
    expected = {name: _RTX50_TARGETS[name][int((name in _SECOND) != alternate)] for name in _FIRST + _SECOND}
    assert case_tiles(tuple(expected), alternate) == expected
    with pytest.raises(KeyboardInterrupt):
        with candidate_scope(stack, tuple(expected), alternate):
            assert tuning._PROFILE_INDEX.source is tuning._PROFILES
            assert tuning._PROFILE_INDEX is not index
            for name, tiles in expected.items():
                kind, shapes, order = cases[name]
                assert _select(desktop, cases[name]) == tiles
                assert _select(other, cases[name]) is None
                adjacent = (shapes[0]._replace(rows=shapes[0].rows + 1), *shapes[1:])
                assert _select(desktop, (kind, adjacent, order)) is None
                if kind == "cross":
                    assert order == (2, 0, 1)
                    assert _select(desktop, (kind, shapes, (0, 1, 2))) is None
            assert all(_select(desktop, cases[name]) is None for name in _EXCLUDED)
            assert all(_select(desktop, stage) == tiles is not None for stage, tiles in shipping.items())
            raise KeyboardInterrupt
    assert tuning._PROFILES is tuning._RELEASE_PROFILES
    assert tuning._PROFILE_INDEX is index
    assert all(_select(desktop, cases[name]) is None for name in expected)
    with candidate_scope(stack, (_CROSS,), alternate):
        assert _select(desktop, cases[_CROSS]) == expected[_CROSS]
        assert _select(desktop, cases[_FIRST[0]]) is None
    assert tuning._PROFILES is tuning._RELEASE_PROFILES
    assert tuning._PROFILE_INDEX is index


@pytest.mark.parametrize("name", _EXCLUDED)
def test_ordinary_cross_plans_cannot_be_installed(desktop, name):
    with (
        pytest.raises(ValueError, match=name),
        candidate_scope(tuning.stack_fingerprint(desktop), (_CROSS, name), False),
    ):
        pytest.fail("installed an ordinary cross-attention stage")
    assert tuning._PROFILES is tuning._RELEASE_PROFILES


@pytest.mark.parametrize("name", _EXCLUDED)
def test_control_already_present_in_release_table_aborts_scope(desktop, name):
    stack = tuning.stack_fingerprint(desktop)
    tuning._PROFILES["cross"] = {stack: {_cases()[name]: _RTX50_TARGETS[name][0]}}
    with pytest.raises(RuntimeError, match=name), candidate_scope(stack, (_CROSS,), False):
        pytest.fail("ignored unexpected release dispatch")
    assert tuning._PROFILES is tuning._RELEASE_PROFILES


def test_candidate_cannot_replace_shipping_tiles(desktop):
    stack = tuning.stack_fingerprint(desktop)
    stage = _cases()[_CROSS]
    original = _RTX50_TARGETS[_CROSS][1]
    tuning._PROFILES["cross"] = {stack: {stage: original}}
    with pytest.raises(RuntimeError, match="replace"), candidate_scope(stack, (_CROSS,), False):
        pytest.fail("shadowed an existing plan")
    assert _select(desktop, stage) == original


def _cross_report():
    audio = ProjectionShape(34, 2048, 2048, 34, True, False)
    video = ProjectionShape(1920, 2048, 4096, 1760, True, False)
    cross = {
        "stage": ("cross", (audio, video, video), (2, 0, 1)),
        "resident": (True, True, True),
        "route": "triton",
        "calls": 2,
        "counts": {
            "triton_shape_hits": 2,
            "triton_hits": 2,
            "scale_checks": 4,
            "status_reads": 2,
            "host_reads": 2,
            "guarded_pack_launches": 6,
            "triton_matmul_launches": 10,
        },
    }
    return {"stages": [cross], "native_projections": 6, "decoded_projections": 0, "health_fallback_counts": {}}


def test_cross_trace_accounts_for_shared_packing_and_each_tail():
    report = _cross_report()
    dispatch, logical = validate_dispatch(report, "candidate", {_CROSS: 2})
    assert dispatch["cases"][_CROSS] == {"stage": report["stages"][0]["stage"], "calls": 2}
    assert logical == Counter(
        {
            ProjectionShape(34, 2048, 2048, 0, True, False): 2,
            ProjectionShape(1920, 2048, 4096, 0, True, False): 4,
        }
    )


@pytest.mark.parametrize(
    "fault",
    ["order", "scale_checks", "status_reads", "guarded_pack_launches", "triton_matmul_launches", "native_projections"],
)
def test_cross_trace_rejects_wrong_order_and_incomplete_work(fault):
    report = _cross_report()
    row = report["stages"][0]
    if fault == "order":
        row["stage"] = ("cross", row["stage"][1], (0, 1, 2))
    elif fault == "native_projections":
        report[fault] -= 1
    else:
        row["counts"][fault] -= 1
    with pytest.raises(RuntimeError, match="candidate"):
        validate_dispatch(report, "candidate", {_CROSS: 2})


@pytest.mark.parametrize("extra", ["fused_pack_calls", "eager_pack_calls", "reference_matmul_launches", "host_reads"])
def test_warm_triton_rejects_extra_work(extra):
    report = _cross_report()
    counts = report["stages"][0]["counts"]
    counts[extra] = counts.get(extra, 0) + 1
    with pytest.raises(RuntimeError, match="candidate"):
        validate_dispatch(report, "candidate", {_CROSS: 2})


@pytest.mark.parametrize(
    ("route", "calibrated", "pack", "reads"),
    [
        ("reference_fused", False, "fused_pack_calls", 1),
        ("reference_eager", False, "eager_pack_calls", 1),
        ("reference_eager", True, "eager_pack_calls", 2),
    ],
    ids=["fused", "eager", "eager-calibrated"],
)
def test_warm_reference_requires_exact_host_reads_and_no_other_launches(route, calibrated, pack, reads):
    shape = ProjectionShape(19, 128, 64, 19, False, calibrated)
    counts = {
        "triton_shape_misses": 1,
        "reference_hits": 1,
        "scale_checks": 1,
        "status_reads": 1,
        "host_reads": reads,
        pack: 1,
        "reference_matmul_launches": 1,
    }
    row = {"stage": ("single", (shape,), ()), "resident": (True,), "route": route, "calls": 1, "counts": counts}
    report = {"stages": [row], "native_projections": 1, "decoded_projections": 0, "health_fallback_counts": {}}
    _, logical = validate_dispatch(report, "baseline", {})
    assert logical == {shape._replace(chunk_rows=0): 1}
    for extra in (
        "eager_pack_calls",
        "fused_pack_calls",
        "guarded_pack_launches",
        "triton_matmul_launches",
        "host_reads",
    ):
        row["counts"] = counts | {extra: counts.get(extra, 0) + 1}
        with pytest.raises(RuntimeError, match="baseline"):
            validate_dispatch(report, "baseline", {})
    row["counts"] = counts | {"host_reads": reads - 1}
    with pytest.raises(RuntimeError, match="baseline"):
        validate_dispatch(report, "baseline", {})


def test_cold_reference_validation_cannot_pass_as_a_warmed_trace():
    # First-use validation compares the fused pack with an eager pack and reads back results.
    row = {
        "stage": ("single", (ProjectionShape(19, 128, 64, 19, False, False),), ()),
        "resident": (True,),
        "route": "reference_fused",
        "calls": 1,
        "counts": {
            "reference_hits": 1,
            "scale_checks": 1,
            "status_reads": 1,
            "host_reads": 5,
            "fused_pack_calls": 1,
            "eager_pack_calls": 1,
            "reference_matmul_launches": 1,
        },
    }
    report = {"stages": [row], "native_projections": 1, "decoded_projections": 0, "health_fallback_counts": {}}
    with pytest.raises(RuntimeError, match="baseline"):
        validate_dispatch(report, "baseline", {})

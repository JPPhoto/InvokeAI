"""CPU denoise fixtures for the real-weight desktop comparison."""

import json
from collections import Counter
from contextlib import contextmanager
from itertools import pairwise
from types import SimpleNamespace

import pytest
import torch

from invokeai.backend.quantization import nvfp4_matmul, nvfp4_tuning
from invokeai.backend.quantization.nvfp4_capability import _CapabilityKey
from invokeai.backend.quantization.nvfp4_health import NVFP4MatmulHealth
from invokeai.backend.quantization.nvfp4_tuning import ProjectionShape, StackFingerprint
from scripts import nvfp4_rtx50_measure
from scripts.nvfp4_rtx50_candidates import CANDIDATES, case_tiles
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


@pytest.fixture
def selector_run(monkeypatch):
    device = torch.device("cuda:0")
    monkeypatch.setattr(torch.cuda, "_lazy_init", lambda: pytest.fail("CUDA initialization"))
    context = _CapabilityKey(
        _STACK.torch_build,
        device,
        torch.bfloat16,
        "single-device default stream",
        _STACK.cuda,
        (_STACK.gpu, "test"),
        _STACK.capability,
        _STACK.driver,
    )
    monkeypatch.setattr(nvfp4_tuning, "stack_fingerprint", lambda context: _STACK)
    profiles = {"single": {_STACK: {}}, "group": {_STACK: {STAGES[_JOINT]: ((128, 128, 128, 4, 3),) * 2}}}
    index = nvfp4_tuning._build_profile_index(profiles)
    monkeypatch.setattr(nvfp4_tuning, "_PROFILES", profiles)
    monkeypatch.setattr(nvfp4_tuning, "_PROFILE_INDEX", index)
    live = nvfp4_matmul._select_triton_stage
    unindexed = nvfp4_matmul._select_triton_stage_unindexed
    timed = []
    stages = None
    trace_count = 0

    @contextmanager
    def trace(device):
        nonlocal stages, trace_count
        stages = []
        trace_count += 1
        try:
            yield SimpleNamespace(report=lambda rows=stages: _report(rows))
        finally:
            stages = None

    monkeypatch.setattr(nvfp4_rtx50_measure, "trace_nvfp4", trace)

    def run(*, z_image=True, alternate=False, reverse=False, fault=None):
        workload = (STAGES[_JOINT], _CONTEXT_STAGE) if z_image else (_STAGE,)
        affected_misses = {"extra-miss": (2, 1), "missing-miss": (1, 0), "canceling-misses": (2, 0)}.get(fault)
        miss_overrides = {}
        if affected_misses is not None:
            nontargets = tuple(("single", (_STAGE[1][0]._replace(rows=n, chunk_rows=n),), ()) for n in (7, 8))
            workload += nontargets
            miss_overrides = dict(zip(nontargets, affected_misses, strict=True))
        current = live
        if fault == "bypass-index":
            current = unindexed
        elif fault in ("tiles", "extra-index"):

            def current(projection):
                if fault == "extra-index":
                    nvfp4_matmul._indexed_triton_shapes(projection)
                result = live(projection)
                if fault == "tiles" and result is not None:
                    return result._replace(tiles=result.tiles[::-1] + result.tiles[:1])
                return result

        monkeypatch.setattr(nvfp4_matmul, "_select_triton_stage", current)
        if fault in ("stale-candidate-index", "invert-install", "late-invert", "missing-inactive", "shipping-tiles"):
            real_scope = nvfp4_rtx50_measure.candidate_scope

            @contextmanager
            def corrupt_scope(stack, names, requested_alternate):
                invert = fault == "invert-install" or (fault == "late-invert" and trace_count >= 4)
                with real_scope(stack, names, requested_alternate ^ invert), monkeypatch.context() as patches:
                    if fault == "stale-candidate-index":
                        patches.setattr(nvfp4_tuning, "_PROFILE_INDEX", index)
                    elif fault == "missing-inactive":
                        del nvfp4_tuning._PROFILES["single"][stack][_STAGE]
                    elif fault == "shipping-tiles":
                        nvfp4_tuning._PROFILES["group"][stack][STAGES[_JOINT]] = ((16, 64, 64, 4, 2),) * 2
                    yield

            monkeypatch.setattr(nvfp4_rtx50_measure, "candidate_scope", corrupt_scope)
        if fault == "shared-selected-tiles":
            select_tiles = nvfp4_tuning.select_triton_tiles

            def corrupt_selected_tiles(context, kind, shapes, *, order=()):
                if stages is not None and trace_count == 4 and (kind, shapes, order) == _CONTEXT_STAGE:
                    return case_tiles((_CONTEXT,), not alternate)[_CONTEXT]
                return select_tiles(context, kind, shapes, order=order)

            monkeypatch.setattr(nvfp4_tuning, "select_triton_tiles", corrupt_selected_tiles)

        def measure(forward, device, arm):
            assert stages is None
            assert nvfp4_matmul._select_triton_stage is (unindexed if arm == "baseline" else current)
            assert (profile_index := nvfp4_tuning._PROFILE_INDEX).source is nvfp4_tuning._PROFILES or fault
            assert (profile_index is index) == (arm != "candidate" or fault == "stale-candidate-index")
            assert nvfp4_matmul._force_reference.get() == (arm == "reference")
            seconds = {"reference": 8, "baseline": 6, "indexed": 4, "candidate": 2}[arm]
            timed.append(arm)
            return forward(), {"wall_seconds": seconds}

        monkeypatch.setattr(nvfp4_rtx50_measure, "measure", measure)

        def forward():
            for stage in workload:
                shapes = stage[1]
                row = shapes[0]
                x = torch.empty((row.rows, row.k), device="meta")
                w = torch.empty((row.n, row.k // 2), device="meta")
                operands = tuple((w, None, None, w[0] if shape.bias else None) for shape in shapes)
                projection = nvfp4_matmul._Projection(x, operands, context, None)
                route = "reference_fused"
                misses = 0
                if not nvfp4_matmul._force_reference.get() and not (fault == "no-calls" and trace_count == 3):
                    if fault == "extra-select" and stages is not None and trace_count == 3:
                        nvfp4_matmul._select_triton_stage(projection)
                    calls = miss_overrides.get(stage, 1) if stages is not None and trace_count == 4 else 1
                    for _ in range(calls):
                        if nvfp4_matmul._select_triton_stage(projection) is not None:
                            route = "triton"
                        else:
                            misses += 1
                if stages is not None:
                    observed = _row(stage, route, 1)
                    if misses:
                        observed["counts"]["triton_shape_misses"] = misses
                    if fault == "dispatch" and trace_count == 3:
                        observed["route"] = "reference_eager"
                        observed["counts"]["eager_pack_calls"] = observed["counts"].pop("fused_pack_calls")
                    stages.append(observed)
            return tuple(torch.zeros(1) for _ in range(9))

        try:
            return nvfp4_rtx50_measure.compare(
                forward,
                device,
                _STACK,
                baseline={_JOINT: 1} if z_image else {},
                additions={_CONTEXT if z_image else _AUDIO: 1},
                pairs=4,
                alternate=alternate,
                reverse=reverse,
                selector=True,
            )
        finally:
            assert nvfp4_matmul._select_triton_stage is current
            assert nvfp4_tuning._PROFILES is profiles and nvfp4_tuning._PROFILE_INDEX is index
            assert not nvfp4_matmul._force_reference.get()
            assert stages is None

    return run, timed


@pytest.mark.parametrize(("z_image", "reverse"), [(True, False), (False, True)], ids=["z-image", "ltx-reverse"])
def test_selector_times_and_validates_each_arm_in_counterbalanced_blocks(selector_run, z_image, reverse):
    run, timed = selector_run
    report = run(z_image=z_image, reverse=reverse)
    orders = [block["order"] for block in report["warm_blocks"]]
    arms = ("reference", "baseline", "indexed", "candidate")
    assert tuple(report["first_resident_denoise"]) == tuple(report["warmup"]) == arms
    assert tuple(timed) == arms * 2 + sum(orders, ())
    assert orders[0] == (arms[::-1] if reverse else arms)
    assert all(set(column) == set(arms) for column in zip(*orders, strict=True))
    assert len({pair for order in orders for pair in pairwise(order)}) == 12
    comparisons = report["comparisons"]
    assert comparisons["indexed_to_baseline"] == {"median_wall_ratio": 4 / 6, "wins": 4}
    assert comparisons["candidate_to_indexed"] == {"median_wall_ratio": 2 / 4, "wins": 4}
    assert comparisons["candidate_to_baseline"] == {"median_wall_ratio": 2 / 6, "wins": 4}
    assert [comparisons[f"{arm}_to_reference"]["median_wall_ratio"] for arm in arms[1:]] == [6 / 8, 4 / 8, 2 / 8]
    counts = report["selector_trace"]
    assert [counts[arm]["index_calls"] for arm in arms] == ([0, 0, 2, 2] if z_image else [0, 0, 1, 1])
    assert [counts[arm]["hits"] for arm in arms] == ([0, 1, 1, 2] if z_image else [0, 0, 0, 1])
    assert [counts[arm]["index_shape_hits"] for arm in arms] == ([0, 0, 1, 2] if z_image else [0, 0, 0, 1])
    assert set(report["candidate_tiles"]) == set(CANDIDATES)


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        ("bypass-index", "indexed used an unexpected NVFP4 selector path"),
        ("extra-index", "indexed used an unexpected NVFP4 selector path"),
        ("no-calls", "indexed did not exercise the NVFP4 shape index"),
        ("extra-select", "indexed selector calls disagreed with the traced NVFP4 dispatch"),
        ("dispatch", "Indexed and baseline selectors published different NVFP4 dispatch"),
        ("tiles", "indexed selected different NVFP4 tiles"),
        ("stale-candidate-index", "candidate used an unexpected NVFP4 selector path"),
    ],
)
def test_selector_rejects_missing_extra_or_different_dispatch_before_warm_timings(selector_run, fault, error):
    run, timed = selector_run
    with pytest.raises(RuntimeError, match=error):
        run(z_image=fault not in ("no-calls", "dispatch"), fault=fault)
    assert len(timed) == 8


@pytest.mark.parametrize("fault", ["invert-install", "missing-inactive", "shipping-tiles", "late-invert"])
def test_selector_checks_complete_requested_table_on_each_install(selector_run, fault):
    run, timed = selector_run
    with pytest.raises(RuntimeError, match="candidate installed NVFP4 plans differ"):
        run(alternate=True, fault=fault)
    assert len(timed) == (11 if fault == "late-invert" else 3)


def test_selector_rejects_wrong_tiles_even_when_both_selectors_choose_them(selector_run):
    run, timed = selector_run
    with pytest.raises(RuntimeError, match="candidate selected unexpected NVFP4 tiles"):
        run(fault="shared-selected-tiles")
    assert len(timed) == 8


@pytest.mark.parametrize("fault", ["extra-miss", "missing-miss", "canceling-misses"])
def test_selector_counts_each_rows_lookups_even_when_both_traces_agree(selector_run, fault):
    run, timed = selector_run
    with pytest.raises(RuntimeError, match="candidate expected warmed reference_fused counts"):
        run(fault=fault)
    assert len(timed) == 8

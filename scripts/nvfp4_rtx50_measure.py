"""Compare complete resident denoises against shipping dispatch with a protected PyTorch oracle."""

import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from functools import wraps
from statistics import median
from unittest.mock import patch

import psutil
import torch

from invokeai.backend.ltx2.guidance import LTX2Guidance
from invokeai.backend.quantization import nvfp4_matmul as matmul
from invokeai.backend.quantization.nvfp4_health import matmul_health
from invokeai.backend.quantization.nvfp4_tuning import StackFingerprint, Stage, StageKind, Tile
from scripts.nvfp4_rtx50_candidates import (
    _STAGES,
    CANDIDATES,
    candidate_scope,
    case_tiles,
    stack_plans,
    validate_dispatch,
)
from scripts.nvfp4_z_image import DENOISE_STEPS
from scripts.trace_nvfp4 import trace_nvfp4

Denoise = Callable[[], tuple[torch.Tensor, ...]]
_Z_OUTPUTS = (*(f"denoising step {i + 1}" for i in range(DENOISE_STEPS)), "final latent")
_LTX_OUTPUTS = ("video latent", "audio latent")
# Each arm occupies every position and precedes every other arm once per cycle.
_SELECTOR_ORDERS = (
    ("reference", "baseline", "indexed", "candidate"),
    ("baseline", "candidate", "reference", "indexed"),
    ("candidate", "indexed", "baseline", "reference"),
    ("indexed", "reference", "candidate", "baseline"),
)


def check_outputs(
    outputs: tuple[torch.Tensor, ...],
    reference: tuple[torch.Tensor, ...] | None,
    arm: str,
    labels: tuple[str, ...] = _Z_OUTPUTS,
) -> tuple[torch.Tensor, ...]:
    if len(outputs) != len(labels):
        raise RuntimeError(f"{arm} returned {len(outputs)} outputs, expected {len(labels)}")
    actual = tuple(tensor.to("cpu", copy=True, memory_format=torch.contiguous_format) for tensor in outputs)
    for index, tensor in enumerate(actual):
        label = labels[index]
        if not tensor.numel() or not torch.isfinite(tensor).all():
            raise RuntimeError(f"{arm} produced an empty or non-finite tensor at {label}")
        if reference is not None:
            expected = reference[index]
            if (
                tensor.dtype != expected.dtype
                or tensor.shape != expected.shape
                or not torch.equal(tensor.reshape(-1).view(torch.uint8), expected.reshape(-1).view(torch.uint8))
            ):
                raise RuntimeError(f"{arm} was not bitwise equal to protected PyTorch at {label}")
    return actual if reference is None else reference


def measure(forward: Denoise, device: torch.device, arm: str) -> tuple[tuple[torch.Tensor, ...], dict]:
    torch.cuda.synchronize(device)
    torch.cuda.reset_peak_memory_stats(device)
    allocated = torch.cuda.memory_allocated(device)
    reserved = torch.cuda.memory_reserved(device)
    before = Counter(matmul_health.fallback_counts())
    started = time.perf_counter()
    outputs = forward()
    torch.cuda.synchronize(device)
    seconds = time.perf_counter() - started
    fallbacks = dict(Counter(matmul_health.fallback_counts()) - before)
    if fallbacks:
        raise RuntimeError(f"{arm} recorded NVFP4 fallback during denoising: {fallbacks}")
    return outputs, {
        "wall_seconds": seconds,
        "allocated_before_bytes": allocated,
        "reserved_before_bytes": reserved,
        "peak_allocated_bytes": torch.cuda.max_memory_allocated(device),
        "peak_reserved_bytes": torch.cuda.max_memory_reserved(device),
        "health_fallback_counts": fallbacks,
    }


@contextmanager
def _trace_selector(arm: str, plans: dict[StageKind, dict[Stage, tuple[Tile, ...]]]) -> Iterator[dict[str, int]]:
    """Compare the live decision with the original selector on the current table, including misses."""
    live = matmul._select_triton_stage
    original = matmul._select_triton_stage_unindexed
    shapes = matmul._indexed_triton_shapes
    indexed = arm in ("indexed", "candidate")
    counts = {"calls": 0, "hits": 0, "index_calls": 0, "index_shape_hits": 0}

    @wraps(shapes)
    def count_shapes(*args, **kwargs):
        counts["index_calls"] += 1
        result = shapes(*args, **kwargs)
        counts["index_shape_hits"] += result is not None
        return result

    @wraps(live)
    def select(*projections, **kwargs):
        counts["calls"] += 1
        before = counts["index_calls"]
        result = live(*projections, **kwargs)
        counts["hits"] += result is not None
        stage = "group" if len(projections[0].operands) > 1 else "single"
        order = kwargs.get("order", ())
        wants_index = indexed and len(projections) == 1 and not order and stage in plans
        if counts["index_calls"] - before != wants_index:
            raise RuntimeError(f"{arm} used an unexpected NVFP4 selector path")
        if indexed and result != original(*projections, **kwargs):
            raise RuntimeError(f"{arm} selected different NVFP4 tiles or geometry from the original selector")
        if result is not None:
            key = result.stage, result.shapes, order
            if result.tiles != plans.get(result.stage, {}).get(key):
                raise RuntimeError(f"{arm} selected unexpected NVFP4 tiles for {key}")
        return result

    with (
        patch.object(matmul, "_select_triton_stage", select),
        patch.object(matmul, "_indexed_triton_shapes", count_shapes),
    ):
        yield counts
    if indexed and not counts["index_calls"]:
        raise RuntimeError(f"{arm} did not exercise the NVFP4 shape index")
    if arm == "reference" and counts["calls"]:
        raise RuntimeError("Protected PyTorch entered the NVFP4 Triton selector")


def compare(
    forward: Denoise,
    device: torch.device,
    stack: StackFingerprint,
    *,
    baseline: dict[str, int],
    additions: dict[str, int],
    pairs: int,
    alternate: bool,
    reverse: bool,
    selector: bool = False,
    capture: Callable[[], AbstractContextManager[list[str]]] | None = None,
) -> dict:
    """Check every timed output outside its timer. Only separate warmed forwards carry trace hooks."""
    if pairs < 1:
        raise ValueError("Expected at least one warm timing pair")
    names = tuple(CANDIDATES if selector else additions)
    tiles = case_tiles(names, alternate)
    release_plans = stack_plans(stack) if selector else {}
    candidate_plans = {kind: plans.copy() for kind, plans in release_plans.items()}
    if selector:
        for name, vector in tiles.items():
            stage = _STAGES[name]
            candidate_plans.setdefault(stage[0], {})[stage] = vector
    labels = _LTX_OUTPUTS if capture else _Z_OUTPUTS
    # A zero-hit control still installs its plans. An empty set measures shipping against itself.
    expected = {
        "reference": {},
        "baseline": baseline,
        **({"indexed": baseline} if selector else {}),
        "candidate": baseline | {name: hits for name, hits in additions.items() if hits},
    }
    process = psutil.Process()
    reference = None

    @contextmanager
    def scope(arm):
        if arm == "reference":
            active = matmul.use_nvfp4_reference_strategy()
        elif arm == "baseline" and selector:
            active = patch.object(matmul, "_select_triton_stage", matmul._select_triton_stage_unindexed)
        elif arm == "candidate" and names:
            active = candidate_scope(stack, names, alternate)
        else:
            active = nullcontext()
        plans = candidate_plans if arm == "candidate" else release_plans
        with active:
            if selector and stack_plans(stack) != plans:
                raise RuntimeError(f"{arm} installed NVFP4 plans differ from the expected stack plans")
            yield plans

    def sample(arm, phase):
        nonlocal reference
        print(f"{phase} for {arm}", flush=True)
        with scope(arm):
            outputs, timing = measure(forward, device, arm)
        timing["process_rss_bytes"] = process.memory_info().rss
        reference = check_outputs(outputs, reference, arm, labels)
        return timing

    first = {arm: sample(arm, "First resident denoise") for arm in expected}
    warmup = {arm: sample(arm, "Warmup") for arm in expected}
    dispatch = {}
    selector_trace = {}
    for arm, hits in expected.items():
        print(f"Tracing {arm} dispatch", flush=True)
        with (
            scope(arm) as plans,
            _trace_selector(arm, plans) if selector else nullcontext({}) as selector_counts,
            trace_nvfp4(device) as trace,
            capture() if capture else nullcontext([]) as predictions,
        ):
            outputs = forward()
        check_outputs(outputs, reference, arm, labels)
        del outputs
        dispatch[arm], logical = validate_dispatch(trace.report(), arm, hits, selector=selector)
        if selector:
            counts = Counter()
            for row in dispatch[arm]["routes"]:
                counts.update(row["counts"])
            selections, misses = counts["triton_shape_hits"], counts["triton_shape_misses"]
            if (selector_counts["calls"], selector_counts["hits"]) != (selections + misses, selections):
                raise RuntimeError(f"{arm} selector calls disagreed with the traced NVFP4 dispatch")
            selector_trace[arm] = selector_counts
            if arm == "indexed" and dispatch[arm] != dispatch["baseline"]:
                raise RuntimeError("Indexed and baseline selectors published different NVFP4 dispatch")
        if arm == "reference":
            reference_logical = logical
            reference_predictions = predictions
        elif logical != reference_logical:
            raise RuntimeError(f"{arm} published different logical NVFP4 projections from protected PyTorch")
        if capture and (not predictions or len(predictions) != len(reference_predictions)):
            raise RuntimeError(f"{arm} returned incomplete LTX guidance predictions")
        for index, (actual, target) in enumerate(zip(predictions, reference_predictions, strict=True)):
            if actual != target:
                passes = LTX2Guidance().passes
                step, position = divmod(index // 2, len(passes))
                stream = ("video", "audio")[index % 2]
                raise RuntimeError(
                    f"{arm} differed from protected PyTorch at step {step + 1}, "
                    f"guidance pass {passes[position]}, {stream} prediction"
                )

    orders = _SELECTOR_ORDERS if selector else (("baseline", "candidate"), ("candidate", "baseline"))
    samples = []
    for index in range(pairs):
        order = orders[index % len(orders)]
        if reverse:
            order = order[::-1]
        label = "block" if selector else "pair"
        timings = {arm: sample(arm, f"Warm {label} {index + 1}/{pairs}") for arm in order}
        samples.append({"order": order, **timings})

    def paired_ratios(numerator, denominator):
        return [sample[numerator]["wall_seconds"] / sample[denominator]["wall_seconds"] for sample in samples]

    if selector:
        comparisons = {}
        for numerator, denominator in (
            ("indexed", "baseline"),
            ("candidate", "indexed"),
            ("candidate", "baseline"),
            ("baseline", "reference"),
            ("indexed", "reference"),
            ("candidate", "reference"),
        ):
            ratios = paired_ratios(numerator, denominator)
            comparisons[f"{numerator}_to_{denominator}"] = {
                "median_wall_ratio": median(ratios),
                "wins": sum(ratio < 1 for ratio in ratios),
            }
        timings = {"warm_blocks": samples, "comparisons": comparisons, "selector_trace": selector_trace}
    else:
        ratios = paired_ratios("candidate", "baseline")
        timings = {
            "warm_pairs": samples,
            "median_candidate_to_baseline_wall_ratio": median(ratios),
            "candidate_wins": sum(ratio < 1 for ratio in ratios),
        }
    return {
        "first_resident_denoise": first,
        "first_resident_denoise_scope": "First call per arm, including any compilation, with shared process caches",
        "warmup": warmup,
        **timings,
        "candidate_tiles": tiles,
        "dispatch": dispatch,
        "dispatch_scope": "Separate warmed traces. Timed runs check health fallback counts and output parity.",
        "correctness": {
            "finite": True,
            "bitwise_equal": True,
            "timed_outputs_per_run": len(labels),
            "untimed_ltx_prediction_digests_per_arm": len(reference_predictions),
        },
    }

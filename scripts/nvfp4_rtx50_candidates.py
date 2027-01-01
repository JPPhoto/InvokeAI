"""Benchmark-only desktop RTX 50 plans and warmed resident dispatch checks."""

from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from math import ceil
from unittest.mock import patch

from invokeai.backend.quantization import nvfp4_tuning as tuning
from invokeai.backend.quantization.nvfp4_tuning import ProjectionShape, StackFingerprint, Stage, StageKind, Tile
from scripts.benchmark_nvfp4 import _RTX50_TARGETS, _cases, _shared_cases
from scripts.nvfp4_rtx50_profiles import STAGES

# One-based positions in the two-seed synthetic sweep, ranked by worst-case speedup.
CANDIDATES: dict[str, int] = {
    "ltx-9-video-text-cross-perturbed": 1,
    "ltx-9-video-av-cross-perturbed": 1,
    "ltx-9-audio-ff-in": 2,
    "ltx-9-audio-av-cross-perturbed": 1,
    "ltx-33-video-av-cross-perturbed": 1,
    "ltx-33-audio-self": 2,
    "ltx-33-audio-ff-in": 2,
    "ltx-33-audio-av-cross-perturbed": 1,
    "z-image-context-refiner-text512-qkv": 1,
}
CONTROLS = (
    "ltx-9-video-av-cross",
    "ltx-9-audio-text-cross",
    "ltx-33-video-av-cross",
    "ltx-33-audio-text-cross",
    "ltx-33-audio-av-cross",
)
_EXCLUDED = (*CONTROLS, "ltx-9-video-text-cross")
_CASES = _cases() | _shared_cases()
_STAGES = STAGES | {name: _CASES[name] for name in CANDIDATES}


def case_tiles(names: tuple[str, ...], alternate: bool) -> dict[str, tuple[Tile, ...]]:
    """Keep vectors in projection order (Q/K/V), including for V/Q/K execution."""
    plans = {}
    for name in names:
        if name not in CANDIDATES:
            raise ValueError(f"Unknown desktop RTX 50 candidate: {name}")
        first = CANDIDATES[name] - 1
        plans[name] = _RTX50_TARGETS[name][1 - first if alternate else first]
    return plans


def stack_plans(stack: StackFingerprint) -> dict[StageKind, dict[Stage, tuple[Tile, ...]]]:
    """Snapshot the active stack's exact plans, including nested entries shared by release stacks."""
    return {
        kind: plans.copy() for kind, by_stack in tuning._PROFILES.items() if (plans := by_stack.get(stack)) is not None
    }


@contextmanager
def candidate_scope(stack: StackFingerprint, names: tuple[str, ...], alternate: bool) -> Iterator[None]:
    """Add exact plans for the admitted stack in a dedicated benchmark process."""
    profiles = tuning._PROFILES.copy()
    for name, tiles in case_tiles(names, alternate).items():
        stage = _STAGES[name]
        kind = stage[0]
        by_stack = profiles.get(kind, {})
        active = by_stack.get(stack, {})
        if stage in active:
            raise RuntimeError(f"Candidate {name} would replace an existing profile")
        # Desktop stacks share their shipping tables. Replace only the active stack's mapping.
        profiles[kind] = by_stack | {stack: active | {stage: tiles}}
    with (
        patch.object(tuning, "_PROFILES", profiles if names else tuning._PROFILES),
        patch.object(
            tuning, "_PROFILE_INDEX", tuning._build_profile_index(profiles) if names else tuning._PROFILE_INDEX
        ),
    ):
        for name in _EXCLUDED:
            if tuning.has_triton_stage(_CASES[name]):
                raise RuntimeError(f"Unexpected ordinary cross-attention profile: {name}")
        yield


def validate_dispatch(
    report: dict, arm: str, expected: dict[str, int], *, selector: bool = False
) -> tuple[dict, Counter[ProjectionShape]]:
    if report["health_fallback_counts"]:
        raise RuntimeError(f"{arm} recorded NVFP4 fallback in the trace: {report['health_fallback_counts']}")
    if not report["native_projections"] or report["decoded_projections"]:
        raise RuntimeError(f"{arm} did not keep all traced NVFP4 projections native")

    wanted = Counter({_STAGES[name]: hits for name, hits in expected.items()})
    published: Counter[Stage] = Counter()
    logical: Counter[ProjectionShape] = Counter()
    routes = []
    for row in report["stages"]:
        stage, resident, route, calls, counts = (row[key] for key in ("stage", "resident", "route", "calls", "counts"))
        if (
            calls <= 0
            or len(resident) != len(stage[1])
            or not all(resident)
            or route not in {"reference_eager", "reference_fused", "triton"}
        ):
            raise RuntimeError(f"{arm} recorded an incomplete or nonresident NVFP4 dispatch: {row}")
        chunks = [ceil(shape.rows / shape.chunk_rows) for shape in stage[1]]
        # Cross-attention checks Q and shared K/V separately, but reads their statuses together.
        inputs = 2 if stage[0] == "cross" else 1
        packs = calls * sum(chunks[:inputs])
        multiplies = calls * sum(chunks)
        warm = {"scale_checks": calls * inputs, "status_reads": calls, "host_reads": calls}
        if route == "triton":
            if stage not in wanted:
                raise RuntimeError(f"{arm} published an unexpected Triton stage: {stage}")
            warm.update(
                triton_hits=calls,
                triton_shape_hits=calls,
                guarded_pack_launches=packs,
                triton_matmul_launches=multiplies,
            )
            published[stage] += calls
        else:
            warm.update(reference_hits=calls, reference_matmul_launches=multiplies)
            warm["fused_pack_calls" if route == "reference_fused" else "eager_pack_calls"] = packs
            if route == "reference_eager" and stage[1][0].calibrated:
                # Static eager packing checks finite input extrema separately from the scale status.
                warm["host_reads"] += calls
            if selector and arm != "reference":
                warm["triton_shape_misses"] = calls
            elif not selector and "triton_shape_misses" in counts:
                warm["triton_shape_misses"] = counts["triton_shape_misses"]
        if counts != warm:
            raise RuntimeError(f"{arm} expected warmed {route} counts {warm}, observed {row}")
        for shape in stage[1]:
            logical[shape._replace(chunk_rows=0)] += calls
        routes.append({key: row[key] for key in ("stage", "resident", "route", "calls", "counts")})

    if logical.total() != report["native_projections"]:
        raise RuntimeError(f"{arm} native projection count disagrees with the traced stages")
    if any(hits <= 0 for hits in wanted.values()) or published != wanted:
        observed = {name: published[_STAGES[name]] for name in expected}
        raise RuntimeError(f"{arm} published unexpected Triton dispatches. Expected {expected}, observed {observed}")
    return {
        "native_projections": report["native_projections"],
        "decoded_projections": report["decoded_projections"],
        "health_fallback_counts": report["health_fallback_counts"],
        "cases": {name: {"stage": _STAGES[name], "calls": published[_STAGES[name]]} for name in expected},
        "routes": routes,
    }, logical

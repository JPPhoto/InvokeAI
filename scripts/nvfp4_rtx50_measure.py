"""Compare complete resident denoises against shipping dispatch with a protected PyTorch oracle."""

import time
from collections import Counter
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from statistics import median

import psutil
import torch

from invokeai.backend.ltx2.guidance import LTX2Guidance
from invokeai.backend.quantization.nvfp4_health import matmul_health
from invokeai.backend.quantization.nvfp4_matmul import use_nvfp4_reference_strategy
from invokeai.backend.quantization.nvfp4_tuning import StackFingerprint
from scripts.nvfp4_rtx50_candidates import candidate_scope, case_tiles, validate_dispatch
from scripts.nvfp4_z_image import DENOISE_STEPS
from scripts.trace_nvfp4 import trace_nvfp4

Denoise = Callable[[], tuple[torch.Tensor, ...]]
_Z_OUTPUTS = (*(f"denoising step {i + 1}" for i in range(DENOISE_STEPS)), "final latent")
_LTX_OUTPUTS = ("video latent", "audio latent")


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
    capture: Callable[[], AbstractContextManager[list[str]]] | None = None,
) -> dict:
    """Check every timed output outside its timer. Only separate warmed forwards carry trace hooks."""
    if pairs < 1:
        raise ValueError("Expected at least one warm timing pair")
    names = tuple(additions)
    tiles = case_tiles(names, alternate)
    labels = _LTX_OUTPUTS if capture else _Z_OUTPUTS
    # A zero-hit control still installs its plans. An empty set measures shipping against itself.
    expected = {
        "reference": {},
        "baseline": baseline,
        "candidate": baseline | {name: hits for name, hits in additions.items() if hits},
    }
    process = psutil.Process()
    reference = None

    def scope(arm):
        if arm == "reference":
            return use_nvfp4_reference_strategy()
        if arm == "candidate" and names:
            return candidate_scope(stack, names, alternate)
        return nullcontext()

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
    for arm, hits in expected.items():
        print(f"Tracing {arm} dispatch", flush=True)
        with scope(arm), trace_nvfp4(device) as trace, capture() if capture else nullcontext([]) as predictions:
            outputs = forward()
        check_outputs(outputs, reference, arm, labels)
        del outputs
        dispatch[arm], logical = validate_dispatch(trace.report(), arm, hits)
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

    samples = []
    order = ("candidate", "baseline") if reverse else ("baseline", "candidate")
    for index in range(pairs):
        timings = {arm: sample(arm, f"Warm pair {index + 1}/{pairs}") for arm in order}
        samples.append({"order": order, **timings})
        order = order[::-1]
    ratios = [pair["candidate"]["wall_seconds"] / pair["baseline"]["wall_seconds"] for pair in samples]
    return {
        "first_resident_denoise": first,
        "first_resident_denoise_scope": "First call per arm, including any compilation, with shared process caches",
        "warmup": warmup,
        "warm_pairs": samples,
        "median_candidate_to_baseline_wall_ratio": median(ratios),
        "candidate_wins": sum(ratio < 1 for ratio in ratios),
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

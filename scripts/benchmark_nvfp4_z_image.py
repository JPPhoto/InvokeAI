"""Compare protected PyTorch NVFP4 and release Triton dispatch on resident Z-Image-Turbo.

Run from the repository root with one visible desktop RTX 50 GPU on a supported release stack::

    python -m scripts.benchmark_nvfp4_z_image --checkpoint PATH --output NEW.json

Use a calibrated NVFP4 checkpoint at 1024 or a dense BF16 checkpoint at 1024 or
2048. Dense weights are packed at load time. All arms use the same resident
transformer, seeded latent and synthetic conditioning.
"""

from __future__ import annotations

import argparse
import json
from contextlib import nullcontext
from pathlib import Path
from statistics import median
from unittest.mock import patch

import torch

from invokeai.backend.quantization import nvfp4_matmul, nvfp4_tuning
from scripts.nvfp4_rtx50_candidates import validate_dispatch
from scripts.nvfp4_rtx50_measure import Denoise, check_outputs, measure
from scripts.nvfp4_rtx50_profiles import require_stack
from scripts.nvfp4_z_image import DENOISE_STEPS, make_denoiser, resident_transformer
from scripts.trace_nvfp4 import trace_nvfp4

_BASELINE = "baseline"
_GROUPED = "candidate"
_SINGLE = "single_only"


def _workload(
    size: int, calibrated: bool, joint_blocks: int, image_blocks: int
) -> tuple[int, dict[str, dict[str, int]]]:
    joint = joint_blocks * DENOISE_STEPS
    image = image_blocks * DENOISE_STEPS
    if calibrated:
        return 128, {_GROUPED: {"trace-001": joint, "trace-002": joint}}
    if size == 1024:
        return 512, {_GROUPED: {"z-image-1024-joint-text512-w1-w3": joint}}
    return 512, {
        _GROUPED: {
            "z-image-2048-joint-text512-w1-w3": joint,
            "z-image-2048-image-refiner-w1-w3": image,
        },
        _SINGLE: {"z-image-2048-joint-text512-ff-in": 2 * joint},
    }


def _compare(forward: Denoise, device: torch.device, plans: dict[str, dict[str, int]], pairs: int) -> dict:
    reference = None

    def scope(arm):
        if arm == _BASELINE:
            return nvfp4_matmul.use_nvfp4_reference_strategy()
        if arm == _SINGLE:
            return patch.object(
                nvfp4_tuning,
                "_PROFILES",
                {stage: profiles for stage, profiles in nvfp4_tuning._PROFILES.items() if stage != "group"},
            )
        return nullcontext()

    def sample(arm, phase):
        nonlocal reference
        print(f"{phase} for {arm}", flush=True)
        with scope(arm):
            outputs, timing = measure(forward, device, arm)
        reference = check_outputs(outputs, reference, arm)
        return timing

    arms = (_BASELINE, *plans)
    cold = {arm: sample(arm, "First resident denoise") for arm in arms}
    warmup = {arm: sample(arm, "Warmup") for arm in arms}
    comparisons = {}
    for candidate in plans:
        samples = []
        for index in range(pairs):
            order = (_BASELINE, candidate) if index % 2 == 0 else (candidate, _BASELINE)
            phase = f"Warm pair {index + 1}/{pairs} ({candidate} comparison)"
            timings = {arm: sample(arm, phase) for arm in order}
            samples.append({"order": order, **timings})
        ratios = [row[candidate]["wall_seconds"] / row[_BASELINE]["wall_seconds"] for row in samples]
        comparisons[candidate] = {"warm_pairs": samples, "median_candidate_to_baseline_wall_ratio": median(ratios)}

    dispatch = {}
    baseline_logical = None
    for arm in arms:
        print(f"Tracing {arm} dispatch", flush=True)
        with scope(arm), trace_nvfp4(device) as trace:
            outputs = forward()
        check_outputs(outputs, reference, arm)
        del outputs
        dispatch[arm], logical = validate_dispatch(trace.report(), arm, plans.get(arm, {}))
        if baseline_logical is None:
            baseline_logical = logical
        elif logical != baseline_logical:
            raise RuntimeError(f"{arm} did not publish the same logical NVFP4 projections as baseline")

    return {
        "first_resident_denoise": cold,
        "warmup": warmup,
        "comparisons": comparisons,
        "dispatch": dispatch,
        "correctness": {"finite": True, "bitwise_equal": True, "step_predictions": DENOISE_STEPS, "final_latent": True},
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--checkpoint", type=Path, required=True, help="Local Z-Image-Turbo safetensors checkpoint")
    parser.add_argument("--output", type=Path, required=True, help="Write a new JSON report after all checks pass")
    parser.add_argument("--size", type=int, choices=(1024, 2048), default=1024, help="Square image size in pixels")
    parser.add_argument("--pairs", type=int, default=3, help="Number of warm pairs per comparison")
    parser.add_argument("--seed", type=int, default=10728, help="Seed for the latent and synthetic conditioning")
    args = parser.parse_args(argv)
    if args.pairs < 1:
        parser.error("--pairs must be positive")
    if not 0 <= args.seed < 2**64:
        parser.error("--seed must be between 0 and 2**64 - 1")
    if not args.checkpoint.is_file():
        parser.error("--checkpoint must be an existing file")
    if args.output.exists() or args.output.is_symlink() or not args.output.parent.is_dir():
        parser.error("--output must name a new file in an existing directory")
    if torch.cuda.device_count() != 1:
        parser.error("Z-Image NVFP4 validation requires exactly one visible NVIDIA CUDA device")

    device = torch.device("cuda:0")
    with torch.inference_mode(), torch.cuda.device(device), patch.object(nvfp4_matmul, "_nvfp4_compute_override", True):
        stack = require_stack(device)
        print(f"Loading resident Z-Image transformer on {stack.gpu}", flush=True)
        with resident_transformer(args.checkpoint, device, size=args.size) as (model, calibrated):
            tokens, plans = _workload(args.size, calibrated, len(model.layers), len(model.noise_refiner))
            forward = make_denoiser(model, device, size=args.size, tokens=tokens, seed=args.seed)
            print(f"Benchmarking {args.size}x{args.size} with {tokens} synthetic caption tokens", flush=True)
            report = _compare(forward, device, plans, args.pairs)
            del forward, model

    report.update(
        stack=stack._asdict(),
        checkpoint_type="calibrated_nvfp4" if calibrated else "dense_bf16_to_nvfp4",
        width=args.size,
        height=args.size,
        text_tokens=tokens,
        seed=args.seed,
        first_resident_denoise_scope="First call per arm in one process with shared caches, excluding model load",
    )
    payload = json.dumps(report, indent=2, allow_nan=False) + "\n"
    with args.output.open("x", encoding="utf-8") as stream:
        stream.write(payload)
    print("Wrote validation report.", flush=True)


if __name__ == "__main__":
    main()

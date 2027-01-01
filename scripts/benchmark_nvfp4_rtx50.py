r"""Measure offline desktop RTX 50 NVFP4 candidates on resident BF16-to-NVFP4 transformers.

Supply one or both local checkpoints. Run from the repository root, for example::

    python -m scripts.benchmark_nvfp4_rtx50 --ltx-checkpoint DEV.safetensors \
        --z-image-checkpoint TURBO.safetensors --output NEW.zip

Completed JSON reports are also saved incrementally in NEW.reports/.
"""

import argparse
import json
import time
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import NamedTuple
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

import psutil
import torch

from invokeai.backend.ltx2.constants import LTX2_DEFAULT_FPS, LTX2_MAX_SEQUENCE_LENGTH
from invokeai.backend.quantization import nvfp4_matmul
from invokeai.backend.quantization.nvfp4_tuning import StackFingerprint
from scripts import nvfp4_ltx2 as ltx
from scripts import nvfp4_z_image as z_image
from scripts.benchmark_nvfp4_z_image import _workload
from scripts.nvfp4_rtx50_candidates import CANDIDATES, CONTROLS
from scripts.nvfp4_rtx50_measure import compare
from scripts.nvfp4_rtx50_profiles import require_stack

_CONTEXT = "z-image-context-refiner-text512-qkv"


class _Job(NamedTuple):
    name: str
    cases: tuple[str, ...]
    frames: int = 0
    size: int = 0
    tokens: int = 0


def _jobs(args: argparse.Namespace, skipped: dict[str, str]) -> dict[str, list[_Job]]:
    plan = {}
    for family, checkpoint in (("ltx", args.ltx_checkpoint), ("z-image", args.z_image_checkpoint)):
        cases = []
        for name in CANDIDATES:
            if not name.startswith(family + "-"):
                continue
            if not checkpoint:
                skipped[name] = (
                    "no checkpoint supplied for workload exercising this installed plan"
                    if args.mode == "selector"
                    else "no checkpoint supplied"
                )
            elif args.case and name not in args.case:
                skipped[name] = "excluded by --case"
            else:
                cases.append(name)
        if not cases:
            continue
        jobs = []
        plan[family] = jobs
        if family == "z-image":
            sizes = [(1024, n) for n in (480, 481, 513)] if args.mode == "control" else [(1024, 512), (2048, 512)]
            for size, tokens in sizes:
                jobs.append(_Job(f"z-image-{size}-text{tokens}", tuple(cases), size=size, tokens=tokens))
        elif args.mode == "control":
            jobs.append(_Job("ltx-17", tuple(cases), frames=17))
        else:
            for frames in (9, 33):
                selected = tuple(name for name in cases if name.startswith(f"ltx-{frames}-"))
                if args.mode == "individual":
                    jobs.extend(_Job(name, (name,), frames=frames) for name in selected)
                elif selected:
                    jobs.append(_Job(f"ltx-{frames}", selected, frames=frames))
    return plan


def _run_job(
    job: _Job, model: torch.nn.Module, device: torch.device, stack: StackFingerprint, args: argparse.Namespace
) -> dict:
    baseline = {}
    capture = None
    seed = args.seed if args.seed is not None else (42 if job.frames else 10728)
    if job.frames:
        width, height = ltx.SIZES[job.frames]
        config = {"frames": job.frames, "steps": args.steps, "seed": seed}
        metadata = {
            "width": width,
            "height": height,
            "fps": LTX2_DEFAULT_FPS,
            "text_tokens": LTX2_MAX_SEQUENCE_LENGTH,
        }
        hits = ltx.expected_hits(job.frames, args.steps)
        additions = {name: 0 if job.frames == 17 else hits[name] for name in job.cases}
        forward = ltx.make_denoiser(model, device, **config)
        capture = partial(ltx.capture_predictions, model, args.steps)
    else:
        config = {"size": job.size, "tokens": job.tokens, "seed": seed}
        metadata = {"width": job.size, "height": job.size, "steps": z_image.DENOISE_STEPS}
        # Diffusers pads the caption to a multiple of 32 before both context and joint attention.
        additions = {_CONTEXT: 0}
        if 481 <= job.tokens <= 512:
            _, plans = _workload(job.size, False, len(model.layers), len(model.noise_refiner))
            baseline = plans["candidate"]
            if not model.context_refiner:
                raise RuntimeError("Expected context refiner blocks for the 512-row Z-Image candidate")
            additions[_CONTEXT] = len(model.context_refiner) * z_image.DENOISE_STEPS
        forward = z_image.make_denoiser(model, device, **config)
    result = compare(
        forward,
        device,
        stack,
        baseline=baseline,
        additions={} if args.mode == "noise" else additions,
        pairs=args.pairs,
        alternate=args.alternate,
        reverse=args.reverse,
        selector=args.mode == "selector",
        capture=capture,
    )
    return {**metadata, **config, **result}


def _run(
    args: argparse.Namespace,
    plan: dict[str, list[_Job]],
    summary: dict,
    save: Callable[[str, dict], None],
) -> None:
    if torch.cuda.device_count() != 1:
        raise RuntimeError("Expected exactly one visible NVIDIA CUDA device")
    device = torch.device("cuda:0")
    with (
        torch.inference_mode(),
        torch.cuda.device(device),
        patch.object(nvfp4_matmul, "_nvfp4_compute_override", True),
    ):
        stack = require_stack(device)
        summary["stack"] = stack._asdict()
        for family, jobs in plan.items():
            summary["failed_at"] = f"load-{family}"
            print(f"Loading {family} on {stack.gpu}", flush=True)
            resident = (
                ltx.resident_transformer(args.ltx_checkpoint, device)
                if family == "ltx"
                else z_image.resident_transformer(args.z_image_checkpoint, device, size=jobs[0].size, dense_only=True)
            )
            torch.cuda.synchronize(device)
            torch.cuda.reset_peak_memory_stats(device)
            start = time.perf_counter()
            with resident as loaded:
                torch.cuda.synchronize(device)
                summary["load"][family] = {
                    "wall_seconds": time.perf_counter() - start,
                    "peak_allocated_bytes": torch.cuda.max_memory_allocated(device),
                    "peak_reserved_bytes": torch.cuda.max_memory_reserved(device),
                    "process_rss_bytes": psutil.Process().memory_info().rss,
                }
                for job in jobs:
                    summary["failed_at"] = job.name
                    print(f"Benchmarking {job.name}", flush=True)
                    save(job.name, _run_job(job, loaded if job.frames else loaded[0], device, stack, args))
                    summary["completed"].append(job.name)
                del loaded
                summary["failed_at"] = f"unload-{family}"


def _parse_args(argv: list[str] | None) -> tuple[argparse.Namespace, Path]:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ltx-checkpoint", type=Path, help="Original LTX-2.5 Dev BF16 transformer")
    parser.add_argument("--z-image-checkpoint", type=Path, help="Original Z-Image Turbo BF16 transformer")
    parser.add_argument("--output", required=True, type=Path, help="New ZIP file in an existing directory")
    parser.add_argument("--pairs", type=int, default=8, help="Warm pairs or four-arm selector blocks (default 8)")
    parser.add_argument("--steps", type=int, default=30, help="LTX denoise steps (default 30, use 1 for smoke)")
    parser.add_argument("--seed", type=int, help="Override LTX seed 42 and Z-Image seed 10728")
    parser.add_argument("--alternate", action="store_true", help="Use each candidate's other screened tile vector")
    parser.add_argument("--reverse", action="store_true", help="Reverse the order within every warm pair or block")
    parser.add_argument("--case", choices=CANDIDATES, action="append", help="Restrict combined or individual cases")
    parser.add_argument(
        "--mode",
        choices=("combined", "individual", "noise", "control", "selector"),
        default="combined",
        help="Compare matching candidates together, one at a time, shipping against itself, nearby shapes, "
        "or four arms that isolate selector and profile changes",
    )
    args = parser.parse_args(argv)
    if args.pairs < 1 or args.steps < 1:
        parser.error("--pairs and --steps must be positive")
    if args.seed is not None and not 0 <= args.seed < 2**32:
        parser.error("--seed must be between 0 and 2**32 - 1")
    if args.mode not in ("combined", "individual") and args.case:
        parser.error("--case applies only to combined and individual comparisons")
    if args.mode == "noise" and args.alternate:
        parser.error("--alternate requires candidate plans")
    if not (args.ltx_checkpoint or args.z_image_checkpoint):
        parser.error("supply --ltx-checkpoint and/or --z-image-checkpoint")
    for family, path in (("ltx", args.ltx_checkpoint), ("z-image", args.z_image_checkpoint)):
        if path and (not path.is_file() or path.suffix != ".safetensors"):
            parser.error(f"--{family}-checkpoint must name a local .safetensors file")
        if not path and any(name.startswith(family + "-") for name in args.case or ()):
            parser.error(f"requested --case requires --{family}-checkpoint")
    if args.output.suffix.lower() != ".zip" or not args.output.parent.is_dir():
        parser.error("--output must name a new .zip in an existing directory")
    reports = args.output.with_suffix(".reports")
    if any(path.exists() or path.is_symlink() for path in (args.output, reports)):
        parser.error("the output ZIP and adjacent .reports directory must both be new")

    return args, reports


def main(argv: list[str] | None = None) -> None:
    args, reports = _parse_args(argv)
    skipped = {}
    plan = _jobs(args, skipped)
    summary = {
        "mode": args.mode,
        "pairs": args.pairs,
        "alternate": args.alternate,
        "reverse": args.reverse,
        "checkpoint_type": "dense_bf16_to_nvfp4",
        "negative_controls": CONTROLS if args.mode != "noise" else (),
        "planned": [job.name for jobs in plan.values() for job in jobs],
        "skipped": skipped,
        "completed": [],
        "load": {},
    }
    if args.mode == "selector":
        summary["installed_candidate_profiles"] = tuple(CANDIDATES)
    reports.mkdir()
    archive = ZipFile(args.output, "x", ZIP_DEFLATED)

    def save(name: str, report: dict) -> None:
        payload = json.dumps(report, indent=2, allow_nan=False) + "\n"
        with (reports / f"{name}.json").open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
        archive.writestr(f"{name}.json", payload)

    summary["failed_at"] = "stack"
    try:
        _run(args, plan, summary, save)
    except BaseException as exc:
        # Exception text may contain paths, checkpoint metadata or other local information.
        summary.update(status="failed", error=type(exc).__name__)
        try:
            with archive:
                save("summary", summary)
        except Exception as write_error:
            exc.add_note(f"Could not write failure summary: {write_error}")
        raise
    del summary["failed_at"]
    with archive:
        save("summary", dict(summary, status="complete"))
    print("Wrote benchmark reports and ZIP.", flush=True)


if __name__ == "__main__":
    main()

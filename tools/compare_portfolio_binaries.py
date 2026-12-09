"""Interleave baseline and optimized binaries to reduce session/order bias."""
import argparse
import json
import os
from pathlib import Path
import platform
import random
import shutil
import statistics
import subprocess
import tempfile

from benchmark_portfolios import ROOT, prepare, run_case, sha, verify


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--optimized", type=Path, default=ROOT / "build/core/cfcore")
    parser.add_argument("--deals", type=int, default=300000)
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--mode", choices=("summary", "flows"), default="summary")
    parser.add_argument("--baseline-reference", type=Path)
    parser.add_argument("--include-four", action="store_true", help="Also compare sequential and concurrent four-part runs")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not 4 <= args.deals <= 300000 or args.threads < 2 or args.repeats < 1:
        parser.error("Require 4..300000 deals, >=2 threads, >=1 repeats")
    (ROOT / "out").mkdir(exist_ok=True)
    flows = args.mode == "flows"
    estimate = args.deals * (30000 if flows else 1500)
    if estimate > 3 * 1024**3:
        parser.error("Estimated temporary output exceeds 3 GiB; reduce CSV trials to 100000 deals")
    if shutil.disk_usage(ROOT / "out").free < estimate + 4 * 1024**3:
        parser.error("Require estimated output plus 4 GiB free")
    binaries = {"baseline": args.baseline.resolve(), "optimized": args.optimized.resolve()}
    cases = [("single", 1, False), ("sequential-2", 2, False), ("parallel-2", 2, True)]
    if args.include_four:
        cases += [("sequential-4", 4, False), ("parallel-4", 4, True)]
    info = {"deals": args.deals, "threads": args.threads, "seed": args.seed, "mode": args.mode,
            "repeats": args.repeats, "platform": platform.platform(), "cpu_count": os.cpu_count(),
            "binary_sha256": {label: sha(binary) for label, binary in binaries.items()},
            "optimized_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
            "samples": [], "summary": {}}
    if platform.system() == "Darwin":
        info["power_settings"] = subprocess.check_output(["pmset", "-g", "custom"], text=True)
    reference = json.loads(args.baseline_reference.read_text()) if args.baseline_reference else None
    if reference:
        if reference["binary_sha256"] != info["binary_sha256"]["baseline"]:
            raise RuntimeError("Baseline binary differs from the original benchmark")
        info["baseline_commit"] = reference["commit"]
    args.output.parent.mkdir(parents=True, exist_ok=True)
    def save():
        args.output.write_text(json.dumps(info, indent=2) + "\n")
    with tempfile.TemporaryDirectory(prefix="portfolio-comparison-", dir=ROOT / "out") as temporary:
        work = Path(temporary)
        inputs = prepare(work, args.deals, args.seed)
        info["input_sha256"] = sha(inputs[1][0])
        if reference and reference["input_sha256"] != info["input_sha256"]:
            raise RuntimeError("Input differs from the original benchmark")
        print(f"Warm-up of both binaries; {args.mode}", flush=True)
        _, expected = run_case(binaries["baseline"], inputs, work, cases[0], args.threads, flows)
        if reference:
            verify(expected, reference["references"][args.mode])
        _, actual = run_case(binaries["optimized"], inputs, work, cases[0], args.threads, flows)
        verify(actual, expected)
        for repeat in range(args.repeats):
            order = [(label, case) for label in binaries for case in cases]
            random.Random(args.seed + repeat).shuffle(order)
            for label, case in order:
                if shutil.disk_usage(work).free < estimate + 4 * 1024**3:
                    raise RuntimeError("Stopping before the next case: insufficient free space")
                sample, actual = run_case(binaries[label], inputs, work, case, args.threads, flows)
                verify(actual, expected)
                sample.update({"binary": label, "repeat": repeat + 1, "verified": True})
                info["samples"].append(sample)
                save()
                print(f"{repeat + 1}/{args.repeats} {label} {case[0]}: {sample['seconds']:.3f}s; verified", flush=True)
        for label in binaries:
            info["summary"][label] = {}
            for name, _, _ in cases:
                samples = [s for s in info["samples"] if s["binary"] == label and s["case"] == name]
                values = [s["seconds"] for s in samples]
                info["summary"][label][name] = {
                    "median_seconds": statistics.median(values), "min_seconds": min(values), "max_seconds": max(values),
                    "median_cpu_cores": statistics.median(s["average_cpu_cores"] for s in samples)}
        save()
    print(json.dumps(info["summary"], indent=2), flush=True)


if __name__ == "__main__":
    main()

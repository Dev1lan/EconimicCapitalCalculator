"""Compare equal total input under sequential and concurrent CLI execution.

Only the standard library is needed. Large outputs are verified and removed
after EACH case, including on failure. Timing excludes generation/verification.
"""
import argparse
import csv
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import platform
import random
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def sha(path):
    result = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(block)
    return result.hexdigest()


def prepare(work, count, seed):
    full = work / "deals.csv"
    subprocess.run([sys.executable, str(ROOT / "tools/gen_synthetic.py"), str(full),
                    "--deals", str(count), "--seed", str(seed)], check=True)
    inputs = {1: [full]}
    for parts in (2, 4):
        inputs[parts] = [work / f"part-{parts}-{i}.csv" for i in range(parts)]
        with full.open("rb") as source:
            header = source.readline()
            for i, path in enumerate(inputs[parts]):
                # Contiguous partitions preserve row order and global deal IDs.
                size = count // parts + (i < count % parts)
                with path.open("wb") as target:
                    target.write(header)
                    for _ in range(size):
                        target.write(next(source))
            if source.read(1):
                raise RuntimeError("Partition did not consume the full input")
    return inputs


def fingerprint(directories, flows):
    result = {"hashes": {}, "counts": {}, "buckets": {}}
    for name in ("deal_summary.csv", "errors.csv") + (("cashflows.csv",) if flows else ()):
        digest = hashlib.sha256()
        for directory in directories:
            with (directory / name).open("rb") as stream:
                stream.readline()  # Each partition has its own identical header.
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
        result["hashes"][name] = digest.hexdigest()
    for directory in directories:
        manifest = json.loads((directory / "run_manifest.json").read_text())
        for name in ("deals_ok", "deals_failed", "flows"):
            if name in manifest:
                result["counts"][name] = result["counts"].get(name, 0) + manifest[name]
        with (directory / "buckets.csv").open() as stream:
            for row in csv.DictReader(stream):
                key = ":".join(row[x] for x in ("portfolio_key", "currency", "side", "bucket"))
                totals = result["buckets"].setdefault(key, [Decimal(0), Decimal(0)])
                totals[0] += Decimal(row["principal_cf"])
                totals[1] += Decimal(row["interest_cf"])
    result["buckets"] = {key: [str(x) for x in sums] for key, sums in result["buckets"].items()}
    return result


def verify(actual, expected):
    if actual["hashes"] != expected["hashes"] or actual["counts"] != expected["counts"]:
        raise RuntimeError("Per-deal exports or manifest counters differ from reference")
    if actual["buckets"].keys() != expected["buckets"].keys():
        raise RuntimeError("Bucket keys differ from reference")
    for key, sums in actual["buckets"].items():
        for value, reference in zip(sums, expected["buckets"][key]):
            a, b = Decimal(value), Decimal(reference)
            # Independent processes change the reduction grouping. Individual
            # deal exports above must still match byte for byte.
            if abs(a - b) > Decimal("0.000001") + abs(b) * Decimal("1e-12"):
                raise RuntimeError(f"Bucket totals differ: {key}: {a} versus {b}")


def run_case(binary, inputs, work, case, budget, flows):
    name, parts, concurrent = case
    process_count = parts if concurrent else 1
    budgets = [budget // process_count + (i < budget % process_count) for i in range(process_count)]
    if min(budgets) < 1:
        raise ValueError("Thread budget must be at least the concurrency")
    before = resource.getrusage(resource.RUSAGE_CHILDREN)
    processes = []
    with tempfile.TemporaryDirectory(prefix="case-", dir=work) as temporary:
        directories = [Path(temporary) / str(i) for i in range(parts)]
        started = time.perf_counter()
        try:
            for i, (source, directory) in enumerate(zip(inputs[parts], directories)):
                command = [str(binary), "--input", str(source), "--output-dir", str(directory),
                           "--threads", str(budgets[i] if concurrent else budget)]
                if not flows:
                    command.append("--no-flows")
                process = subprocess.Popen(command, stdout=subprocess.DEVNULL)
                processes.append(process)
                if not concurrent and process.wait() != 0:
                    raise RuntimeError(f"Failed calculation: {name}")
            if any(process.wait() != 0 for process in processes):
                raise RuntimeError(f"Failed calculation: {name}")
        finally:
            for process in processes:
                if process.poll() is None:
                    process.terminate()
            for process in processes:
                process.wait()
        elapsed = time.perf_counter() - started
        after = resource.getrusage(resource.RUSAGE_CHILDREN)
        cpu = after.ru_utime + after.ru_stime - before.ru_utime - before.ru_stime
        size = sum(path.stat().st_size for directory in directories for path in directory.iterdir())
        stages = {}
        for directory in directories:
            manifest = json.loads((directory / "run_manifest.json").read_text())
            for key, value in manifest.get("pipeline", {}).items():
                if key.endswith("_seconds"):
                    stages[key] = stages.get(key, 0) + value
        outputs = fingerprint(directories, flows)
        return {"case": name, "flows": flows, "seconds": elapsed,
                "cpu_seconds": cpu, "average_cpu_cores": cpu / elapsed,
                "threads_per_process": budgets, "output_bytes": size,
                "pipeline_stage_seconds_sum": stages}, outputs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--binary", type=Path, default=ROOT / "build/core/cfcore")
    parser.add_argument("--deals", type=int, default=300000)
    parser.add_argument("--threads", type=int, default=os.cpu_count())
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--reference", type=Path, help="Also verify against another binary's benchmark")
    parser.add_argument("--modes", nargs="+", choices=("summary", "flows"), default=["summary"])
    parser.add_argument("--max-output-gib", type=float, default=3,
                        help="Refuse runs whose estimated temporary output exceeds this bound")
    args = parser.parse_args()
    if not 4 <= args.deals <= 300000 or args.threads < 4 or args.repeats < 1:
        parser.error("Require 4..300000 deals, >=4 threads and >=1 repeats")
    estimate = args.deals * (30000 if "flows" in args.modes else 1500)
    if estimate > args.max_output_gib * 1024**3:
        parser.error("Estimated output exceeds --max-output-gib; use fewer deals for CSV trials")
    if shutil.disk_usage(ROOT / "out").free < estimate + 4 * 1024**3:
        parser.error("Insufficient space: require estimated output plus 4 GiB free")
    binary = args.binary.resolve()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    reference = json.loads(args.reference.read_text()) if args.reference else None
    info = {"deals": args.deals, "seed": args.seed, "threads": args.threads,
            "repeats": args.repeats, "platform": platform.platform(), "machine": platform.machine(),
            "modes": args.modes,
            "cpu_count": os.cpu_count(), "binary_sha256": sha(binary),
            "commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
            "samples": [], "references": {}, "medians": {}}
    cases = [("single", 1, False), ("sequential-2", 2, False), ("parallel-2", 2, True),
             ("sequential-4", 4, False), ("parallel-4", 4, True)]
    def save():
        args.output.write_text(json.dumps(info, indent=2) + "\n")
    with tempfile.TemporaryDirectory(prefix="portfolio-benchmark-", dir=ROOT / "out") as temporary:
        work = Path(temporary)
        inputs = prepare(work, args.deals, args.seed)
        info["input_sha256"] = sha(inputs[1][0])
        if reference and any(info[k] != reference[k] for k in ("input_sha256", "deals", "seed", "threads")):
            raise RuntimeError("Reference must use the same input and thread budget")
        for mode in args.modes:
            flows = mode == "flows"
            print(f"Warm-up/reference: {mode}", flush=True)
            _, expected = run_case(binary, inputs, work, cases[0], args.threads, flows)
            if reference:
                verify(expected, reference["references"][mode])
            info["references"][mode] = expected
            save()
            for repeat in range(args.repeats):
                order = cases.copy()
                random.Random(args.seed + repeat).shuffle(order)
                for case in order:
                    sample, actual = run_case(binary, inputs, work, case, args.threads, flows)
                    verify(actual, expected)
                    sample.update({"repeat": repeat + 1, "verified": True})
                    info["samples"].append(sample)
                    save()
                    print(f"{mode} {repeat + 1}/{args.repeats} {case[0]}: "
                          f"{sample['seconds']:.3f}s, {sample['average_cpu_cores']:.2f} CPU cores; verified", flush=True)
            info["medians"][mode] = {
                case[0]: statistics.median(sample["seconds"] for sample in info["samples"]
                                          if sample["case"] == case[0] and sample["flows"] == flows)
                for case in cases}
            save()
    print(json.dumps(info["medians"], indent=2), flush=True)


if __name__ == "__main__":
    (ROOT / "out").mkdir(exist_ok=True)
    main()

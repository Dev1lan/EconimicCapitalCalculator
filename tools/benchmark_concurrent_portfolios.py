"""Large concurrent Parquet stress test with bounded disk/RSS and cleanup.

One fresh single-process control precedes the concurrent batch. Completed Parquet
files are removed after their footer is retained; report hashes and footer hashes
are checked AFTER timing to avoid competing with calculations. The final Parquet
file is also checked byte-for-byte against the control. User inputs/outputs outside
the owned temporary directory are never modified.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import shutil
import subprocess
import sys
import tempfile
import time

import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
GIB = 1024**3


def sha(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def footer_sha(metadata):
    payload = json.dumps(metadata.to_dict(), sort_keys=True, default=str).encode()
    return hashlib.sha256(payload).hexdigest()


def report_hashes(directory):
    return {name: sha(directory / name) for name in ('deal_summary.csv', 'buckets.csv', 'errors.csv')}


def command_text(command):
    return subprocess.check_output(command, text=True).strip()


def swap_mib():
    text = command_text(['sysctl', 'vm.swapusage'])
    return float(text.split('used = ')[1].split('M')[0])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, default=ROOT / 'build/core/cfcore')
    parser.add_argument('--input', type=Path, default=ROOT / 'out/synthetic_1m/deals.csv')
    parser.add_argument('--jobs', type=int, default=10)
    parser.add_argument('--threads-per-job', type=int, default=8)
    parser.add_argument('--min-free-gib', type=float, default=1)
    parser.add_argument('--max-rss-gib', type=float, default=11)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if platform.system() != 'Darwin':
        parser.error('This resource-monitored experiment uses macOS ps/sysctl and wait4 RSS units')
    if not 1 <= args.jobs <= 10 or args.threads_per_job < 1:
        parser.error('Require 1..10 jobs and positive thread count')
    if args.min_free_gib < 1 or args.max_rss_gib <= 0:
        parser.error('Keep at least 1 GiB disk reserve and a positive RSS limit')
    binary = args.binary.resolve()
    source = args.input.resolve()
    if not json.loads(command_text([str(binary), '--features']))['parquet']:
        parser.error('Binary lacks Parquet support')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    (ROOT / 'out').mkdir(exist_ok=True)
    with source.open('rb') as stream:
        deals = sum(1 for _ in stream) - 1
    if deals != 1_000_000:
        parser.error(f'This experiment requires exactly 1000000 input rows; got {deals}')
    result = {'status': 'running', 'input': str(source), 'input_sha256': sha(source),
              'binary_sha256': sha(binary), 'commit': command_text(['git', 'rev-parse', 'HEAD']),
              'jobs': args.jobs, 'deals_per_job': deals, 'threads_per_job': args.threads_per_job,
              'logical_cpus': int(command_text(['sysctl', '-n', 'hw.logicalcpu'])),
              'ram_bytes': int(command_text(['sysctl', '-n', 'hw.memsize'])),
              'power_settings': command_text(['pmset', '-g', 'custom']),
              'platform': platform.platform(), 'min_free_gib_guard': args.min_free_gib,
              'aggregate_rss_gib_guard': args.max_rss_gib, 'samples': []}
    def save():
        args.output.write_text(json.dumps(result, indent=2) + '\n')
    save()
    with tempfile.TemporaryDirectory(prefix='concurrent-portfolios-', dir=ROOT / 'out') as temporary:
        work = Path(temporary)
        def execute(count, label):
            jobs = []
            metrics = {'peak_combined_rss_bytes': 0, 'minimum_free_bytes': shutil.disk_usage(work).free,
                       'swap_start_mib': swap_mib()}
            result[f'{label}_monitor'] = metrics
            started = time.perf_counter()
            last_sample = -1
            try:
                for i in range(count):
                    directory = work / f'{label}-{i + 1}'
                    directory.mkdir()
                    log = (directory / 'stdout.log').open('wb')
                    argv = [str(binary), '--input', str(source), '--output-dir', str(directory),
                            '--threads', str(args.threads_per_job), '--flows-format', 'parquet',
                            '--parquet-compression', 'zstd']
                    job_start = time.perf_counter()
                    process = subprocess.Popen(argv, stdout=log, stderr=subprocess.STDOUT)
                    jobs.append({'process': process, 'directory': directory, 'log': log, 'started': job_start,
                                 'number': i + 1, 'done': False})
                remaining = count
                while remaining:
                    for job in jobs:
                        if job['done']:
                            continue
                        process = job['process']
                        pid, status, usage = os.wait4(process.pid, os.WNOHANG)
                        if not pid:
                            continue
                        ended = time.perf_counter()
                        process.returncode = os.waitstatus_to_exitcode(status)
                        job['done'] = True
                        remaining -= 1
                        job['log'].close()
                        if process.returncode:
                            raise RuntimeError(f'{label} job {job["number"]} failed: '
                                               + (job['directory'] / 'stdout.log').read_text()[-2000:])
                        manifest = json.loads((job['directory'] / 'run_manifest.json').read_text())
                        path = job['directory'] / 'cashflows.parquet'
                        reader = pq.ParquetFile(path)
                        metadata = reader.metadata
                        reader.close()
                        if manifest['deals_ok'] != deals or manifest['deals_failed'] != 0:
                            raise RuntimeError('Missing or rejected deals')
                        if metadata.num_rows != manifest['flows']:
                            raise RuntimeError('Parquet footer count disagrees with calculation')
                        elapsed = ended - job['started']
                        sample = {'job': job['number'], 'seconds': elapsed,
                                  'cpu_seconds': usage.ru_utime + usage.ru_stime,
                                  'max_rss_bytes': usage.ru_maxrss,
                                  'parquet_bytes': path.stat().st_size, 'manifest': manifest}
                        sample['average_cpu_cores'] = sample['cpu_seconds'] / elapsed
                        job.update({'sample': sample, 'metadata': metadata})
                        result.setdefault('progress', []).append({'phase': label, **sample})
                        save()
                        # Keep at most the last finishing file for an untimed full checksum.
                        if remaining:
                            path.unlink()
                        print(f'{label}: finished {job["number"]}/{count}, {elapsed:.2f}s; '
                              f'{remaining} running', flush=True)
                        if not remaining:
                            metrics['seconds'] = ended - started
                    elapsed = time.perf_counter() - started
                    if remaining and elapsed - last_sample >= 0.5:
                        pids = [str(j['process'].pid) for j in jobs if not j['done']]
                        probe = subprocess.run(['ps', '-o', 'rss=', '-p', ','.join(pids)],
                                               capture_output=True, text=True)
                        rss = sum(int(line) for line in probe.stdout.splitlines() if line.strip()) * 1024
                        free = shutil.disk_usage(work).free
                        metrics['peak_combined_rss_bytes'] = max(metrics['peak_combined_rss_bytes'], rss)
                        metrics['minimum_free_bytes'] = min(metrics['minimum_free_bytes'], free)
                        if free < args.min_free_gib * GIB:
                            raise RuntimeError('Disk reserve guard reached; stopping all owned jobs')
                        if rss > args.max_rss_gib * GIB:
                            raise RuntimeError('Aggregate RSS guard reached; stopping all owned jobs')
                        last_sample = elapsed
                    if remaining:
                        time.sleep(0.05)
                metrics['swap_end_mib'] = swap_mib()
                return jobs, metrics
            finally:
                for job in jobs:
                    if not job['done'] and job['process'].poll() is None:
                        job['process'].terminate()
                for job in jobs:
                    if not job['done']:
                        try:
                            job['process'].wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            job['process'].kill()
                            job['process'].wait()
                    job['log'].close()
        try:
            print('Fresh single-portfolio control, 1000000 deals, Parquet Zstd', flush=True)
            baseline_jobs, baseline_metrics = execute(1, 'control')
            baseline = baseline_jobs[0]
            expected_hashes = report_hashes(baseline['directory'])
            expected_footer = footer_sha(baseline['metadata'])
            expected_parquet = sha(baseline['directory'] / 'cashflows.parquet')
            result['control'] = {**baseline['sample'], 'monitor': baseline_metrics,
                                 'report_sha256': expected_hashes, 'footer_sha256': expected_footer,
                                 'parquet_sha256': expected_parquet}
            estimated = args.jobs * (baseline['sample']['parquet_bytes'] +
                                      (baseline['directory'] / 'deal_summary.csv').stat().st_size)
            shutil.rmtree(baseline['directory'])
            if shutil.disk_usage(work).free < estimated + args.min_free_gib * GIB:
                raise RuntimeError('Not enough disk for all ten outputs and the configured reserve')
            save()
            print(f'Starting {args.jobs} simultaneous portfolios, '
                  f'{args.threads_per_job} workers each', flush=True)
            jobs, metrics = execute(args.jobs, 'parallel')
            result['monitor'] = metrics
            for job in jobs:
                sample = job['sample']
                if report_hashes(job['directory']) != expected_hashes:
                    raise RuntimeError('Calculation report checksum differs from the control')
                if footer_sha(job['metadata']) != expected_footer:
                    raise RuntimeError('Parquet footer/statistics differ from the control')
                path = job['directory'] / 'cashflows.parquet'
                if path.exists():
                    if sha(path) != expected_parquet:
                        raise RuntimeError('Last Parquet file differs byte-for-byte from the control')
                    sample['parquet_sha256'] = expected_parquet
                    path.unlink()
                sample['verified'] = True
                result['samples'].append(sample)
            wall = metrics['seconds']
            cpu_seconds = sum(s['cpu_seconds'] for s in result['samples'])
            result.update({'status': 'complete', 'total_deals': args.jobs * deals,
                           'seconds': wall, 'deals_per_second': args.jobs * deals / wall,
                           'cpu_seconds': cpu_seconds, 'average_cpu_cores': cpu_seconds / wall,
                           'sequential_estimate_seconds': args.jobs * baseline['sample']['seconds'],
                           'speedup_over_sequential_estimate': args.jobs * baseline['sample']['seconds'] / wall,
                           'verification': 'All report SHA256 and complete footer/statistics checked; '
                                           'last-finishing Parquet SHA256 checked against control. '
                                           'Other full Parquet bodies were removed after footer capture.'})
            save()
            print(json.dumps({key: result[key] for key in ('status', 'seconds', 'deals_per_second',
                             'average_cpu_cores', 'speedup_over_sequential_estimate')}, indent=2), flush=True)
        except BaseException as error:
            result['status'] = 'stopped' if isinstance(error, KeyboardInterrupt) else 'failed'
            result['error'] = str(error) or type(error).__name__
            save()
            raise


if __name__ == '__main__':
    main()

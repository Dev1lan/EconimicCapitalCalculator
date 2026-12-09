"""Bounded benchmark of typed handoff and cashflow formats (at most 100k deals).

Temporary files are removed after EACH case. Input tests include conversion,
transport and calculation, but exclude normalization itself. Output tests retain
one prepared input and time native calculation/output only. Verification is untimed.
"""
import argparse
import hashlib
import json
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
sys.path.insert(0, str(ROOT / 'cf-normalizer/src'))
import polars as pl
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from normalizer.writer import write_csv, write_parquet, write_arrow, stream_arrow


def sha(path):
    value = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b''):
            value.update(chunk)
    return value.hexdigest()


def reports(folder):
    manifest = json.loads((folder / 'run_manifest.json').read_text())
    return {'hashes': {name: sha(folder / name) for name in ('deal_summary.csv', 'buckets.csv', 'errors.csv')},
            'counts': {key: manifest[key] for key in ('deals_ok', 'deals_failed', 'flows')}}


def numeric_digest(path):
    """Column-wise hashes are independent of record-batch/row-group boundaries."""
    names = ('instrument_id', 'payment_date', 'cash_flow_type', 'amount', 'rate_used', 'year_fraction')
    hashes = {name: hashlib.sha256() for name in names}
    rows = 0
    def consume(batch):
        nonlocal rows
        assert batch.schema.names == list(names)
        rows += batch.num_rows
        for name, array in zip(names, batch.columns, strict=True):
            assert array.null_count == 0
            if name == 'cash_flow_type':
                if pa.types.is_dictionary(array.type):
                    array = array.dictionary_decode()
                assert pc.all(pc.is_in(array, value_set=pa.array(['PRINCIPAL', 'INTEREST']))).as_py()
                array = pc.equal(array, 'INTEREST').cast(pa.uint8())
            elif name == 'payment_date':
                array = array.cast(pa.int32())
            width = array.type.bit_width // 8
            data = memoryview(array.buffers()[1])[array.offset * width:(array.offset + len(array)) * width]
            hashes[name].update(data)
    if path.suffix == '.parquet':
        for batch in pq.ParquetFile(path).iter_batches(batch_size=65536):
            consume(batch)
    else:
        with pa.memory_map(str(path), 'r') as source:
            reader = pa.ipc.open_file(source)
            for i in range(reader.num_record_batches):
                consume(reader.get_batch(i))
    return {'rows': rows, 'columns': {key: h.hexdigest() for key, h in hashes.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, default=ROOT / 'build/core/cfcore')
    parser.add_argument('--deals', type=int, default=100000)
    parser.add_argument('--threads', type=int, default=8)
    parser.add_argument('--repeats', type=int, default=3)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not 1 <= args.deals <= 100000 or args.repeats < 1 or args.threads < 1:
        parser.error('Require 1..100000 deals, positive repeats/threads')
    (ROOT / 'out').mkdir(exist_ok=True)
    def space():
        if shutil.disk_usage(ROOT / 'out').free < args.deals * 30000 + 4 * 1024**3:
            raise RuntimeError('Insufficient free space for bounded CSV output plus 4 GiB reserve')
    space()
    binary = args.binary.resolve()
    data = {'deals': args.deals, 'threads': args.threads, 'repeats': args.repeats,
            'platform': platform.platform(), 'binary_sha256': sha(binary),
            'commit': subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip(),
            'input_samples': [], 'output_samples': []}
    if platform.system() == 'Darwin':
        data['power_settings'] = subprocess.check_output(['pmset', '-g', 'custom'], text=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    def save():
        args.output.write_text(json.dumps(data, indent=2) + '\n')
    def cpu():
        # Include the producer for handoff comparisons; it is idle during native output tests.
        own = resource.getrusage(resource.RUSAGE_SELF)
        children = resource.getrusage(resource.RUSAGE_CHILDREN)
        return own.ru_utime + own.ru_stime + children.ru_utime + children.ru_stime
    with tempfile.TemporaryDirectory(prefix='columnar-benchmark-', dir=ROOT / 'out') as temporary:
        work = Path(temporary)
        csv_input = work / 'deals.csv'
        subprocess.run([sys.executable, str(ROOT / 'tools/gen_synthetic.py'), str(csv_input),
                        '--deals', str(args.deals), '--seed', '42'], check=True)
        deals = pl.read_csv(csv_input, separator=';', infer_schema=False)
        data['input_sha256'] = sha(csv_input)
        parquet_input = write_parquet(deals, work / 'deals.parquet')
        expected_reports = None
        def input_case(kind):
            space()
            with tempfile.TemporaryDirectory(prefix='input-', dir=work) as directory:
                folder = Path(directory)
                source = folder / f'input.{kind}'
                command = [str(binary), '--input', '-' if kind == 'stream' else str(source),
                           '--output-dir', str(folder / 'result'), '--threads', str(args.threads), '--no-flows']
                cpu_before = cpu()
                started = time.perf_counter()
                if kind == 'stream':
                    command += ['--input-format', 'arrow-stream']
                    process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL)
                    try:
                        with process.stdin as sink:
                            stream_arrow(deals, sink)
                        if process.wait() != 0:
                            raise RuntimeError('Arrow stream calculation failed')
                    finally:
                        if process.poll() is None:
                            process.terminate()
                        process.wait()
                else:
                    {'csv': write_csv, 'parquet': write_parquet, 'arrow': write_arrow}[kind](deals, source)
                    subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
                elapsed = time.perf_counter() - started
                cpu_seconds = cpu() - cpu_before
                signature = reports(folder / 'result')
                return {'case': kind, 'seconds': elapsed, 'cpu_seconds': cpu_seconds,
                        'average_cpu_cores': cpu_seconds / elapsed, 'verified': True}, signature
        print('Warm-up handoff: CSV', flush=True)
        _, expected_reports = input_case('csv')
        for repeat in range(args.repeats):
            order = ['csv', 'parquet', 'arrow', 'stream']
            random.Random(42 + repeat).shuffle(order)
            for kind in order:
                sample, signature = input_case(kind)
                if signature != expected_reports:
                    raise RuntimeError('Input transport changed calculation results')
                sample['repeat'] = repeat + 1
                data['input_samples'].append(sample)
                save()
                print(f'handoff {repeat + 1}/{args.repeats} {kind}: {sample["seconds"]:.3f}s', flush=True)
        cases = [('csv', 'csv', 'csv', 'none'), ('arrow-ipc', 'csv', 'arrow', 'none'),
                 ('parquet-none', 'csv', 'parquet', 'none'), ('parquet-snappy', 'csv', 'parquet', 'snappy'),
                 ('parquet-zstd', 'csv', 'parquet', 'zstd'), ('parquet-both', 'parquet', 'parquet', 'zstd')]
        expected_binary = expected_csv = None
        def output_case(case):
            space()
            name, input_format, format, codec = case
            with tempfile.TemporaryDirectory(prefix='output-', dir=work) as directory:
                folder = Path(directory)
                command = [str(binary), '--input', str(csv_input if input_format == 'csv' else parquet_input),
                           '--output-dir', str(folder), '--threads', str(args.threads), '--flows-format', format]
                if format == 'parquet':
                    command += ['--parquet-compression', codec]
                cpu_before = cpu()
                started = time.perf_counter()
                subprocess.run(command, check=True, stdout=subprocess.DEVNULL)
                elapsed = time.perf_counter() - started
                cpu_seconds = cpu() - cpu_before
                if reports(folder) != expected_reports:
                    raise RuntimeError('Output format changed calculation reports/counters')
                path = folder / f'cashflows.{format}'
                sample = {'case': name, 'seconds': elapsed, 'bytes': path.stat().st_size,
                          'cpu_seconds': cpu_seconds, 'average_cpu_cores': cpu_seconds / elapsed, 'verified': True}
                digest = sha(path) if format == 'csv' else numeric_digest(path)
                if format != 'csv' and digest['rows'] != expected_reports['counts']['flows']:
                    raise RuntimeError('Lost cashflows')
                return sample, digest
        print('Warm-up output references: CSV and Arrow IPC', flush=True)
        _, expected_csv = output_case(cases[0])
        _, expected_binary = output_case(cases[1])
        for repeat in range(args.repeats):
            order = cases.copy()
            random.Random(42 + repeat).shuffle(order)
            for case in order:
                sample, signature = output_case(case)
                if signature != (expected_csv if case[0] == 'csv' else expected_binary):
                    raise RuntimeError('Output round-trip checksum differs')
                sample['repeat'] = repeat + 1
                data['output_samples'].append(sample)
                save()
                print(f'output {repeat + 1}/{args.repeats} {case[0]}: {sample["seconds"]:.3f}s, '
                      f'{sample["bytes"] / 1024**2:.1f} MiB; verified', flush=True)
        data['reference_reports'] = expected_reports
        data['typed_column_hashes'] = expected_binary
        data['medians'] = {section: {name: statistics.median(s['seconds'] for s in data[section] if s['case'] == name)
                                    for name in dict.fromkeys(s['case'] for s in data[section])}
                           for section in ('input_samples', 'output_samples')}
        save()
        print(json.dumps(data['medians'], indent=2), flush=True)


if __name__ == '__main__':
    main()

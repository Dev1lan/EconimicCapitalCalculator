"""Typed transport/output parity against the established CSV calculation."""
import csv
import json
import os
from pathlib import Path
import subprocess

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from normalizer.__main__ import main
from normalizer.processor import normalize_deals
from normalizer.reader import read_csv
from normalizer.writer import write_csv, write_parquet, write_arrow, stream_arrow

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / 'data/input/test_deals_mai.csv'
FIXINGS = ROOT / 'data/input/key_rate.csv'
REPORTS = ('deal_summary.csv', 'buckets.csv', 'errors.csv', 'events.csv', 'deal_trace.csv')


@pytest.fixture
def binary():
    path = os.environ.get('CFCORE_BIN')
    if not path:
        pytest.skip('CFCORE_BIN required')
    path = Path(path).resolve()
    features = subprocess.run([str(path), '--features'], capture_output=True, text=True, check=True)
    if not json.loads(features.stdout)['arrow']:
        pytest.skip('CFCORE_WITH_ARROW required')
    return path


def run(binary, source, output, *args, success=True):
    command = [str(binary), '--input', str(source), '--output-dir', str(output), '--threads', '2', *args]
    if os.name == 'posix':
        # These fixtures produce at most a few MiB. Bound disk use if an EOF
        # regression repeats batches; no process can fill the developer's SSD.
        command = ['/bin/sh', '-c', 'ulimit -c 0; ulimit -f 65536; exec "$@"', 'cfcore-test', *command]
    result = subprocess.run(command, capture_output=True, text=True, timeout=30)
    assert (result.returncode == 0) == success, result.stderr
    return result


def flow_rows(path):
    if path.suffix == '.parquet':
        return pq.read_table(path).to_pylist()
    with pa.memory_map(str(path), 'r') as source:
        return pa.ipc.open_file(source).read_all().to_pylist()


def compare_flows(path, expected):
    actual = flow_rows(path)
    assert len(actual) == len(expected)
    for row, reference in zip(actual, expected, strict=True):
        assert row['instrument_id'] == int(reference['instrument_id'])
        assert row['payment_date'].isoformat() == reference['payment_date']
        assert row['cash_flow_type'] == reference['cash_flow_type']
        for field in ('amount', 'rate_used', 'year_fraction'):
            assert row[field] == pytest.approx(float(reference[field]), rel=1e-14, abs=5.1e-10)


@pytest.mark.parametrize('policy', ['base', 'legacy-excel', 'contractual-v2'])
def test_all_columnar_paths_match_csv(tmp_path, binary, policy):
    deals = normalize_deals(read_csv(SAMPLE), use_external_fixings=True,
                            contractual_v2=policy == 'contractual-v2').deals
    sources = {'csv': write_csv(deals, tmp_path / 'deals.csv'),
               'parquet': write_parquet(deals, tmp_path / 'deals.parquet'),
               'arrow': write_arrow(deals, tmp_path / 'deals.arrow')}
    with (tmp_path / 'stream.ipc').open('wb') as sink:
        stream_arrow(deals, sink)
    sources['arrow-stream'] = tmp_path / 'stream.ipc'
    args = ['--policy', policy, '--fixings', str(FIXINGS), '--events', '--trace-deal', '44']
    baseline = tmp_path / 'baseline'
    run(binary, sources['csv'], baseline, *args)
    reference = {name: (baseline / name).read_bytes() for name in REPORTS}
    with (baseline / 'cashflows.csv').open() as stream:
        flows = list(csv.DictReader(stream))
    for input_format, source in sources.items():
        for output_format in ('csv', 'parquet', 'arrow'):
            output = tmp_path / f'{input_format}-{output_format}'
            run(binary, source, output, *args, '--input-format', input_format, '--flows-format', output_format)
            assert {name: (output / name).read_bytes() for name in REPORTS} == reference
            manifest = json.loads((output / 'run_manifest.json').read_text())
            assert manifest['input_format'] == input_format
            assert manifest['flows_format'] == output_format
            assert manifest['flows'] == len(flows)
            if output_format == 'csv':
                assert (output / 'cashflows.csv').read_bytes() == (baseline / 'cashflows.csv').read_bytes()
            else:
                compare_flows(output / f'cashflows.{output_format}', flows)
            assert not list(output.glob('*.partial'))


@pytest.mark.parametrize('stream', [False, True])
@pytest.mark.parametrize('fixings', ['--fixings', '--fallback-fixings'])
def test_normalizer_uses_typed_transport_by_default(tmp_path, binary, stream, fixings):
    args = [str(SAMPLE), '--output-dir', str(tmp_path), '--cfcore', str(binary), fixings, str(FIXINGS)]
    if stream:
        args.append('--arrow-stream')
    assert main(args) == 0
    assert not (tmp_path / 'normalized_deals.csv').exists()
    assert (tmp_path / 'normalized_deals.parquet').exists() != stream
    assert not (tmp_path / 'normalized_deals.arrow').exists()
    assert not (tmp_path / 'core/cashflows.csv').exists()
    manifest = json.loads((tmp_path / 'core/run_manifest.json').read_text())
    assert manifest['input_format'] == ('arrow-stream' if stream else 'parquet')
    assert manifest['flows'] == 3965
    assert pq.read_table(tmp_path / 'core/cashflows.parquet').num_rows == 3965


def short_deals(count=1):
    source = pl.DataFrame({'deal_id': ['1'], 'report_dttm': ['2022-08-31'],
        'discriminator': ['SIMPLE'], 'currency_id': ['RUB'], 'current_principal_amt': ['1000'],
        'deal_dttm': ['2022-08-31'], 'maturity_dttm': ['2022-10-31'], 'rate_type_cd': ['FIXED'],
        'interest_rate': ['0.123456789012345'], 'day_convention_cd': ['ACT/365'],
        'interest_payment': ['2022-09-30 2022-10-31']})
    base = normalize_deals(source).deals
    values = {name: [value] * count for name, value in base.row(0, named=True).items()}
    values['deal_id'] = [str(i + 1) for i in range(count)]
    return pl.DataFrame(values, schema=base.schema)


def test_many_batches_preserve_errors_zero_null_and_order(tmp_path, binary):
    deals = short_deals(33000).with_columns(
        pl.when(pl.col('deal_id') == '16385').then(pl.lit('BAD')).otherwise(pl.col('day_convention_cd')).alias('day_convention_cd'),
        pl.when(pl.col('deal_id') == '32768').then(pl.lit('2022-09-30,100 broken')).otherwise(pl.col('principal_payment')).alias('principal_payment'),
        pl.when(pl.col('deal_id') == '1').then(pl.lit('0')).otherwise(pl.col('accrued_interest')).alias('accrued_interest'))
    source = write_csv(deals, tmp_path / 'deals.csv')
    baseline = tmp_path / 'baseline'
    run(binary, source, baseline)
    for kind, write in (('parquet', write_parquet), ('arrow', write_arrow)):
        source = write(deals, tmp_path / f'deals.{kind}')
        for threads in (1, 8):
            output = tmp_path / f'typed-{kind}-{threads}'
            run(binary, source, output, '--threads', str(threads))
            for name in ('cashflows.csv', 'deal_summary.csv', 'errors.csv', 'buckets.csv'):
                assert (output / name).read_bytes() == (baseline / name).read_bytes()


@pytest.mark.parametrize('format', ['parquet', 'arrow'])
def test_empty_output_no_flows_and_binary_precision(tmp_path, binary, format):
    deals = short_deals()
    source = write_parquet(deals, tmp_path / 'deals.parquet')
    output = tmp_path / 'result'
    run(binary, source, output, '--flows-format', format, '--round-money')
    rows = flow_rows(output / f'cashflows.{format}')
    interests = [r for r in rows if r['cash_flow_type'] == 'INTEREST']
    assert interests
    assert interests[0]['rate_used'] == float('0.123456789012345')
    assert all(abs(r['amount'] * 100 - round(r['amount'] * 100)) < 1e-8 for r in rows)
    source = write_parquet(deals.head(0), tmp_path / 'empty.parquet')
    run(binary, source, tmp_path / 'empty', '--flows-format', format)
    assert flow_rows(tmp_path / f'empty/cashflows.{format}') == []
    run(binary, source, tmp_path / 'none', '--flows-format', format, '--no-flows')
    assert not list((tmp_path / 'none').glob('cashflows.*'))


@pytest.mark.parametrize('change', ['missing', 'wrong_type', 'duplicate', 'truncated'])
def test_bad_input_does_not_publish_partial_file_or_stale_manifest(tmp_path, binary, change):
    source = write_parquet(short_deals(), tmp_path / 'valid.parquet')
    output = tmp_path / 'result'
    run(binary, source, output, '--flows-format', 'parquet')
    original = (output / 'cashflows.parquet').read_bytes()
    table = pq.read_table(source)
    if change == 'missing':
        table = table.drop(['report_dttm'])
    elif change == 'wrong_type':
        table = table.set_column(0, 'deal_id', table['deal_id'].cast(pa.string()))
    elif change == 'duplicate':
        table = table.add_column(0, 'deal_id', table['deal_id'])
    bad = tmp_path / 'bad.parquet'
    pq.write_table(table, bad)
    if change == 'truncated':
        bad.write_bytes(bad.read_bytes()[:30])
    run(binary, bad, output, '--flows-format', 'parquet', success=False)
    assert not (output / 'run_manifest.json').exists()
    assert not list(output.glob('*.partial'))
    assert (output / 'cashflows.parquet').read_bytes() == original


def test_truncated_arrow_stream_fails_without_hanging(tmp_path, binary):
    data = pa.BufferOutputStream()
    stream_arrow(short_deals(10), data)
    raw = data.getvalue().to_pybytes()
    source = tmp_path / 'broken.ipc'
    source.write_bytes(raw[:-100])
    output = tmp_path / 'failed'
    run(binary, source, output, '--input-format', 'arrow-stream', '--flows-format', 'parquet', success=False)
    assert not (output / 'cashflows.parquet').exists()
    assert not list(output.glob('*.partial'))

"""Экспорт нормализованных сделок по контракту INP-14."""

import csv
from contextlib import contextmanager
from pathlib import Path

import polars as pl
import pyarrow as pa
import pyarrow.parquet as pq

from normalizer.processor import OUTPUT_COLUMNS, OUTPUT_COLUMNS_V2


_REQUIRED = {
    "deal_id", "report_dttm", "discriminator", "currency_id", "side", "portfolio_key",
    "current_principal_amt", "deal_dttm", "maturity_dttm", "rate_type_cd", "interest_rate",
    "day_convention_cd",
}
_DATES = {
    "report_dttm", "deal_dttm", "maturity_dttm",
    "interest_payment_rule_start_dttm", "regular_payment_rule_start_dttm",
    "repricing_rule_start_dttm",
}
_FLOATS = {
    "current_principal_amt", "interest_rate", "base_indicator_rate",
    "cap_limit_interest_rate", "floor_limit_interest_rate", "accrued_interest",
}
_INT32 = {
    "portfolio_key", "interest_payment_rule_day_num", "regular_payment_rule_day_num",
    "repricing_rule_day_num", "indicator_lag_days",
}


def _check_deals(deals: pl.DataFrame) -> None:
    if tuple(deals.columns) not in (OUTPUT_COLUMNS, OUTPUT_COLUMNS_V2):
        raise ValueError("Колонки или их порядок не соответствуют контракту INP-14")
    for name in _REQUIRED:
        if deals.get_column(name).null_count() or (deals.get_column(name) == "").any():
            raise ValueError(f"Обязательное поле {name} содержит пустые значения")


def _write_table_csv(
    data: pl.DataFrame, path: str | Path, *, delimiter: str, quoting: int = csv.QUOTE_NONE
) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, delimiter=delimiter, quoting=quoting, lineterminator="\n")
        writer.writerow(data.columns)
        writer.writerows(data.iter_rows())
    return target


def write_csv(deals: pl.DataFrame, path: str | Path) -> Path:
    """Создать CSV v1 или v2 для cfcore::CsvDealReader."""
    _check_deals(deals)
    return _write_table_csv(deals, path, delimiter=";")


def write_quarantine(quarantine: pl.DataFrame, path: str | Path) -> Path:
    """Создать файл отклонённых сделок: deal_id,reason_code."""
    if quarantine.columns != ["deal_id", "reason_code"]:
        raise ValueError("Ожидаются колонки deal_id, reason_code")
    return _write_table_csv(quarantine, path, delimiter=",", quoting=csv.QUOTE_MINIMAL)


def parquet_schema(columns=OUTPUT_COLUMNS) -> pa.Schema:
    """Физическая Arrow/Parquet-схема выбранного контракта."""
    fields = []
    for name in columns:
        if name == "deal_id":
            dtype = pa.int64()
        elif name in _INT32:
            dtype = pa.int32()
        elif name in _FLOATS:
            dtype = pa.float64()
        elif name in _DATES:
            dtype = pa.date32()
        else:
            dtype = pa.string()
        fields.append(pa.field(name, dtype, nullable=name not in _REQUIRED))
    return pa.schema(fields)


def write_parquet(deals: pl.DataFrame, path: str | Path) -> Path:
    """Типизированный вход ядра: порционная запись, без Python-списков на весь вход."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _check_deals(deals)
    with _atomic_target(target) as temporary:
        with pq.ParquetWriter(temporary, parquet_schema(deals.columns), compression="zstd", compression_level=1) as writer:
            for batch in arrow_batches(deals, batch_size=65536):
                writer.write_batch(batch)
    return target


@contextmanager
def _atomic_target(target: Path):
    temporary = target.with_name(target.name + ".partial")
    try:
        yield temporary
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def arrow_batches(deals: pl.DataFrame, batch_size: int = 16384):
    """Cast in Polars/Arrow native code; retain only a bounded converted slice.

    Normalization itself still owns the original Polars frame. This bounds the
    additional conversion/transport buffers, not the entire normalizer's RAM.
    """
    _check_deals(deals)
    schema = parquet_schema(deals.columns)
    expressions = []
    for field in schema:
        col = pl.col(field.name)
        if pa.types.is_date32(field.type):
            col = col.str.to_date("%Y-%m-%d", strict=True)
        elif pa.types.is_int64(field.type):
            col = col.cast(pl.Int64, strict=True)
        elif pa.types.is_int32(field.type):
            col = col.cast(pl.Int32, strict=True)
        elif pa.types.is_floating(field.type):
            col = col.cast(pl.Float64, strict=True)
        expressions.append(col)
    for chunk in deals.iter_slices(n_rows=batch_size):
        typed = chunk.with_columns(expressions)
        for name in _FLOATS & set(typed.columns):
            if not typed.get_column(name).is_finite().all():
                raise ValueError("Arrow/Parquet не допускает NaN и бесконечные ставки/суммы")
        table = typed.to_arrow().cast(schema, safe=True)
        yield from table.to_batches(max_chunksize=batch_size)


def write_arrow(deals: pl.DataFrame, path: str | Path) -> Path:
    """Arrow IPC file for replay/memory-mapped reading in C++."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    _check_deals(deals)
    with _atomic_target(target) as temporary:
        with pa.OSFile(str(temporary), "wb") as sink:
            with pa.ipc.new_file(sink, parquet_schema(deals.columns)) as writer:
                for batch in arrow_batches(deals):
                    writer.write_batch(batch)
    return target


def stream_arrow(deals: pl.DataFrame, sink) -> None:
    """Write IPC stream into a pipe; downstream backpressure bounds transport RAM."""
    _check_deals(deals)
    with pa.ipc.new_stream(sink, parquet_schema(deals.columns)) as writer:
        for batch in arrow_batches(deals):
            writer.write_batch(batch)

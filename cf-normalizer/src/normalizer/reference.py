"""Complete missing CSV fields from a matching reference snapshot."""

from collections import defaultdict
from pathlib import Path

import polars as pl

from normalizer.processor import OUTPUT_COLUMNS_V2
from normalizer.validator import RowError, parse_date, parse_int, parse_number


_DATES = ("report_dttm", "deal_dttm", "maturity_dttm")
_IDENTITY_CODES = ("currency_id", "discriminator", "rate_type_cd")
_DEAL_FIELDS = set(OUTPUT_COLUMNS_V2) | {
    "base_indicator", "product", "behavior_model_cd", "indicator_lag_cd", "repricing_dttm_rate_schedule",
}
SOURCE_COLUMNS = ("deal_id", "report_dttm", "field", "value", "source", "cell")


def _text(row: dict, field: str) -> str:
    return (row.get(field) or "").strip()


def _id(row: dict) -> int | None:
    try:
        return parse_int(_text(row, "deal_id"), "INVALID_ID", -(2**63), 2**63 - 1)
    except RowError:
        return None


def _matches(row: dict, candidate: dict, *, strict_match: bool) -> bool:
    try:
        supplied_dates = [field for field in _DATES if _text(row, field) and _text(candidate, field)]
        if _text(row, "report_dttm") and "report_dttm" not in supplied_dates:
            return False
        if any(parse_date(_text(row, field)) != parse_date(_text(candidate, field))
               for field in supplied_dates):
            return False
        if any(_text(row, field) and _text(candidate, field)
               and _text(row, field).upper() != _text(candidate, field).upper()
               for field in _IDENTITY_CODES):
            return False
        if (_text(row, "base_indicator") and _text(candidate, "base_indicator")
                and _text(row, "base_indicator").upper() != _text(candidate, "base_indicator").upper()):
            return False
        if not strict_match:
            return True
        matched_numbers = 0
        for field in ("current_principal_amt", "interest_rate"):
            value = _text(row, field)
            if value:
                is_rate = field == "interest_rate"
                given = parse_number(value, allow_percent=is_rate)
                original = parse_number(_text(candidate, field), allow_percent=is_rate)
                if is_rate and given != original:
                    return False
                if not is_rate and given.copy_abs() != original.copy_abs():
                    return False
                matched_numbers += 1
        return len(supplied_dates) >= 2 or (len(supplied_dates) == 1 and matched_numbers == 2)
    except RowError:
        return False


def complete_from_reference(
    deals: pl.DataFrame, reference: pl.DataFrame, path: Path, *,
    strict_match: bool = False, locations: list[dict[str, str]] | None = None,
) -> tuple[pl.DataFrame, pl.DataFrame]:
    if "deal_id" not in reference.columns:
        raise ValueError("В базе сделок отсутствует колонка deal_id")
    reference_rows = defaultdict(list)
    for offset, row in enumerate(reference.iter_rows(named=True)):
        identifier = _id(row)
        if identifier is not None:
            reference_rows[identifier].append((offset, row))

    fields = [field for field in reference.columns if field != "deal_id"
              and (field in _DEAL_FIELDS or field.startswith("sub_"))]
    records = []
    provenance = []
    for row in deals.iter_rows(named=True):
        candidates = reference_rows.get(_id(row), ())
        matches = [(offset, candidate) for offset, candidate in candidates
                   if _matches(row, candidate, strict_match=strict_match)]
        if len(matches) == 1:
            offset, match = matches[0]
            for field in fields:
                value = _text(match, field)
                if value and not _text(row, field):
                    row[field] = value
                    address = locations[offset].get(field) if locations is not None else None
                    provenance.append((
                        _text(row, "deal_id"), _text(match, "report_dttm"), field, value, str(path), address
                    ))
        records.append(row)

    schema = {name: pl.String for name in dict.fromkeys([*deals.columns, *fields])}
    sources_schema = {name: pl.String for name in SOURCE_COLUMNS}
    return pl.DataFrame(records, schema=schema), pl.DataFrame(provenance, schema=sources_schema, orient="row")

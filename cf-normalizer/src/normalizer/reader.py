import csv
from pathlib import Path

import polars as pl


_DELIMITERS = (";", ",", "\t")


def read_csv(path: str | Path) -> pl.DataFrame:
    """Загрузить UTF-8 CSV со строковыми ячейками и нормализовать заголовки."""
    path = Path(path)
    with path.open(encoding="utf-8-sig", newline="") as stream:
        header = stream.readline()
        hint = header.rstrip("\r\n").lower()
        skip_rows = int(hint.startswith("sep=") and hint[4:] in _DELIMITERS)
        if skip_rows:
            header = stream.readline()

    delimiters = (hint[4:],) if skip_rows else _DELIMITERS
    candidates = [(delimiter, next(csv.reader([header], delimiter=delimiter)))
                  for delimiter in delimiters]
    separator, names = max(candidates, key=lambda candidate: len(candidate[1]))
    columns = [name.strip().lower() for name in names]
    if len(set(columns)) != len(columns):
        raise ValueError("В CSV повторяются имена колонок")
    return pl.read_csv(
        path,
        separator=separator,
        skip_rows=skip_rows,
        new_columns=columns,
        infer_schema=False,
        encoding="utf8",
        glob=False,
    )

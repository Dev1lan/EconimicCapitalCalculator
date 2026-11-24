"""Read the existing IRRBB assumptions and deal table without recalculating Excel."""

from datetime import date, timedelta
from pathlib import Path
from posixpath import join, normpath
import re
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

import polars as pl

from normalizer.validator import parse_date, parse_number


_SHEET_NS = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
_RELATIONSHIP_ID = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
_DEAL_FIELDS = {
    "Deal ID": "deal_id",
    "Тип": "discriminator",
    "Валюта": "currency_id",
    "Текущий остаток": "current_principal_amt",
    "Погашение": "maturity_dttm",
    "Тип ставки": "rate_type_cd",
    "Ставка (contract)": "interest_rate",
    "Индикатор": "base_indicator",
    "Период %": "interest_payment_rule_period_cd",
}


def _read_rows(book: ZipFile, target: str, shared: list[str]) -> list[dict[str, tuple[str, str]]]:
    rows = []
    for row in ET.fromstring(book.read(target)).iter(_SHEET_NS + "row"):
        cells = {}
        for cell in row.findall(_SHEET_NS + "c"):
            address = cell.attrib["r"]
            value = cell.findtext(_SHEET_NS + "v", default="")
            kind = cell.get("t")
            if kind == "s":
                value = shared[int(value)]
            elif kind == "inlineStr":
                value = "".join(text.text or "" for text in cell.iter(_SHEET_NS + "t"))
            elif kind == "e":
                value = ""
            if value.strip():
                cells[re.match(r"[A-Z]+", address).group()] = (value.strip(), address)
        rows.append(cells)
    return rows


def _excel_date(value: str, epoch: date) -> str:
    if value.isascii() and value.isdecimal():
        return (epoch + timedelta(days=int(value))).isoformat()
    return parse_date(value)


def read_assumptions(path: Path) -> tuple[pl.DataFrame, list[dict[str, str]]]:
    """Return rows and the Excel cell address for each value."""
    try:
        with ZipFile(path) as book:
            workbook = ET.fromstring(book.read("xl/workbook.xml"))
            targets = {item.attrib["Id"]: item.attrib["Target"]
                       for item in ET.fromstring(book.read("xl/_rels/workbook.xml.rels"))}
            sheets = {sheet.attrib["name"]: targets[sheet.attrib[_RELATIONSHIP_ID]]
                      for sheet in workbook.iter(_SHEET_NS + "sheet")}
            properties = workbook.find(_SHEET_NS + "workbookPr")
            mac_dates = properties is not None and properties.get("date1904") in {"1", "true"}
            epoch = date(1904, 1, 1) if mac_dates else date(1899, 12, 30)
            shared = []
            if "xl/sharedStrings.xml" in book.namelist():
                shared = ["".join(text.text or "" for text in item.iter(_SHEET_NS + "t"))
                          for item in ET.fromstring(book.read("xl/sharedStrings.xml"))]
            info, deal_table = [
                _read_rows(book, sheets[name].lstrip("/") if sheets[name].startswith("/")
                           else normpath(join("xl", sheets[name])), shared)
                for name in ("Инфо", "Сделки")
            ]
        assumptions = {}
        for row in info:
            if "A" in row and "B" in row:
                name = row["A"][0]
                if name in assumptions:
                    raise ValueError(f"повторяющееся допущение {name}")
                assumptions[name] = row["B"]
        date_value, date_cell = assumptions["Дата расчёта"]
        rate_value, rate_cell = assumptions["Ключевая ставка ЦБ РФ"]
        report_date = _excel_date(date_value, epoch)
        parse_number(rate_value, allow_percent=True)

        header_index, columns = next(
            (index, {column: _DEAL_FIELDS[value] for column, (value, _) in row.items()
                     if value in _DEAL_FIELDS})
            for index, row in enumerate(deal_table) if any(value == "Deal ID" for value, _ in row.values())
        )
        if set(columns.values()) != set(_DEAL_FIELDS.values()) or len(columns) != len(_DEAL_FIELDS):
            raise ValueError("изменились заголовки листа «Сделки»")
        records, locations = [], []
        for cells in deal_table[header_index + 1:]:
            row = {field: cells[column][0] for column, field in columns.items() if column in cells}
            if not row.get("deal_id"):
                continue
            location = {field: f"Сделки!{cells[column][1]}" for column, field in columns.items()
                        if column in cells}
            row["report_dttm"] = report_date
            location["report_dttm"] = f"Инфо!{date_cell}"
            if "maturity_dttm" in row:
                row["maturity_dttm"] = _excel_date(row["maturity_dttm"], epoch)
            if row.get("rate_type_cd", "").upper() == "FLOAT" and row.get("base_indicator", "").upper() == "CBKEY1M":
                row["base_indicator_rate"] = rate_value
                location["base_indicator_rate"] = f"Инфо!{rate_cell}"
            records.append(row)
            locations.append(location)
    except (BadZipFile, ET.ParseError, KeyError, IndexError, StopIteration, ValueError, OverflowError) as error:
        raise ValueError(f"Не удалось прочитать Excel с допущениями {path}: {error}") from error

    schema = dict.fromkeys([*_DEAL_FIELDS.values(), "report_dttm", "base_indicator_rate"], pl.String)
    return pl.DataFrame(records, schema=schema), locations

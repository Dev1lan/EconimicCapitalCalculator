import csv
import json
import os
from pathlib import Path
import subprocess
import sys

import pyarrow.parquet as pq
import pytest

from normalizer.__main__ import main


ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "tests/data/тестовые_сделки_МАИ.csv"


def test_cli_writes_all_three_files(tmp_path, capsys):
    out = tmp_path / "normalizer-out"
    assert main([str(SAMPLE), "--output-dir", str(out)]) == 0
    assert (out / "normalized_deals.csv").is_file()
    assert (out / "normalized_deals.parquet").is_file()
    assert (out / "quarantine.csv").is_file()
    assert pq.read_table(out / "normalized_deals.parquet").num_rows == 45
    assert "принято: 45; отклонено: 10" in capsys.readouterr().out


def test_cli_csv_without_fixings_keeps_indicator(tmp_path):
    out = tmp_path / "out"
    assert main([str(SAMPLE), "--output-dir", str(out), "--format", "csv"]) == 0
    assert not (out / "normalized_deals.parquet").exists()
    with (out / "normalized_deals.csv").open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file, delimiter=";"))
    row42 = next(row for row in rows if row["deal_id"] == "42")
    assert row42["rate_type_cd"] == "FLOAT"
    assert row42["base_indicator_rate"] == "0.08"


def test_reference_fills_only_empty_fields_from_one_matching_snapshot(tmp_path):
    source = tmp_path / "partial.csv"
    source.write_text("deal_id;report_dttm;accrued_interest\n1;31.08.2022;0\n2;31.08.2022;0\n",
                      encoding="utf-8")
    reference = tmp_path / "reference.csv"
    reference.write_text(
        "deal_id;report_dttm;deal_dttm;maturity_dttm;discriminator;currency_id;current_principal_amt;"
        "rate_type_cd;interest_rate;day_convention_cd;accrued_interest\n"
        "1;2022-08-30;2022-08-01;2022-12-31;SIMPLE;RUB;1000;FIXED;0.50;ACT/365;100\n"
        "1;2022-08-31;2022-08-01;2022-12-31;SIMPLE;RUB;1000;FIXED;0.10;ACT/365;200\n"
        "2;2022-08-31;2022-08-01;2022-12-31;SIMPLE;RUB;1000;FIXED;0.10;ACT/365;200\n"
        "2;2022-08-31;2022-08-01;2022-12-31;SIMPLE;RUB;1000;FIXED;0.20;ACT/365;200\n",
        encoding="utf-8",
    )
    out = tmp_path / "out"
    assert main([str(source), "--deal-base", str(reference), "--output-dir", str(out), "--format", "csv"]) == 0
    with (out / "normalized_deals.csv").open(encoding="utf-8") as file:
        deal, = csv.DictReader(file, delimiter=";")
    assert deal["deal_id"] == "1"
    assert deal["interest_rate"] == "0.10"
    assert deal["accrued_interest"] == "0"
    with (out / "field_sources.csv").open(encoding="utf-8") as file:
        fields = {row["field"]: row["source"] for row in csv.DictReader(file)}
    assert fields["interest_rate"] == str(reference)
    assert "accrued_interest" not in fields
    assert (out / "quarantine.csv").read_text(encoding="utf-8").splitlines() == [
        "deal_id,reason_code", "2,MISSING_REQUIRED",
    ]


@pytest.mark.parametrize(("delimiter", "excel_hint"), [(";", False), (",", False), ("\t", False), (";", True)])
def test_cli_normalizes_common_excel_csv_formats(tmp_path, delimiter, excel_hint):
    source = tmp_path / "from-excel.csv"
    row = {
        " Deal_ID ": "1", " REPORT_DTTM ": "8/31/2022", "Deal_Dttm": "1.8.2022",
        "maturity_dttm": "2022/12/31", "currency_id": "rub", "discriminator": "simple",
        "rate_type_cd": "FIXED ", "day_convention_cd": "act / act  isda",
        "current_principal_amt": "1\u202f234,56", "interest_rate": "7,5 %",
        "interest_payment_rule_period_cd": "1 m", "base_indicator_rate": "0,075",
        "principal_payment": "31.12.2022,1234,56",
        "repricing_dttm_rate_schedule_fixed": "2022-10-01,8,5%",
    }
    with source.open("w", encoding="utf-8-sig", newline="") as file:
        if excel_hint:
            file.write(f"sep={delimiter}\r\n")
        writer = csv.DictWriter(file, fieldnames=list(row), delimiter=delimiter)
        writer.writeheader()
        writer.writerow(row)
        writer.writerow(row | {" Deal_ID ": "2", " REPORT_DTTM ": "9/1/2022"})
        writer.writerow(row | {" Deal_ID ": "bad,id"})

    out = tmp_path / "out"
    assert main([str(source), "--format", "csv", "--output-dir", str(out)]) == 0
    with (out / "normalized_deals.csv").open(encoding="utf-8", newline="") as file:
        normalized, = csv.DictReader(file, delimiter=";")
    assert normalized["report_dttm"] == "2022-08-31"
    assert normalized["deal_dttm"] == "2022-08-01"
    assert normalized["maturity_dttm"] == "2022-12-31"
    assert normalized["currency_id"] == "RUB"
    assert normalized["discriminator"] == "SIMPLE"
    assert normalized["day_convention_cd"] == "ACT_ACT_ISDA"
    assert normalized["current_principal_amt"] == "1234.56"
    assert normalized["interest_rate"] == normalized["base_indicator_rate"] == "0.075"
    assert normalized["interest_payment_rule_period_cd"] == "1M"
    assert normalized["principal_payment"] == "2022-12-31,1234.56"
    assert normalized["repricing_dttm_rate_schedule_fixed"] == "2022-10-01,0.085"
    with (out / "quarantine.csv").open(encoding="utf-8", newline="") as file:
        assert list(csv.DictReader(file)) == [
            {"deal_id": "2", "reason_code": "INVALID_DATE"},
            {"deal_id": "bad,id", "reason_code": "INVALID_ID"},
        ]


def test_cli_parquet_only_does_not_create_core_csv(tmp_path):
    out = tmp_path / "out"
    assert main([str(SAMPLE), "--output-dir", str(out), "--format", "parquet"]) == 0
    assert (out / "normalized_deals.parquet").exists()
    assert (out / "quarantine.csv").exists()
    assert not (out / "normalized_deals.csv").exists()


def test_python_m_normalizer_entrypoint(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    completed = subprocess.run(
        [sys.executable, "-m", "normalizer", str(SAMPLE), "--output-dir", str(tmp_path),
         "--format", "csv"],
        env=env, check=False, text=True, capture_output=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert (tmp_path / "normalized_deals.csv").exists()


@pytest.mark.skipif(sys.platform == "win32", reason="исполняемый скрипт POSIX")
def test_cli_both_exports_passes_parquet_to_cfcore(tmp_path):
    fake = tmp_path / "fake_cfcore"
    fake.write_text(
        f"#!{sys.executable}\n"
        "import argparse, json\n"
        "from pathlib import Path\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--input')\n"
        "p.add_argument('--output-dir')\n"
        "p.add_argument('--fixings')\n"
        "p.add_argument('--threads')\n"
        "a = p.parse_args()\n"
        "out = Path(a.output_dir)\n"
        "out.mkdir(parents=True, exist_ok=True)\n"
        "(out / 'args.json').write_text(json.dumps(vars(a)), encoding='utf8')\n",
        encoding="utf-8",
    )
    fake.chmod(0o755)
    fixings = tmp_path / "key_rate.csv"
    fixings.write_text("date,value\n2022-08-31,0.08\n", encoding="utf-8")
    out = tmp_path / "result"

    assert main([
        str(SAMPLE), "--output-dir", str(out), "--format", "both",
        "--cfcore", str(fake), "--fixings", str(fixings), "--threads", "2",
    ]) == 0
    arguments = json.loads((out / "core/args.json").read_text(encoding="utf-8"))
    assert arguments["input"] == str((out / "normalized_deals.parquet").resolve())
    assert arguments["fixings"] == str(fixings.resolve())
    assert arguments["threads"] == "2"
    with (out / "normalized_deals.csv").open(encoding="utf-8", newline="") as file:
        row42 = next(row for row in csv.DictReader(file, delimiter=";") if row["deal_id"] == "42")
    assert row42["base_indicator_rate"] == ""


def test_cli_rejects_invalid_core_executable(tmp_path):
    fake = tmp_path / "fake_cfcore"
    fake.write_text("", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main([
            str(SAMPLE), "--output-dir", str(tmp_path / "out"),
            "--format", "parquet", "--cfcore", str(fake),
        ])
    assert exc.value.code == 2


def test_cli_rejects_invalid_threads(tmp_path):
    with pytest.raises(SystemExit) as exc:
        main([str(SAMPLE), "--output-dir", str(tmp_path), "--threads", "0"])
    assert exc.value.code == 2

"""Запуск нормализации и расчёта банковского CSV через ./cf."""
import argparse
import csv
from itertools import islice
import json
import pathlib
import subprocess
import sys
import tempfile
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
BINARY = ROOT / "build" / "core" / "cfcore"
OUT = ROOT / "out" / "cli"
FIXINGS = ROOT / "data" / "input" / "key_rate.csv"
DEAL_BASE = ROOT / "data" / "input" / "assumptions.xlsx"


def ensure_built():
    sources = [ROOT / "CMakeLists.txt"]
    sources.extend(p for p in (ROOT / "core").rglob("*") if p.suffix in {".cpp", ".hpp", ".txt", ".cmake"})
    newest = max(p.stat().st_mtime for p in sources)
    if BINARY.exists() and BINARY.stat().st_mtime >= newest:
        return
    subprocess.run(["cmake", "-S", str(ROOT), "-B", str(ROOT / "build"), "-DCMAKE_BUILD_TYPE=Release"],
                   check=True, stdout=subprocess.DEVNULL)
    subprocess.run(["cmake", "--build", str(ROOT / "build"), "-j8", "--target", "cfcore_cli"],
                   check=True, stdout=subprocess.DEVNULL)


def command_file(args):
    path = pathlib.Path(args.path).expanduser().resolve()
    if not path.is_file():
        print(f"Файл не найден: {path}", file=sys.stderr)
        return 1
    ensure_built()
    OUT.mkdir(parents=True, exist_ok=True)
    out_dir = pathlib.Path(tempfile.mkdtemp(prefix=f"file_{path.stem}_", dir=OUT))
    command = [str(BINARY), "--input", str(path), "--output-dir", str(out_dir), "--fixings", str(FIXINGS),
               "--details-only", "--flows-format", args.flows_format]
    if args.summary_only:
        command.append("--no-flows")
    started = time.monotonic()
    result = subprocess.run(command)
    elapsed = time.monotonic() - started
    if result.returncode == 0:
        if not args.summary_only:
            print(out_dir / f"cashflows.{args.flows_format}")
        print(out_dir / "deal_summary.csv")
        print(f"Время: {elapsed:.3f} с")
    return result.returncode


def command_csv(args):
    path = pathlib.Path(args.path).expanduser().resolve()
    if not path.is_file():
        print(f"Файл не найден: {path}", file=sys.stderr)
        return 1
    if path.suffix.lower() in {".xls", ".xlsx"}:
        print("В Excel сохраните лист как CSV UTF-8.", file=sys.stderr)
        return 2

    try:
        from normalizer.__main__ import main as normalize
    except ModuleNotFoundError as error:
        print(f"Для расчёта CSV нужна установка нормализатора ({error}).\n"
              "Из корня проекта: python3 -m venv .venv\n"
              ".venv/bin/python -m pip install -e ./cf-normalizer", file=sys.stderr)
        return 2

    ensure_built()
    OUT.mkdir(parents=True, exist_ok=True)
    out_dir = pathlib.Path(tempfile.mkdtemp(prefix=f"csv_{path.stem}_", dir=OUT))
    options = [str(path), "--output-dir", str(out_dir), "--cfcore", str(BINARY),
               "--flows-format", args.flows_format]
    if args.transfer == "arrow":
        options.append("--arrow-stream")
    else:
        options.extend(["--format", args.transfer])
    if args.summary_only:
        options.append("--no-flows")
    if args.deal_base is not None:
        options.extend(["--deal-base", str(pathlib.Path(args.deal_base).expanduser())])
    elif DEAL_BASE.is_file():
        options.extend(["--deal-base", str(DEAL_BASE), "--strict-deal-match"])
    if args.fixings is not None:
        options.extend(["--fixings", str(pathlib.Path(args.fixings).expanduser())])
    elif FIXINGS.is_file():
        options.extend(["--fallback-fixings", str(FIXINGS)])
    status = normalize(options)
    if status:
        return status

    core_dir = out_dir / "core"
    manifest = json.loads((core_dir / "run_manifest.json").read_text(encoding="utf-8"))
    if manifest["deals_ok"]:
        if not args.summary_only:
            print(core_dir / f"cashflows.{args.flows_format}")
        print(core_dir / "deal_summary.csv", flush=True)
    quarantine_path = out_dir / "quarantine.csv"
    with quarantine_path.open(encoding="utf-8", newline="") as quarantine:
        rejected = list(islice(csv.DictReader(quarantine), 5))
    for row in rejected:
        message = f"Строка {row['deal_id'] or '(пустой ID)'}: {row['reason_code']}"
        if row["reason_code"] in {"MISSING_BASE_INDICATOR", "UNSUPPORTED_BASE_INDICATOR"}:
            message += ". Укажите код и значение индекса либо передайте проверенный источник."
        print(message, file=sys.stderr)
    if manifest["deals_failed"]:
        errors_path = core_dir / "errors.csv"
        with errors_path.open(encoding="utf-8", newline="") as errors:
            for error in islice(csv.DictReader(errors), 5):
                message = f"Сделка {error['instrument_id']}: {error['error_code']}"
                if error["error_code"] == "MISSING_RATE":
                    message += ". Укажите base_indicator_rate или передайте историю индекса через --fixings."
                print(message, file=sys.stderr)
        print(f"Отказы ядра: {manifest['deals_failed']}. См. {errors_path}.", file=sys.stderr)
        return 2
    if rejected or manifest["deals_ok"] == 0:
        print(f"См. {quarantine_path}.", file=sys.stderr)
        return 2
    return 0


def main():
    parser = argparse.ArgumentParser(
        prog="./cf",
        description="Передайте банковский CSV для расчёта: ./cf сделка.csv",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    file = commands.add_parser("file", help="посчитать нормализованный файл")
    file.add_argument("path")
    file.add_argument("--summary-only", action="store_true", help="писать только deal_summary.csv")
    file.add_argument("--flows-format", choices=("csv", "parquet", "arrow"), default="parquet")
    file.set_defaults(handler=command_file)
    csv = commands.add_parser("csv", help="нормализовать банковский CSV и посчитать сделки")
    csv.add_argument("path", help="банковский CSV или экспорт из Excel")
    csv.add_argument("--fixings", help="CSV истории индикатора для FLOAT")
    csv.add_argument("--deal-base", help="Excel с допущениями или CSV базы для заполнения полей")
    csv.add_argument("--transfer", choices=("parquet", "arrow", "csv"), default="parquet",
                     help="parquet: файл; arrow: IPC напрямую в stdin ядра")
    csv.add_argument("--flows-format", choices=("csv", "parquet", "arrow"), default="parquet")
    csv.add_argument("--summary-only", action="store_true")
    csv.set_defaults(handler=command_csv)
    argv = sys.argv[1:]
    if argv and not argv[0].startswith("-") and argv[0] not in {"file", "csv"}:
        command = "file" if pathlib.Path(argv[0]).suffix.lower() in {".parquet", ".arrow", ".ipc"} else "csv"
        argv = [command, *argv]
    args = parser.parse_args(argv)
    try:
        return args.handler(args)
    except KeyboardInterrupt:
        print()
        return 130
    except subprocess.CalledProcessError as error:
        print(f"Ошибка сборки ядра: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

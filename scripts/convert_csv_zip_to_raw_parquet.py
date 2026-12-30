"""Convert the vendor 1-minute CSV ZIP archive into Layer 1 raw Parquet files.

Manual ops script that lives in scripts/ (outside the three frozen layers).

The v1 vendor archive (code name "moneta", the same OANDA source) holds one
flat CSV per symbol with the layout:

    ts,m_o,m_h,m_l,m_c,a_o,a_h,a_l,a_c,b_o,b_h,b_l,b_c,volume

which is mapped onto the frozen raw 15-column schema (INTERFACES 2.1):

    symbol:string, ts:timestamp[us] (naive UTC),
    bid_open..bid_close, ask_open..ask_close, mid_open..mid_close, volume:float64

Every output file is written to <symbol>.parquet.tmp and is fully validated ON
the temporary file before os.replace moves it into place.  A partially written
file can therefore never be picked up by "python -m data_layer.cli build" and an
existing good file is never replaced by a broken one.

The vendor layout carries no is_complete column and every member ends with CRLF
line endings; LF archives are accepted as well.  The only transformation is the
column renaming above: the original m_* (mid) values are carried over untouched
and are never recomputed as (bid+ask)/2.

The script is a standalone CLI: importing it has no side effect.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

VENDOR_COLUMNS: tuple[str, ...] = (
    "ts",
    "m_o",
    "m_h",
    "m_l",
    "m_c",
    "a_o",
    "a_h",
    "a_l",
    "a_c",
    "b_o",
    "b_h",
    "b_l",
    "b_c",
    "volume",
)

VENDOR_TO_RAW: dict[str, str] = {
    "b_o": "bid_open",
    "b_h": "bid_high",
    "b_l": "bid_low",
    "b_c": "bid_close",
    "a_o": "ask_open",
    "a_h": "ask_high",
    "a_l": "ask_low",
    "a_c": "ask_close",
    "m_o": "mid_open",
    "m_h": "mid_high",
    "m_l": "mid_low",
    "m_c": "mid_close",
    "volume": "volume",
}

RAW_COLUMNS: tuple[str, ...] = (
    "symbol",
    "ts",
    "bid_open",
    "bid_high",
    "bid_low",
    "bid_close",
    "ask_open",
    "ask_high",
    "ask_low",
    "ask_close",
    "mid_open",
    "mid_high",
    "mid_low",
    "mid_close",
    "volume",
)

NUMERIC_COLUMNS: tuple[str, ...] = RAW_COLUMNS[2:]

PRICE_COLUMNS: tuple[str, ...] = NUMERIC_COLUMNS[:-1]
PRICE_SIDES: tuple[str, ...] = ("bid", "ask", "mid")

SYMBOL_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")

WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)

DEFAULT_MEMORY_LIMIT = "8GB"
DEFAULT_THREADS = 4


class ConversionError(RuntimeError):
    """Raised when a vendor CSV cannot be converted into a contract-shaped raw file."""


def _quote_literal(value: str) -> str:
    """Single-quote a SQL string literal (DuckDB does not treat backslash as an escape)."""
    if "\x00" in value:
        raise ConversionError("SQL literal must not contain NUL byte")
    return "'" + value.replace("'", "''") + "'"


def _quote_ident(name: str) -> str:
    """Double-quote a SQL identifier."""
    if "\x00" in name:
        raise ConversionError("SQL identifier must not contain NUL byte")
    return '"' + name.replace('"', '""') + '"'


def _abs_posix(path: Path) -> str:
    """Render one path as an absolute POSIX-style string for a SQL literal."""
    return Path(os.path.abspath(str(path))).as_posix()


def _reject_symlink_or_junction(path: Path, label: str) -> None:
    """Reject symlinks and NTFS junctions on a path or any of its ancestor directories."""
    abs_path = Path(os.path.abspath(str(path)))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink():
            raise ConversionError(f"{label} must not be or traverse a symlink")
        if candidate.is_junction():
            raise ConversionError(f"{label} must not be or traverse an NTFS junction")


def _check_symbol(symbol: str) -> None:
    """Reject a symbol that is malformed or a reserved Windows device name."""
    if SYMBOL_RE.fullmatch(symbol) is None:
        raise ConversionError(f"invalid symbol name: {symbol!r}")
    if symbol.lower() in WINDOWS_RESERVED_NAMES:
        raise ConversionError(f"symbol is a reserved Windows device name: {symbol!r}")


def _check_member_name(name: str) -> None:
    """Reject an archive member that escapes the archive root (zip-slip)."""
    if not name or name.strip() != name:
        raise ConversionError("archive member name has leading or trailing blanks")
    if "\x00" in name:
        raise ConversionError("archive member name contains a NUL byte")
    if "\\" in name:
        raise ConversionError("archive member name uses a backslash separator")
    if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        raise ConversionError("archive member name is an absolute path")
    if any(part in ("", ".", "..") for part in name.split("/")):
        raise ConversionError("archive member name escapes the archive root")


def _has_utf8_bom(path: Path) -> bool:
    """Report whether a file starts with a UTF-8 byte order mark."""
    with path.open("rb") as handle:
        return handle.read(3) == b"\xef\xbb\xbf"


def _detect_newline(path: Path) -> str:
    """Return the line ending of a CSV file; reject anything but LF and CRLF."""
    with path.open("rb") as handle:
        chunk = handle.read(1 << 20)
    crlf = chunk.count(b"\r\n")
    lf = chunk.count(b"\n") - crlf
    cr = chunk.count(b"\r") - crlf
    if cr:
        raise ConversionError("CSV uses bare CR line endings")
    if crlf and lf:
        raise ConversionError("CSV mixes CRLF and LF line endings")
    return "\r\n" if crlf else "\n"


def _read_csv_header(path: Path) -> list[str]:
    """Return the CSV header fields of an extracted vendor CSV."""
    with path.open("r", encoding="utf-8", newline="") as handle:
        line = handle.readline()
    if not line:
        raise ConversionError("CSV file is empty")
    return [field.strip() for field in line.rstrip("\r\n").split(",")]


def _extract_member(archive: zipfile.ZipFile, member_name: str, target: Path) -> None:
    """Stream one archive member to a local file."""
    with archive.open(member_name) as source, target.open("wb") as sink:
        shutil.copyfileobj(source, sink, length=1 << 22)


def _vendor_columns_sql() -> str:
    """Render the explicit read_csv column list (every column is DOUBLE but ts)."""
    parts = [f"{_quote_literal(name)}: 'DOUBLE'" for name in VENDOR_COLUMNS if name != "ts"]
    parts.insert(0, f"{_quote_literal('ts')}: 'VARCHAR'")
    return "{" + ", ".join(parts) + "}"


def _raw_select_sql() -> str:
    """Render the projection that renames the vendor columns to the raw schema.

    The projection follows the frozen column order and turns a NaN volume
    into an explicit SQL NULL.
    """
    raw_to_vendor = {raw: vendor for vendor, raw in VENDOR_TO_RAW.items()}
    pieces = ["CAST(ts AS TIMESTAMP) AS ts"]
    for raw in RAW_COLUMNS[2:]:
        vendor = raw_to_vendor[raw]
        if raw == "volume":
            pieces.append(f"CASE WHEN isnan({vendor}) THEN NULL ELSE {vendor} END AS {raw}")
        else:
            pieces.append(f"{vendor} AS {raw}")
    return ", ".join(pieces)


def _price_valid_sql() -> str:
    """Render the raw price/spread/OHLC validity predicate."""
    clauses = [
        f"({_quote_ident(name)} IS NOT NULL AND isfinite({_quote_ident(name)}) "
        f"AND {_quote_ident(name)} > 0.0)"
        for name in PRICE_COLUMNS
    ]
    clauses.append(f"({_quote_ident('ask_open')} >= {_quote_ident('bid_open')})")
    clauses.append(f"({_quote_ident('ask_close')} >= {_quote_ident('bid_close')})")
    for side in PRICE_SIDES:
        high = _quote_ident(f"{side}_high")
        low = _quote_ident(f"{side}_low")
        open_col = _quote_ident(f"{side}_open")
        close_col = _quote_ident(f"{side}_close")
        clauses.append(f"({high} >= GREATEST({open_col}, {close_col}))")
        clauses.append(f"({low} <= LEAST({open_col}, {close_col}))")
    return " AND ".join(clauses)


def validate_raw_file(con: Any, path: Path, symbol: str) -> dict[str, Any]:
    """Validate one written raw Parquet file against the frozen raw contract.

    The caller passes the file exactly as it sits on disk (the temporary path),
    so a file is only published after it passed every check.  Only counts are
    returned: no price value and no timestamp is ever echoed.
    """
    try:
        schema = pq.read_schema(path)
    except (OSError, ValueError):
        raise ConversionError(f"{symbol}: cannot read the written Parquet schema") from None

    names = list(schema.names)
    if len(names) != len(RAW_COLUMNS) or set(names) != set(RAW_COLUMNS):
        raise ConversionError(
            f"{symbol}: written file has {len(names)} columns, expected {len(RAW_COLUMNS)}"
        )
    if not pa.types.is_string(schema.field("symbol").type):
        raise ConversionError(f"{symbol}: column symbol must be string")
    ts_type = schema.field("ts").type
    if not pa.types.is_timestamp(ts_type) or ts_type.unit != "us" or ts_type.tz is not None:
        raise ConversionError(f"{symbol}: column ts must be timestamp[us] without timezone")
    for name in NUMERIC_COLUMNS:
        if not pa.types.is_float64(schema.field(name).type):
            raise ConversionError(f"{symbol}: column {name} must be float64")
    if schema.metadata:
        raise ConversionError(f"{symbol}: written file carries unexpected Parquet metadata")

    quoted = _quote_literal(_abs_posix(path))
    source = f"read_parquet({quoted}, file_row_number=true)"
    symbol_literal = _quote_literal(symbol)
    row = con.execute(
        f"""
        SELECT
            COUNT(*) AS rows_total,
            COUNT(*) FILTER (WHERE symbol IS NULL) AS symbol_nulls,
            COUNT(DISTINCT symbol) AS symbol_values,
            COUNT(*) FILTER (WHERE symbol IS NOT NULL AND symbol <> {symbol_literal}) AS symbol_foreign,
            COUNT(*) FILTER (WHERE ts IS NULL) AS ts_nulls,
            COUNT(*) FILTER (WHERE NOT ({_price_valid_sql()})) AS bad_prices,
            COUNT(*) FILTER (
                WHERE volume IS NOT NULL AND (NOT isfinite(volume) OR volume < 0.0)
            ) AS bad_volume
        FROM {source}
        """
    ).fetchone()
    if row is None:
        raise ConversionError(f"{symbol}: validation query returned no row")
    rows_total, symbol_nulls, symbol_values, symbol_foreign, ts_nulls, bad_prices, bad_volume = (
        int(value) for value in row
    )
    if rows_total <= 0:
        raise ConversionError(f"{symbol}: written file has no data row")
    if symbol_nulls or symbol_foreign or symbol_values != 1:
        raise ConversionError(f"{symbol}: written file does not hold exactly one symbol")
    if ts_nulls:
        raise ConversionError(f"{symbol}: written file has null timestamps")
    if bad_prices:
        raise ConversionError(f"{symbol}: written file has {bad_prices} invalid price row(s)")
    if bad_volume:
        raise ConversionError(f"{symbol}: written file has {bad_volume} invalid volume row(s)")

    order = con.execute(
        f"""
        SELECT COUNT(*)
        FROM (
            SELECT ts, LAG(ts) OVER (ORDER BY file_row_number) AS prev_ts
            FROM {source}
        ) ordered
        WHERE prev_ts IS NOT NULL AND ts <= prev_ts
        """
    ).fetchone()
    if order is None:
        raise ConversionError(f"{symbol}: ordering query returned no row")
    non_increasing = int(order[0])
    if non_increasing:
        raise ConversionError(f"{symbol}: written file has {non_increasing} non-increasing timestamp row(s)")

    warnings = con.execute(
        f"""
        SELECT COUNT(*)
        FROM (
            SELECT
                volume, bid_high, bid_low, bid_close, bid_open,
                mid_high, mid_low, mid_close, mid_open
            FROM {source}
        ) normalized
        WHERE volume IS NULL
           OR (
                volume = 0.0
                AND (
                    bid_high <> bid_low
                    OR bid_close <> bid_open
                    OR mid_high <> mid_low
                    OR mid_close <> mid_open
                )
           )
        """
    ).fetchone()
    if warnings is None:
        raise ConversionError(f"{symbol}: warning query returned no row")

    return {
        "symbol": symbol,
        "rows": rows_total,
        "bytes": Path(path).stat().st_size,
        "volume_warning_count": int(warnings[0]),
    }


def _convert_entry(
    con: Any,
    archive: zipfile.ZipFile,
    member_name: str,
    out_dir: Path,
    work_dir: Path,
) -> dict[str, Any]:
    """Convert one archive member into out_dir/<symbol>.parquet."""
    symbol = Path(member_name).stem
    _check_symbol(symbol)

    final_path = out_dir / f"{symbol}.parquet"
    tmp_path = out_dir / f"{symbol}.parquet.tmp"
    tmp_path.unlink(missing_ok=True)
    csv_path = work_dir / f"{symbol}.csv"

    published = False
    try:
        _extract_member(archive, member_name, csv_path)
        if _has_utf8_bom(csv_path):
            raise ConversionError(f"{symbol}: CSV starts with a UTF-8 BOM")
        _detect_newline(csv_path)
        header = _read_csv_header(csv_path)
        if tuple(header) != VENDOR_COLUMNS:
            raise ConversionError(
                f"{symbol}: unexpected CSV header ({len(header)} field(s), "
                f"expected {len(VENDOR_COLUMNS)})"
            )

        copy_sql = (
            f"COPY (SELECT {_quote_literal(symbol)} AS symbol, {_raw_select_sql()} "
            f"FROM read_csv({_quote_literal(_abs_posix(csv_path))}, header = true, delim = ',', "
            f"auto_detect = false, columns = {_vendor_columns_sql()}) ORDER BY ts) "
            f"TO {_quote_literal(_abs_posix(tmp_path))} (FORMAT PARQUET, COMPRESSION SNAPPY)"
        )
        con.execute(copy_sql)

        stats = validate_raw_file(con, tmp_path, symbol)
        os.replace(tmp_path, final_path)
        published = True
    finally:
        csv_path.unlink(missing_ok=True)
        if not published:
            tmp_path.unlink(missing_ok=True)
    return stats


def convert(
    zip_path: Path | str,
    out_dir: Path | str,
    *,
    symbols: tuple[str, ...] = (),
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    threads: int = DEFAULT_THREADS,
) -> list[dict[str, Any]]:
    """Convert every CSV entry of the archive into one raw Parquet file per symbol."""
    archive_path = Path(zip_path)
    target_dir = Path(out_dir)
    _reject_symlink_or_junction(archive_path, "archive path")
    _reject_symlink_or_junction(target_dir, "output directory")
    if isinstance(threads, bool) or not isinstance(threads, int) or threads < 1:
        raise ConversionError(f"threads must be a positive int, got {threads!r}")
    if not archive_path.is_file():
        raise ConversionError(f"archive not found: {archive_path}")

    target_dir.mkdir(parents=True, exist_ok=True)
    work_dir = Path(tempfile.mkdtemp(prefix="rei_raw_csv_", dir=str(target_dir.parent)))
    results: list[dict[str, Any]] = []
    try:
        with zipfile.ZipFile(archive_path) as archive:
            members: list[str] = []
            stems: dict[str, str] = {}
            for name in archive.namelist():
                if name.endswith("/"):
                    continue
                if not name.lower().endswith(".csv"):
                    continue
                _check_member_name(name)
                stem = Path(name).stem
                if stem in stems:
                    raise ConversionError(f"duplicate symbol stem {stem!r} in the archive")
                stems[stem] = name
                members.append(name)

            if symbols:
                wanted = set(symbols)
                for symbol in sorted(wanted):
                    _check_symbol(symbol)
                missing = sorted(wanted - set(stems))
                if missing:
                    raise ConversionError("symbol not present in the archive: " + ", ".join(missing))
                members = [name for name in members if Path(name).stem in wanted]
            if not members:
                raise ConversionError("no CSV entry selected")

            con = duckdb.connect(":memory:")
            try:
                con.execute(f"SET memory_limit = {_quote_literal(memory_limit)}")
                con.execute(f"SET threads = {int(threads)}")
                con.execute("SET TimeZone = 'UTC'")
                duckdb_tmp = work_dir / "duckdb_tmp"
                duckdb_tmp.mkdir(parents=True, exist_ok=True)
                con.execute(f"SET temp_directory = {_quote_literal(duckdb_tmp.as_posix())}")
                for member in sorted(members):
                    results.append(_convert_entry(con, archive, member, target_dir, work_dir))
            finally:
                con.close()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)
    return results


def _write_summary(path: Path, payload: dict[str, Any]) -> None:
    """Write one JSON summary document atomically."""
    _reject_symlink_or_junction(path, "summary path")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(path.name + ".tmp")
    tmp_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(tmp_path, path)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point: convert an archive into raw Parquet files."""
    parser = argparse.ArgumentParser(
        description="Convert the vendor CSV ZIP archive into Layer 1 raw Parquet files."
    )
    parser.add_argument("--zip", required=True, help="path to the vendor CSV ZIP archive (read only)")
    parser.add_argument("--out-dir", required=True, help="directory that receives <symbol>.parquet")
    parser.add_argument("--summary-json", default="", help="optional path for the JSON summary")
    parser.add_argument(
        "--symbol", action="append", default=[], help="limit the conversion to one symbol (repeatable)"
    )
    parser.add_argument("--threads", type=int, default=DEFAULT_THREADS, help="DuckDB thread count")
    parser.add_argument("--memory-limit", default=DEFAULT_MEMORY_LIMIT, help="DuckDB memory limit")
    args = parser.parse_args(argv)

    try:
        summary = convert(
            Path(args.zip),
            Path(args.out_dir),
            symbols=tuple(args.symbol),
            memory_limit=args.memory_limit,
            threads=args.threads,
        )
    except ConversionError as exc:
        print(f"[convert] error: {exc}", file=sys.stderr)
        return 2

    total_rows = sum(int(item["rows"]) for item in summary)
    total_bytes = sum(int(item["bytes"]) for item in summary)
    total_warnings = sum(int(item["volume_warning_count"]) for item in summary)
    for item in summary:
        print(f"[convert] symbol={item['symbol']} rows={item['rows']} bytes={item['bytes']}")
    print(
        f"[convert] files={len(summary)} rows={total_rows} bytes={total_bytes} "
        f"volume_warnings={total_warnings}"
    )

    if args.summary_json:
        _write_summary(
            Path(args.summary_json),
            {
                "stage": "convert",
                "files": len(summary),
                "rows": total_rows,
                "bytes": total_bytes,
                "volume_warning_count": total_warnings,
                "symbols": [
                    {
                        "symbol": item["symbol"],
                        "rows": int(item["rows"]),
                        "bytes": int(item["bytes"]),
                        "volume_warning_count": int(item["volume_warning_count"]),
                    }
                    for item in summary
                ],
            },
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

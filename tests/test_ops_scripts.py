"""Isolated unit tests for the two manual ops scripts in scripts/.

Every test runs fully offline: the archives are tiny synthetic ZIP files written
under tmp_path and the OANDA HTTP layer is replaced by an in-process stub, so no
real network access ever happens and no real archive is ever touched.
"""

from __future__ import annotations

import argparse
import email.message
import importlib.util
import io
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"

VENDOR_HEADER = "ts,m_o,m_h,m_l,m_c,a_o,a_h,a_l,a_c,b_o,b_h,b_l,b_c,volume"


def _load_module(name: str, filename: str) -> ModuleType:
    """Load one ops script by path (the scripts/ directory is not a package)."""
    path = SCRIPTS_DIR / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


CONVERT = _load_module("rei_ops_convert", "convert_csv_zip_to_raw_parquet.py")
BACKFILL = _load_module("rei_ops_backfill", "oanda_backfill_m1.py")


# --------------------------------------------------------------------------- #
# synthetic vendor data
# --------------------------------------------------------------------------- #


def _vendor_row(stamp: str, *, mid: float = 1.10000, spread: float = 0.00020, volume: str = "10") -> str:
    """Build one vendor-layout CSV row (mid, ask and bid around a base price)."""
    m_o = f"{mid:.5f}"
    m_h = f"{mid + 0.00010:.5f}"
    m_l = f"{mid - 0.00010:.5f}"
    m_c = f"{mid + 0.00002:.5f}"
    a_o = f"{mid + spread:.5f}"
    a_h = f"{mid + spread + 0.00010:.5f}"
    a_l = f"{mid + spread - 0.00010:.5f}"
    a_c = f"{mid + spread + 0.00004:.5f}"
    b_o = f"{mid - spread:.5f}"
    b_h = f"{mid - spread + 0.00010:.5f}"
    b_l = f"{mid - spread - 0.00010:.5f}"
    b_c = f"{mid - spread + 0.00002:.5f}"
    return f"{stamp},{m_o},{m_h},{m_l},{m_c},{a_o},{a_h},{a_l},{a_c},{b_o},{b_h},{b_l},{b_c},{volume}"


def _vendor_body(
    count: int = 3,
    *,
    start: str = "2026-01-05 00:00:00",
    newline: str = "\r\n",
    mid: float = 1.10000,
    volume: str = "10",
) -> str:
    """Build a tiny vendor-layout CSV body with the given line ending."""
    base = datetime.strptime(start, "%Y-%m-%d %H:%M:%S")
    lines = [VENDOR_HEADER]
    for index in range(count):
        stamp = (base + timedelta(minutes=index)).strftime("%Y-%m-%d %H:%M:%S")
        lines.append(_vendor_row(stamp, mid=mid + index * 0.00001, volume=volume))
    return newline.join(lines) + newline


def _write_zip(path: Path, members: dict[str, str]) -> Path:
    """Write one ZIP archive with the given member names and bodies."""
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, body in members.items():
            archive.writestr(name, body)
    return path


def _read_raw(path: Path) -> dict[str, list[Any]]:
    """Read one raw Parquet file into a column dictionary."""
    table = pq.read_table(path)
    return {name: table.column(name).to_pylist() for name in table.column_names}


def _write_raw_parquet(path: Path, symbol: str, points: list[tuple[str, float]]) -> None:
    """Write a tiny raw Parquet file that follows the frozen 15-column schema."""
    schema = pa.schema(
        [
            pa.field("symbol", pa.string()),
            pa.field("ts", pa.timestamp("us")),
            *(pa.field(name, pa.float64()) for name in CONVERT.NUMERIC_COLUMNS),
        ]
    )
    stamps = [datetime.strptime(stamp, "%Y-%m-%d %H:%M:%S") for stamp, _price in points]
    columns: dict[str, list[Any]] = {"symbol": [symbol] * len(points), "ts": stamps}
    for name in CONVERT.PRICE_COLUMNS:
        side = name.split("_", 1)[0]
        offset = 0.0 if side == "bid" else (0.00020 if side == "ask" else 0.00010)
        columns[name] = [price + offset for _stamp, price in points]
    columns["volume"] = [10.0] * len(points)
    table = pa.Table.from_pydict(columns, schema=schema)
    pq.write_table(table, path)


def _make_directory_link(base: Path, name: str, *, junction: bool = False) -> Path:
    """Create a directory link (a symlink, or an NTFS junction) and return its path."""
    target = base / "link_target"
    target.mkdir(exist_ok=True)
    link = base / name
    if junction:
        subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            check=True,
            capture_output=True,
        )
        return link
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        return _make_directory_link(base, name, junction=True)
    return link


# --------------------------------------------------------------------------- #
# HTTP stubs
# --------------------------------------------------------------------------- #


class _FakeResponse:
    """Minimal context manager that serves one canned JSON body."""

    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def __enter__(self) -> _FakeResponse:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        return False

    def read(self) -> bytes:
        return self._payload


def _http_error(code: int, body: str, headers: dict[str, str] | None = None) -> urllib.error.HTTPError:
    """Build one HTTPError with a canned body and headers."""
    message = email.message.Message()
    for key, value in (headers or {}).items():
        message[key] = value
    return urllib.error.HTTPError(
        "http://stub", code, "stub", message, io.BytesIO(body.encode("utf-8"))
    )


class _HttpStub:
    """Serves canned answers per request, either a fixed list or per URL path."""

    def __init__(self, answers: list[Any] | None = None, routes: dict[str, Any] | None = None) -> None:
        self.answers = list(answers or [])
        self.routes = dict(routes or {})
        self.urls: list[str] = []
        self.headers: list[dict[str, str]] = []

    def __call__(self, request: Any, timeout: float) -> Any:
        self.urls.append(request.full_url)
        self.headers.append({key.lower(): value for key, value in request.header_items()})
        parsed = urllib.parse.urlparse(request.full_url)
        answer: Any = self.routes.get(parsed.path)
        if answer is None:
            answer = self.answers.pop(0) if self.answers else {}
        if isinstance(answer, Exception):
            raise answer
        return _FakeResponse(json.dumps(answer).encode("utf-8"))


def _query(url: str) -> dict[str, str]:
    """Read the query parameters of one request URL."""
    return {key: values[0] for key, values in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}


def _candle_payload(
    stamp: str, *, mid: float = 1.10000, spread: float = 0.00020, volume: Any = 10
) -> dict[str, Any]:
    """Build one OANDA M1 candle payload with real mid, bid and ask quotes."""
    return {
        "time": stamp,
        "complete": True,
        "volume": volume,
        "mid": {"o": mid, "h": mid + 0.00010, "l": mid - 0.00010, "c": mid + 0.00002},
        "bid": {
            "o": mid - spread,
            "h": mid - spread + 0.00010,
            "l": mid - spread - 0.00010,
            "c": mid - spread + 0.00002,
        },
        "ask": {
            "o": mid + spread,
            "h": mid + spread + 0.00010,
            "l": mid + spread - 0.00010,
            "c": mid + spread + 0.00004,
        },
    }


def _client(base_url: str = "http://stub") -> Any:
    """Build an OANDA client that neither throttles nor retries slowly."""
    return BACKFILL.OandaClient(base_url, "secret-key", max_rps=0.0, timeout=1.0, retries=2)


def _quiet_sleep(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Replace the sleep helper with a recorder and return the recorded waits."""
    waits: list[float] = []
    monkeypatch.setattr(BACKFILL, "_sleep", waits.append)
    return waits


# --------------------------------------------------------------------------- #
# converter script
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("newline", ["\r\n", "\n"])
def test_convert_reads_both_line_endings(tmp_path: Path, newline: str) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(3, newline=newline)})
    out_dir = tmp_path / "raw"
    summary = CONVERT.convert(zip_path, out_dir)
    assert [item["symbol"] for item in summary] == ["EUR_USD"]
    assert summary[0]["rows"] == 3
    data = _read_raw(out_dir / "EUR_USD.parquet")
    assert data["symbol"] == ["EUR_USD"] * 3
    assert len(set(data["ts"])) == 3
    assert data["ts"] == sorted(data["ts"])


def test_convert_writes_the_frozen_raw_schema(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(2)})
    out_dir = tmp_path / "raw"
    CONVERT.convert(zip_path, out_dir)
    schema = pq.read_schema(out_dir / "EUR_USD.parquet")
    assert list(schema.names) == list(CONVERT.RAW_COLUMNS)
    assert len(schema.names) == 15
    assert schema.field("symbol").type == pa.string()
    assert schema.field("ts").type == pa.timestamp("us")
    assert schema.metadata is None
    for name in CONVERT.NUMERIC_COLUMNS:
        assert schema.field(name).type == pa.float64()


def test_convert_keeps_the_vendor_mid_values(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(1)})
    out_dir = tmp_path / "raw"
    CONVERT.convert(zip_path, out_dir)
    data = _read_raw(out_dir / "EUR_USD.parquet")
    assert data["mid_close"][0] == pytest.approx(1.10002)
    recomputed = (data["bid_close"][0] + data["ask_close"][0]) / 2
    assert recomputed != pytest.approx(data["mid_close"][0])


@pytest.mark.parametrize("volume", ["10", "10.5"])
def test_convert_reads_integer_and_fractional_volume(tmp_path: Path, volume: str) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(2, volume=volume)})
    out_dir = tmp_path / "raw"
    CONVERT.convert(zip_path, out_dir)
    data = _read_raw(out_dir / "EUR_USD.parquet")
    assert all(isinstance(value, float) for value in data["volume"])
    assert data["volume"][0] == pytest.approx(float(volume))


def test_convert_turns_a_nan_volume_into_null(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(2, volume="nan")})
    out_dir = tmp_path / "raw"
    CONVERT.convert(zip_path, out_dir)
    con = duckdb.connect(":memory:")
    try:
        rows = con.execute(
            "SELECT COUNT(*) FROM read_parquet(?) WHERE volume IS NULL",
            [str((out_dir / "EUR_USD.parquet").resolve())],
        ).fetchone()
    finally:
        con.close()
    assert rows is not None
    assert int(rows[0]) == 2


def test_convert_rejects_a_duplicate_symbol_stem(tmp_path: Path) -> None:
    zip_path = _write_zip(
        tmp_path / "vendor.zip",
        {"a/EUR_USD.csv": _vendor_body(1), "b/EUR_USD.csv": _vendor_body(1)},
    )
    with pytest.raises(CONVERT.ConversionError, match="duplicate symbol stem"):
        CONVERT.convert(zip_path, tmp_path / "raw")


def test_convert_rejects_a_zip_slip_member(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"../EUR_USD.csv": _vendor_body(1)})
    with pytest.raises(CONVERT.ConversionError, match="escapes the archive root"):
        CONVERT.convert(zip_path, tmp_path / "raw")


def test_convert_rejects_a_utf8_bom(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": "\ufeff" + _vendor_body(1)})
    with pytest.raises(CONVERT.ConversionError, match="BOM"):
        CONVERT.convert(zip_path, tmp_path / "raw")


def test_convert_rejects_an_unexpected_header(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": "ts,m_o,volume\r\n2026-01-05 00:00:00,1.1,10\r\n"})
    with pytest.raises(CONVERT.ConversionError, match="unexpected CSV header"):
        CONVERT.convert(zip_path, tmp_path / "raw")


def test_convert_rejects_a_reserved_windows_symbol(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"con.csv": _vendor_body(1)})
    with pytest.raises(CONVERT.ConversionError, match="reserved Windows device name"):
        CONVERT.convert(zip_path, tmp_path / "raw")


def test_convert_rejects_an_invalid_symbol(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"bad name.csv": _vendor_body(1)})
    with pytest.raises(CONVERT.ConversionError, match="invalid symbol name"):
        CONVERT.convert(zip_path, tmp_path / "raw")


def test_convert_rejects_an_invalid_spread_and_keeps_the_old_file(tmp_path: Path) -> None:
    body = _vendor_body(2).replace("1.10020", "1.09000")
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": body})
    out_dir = tmp_path / "raw"
    out_dir.mkdir()
    good = out_dir / "EUR_USD.parquet"
    good.write_bytes(b"previous-good-file")
    with pytest.raises(CONVERT.ConversionError, match="invalid price"):
        CONVERT.convert(zip_path, out_dir)
    assert good.read_bytes() == b"previous-good-file"
    assert not list(out_dir.glob("*.tmp"))


def test_convert_rejects_repeated_timestamps(tmp_path: Path) -> None:
    body = _vendor_body(2) + _vendor_row("2026-01-05 00:01:00") + "\r\n"
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": body})
    with pytest.raises(CONVERT.ConversionError, match="non-increasing timestamp"):
        CONVERT.convert(zip_path, tmp_path / "raw")


def test_convert_rejects_an_empty_body(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": VENDOR_HEADER + "\r\n"})
    with pytest.raises(CONVERT.ConversionError, match="no data row"):
        CONVERT.convert(zip_path, tmp_path / "raw")


def test_convert_rejects_a_non_positive_thread_count(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(1)})
    with pytest.raises(CONVERT.ConversionError, match="threads"):
        CONVERT.convert(zip_path, tmp_path / "raw", threads=0)


def test_convert_rejects_a_missing_archive(tmp_path: Path) -> None:
    with pytest.raises(CONVERT.ConversionError, match="archive not found"):
        CONVERT.convert(tmp_path / "missing.zip", tmp_path / "raw")


def test_convert_requires_the_zip_and_the_out_dir() -> None:
    with pytest.raises(SystemExit, match="2"):
        CONVERT.main([])
    with pytest.raises(SystemExit, match="2"):
        CONVERT.main(["--zip", "vendor.zip"])


def test_convert_limits_the_run_to_the_requested_symbols(tmp_path: Path) -> None:
    zip_path = _write_zip(
        tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(1), "GBP_USD.csv": _vendor_body(1)}
    )
    out_dir = tmp_path / "raw"
    summary = CONVERT.convert(zip_path, out_dir, symbols=("EUR_USD",))
    assert [item["symbol"] for item in summary] == ["EUR_USD"]
    assert not (out_dir / "GBP_USD.parquet").exists()


def test_convert_rejects_an_unknown_symbol(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(1)})
    with pytest.raises(CONVERT.ConversionError, match="not present in the archive"):
        CONVERT.convert(zip_path, tmp_path / "raw", symbols=("GBP_USD",))


def test_convert_writes_a_summary_without_prices_or_timestamps(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(2)})
    out_dir = tmp_path / "raw"
    summary_path = tmp_path / "summary.json"
    code = CONVERT.main(
        ["--zip", str(zip_path), "--out-dir", str(out_dir), "--summary-json", str(summary_path)]
    )
    assert code == 0
    payload = json.loads(summary_path.read_text(encoding="utf-8"))
    assert payload["files"] == 1
    assert payload["rows"] == 2
    assert payload["symbols"][0]["symbol"] == "EUR_USD"
    text = summary_path.read_text(encoding="utf-8")
    assert "1.10002" not in text
    assert "2026-01-05" not in text
    assert "last_ts" not in text


def test_convert_prints_only_counts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(2)})
    out_dir = tmp_path / "raw"
    assert CONVERT.main(["--zip", str(zip_path), "--out-dir", str(out_dir)]) == 0
    captured = capsys.readouterr()
    assert "EUR_USD" in captured.out
    assert "1.10002" not in captured.out
    assert "2026-01-05" not in captured.out


def test_convert_removes_the_temporary_file_after_a_failure(tmp_path: Path) -> None:
    body = _vendor_body(2).replace("1.10020", "1.09000")
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": body})
    out_dir = tmp_path / "raw"
    out_dir.mkdir()
    with pytest.raises(CONVERT.ConversionError, match="invalid price"):
        CONVERT.convert(zip_path, out_dir)
    assert not list(out_dir.glob("*.tmp"))


def test_convert_rejects_a_symlinked_output_directory(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(1)})
    link = _make_directory_link(tmp_path, "linked")
    with pytest.raises(CONVERT.ConversionError, match="symlink"):
        CONVERT.convert(zip_path, link / "raw")


def test_convert_rejects_a_junction_output_directory(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(1)})
    link = _make_directory_link(tmp_path, "junction", junction=True)
    with pytest.raises(CONVERT.ConversionError, match="junction"):
        CONVERT.convert(zip_path, link / "raw")


def test_convert_does_not_leave_a_work_directory_behind(tmp_path: Path) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(1)})
    out_dir = tmp_path / "raw"
    CONVERT.convert(zip_path, out_dir)
    assert not [path for path in tmp_path.iterdir() if path.name.startswith("rei_raw_csv_")]


# --------------------------------------------------------------------------- #
# backfill script: helpers and credentials
# --------------------------------------------------------------------------- #


def test_parse_ts_requires_a_timezone() -> None:
    assert BACKFILL._parse_ts("2026-01-05T00:00:00") is None
    assert BACKFILL._parse_ts("2026-01-05T00:00:00Z") == datetime(2026, 1, 5, 0, 0, 0)
    assert BACKFILL._parse_ts("2026-01-05T02:00:00+02:00") == datetime(2026, 1, 5, 0, 0, 0)
    assert BACKFILL._parse_ts(None) is None


def test_parse_ts_rejects_a_sub_microsecond_remainder() -> None:
    assert BACKFILL._parse_ts("2026-01-05T00:00:00.1234567Z") is None
    assert BACKFILL._parse_ts("2026-01-05T00:00:00.1234560Z") == datetime(2026, 1, 5, 0, 0, 0, 123456)
    assert BACKFILL._parse_ts("2026-01-05T00:00:00.123456Z") == datetime(2026, 1, 5, 0, 0, 0, 123456)


def test_parse_naive_ts_reads_the_vendor_layout() -> None:
    assert BACKFILL._parse_naive_ts("2026-01-05 00:00:00") == datetime(2026, 1, 5, 0, 0, 0)
    assert BACKFILL._parse_naive_ts("not-a-timestamp") is None


def test_read_env_file_handles_bom_comments_and_export(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_bytes(
        "\ufeff# a comment\nexport OANDA_API_KEY=secret\nOANDA_ACCOUNT_ID=12345\n\n".encode("utf-8")
    )
    values = BACKFILL._read_env_file(env_path)
    assert values["OANDA_API_KEY"] == "secret"
    assert values["OANDA_ACCOUNT_ID"] == "12345"


def test_read_env_file_rejects_a_malformed_line(tmp_path: Path) -> None:
    env_path = tmp_path / ".env"
    env_path.write_text("OANDA_API_KEY=secret\nnot-a-pair\n", encoding="utf-8")
    with pytest.raises(BACKFILL.BackfillError, match="malformed"):
        BACKFILL._read_env_file(env_path)


def test_redactor_masks_the_api_key() -> None:
    BACKFILL._register_secret("top-secret-key")
    try:
        masked = BACKFILL._redact("token top-secret-key rejected")
        assert "top-secret-key" not in masked
        assert "<REDACTED>" in masked
    finally:
        BACKFILL._register_secret("")


def test_cli_hints_at_the_env_file_instead_of_the_key_flag(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(1)})
    code = BACKFILL.main(
        [
            "--stage",
            "merge",
            "--vendor-zip",
            str(zip_path),
            "--out-dir",
            str(tmp_path / "out"),
            "--api-key",
            "top-secret-key",
        ]
    )
    captured = capsys.readouterr()
    assert code == 2
    assert "--env-file" in captured.err
    assert "top-secret-key" not in captured.err
    assert "top-secret-key" not in captured.out


# --------------------------------------------------------------------------- #
# backfill script: HTTP client
# --------------------------------------------------------------------------- #


def test_client_bounds_the_retries_on_429(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _HttpStub(answers=[_http_error(429, "slow down") for _ in range(8)])
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    _quiet_sleep(monkeypatch)
    client = BACKFILL.OandaClient("http://stub", "key", max_rps=0.0, retries=2)
    with pytest.raises(BACKFILL.OandaError, match="rate limited"):
        client.get_json("/v3/accounts", {})
    assert len(stub.urls) == 3


def test_client_caps_the_retry_after_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _HttpStub(answers=[_http_error(429, "slow", {"Retry-After": "600"}), {"ok": True}])
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    waits = _quiet_sleep(monkeypatch)
    client = BACKFILL.OandaClient("http://stub", "key", max_rps=0.0, retries=2)
    assert client.get_json("/v3/accounts", {}) == {"ok": True}
    assert waits == [60.0]


def test_client_backs_off_between_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _HttpStub(answers=[_http_error(429, "slow"), _http_error(429, "slow"), {"ok": True}])
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    waits = _quiet_sleep(monkeypatch)
    client = BACKFILL.OandaClient("http://stub", "key", max_rps=0.0, retries=2)
    assert client.get_json("/v3/accounts", {}) == {"ok": True}
    assert waits == [1.0, 2.0]


def test_client_sends_the_expected_user_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _HttpStub(answers=[{"ok": True}])
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    client = BACKFILL.OandaClient("http://stub", "key", max_rps=0.0, retries=0)
    client.get_json("/v3/accounts", {})
    assert stub.headers[0]["user-agent"] == "rei-oanda-backfill/1.0"


def test_client_reports_an_authentication_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _HttpStub(answers=[_http_error(401, "denied")])
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    client = BACKFILL.OandaClient("http://stub", "key", max_rps=0.0, retries=0)
    with pytest.raises(BACKFILL.AuthError, match="authentication rejected"):
        client.get_json("/v3/accounts", {})


# --------------------------------------------------------------------------- #
# backfill script: candle paging
# --------------------------------------------------------------------------- #


def test_fetch_candles_does_not_halve_the_page_size_for_an_account_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _HttpStub(answers=[_http_error(400, '{"error":"account not authorized"}')])
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    _quiet_sleep(monkeypatch)
    start = datetime(2026, 1, 5, 0, 0)
    with pytest.raises(BACKFILL.OandaError, match="failed"):
        BACKFILL.fetch_candles(_client(), "acc", "EUR_USD", start, start + timedelta(minutes=5))
    assert len(stub.urls) == 1


def test_fetch_candles_halves_the_page_size_on_a_count_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _HttpStub(
        answers=[
            _http_error(400, '{"error":"count must be less than or equal to 5000"}'),
            {"candles": [_candle_payload("2026-01-05T00:00:00Z")]},
        ]
    )
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    _quiet_sleep(monkeypatch)
    start = datetime(2026, 1, 5, 0, 0)
    candles, _stats = BACKFILL.fetch_candles(
        _client(), "acc", "EUR_USD", start, start + timedelta(minutes=5), count=5000
    )
    assert len(candles) == 1
    assert _query(stub.urls[0])["count"] == "5000"
    assert _query(stub.urls[1])["count"] == "2500"


def test_fetch_candles_advances_the_cursor_when_the_last_candle_equals_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stub = _HttpStub(
        answers=[
            {"candles": [_candle_payload("2026-01-05T00:00:00Z")]},
            {"candles": []},
        ]
    )
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    _quiet_sleep(monkeypatch)
    start = datetime(2026, 1, 5, 0, 0)
    candles, _stats = BACKFILL.fetch_candles(
        _client(), "acc", "EUR_USD", start, start + timedelta(minutes=5)
    )
    assert len(stub.urls) == 2
    assert _query(stub.urls[1])["from"] == "2026-01-05T00:01:00Z"
    assert len(candles) == 1


def test_fetch_candles_keeps_every_timestamp_once(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _HttpStub(
        answers=[
            {
                "candles": [
                    _candle_payload("2026-01-05T00:02:00Z"),
                    _candle_payload("2026-01-05T00:00:00Z"),
                    _candle_payload("2026-01-05T00:02:00Z"),
                ]
            },
            {"candles": []},
        ]
    )
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    _quiet_sleep(monkeypatch)
    start = datetime(2026, 1, 5, 0, 0)
    candles, _stats = BACKFILL.fetch_candles(
        _client(), "acc", "EUR_USD", start, start + timedelta(minutes=5)
    )
    assert [candle.ts for candle in candles] == [
        datetime(2026, 1, 5, 0, 0),
        datetime(2026, 1, 5, 0, 2),
    ]


def test_fetch_candles_counts_an_unparsable_volume(monkeypatch: pytest.MonkeyPatch) -> None:
    stub = _HttpStub(
        answers=[
            {"candles": [_candle_payload("2026-01-05T00:00:00Z", volume="abc")]},
            {"candles": []},
        ]
    )
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    _quiet_sleep(monkeypatch)
    start = datetime(2026, 1, 5, 0, 0)
    candles, stats = BACKFILL.fetch_candles(
        _client(), "acc", "EUR_USD", start, start + timedelta(minutes=5)
    )
    assert candles == []
    assert stats["invalid"] == 1


def test_fetch_candles_rejects_a_candle_without_a_real_quote(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _candle_payload("2026-01-05T00:00:00Z")
    del payload["bid"]
    stub = _HttpStub(answers=[{"candles": [payload]}, {"candles": []}])
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    _quiet_sleep(monkeypatch)
    start = datetime(2026, 1, 5, 0, 0)
    candles, stats = BACKFILL.fetch_candles(
        _client(), "acc", "EUR_USD", start, start + timedelta(minutes=5)
    )
    assert candles == []
    assert stats["invalid"] == 1


def test_fetch_candles_rejects_an_inverted_spread(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _candle_payload("2026-01-05T00:00:00Z")
    payload["ask"] = {"o": 1.0, "h": 1.0, "l": 1.0, "c": 1.0}
    payload["bid"] = {"o": 1.2, "h": 1.2, "l": 1.2, "c": 1.2}
    stub = _HttpStub(answers=[{"candles": [payload]}, {"candles": []}])
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    _quiet_sleep(monkeypatch)
    start = datetime(2026, 1, 5, 0, 0)
    candles, stats = BACKFILL.fetch_candles(
        _client(), "acc", "EUR_USD", start, start + timedelta(minutes=5)
    )
    assert candles == []
    assert stats["invalid"] == 1


def test_fetch_candles_requires_the_mba_price() -> None:
    start = datetime(2026, 1, 5, 0, 0)
    with pytest.raises(BACKFILL.BackfillError, match="MBA"):
        BACKFILL.fetch_candles(_client(), "acc", "EUR_USD", start, start, price="BA")


def test_fetch_candles_drops_an_incomplete_candle(monkeypatch: pytest.MonkeyPatch) -> None:
    payload = _candle_payload("2026-01-05T00:00:00Z")
    payload["complete"] = False
    stub = _HttpStub(answers=[{"candles": [payload]}, {"candles": []}])
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    _quiet_sleep(monkeypatch)
    start = datetime(2026, 1, 5, 0, 0)
    candles, stats = BACKFILL.fetch_candles(
        _client(), "acc", "EUR_USD", start, start + timedelta(minutes=5)
    )
    assert candles == []
    assert stats["incomplete"] == 1


# --------------------------------------------------------------------------- #
# backfill script: fetch stage
# --------------------------------------------------------------------------- #


def test_fetch_writes_the_vendor_layout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(2)})
    stub = _HttpStub(
        routes={
            "/v3/accounts": {"accounts": [{"id": "acc"}]},
            "/v3/accounts/acc/instruments": {
                "instruments": [
                    {"name": "EUR_USD", "granularities": ["M1"], "tradeable": True}
                ]
            },
            "/v3/accounts/acc/instruments/EUR_USD/candles": {
                "candles": [_candle_payload("2026-01-05T00:02:00Z")]
            },
        }
    )
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    _quiet_sleep(monkeypatch)
    out_dir = tmp_path / "out"
    args = BACKFILL._parse_args(
        [
            "--stage",
            "fetch",
            "--vendor-zip",
            str(zip_path),
            "--out-dir",
            str(out_dir),
            "--env",
            "practice",
            "--api-key",
            "secret",
            "--from",
            "2026-01-05T00:02:00Z",
            "--to",
            "2026-01-05T00:03:00Z",
        ]
    )
    results = BACKFILL.run_fetch(args)
    assert results[0]["status"] == "ok"
    assert results[0]["rows"] == 1
    csv_text = (out_dir / "csv" / "EUR_USD.csv").read_text(encoding="utf-8")
    assert csv_text.splitlines()[0] == VENDOR_HEADER
    assert "2026-01-05 00:02:00" in csv_text
    assert "1.10000000" in csv_text
    summary_text = (out_dir / "fetch_summary.json").read_text(encoding="utf-8")
    assert "secret" not in summary_text


def test_fetch_prints_no_price_and_no_timestamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    zip_path = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(2)})
    stub = _HttpStub(
        routes={
            "/v3/accounts": {"accounts": [{"id": "acc"}]},
            "/v3/accounts/acc/instruments": {
                "instruments": [{"name": "EUR_USD", "granularities": ["M1"], "tradeable": True}]
            },
            "/v3/accounts/acc/instruments/EUR_USD/candles": {
                "candles": [_candle_payload("2026-01-05T00:02:00Z")]
            },
        }
    )
    monkeypatch.setattr(BACKFILL, "_urlopen", stub)
    _quiet_sleep(monkeypatch)
    out_dir = tmp_path / "out"
    args = BACKFILL._parse_args(
        [
            "--stage",
            "fetch",
            "--vendor-zip",
            str(zip_path),
            "--out-dir",
            str(out_dir),
            "--env",
            "practice",
            "--api-key",
            "secret",
            "--from",
            "2026-01-05T00:02:00Z",
            "--to",
            "2026-01-05T00:03:00Z",
        ]
    )
    BACKFILL.run_fetch(args)
    captured = capsys.readouterr()
    assert "1.10000000" not in captured.out
    assert "2026-01-05" not in captured.out
    assert "2026-01-05" not in captured.err


# --------------------------------------------------------------------------- #
# backfill script: merge stage
# --------------------------------------------------------------------------- #


def _merge_setup(tmp_path: Path, *, backfill_rows: list[str], base_points: list[tuple[str, float]]) -> Path:
    """Build a vendor archive, a base Parquet file and the backfill CSV."""
    _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(2)})
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    _write_raw_parquet(raw_dir / "EUR_USD.parquet", "EUR_USD", base_points)
    out_dir = tmp_path / "out"
    csv_dir = out_dir / "csv"
    csv_dir.mkdir(parents=True)
    body = VENDOR_HEADER + "\r\n" + "".join(row + "\r\n" for row in backfill_rows)
    (csv_dir / "EUR_USD.csv").write_bytes(body.encode("utf-8"))
    return raw_dir


def _merge_args(tmp_path: Path, vendor_zip: Path, raw_dir: Path, *extra: str) -> argparse.Namespace:
    """Build the merge command line."""
    return BACKFILL._parse_args(
        [
            "--stage",
            "merge",
            "--vendor-zip",
            str(vendor_zip),
            "--out-dir",
            str(tmp_path / "out"),
            "--raw-parquet-dir",
            str(raw_dir),
            "--symbol",
            "EUR_USD",
            *extra,
        ]
    )


def test_merge_keeps_the_base_row_on_an_overlap(tmp_path: Path) -> None:
    rows = [_vendor_row("2026-01-05 00:01:00"), _vendor_row("2026-01-05 00:02:00", mid=1.20000)]
    raw_dir = _merge_setup(
        tmp_path,
        backfill_rows=rows,
        base_points=[("2026-01-05 00:00:00", 1.10000), ("2026-01-05 00:01:00", 1.10000)],
    )
    vendor_zip = tmp_path / "vendor.zip"
    results = BACKFILL.run_merge(_merge_args(tmp_path, vendor_zip, raw_dir))
    assert results[0]["status"] == "ok"
    data = _read_raw(raw_dir / "EUR_USD.parquet")
    assert len(data["ts"]) == 3
    assert data["bid_close"][1] == pytest.approx(1.10000)
    assert data["bid_close"][2] == pytest.approx(1.19982)


def test_merge_prefers_the_backfill_when_asked(tmp_path: Path) -> None:
    rows = [_vendor_row("2026-01-05 00:01:00"), _vendor_row("2026-01-05 00:02:00", mid=1.20000)]
    raw_dir = _merge_setup(
        tmp_path,
        backfill_rows=rows,
        base_points=[("2026-01-05 00:00:00", 1.10000), ("2026-01-05 00:01:00", 1.10000)],
    )
    vendor_zip = tmp_path / "vendor.zip"
    results = BACKFILL.run_merge(_merge_args(tmp_path, vendor_zip, raw_dir, "--prefer-backfill"))
    assert results[0]["status"] == "ok"
    data = _read_raw(raw_dir / "EUR_USD.parquet")
    assert len(data["ts"]) == 3
    assert data["bid_close"][1] == pytest.approx(1.09982)


def test_merge_validates_before_it_publishes(tmp_path: Path) -> None:
    rows = [_vendor_row("2026-01-05 00:02:00").replace("1.10020", "1.09000")]
    raw_dir = _merge_setup(
        tmp_path,
        backfill_rows=rows,
        base_points=[("2026-01-05 00:00:00", 1.10000), ("2026-01-05 00:01:00", 1.10000)],
    )
    vendor_zip = tmp_path / "vendor.zip"
    before = (raw_dir / "EUR_USD.parquet").read_bytes()
    with pytest.raises(BACKFILL.BackfillError, match="invalid price"):
        BACKFILL.run_merge(_merge_args(tmp_path, vendor_zip, raw_dir))
    assert (raw_dir / "EUR_USD.parquet").read_bytes() == before
    assert not list(raw_dir.glob("*.tmp"))


def test_merge_rejects_a_base_with_duplicate_timestamps(tmp_path: Path) -> None:
    rows = [_vendor_row("2026-01-05 00:02:00")]
    raw_dir = _merge_setup(
        tmp_path,
        backfill_rows=rows,
        base_points=[("2026-01-05 00:00:00", 1.10000), ("2026-01-05 00:00:00", 1.10000)],
    )
    vendor_zip = tmp_path / "vendor.zip"
    with pytest.raises(BACKFILL.BackfillError, match="duplicate"):
        BACKFILL.run_merge(_merge_args(tmp_path, vendor_zip, raw_dir))


def test_merge_rejects_a_reserved_windows_csv_stem(tmp_path: Path) -> None:
    vendor_zip = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(2)})
    raw_dir = tmp_path / "raw"
    raw_dir.mkdir()
    out_dir = tmp_path / "out"
    csv_dir = out_dir / "csv"
    csv_dir.mkdir(parents=True)
    (csv_dir / "con.csv").write_text(VENDOR_HEADER + "\r\n", encoding="utf-8")
    args = BACKFILL._parse_args(
        [
            "--stage",
            "merge",
            "--vendor-zip",
            str(vendor_zip),
            "--out-dir",
            str(out_dir),
            "--raw-parquet-dir",
            str(raw_dir),
        ]
    )
    with pytest.raises(BACKFILL.BackfillError, match="reserved Windows device name"):
        BACKFILL.run_merge(args)


def test_merge_requires_the_raw_parquet_dir(tmp_path: Path) -> None:
    vendor_zip = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(1)})
    args = BACKFILL._parse_args(
        ["--stage", "merge", "--vendor-zip", str(vendor_zip), "--out-dir", str(tmp_path / "out")]
    )
    with pytest.raises(BACKFILL.BackfillError, match="raw-parquet-dir"):
        BACKFILL.run_merge(args)


def test_cli_requires_the_vendor_zip_and_the_out_dir() -> None:
    with pytest.raises(SystemExit, match="2"):
        BACKFILL.main([])
    with pytest.raises(SystemExit, match="2"):
        BACKFILL.main(["--vendor-zip", "vendor.zip"])


# --------------------------------------------------------------------------- #
# backfill script: package stage
# --------------------------------------------------------------------------- #


def _package_args(tmp_path: Path, vendor_zip: Path, *extra: str) -> argparse.Namespace:
    """Build the package command line."""
    return BACKFILL._parse_args(
        [
            "--stage",
            "package",
            "--vendor-zip",
            str(vendor_zip),
            "--out-dir",
            str(tmp_path / "out"),
            "--full-zip-name",
            "packed.zip",
            *extra,
        ]
    )


def _package_setup(tmp_path: Path, *, backfill_rows: list[str]) -> Path:
    """Build a vendor archive and the backfill CSV for the package stage."""
    vendor_zip = _write_zip(tmp_path / "vendor.zip", {"EUR_USD.csv": _vendor_body(2)})
    csv_dir = tmp_path / "out" / "csv"
    csv_dir.mkdir(parents=True)
    body = VENDOR_HEADER + "\r\n" + "".join(row + "\r\n" for row in backfill_rows)
    (csv_dir / "EUR_USD.csv").write_bytes(body.encode("utf-8"))
    return vendor_zip


def test_package_reads_a_crlf_base_and_writes_lf(tmp_path: Path) -> None:
    vendor_zip = _package_setup(
        tmp_path, backfill_rows=[_vendor_row("2026-01-05 00:02:00", mid=1.20000)]
    )
    results = BACKFILL.run_package(_package_args(tmp_path, vendor_zip))
    assert results[0]["status"] == "ok"
    merged = (tmp_path / "out" / "merged_csv" / "EUR_USD.csv").read_bytes()
    assert b"\r\n" not in merged
    assert merged.count(b"\n") == 4
    with zipfile.ZipFile(tmp_path / "out" / "packed.zip") as archive:
        assert "EUR_USD.csv" in archive.namelist()


def test_package_keeps_the_base_row_on_an_overlap(tmp_path: Path) -> None:
    vendor_zip = _package_setup(
        tmp_path, backfill_rows=[_vendor_row("2026-01-05 00:01:00", mid=1.20000)]
    )
    BACKFILL.run_package(_package_args(tmp_path, vendor_zip))
    merged = (tmp_path / "out" / "merged_csv" / "EUR_USD.csv").read_text(encoding="utf-8")
    rows = merged.splitlines()[1:]
    assert len(rows) == 2
    assert rows[1].startswith("2026-01-05 00:01:00,1.10001")


def test_package_prefers_the_backfill_when_asked(tmp_path: Path) -> None:
    vendor_zip = _package_setup(
        tmp_path, backfill_rows=[_vendor_row("2026-01-05 00:01:00", mid=1.20000)]
    )
    BACKFILL.run_package(_package_args(tmp_path, vendor_zip, "--prefer-backfill"))
    merged = (tmp_path / "out" / "merged_csv" / "EUR_USD.csv").read_text(encoding="utf-8")
    rows = merged.splitlines()[1:]
    assert rows[1].startswith("2026-01-05 00:01:00,1.20000")


def test_package_rejects_a_non_increasing_merge(tmp_path: Path) -> None:
    vendor_zip = _package_setup(
        tmp_path,
        backfill_rows=[
            _vendor_row("2026-01-05 00:03:00", mid=1.30000),
            _vendor_row("2026-01-05 00:02:00", mid=1.20000),
        ],
    )
    with pytest.raises(BACKFILL.BackfillError, match="strictly increasing"):
        BACKFILL.run_package(_package_args(tmp_path, vendor_zip))
    assert not list((tmp_path / "out" / "merged_csv").glob("*.tmp"))

from __future__ import annotations

import _winapi
import hashlib
import json
import struct
import subprocess
import sys
import time
import traceback
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from data_layer.config import ConfigError, file_digest, load_config, redact
from data_layer.constants import BLIND_START, DATA_START, PERIODS, TRAIN_START
from tests.conftest import assert_isolated_path, guard_quant_config, make_raw_1m

FAKE_OLD_URL = "https://objectstorage.ap-sydney-1.oraclecloud.com/p/secret_token_123/n/ns/b/bkt/o/"
FAKE_NEW_URL = "https://myns.objectstorage.ap-sydney-1.oci.customer-oci.com/p/secret_token_456/n/myns/b/bkt/o/"


def _valid_yaml(
    par_url: str = FAKE_NEW_URL,
    backup_prefix: str = "quant_v4_backup/",
    raw_dir: str = "D:/qp_test/raw_parquet",
    wide_dir: str = "D:/qp_test/wide_parquet",
    duckdb_dir: str = "D:/qp_test/duckdb",
    blind_dir: str = "D:/qp_test/blind_reports",
) -> str:
    return (
        "oci:\n"
        f'  par_url: "{par_url}"\n'
        f'  backup_prefix: "{backup_prefix}"\n'
        "paths:\n"
        f'  raw_parquet_dir: "{raw_dir}"\n'
        f'  wide_parquet_dir: "{wide_dir}"\n'
        f'  duckdb_dir: "{duckdb_dir}"\n'
        f'  blind_reports_dir: "{blind_dir}"\n'
    )


def test_constants_values() -> None:
    assert DATA_START == "2020-01-01"
    assert TRAIN_START == "2020-07-01"
    assert BLIND_START == "2025-01-01"
    assert tuple(PERIODS) == (6, 12, 24, 48, 60, 120, 240)


def test_real_home_guard_rejects_external_paths(tmp_path: Path) -> None:
    with pytest.raises(RuntimeError, match="RealHomeInTests"):
        guard_quant_config(r"D:\quant_data\config.yml", tmp_path)
    with pytest.raises(RuntimeError, match="RealHomeInTests"):
        assert_isolated_path(r"D:\quant_data\raw_parquet", tmp_path)
    inside = tmp_path / "cfg" / "config.yml"
    guard_quant_config(str(inside), tmp_path)
    assert assert_isolated_path(inside, tmp_path) == inside.resolve()


def test_load_config_valid_windows_forward_and_backslash_paths(tmp_path: Path) -> None:
    cfg_path = tmp_path / "config.yml"
    cfg_text = (
        "oci:\n"
        '  par_url: "http://127.0.0.1:8080/par/"\n'
        '  backup_prefix: "quant_v4_backup/"\n'
        "paths:\n"
        '  raw_parquet_dir: "D:/qp_test/raw_parquet"\n'
        '  wide_parquet_dir: "D:\\\\qp_test\\\\wide_parquet"\n'
        "  duckdb_dir: 'D:\\qp_test\\duckdb'\n"
        '  blind_reports_dir: "D:/qp_test/blind_reports"\n'
    )
    cfg_path.write_text(cfg_text, encoding="utf-8", newline="\n")
    cfg = load_config(cfg_path)
    assert cfg.oci.par_url == "http://127.0.0.1:8080/par/"
    assert cfg.oci.backup_prefix == "quant_v4_backup/"
    assert cfg.paths.raw_parquet_dir == Path("D:/qp_test/raw_parquet")
    assert cfg.paths.wide_parquet_dir == Path(r"D:\qp_test\wide_parquet")
    assert cfg.paths.duckdb_dir == Path(r"D:\qp_test\duckdb")
    assert cfg.paths.blind_reports_dir == Path("D:/qp_test/blind_reports")


def test_load_config_via_env_and_missing_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("QUANT_CONFIG", raising=False)
    with pytest.raises(ConfigError, match="QUANT_CONFIG"):
        load_config()
    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(_valid_yaml(), encoding="utf-8", newline="\n")
    monkeypatch.setenv("QUANT_CONFIG", str(cfg_path))
    assert load_config().oci.par_url == FAKE_NEW_URL


def test_load_config_rejects_unknown_and_missing_keys(tmp_path: Path) -> None:
    p = tmp_path / "config.yml"
    p.write_text(_valid_yaml() + "extra: 1\n", encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="unknown"):
        load_config(p)

    p.write_text(_valid_yaml().replace('  backup_prefix: "quant_v4_backup/"\n', ""), encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="missing"):
        load_config(p)

    p.write_text(_valid_yaml().replace("paths:\n", "paths:\n  symbols: ['EUR_USD']\n"), encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="unknown"):
        load_config(p)


@pytest.mark.parametrize(
    "text",
    [
        _valid_yaml() + "oci:\n  par_url: x\n  backup_prefix: y\n",
        _valid_yaml().replace('  par_url: "' + FAKE_NEW_URL + '"\n', '  par_url: "a"\n  par_url: "b"\n'),
        "oci:\n  par_url: \"a\"\n  backup_prefix: [{k: 1, k: 2}]\n"
        "paths:\n"
        '  raw_parquet_dir: "D:/a"\n'
        '  wide_parquet_dir: "D:/b"\n'
        '  duckdb_dir: "D:/c"\n'
        '  blind_reports_dir: "D:/d"\n',
    ],
)
def test_load_config_rejects_duplicate_keys(tmp_path: Path, text: str) -> None:
    p = tmp_path / "config.yml"
    p.write_text(text, encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="duplicate"):
        load_config(p)


@pytest.mark.parametrize(
    "text",
    [
        'base: &b\n  par_url: "a"\n  backup_prefix: "b"\noci: *b\n'
        "paths:\n"
        '  raw_parquet_dir: "D:/a"\n'
        '  wide_parquet_dir: "D:/b"\n'
        '  duckdb_dir: "D:/c"\n'
        '  blind_reports_dir: "D:/d"\n',
        'base: &b\n  backup_prefix: "b"\noci:\n  <<: *b\n  par_url: "a"\n'
        "paths:\n"
        '  raw_parquet_dir: "D:/a"\n'
        '  wide_parquet_dir: "D:/b"\n'
        '  duckdb_dir: "D:/c"\n'
        '  blind_reports_dir: "D:/d"\n',
        'oci:\n  par_url: &p "a"\n  backup_prefix: "b"\n'
        "paths:\n"
        '  raw_parquet_dir: "D:/a"\n'
        '  wide_parquet_dir: "D:/b"\n'
        '  duckdb_dir: "D:/c"\n'
        '  blind_reports_dir: "D:/d"\n',
    ],
)
def test_load_config_rejects_anchors_aliases_merge(tmp_path: Path, text: str) -> None:
    p = tmp_path / "config.yml"
    p.write_text(text, encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="(anchor|alias|merge)"):
        load_config(p)


@pytest.mark.parametrize("word", ["on", "off", "yes", "no", "true", "false", "null"])
def test_load_config_rejects_unquoted_reserved_words_key_and_value(tmp_path: Path, word: str) -> None:
    p = tmp_path / "config.yml"
    p.write_text(_valid_yaml().replace('"quant_v4_backup/"', word), encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="unquoted"):
        load_config(p)

    p.write_text(_valid_yaml() + f"{word}: 1\n", encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="unquoted"):
        load_config(p)


def test_load_config_allows_quoted_reserved_word_value(tmp_path: Path) -> None:
    p = tmp_path / "config.yml"
    p.write_text(_valid_yaml(backup_prefix="yes"), encoding="utf-8", newline="\n")
    assert load_config(p).oci.backup_prefix == "yes"


@pytest.mark.parametrize("bad_path", ["relative/raw", "D:rel", r"\no_drive"])
def test_load_config_rejects_empty_and_non_drive_absolute_paths(tmp_path: Path, bad_path: str) -> None:
    p = tmp_path / "config.yml"
    p.write_text(_valid_yaml(par_url="   "), encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="non-empty"):
        load_config(p)

    p.write_text(_valid_yaml(raw_dir=bad_path), encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="absolute"):
        load_config(p)


def test_load_config_syntax_error_from_none_no_url_leak(tmp_path: Path) -> None:
    p = tmp_path / "config.yml"
    p.write_text(f'oci:\n  par_url: "{FAKE_NEW_URL}\n  broken: [\n', encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="invalid YAML") as exc_info:
        load_config(p)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__suppress_context__ is True
    tb = "".join(traceback.format_exception(exc_info.type, exc_info.value, exc_info.tb))
    assert "objectstorage." not in tb
    assert "secret_token_456" not in tb


def test_load_config_rejects_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real.yml"
    real.write_text(_valid_yaml(), encoding="utf-8", newline="\n")
    link = tmp_path / "link.yml"
    link.symlink_to(real)
    with pytest.raises(ConfigError, match="symlink"):
        load_config(link)


def test_load_config_rejects_ntfs_junction_on_config_parent(tmp_path: Path) -> None:
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    real_cfg = real_dir / "config.yml"
    real_cfg.write_text(_valid_yaml(), encoding="utf-8", newline="\n")
    junc_dir = tmp_path / "junc_dir"
    _winapi.CreateJunction(str(real_dir), str(junc_dir))
    assert junc_dir.is_junction()
    with pytest.raises(ConfigError, match="junction"):
        load_config(junc_dir / "config.yml")


def test_load_config_rejects_ntfs_junction_in_configured_path(tmp_path: Path) -> None:
    real_dir = tmp_path / "real_raw"
    real_dir.mkdir()
    junc_dir = tmp_path / "junc_raw"
    _winapi.CreateJunction(str(real_dir), str(junc_dir))
    assert junc_dir.is_junction()
    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(_valid_yaml(raw_dir=junc_dir.as_posix()), encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="junction"):
        load_config(cfg_path)


@pytest.mark.parametrize("url", [FAKE_OLD_URL, FAKE_NEW_URL])
def test_redact_json_roundtrip(url: str) -> None:
    payload = json.dumps({"e": url, "msg": f"failed fetching ({url}) [retry]"})
    cleaned = redact(payload, url)
    parsed = json.loads(cleaned)
    assert parsed["e"] == "<REDACTED_PAR_URL>"
    assert "objectstorage." not in cleaned
    assert "secret_token" not in cleaned
    parsed_fallback = json.loads(redact(payload, ""))
    assert parsed_fallback["e"] == "<REDACTED_PAR_URL>"


def test_file_digest_matches_sha256(tmp_path: Path) -> None:
    f = tmp_path / "sample.bin"
    raw = b"quant-platform-stage-0"
    f.write_bytes(raw)
    assert file_digest(f) == hashlib.sha256(raw).hexdigest()


# =============================================================================
# Stage 1: duckdb_util (msvcrt file_lock), validate_raw, aggregate, make_raw_1m
# =============================================================================


def _write_table(table: pa.Table, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, path)
    return path


def _mutate_col(
    table: pa.Table,
    col: str,
    values: list[object] | np.ndarray,
    col_type: pa.DataType | None = None,
) -> pa.Table:
    idx = table.schema.get_field_index(col)
    field = table.schema.field(idx)
    if col_type is None:
        arr = pa.array(values, type=field.type)
        return table.set_column(idx, field, arr)
    new_field = pa.field(col, col_type, nullable=True)
    arr = pa.array(values, type=col_type)
    return table.set_column(idx, new_field, arr)


def _float_bits(val: float) -> int:
    return struct.unpack("<Q", struct.pack("<d", val))[0]


def test_open_duckdb_settings_and_context_close(tmp_path: Path) -> None:
    import duckdb

    from data_layer.duckdb_util import open_duckdb

    tmp_dir = tmp_path / "duckdb_tmp"
    assert not tmp_dir.exists()
    with open_duckdb(temp_directory=tmp_dir) as con:
        assert not hasattr(con, "closed")
        rows = con.execute(
            "SELECT name, typed_value FROM duckdb_settings() "
            "WHERE name IN ('TimeZone', 'memory_limit', 'threads', 'temp_directory')"
        ).fetchall()
        settings = dict(rows)
        assert settings["TimeZone"] == "UTC"
        assert settings["threads"] == 4
        assert settings["memory_limit"] == "22.3 GiB"
        assert Path(str(settings["temp_directory"])).resolve() == tmp_dir.resolve()
        assert tmp_dir.is_dir()
    with pytest.raises(duckdb.ConnectionException, match="closed"):
        con.execute("SELECT 1")
    with pytest.raises(ValueError, match="NUL"):
        with open_duckdb(memory_limit="1GB\x00"):
            pass


def test_open_duckdb_rejects_bad_threads() -> None:
    from data_layer.duckdb_util import open_duckdb

    with pytest.raises(ValueError, match="threads"):
        with open_duckdb(threads=0):
            pass
    with pytest.raises(ValueError, match="threads"):
        with open_duckdb(threads=True):  # type: ignore[arg-type]
            pass


@pytest.mark.parametrize(
    "value",
    [
        r"a\b",
        r"a\\b",
        r"C:\data\file's.parquet",
        "D:/qp_test/raw_parquet",
        "trailing\\",
        "it's ''quoted''",
    ],
)
def test_quote_literal_duckdb_no_backslash_escape_roundtrip(value: str) -> None:
    from data_layer.duckdb_util import _quote_literal, open_duckdb

    with open_duckdb() as con:
        res = con.execute(f"SELECT {_quote_literal(value)}").fetchone()
        assert res is not None and res[0] == value


def test_quote_ident_roundtrip_and_nul_rejected() -> None:
    from data_layer.duckdb_util import _quote_ident, _quote_literal, open_duckdb

    ident = 'select "col" name'
    with open_duckdb() as con:
        res = con.execute(f"SELECT 42 AS {_quote_ident(ident)}").description
        assert res is not None and res[0][0] == ident
    with pytest.raises(ValueError, match="NUL"):
        _quote_ident("a\x00b")
    with pytest.raises(ValueError, match="NUL"):
        _quote_literal("a\x00b")


def test_open_duckdb_locks_utc_and_prevents_tz_drift(tmp_path: Path) -> None:
    import duckdb

    from data_layer.duckdb_util import _quote_literal, open_duckdb

    raw_con = duckdb.connect(":memory:")
    try:
        raw_tz_row = raw_con.execute("SELECT value FROM duckdb_settings() WHERE name = 'TimeZone'").fetchone()
        assert raw_tz_row is not None
        assert isinstance(raw_tz_row[0], str) and raw_tz_row[0]
    finally:
        raw_con.close()

    p = _write_table(
        make_raw_1m(
            symbols=("EUR_USD",),
            timestamps=[datetime(2020, 6, 30, 23, 55, tzinfo=UTC)],
            ts_tz="UTC",
        ),
        tmp_path / "tz_utc.parquet",
    )
    with open_duckdb() as con:
        tz_row = con.execute("SELECT value FROM duckdb_settings() WHERE name = 'TimeZone'").fetchone()
        assert tz_row is not None and str(tz_row[0]) == "UTC"
        row = con.execute(
            f"SELECT CAST(ts AS TIMESTAMP) FROM read_parquet({_quote_literal(p.as_posix())})"
        ).fetchone()
        assert row is not None and row[0].isoformat() == "2020-06-30T23:55:00"


def def_holder_code() -> str:
    return (
        "import sys, time\n"
        "from pathlib import Path\n"
        "from data_layer.duckdb_util import file_lock\n"
        "lock_path = Path(sys.argv[1])\n"
        "hold_s = float(sys.argv[2])\n"
        "with file_lock(lock_path):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(hold_s)\n"
        "print('RELEASED', flush=True)\n"
    )


def test_file_lock_non_blocking_fast_fail_and_blocking_wait(tmp_path: Path) -> None:
    from data_layer.duckdb_util import file_lock

    lock_path = tmp_path / "build.lock"
    holder = subprocess.Popen(
        [sys.executable, "-c", def_holder_code(), str(lock_path), "1.0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert holder.stdout is not None
        ready = holder.stdout.readline().strip()
        assert ready == "LOCKED"

        t0 = time.monotonic()
        with pytest.raises(TimeoutError, match="lock"):
            with file_lock(lock_path, non_blocking=True):
                pass
        assert (time.monotonic() - t0) < 0.5

        t1 = time.monotonic()
        with pytest.raises(TimeoutError, match="lock"):
            with file_lock(lock_path, non_blocking=False, timeout_s=0.3):
                pass
        assert 0.25 <= (time.monotonic() - t1) < 0.8

        t2 = time.monotonic()
        with file_lock(lock_path, non_blocking=False, timeout_s=5.0):
            elapsed = time.monotonic() - t2
        assert elapsed < 3.0
    finally:
        holder.wait(timeout=5.0)
        assert holder.returncode == 0


def test_file_lock_auto_release_on_kill(tmp_path: Path) -> None:
    from data_layer.duckdb_util import file_lock

    lock_path = tmp_path / "kill.lock"
    holder = subprocess.Popen(
        [sys.executable, "-c", def_holder_code(), str(lock_path), "60.0"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "LOCKED"
        holder.kill()
        holder.wait(timeout=5.0)
        t0 = time.monotonic()
        with file_lock(lock_path, non_blocking=True):
            assert (time.monotonic() - t0) < 0.5
    finally:
        if holder.poll() is None:
            holder.kill()
            holder.wait(timeout=5.0)


def test_file_lock_rejects_symlink_and_ntfs_junction(tmp_path: Path) -> None:
    from data_layer.duckdb_util import file_lock

    real_lock = tmp_path / "real.lock"
    real_lock.write_bytes(b"\x00")
    sym_lock = tmp_path / "sym.lock"
    sym_lock.symlink_to(real_lock)
    with pytest.raises(ValueError, match="symlink"):
        with file_lock(sym_lock):
            pass

    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    junc_dir = tmp_path / "junc_dir"
    _winapi.CreateJunction(str(real_dir), str(junc_dir))
    assert junc_dir.is_junction()
    with pytest.raises(ValueError, match="junction"):
        with file_lock(junc_dir / "build.lock"):
            pass


def test_make_raw_1m_warmup_before_train_start(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate

    tbl = make_raw_1m(symbols=("EUR_USD",))
    train_dt = datetime.fromisoformat(TRAIN_START)
    tbl_path = _write_table(tbl, tmp_path / "warmup_check.parquet")
    bars_5m = aggregate([tbl_path], "5m")
    bars_1h = aggregate([tbl_path], "1h")
    ts_5m = bars_5m.column("ts").to_pylist()
    ts_1h = bars_1h.column("ts").to_pylist()
    assert sum(1 for t in ts_5m if t < train_dt) >= 240
    assert sum(1 for t in ts_1h if t < train_dt) >= 120


def test_validate_raw_valid_and_fingerprints_and_index_symbols(tmp_path: Path) -> None:
    from data_layer.validate_raw import validate_raw

    syms = ("NAS100_USD", "DE30_EUR", "XAU.USD", "EUR-USD")
    p = _write_table(make_raw_1m(symbols=syms, start="2020-06-29 00:00:00", n_minutes=10), tmp_path / "m.parquet")
    res = validate_raw([p])
    assert res.symbols == sorted(syms)
    assert res.total_rows == 40
    assert res.warnings == []
    assert [fp.symbol for fp in res.fingerprints] == sorted(syms)
    for fp in res.fingerprints:
        sym, rows, min_ts, max_ts = fp
        assert sym in syms
        assert rows == 10
        assert min_ts == datetime(2020, 6, 29, 0, 0)
        assert max_ts == datetime(2020, 6, 29, 0, 9)


def test_validate_raw_second_file_missing_column_fails(tmp_path: Path) -> None:
    from data_layer.validate_raw import RawValidationError, validate_raw

    p1 = _write_table(make_raw_1m(start="2020-06-01 00:00:00", n_minutes=5), tmp_path / "f1.parquet")
    t2 = make_raw_1m(start="2020-06-02 00:00:00", n_minutes=5).drop(["volume"])
    p2 = _write_table(t2, tmp_path / "f2.parquet")
    with pytest.raises(RawValidationError, match="column"):
        validate_raw([p1, p2])


def test_validate_raw_rejects_extra_column_and_bad_numeric_types(tmp_path: Path) -> None:
    from data_layer.validate_raw import RawValidationError, validate_raw

    base = make_raw_1m(start="2020-06-01 00:00:00", n_minutes=3)
    p_extra = _write_table(base.append_column("extra_col", pa.array([1.0, 2.0, 3.0])), tmp_path / "extra.parquet")
    with pytest.raises(RawValidationError, match="column"):
        validate_raw([p_extra])

    p_f32 = _write_table(_mutate_col(base, "bid_open", [1.1, 1.1, 1.1], pa.float32()), tmp_path / "f32.parquet")
    with pytest.raises(RawValidationError, match="float64"):
        validate_raw([p_f32])

    p_int_vol = _write_table(_mutate_col(base, "volume", [1, 2, 3], pa.int64()), tmp_path / "ivol.parquet")
    with pytest.raises(RawValidationError, match="float64"):
        validate_raw([p_int_vol])


def test_validate_raw_rejects_in_file_duplicate_and_out_of_order(tmp_path: Path) -> None:
    from data_layer.validate_raw import RawValidationError, validate_raw

    dup_ts = [datetime(2020, 6, 1, 0, 0), datetime(2020, 6, 1, 0, 1), datetime(2020, 6, 1, 0, 1)]
    p_dup = _write_table(make_raw_1m(timestamps=dup_ts), tmp_path / "dup.parquet")
    with pytest.raises(RawValidationError, match="row_number=2") as exc_dup:
        validate_raw([p_dup])
    assert "2020-06-01" not in str(exc_dup.value)

    rev_ts = [datetime(2020, 6, 1, 0, 0), datetime(2020, 6, 1, 0, 2), datetime(2020, 6, 1, 0, 1)]
    p_rev = _write_table(make_raw_1m(timestamps=rev_ts), tmp_path / "rev.parquet")
    with pytest.raises(RawValidationError, match="row_number=2") as exc_rev:
        validate_raw([p_rev])
    assert "2020-06-01" not in str(exc_rev.value)


def test_validate_raw_non_zero_padded_filenames_ordered_by_min_ts(tmp_path: Path) -> None:
    from data_layer.validate_raw import validate_raw

    p_oct = _write_table(make_raw_1m(start="2020-10-01 00:00:00", n_minutes=5), tmp_path / "2020_10.parquet")
    p_feb = _write_table(make_raw_1m(start="2020-02-01 00:00:00", n_minutes=5), tmp_path / "2020_2.parquet")
    res = validate_raw([p_oct, p_feb])
    assert res.total_rows == 10
    assert res.fingerprints[0].min_ts == datetime(2020, 2, 1, 0, 0)
    assert res.fingerprints[0].max_ts == datetime(2020, 10, 1, 0, 4)


@pytest.mark.parametrize(
    ("s1", "n1", "s2", "n2"),
    [
        ("2020-06-01 00:00:00", 6, "2020-06-01 00:03:00", 6),
        ("2020-06-01 00:00:00", 6, "2020-06-01 00:05:00", 6),
        ("2020-06-01 00:00:00", 5, "2020-06-01 00:00:00", 5),
        ("2020-06-01 00:00:00", 11, "2020-06-01 00:02:00", 4),
    ],
)
def test_validate_raw_rejects_cross_file_overlap_and_boundary_duplicate(
    tmp_path: Path, s1: str, n1: int, s2: str, n2: int
) -> None:
    from data_layer.validate_raw import RawValidationError, validate_raw

    p1 = _write_table(make_raw_1m(start=s1, n_minutes=n1), tmp_path / "a.parquet")
    p2 = _write_table(make_raw_1m(start=s2, n_minutes=n2), tmp_path / "b.parquet")
    with pytest.raises(RawValidationError, match="overlap") as exc_info:
        validate_raw([p1, p2])
    assert "2020-06-01" not in str(exc_info.value)


@pytest.mark.parametrize("bad_sym", ["EUR USD", "EUR/USD", "", "A" * 65, "EUR$USD"])
def test_validate_raw_rejects_invalid_symbol(tmp_path: Path, bad_sym: str) -> None:
    from data_layer.validate_raw import RawValidationError, validate_raw

    p = _write_table(make_raw_1m(symbols=(bad_sym,), start="2020-06-01 00:00:00", n_minutes=2), tmp_path / "s.parquet")
    with pytest.raises(RawValidationError, match="symbol"):
        validate_raw([p])


def test_validate_raw_timestamp_tz_and_unit_matrix(tmp_path: Path) -> None:
    from data_layer.validate_raw import RawValidationError, validate_raw

    base = make_raw_1m(start="2020-06-01 00:00:00", n_minutes=3)

    p_syd = _write_table(
        _mutate_col(
            base,
            "ts",
            [datetime(2020, 6, 1, 0, i, tzinfo=UTC) for i in range(3)],
            pa.timestamp("us", tz="Australia/Sydney"),
        ),
        tmp_path / "syd.parquet",
    )
    with pytest.raises(RawValidationError, match="UTC"):
        validate_raw([p_syd])

    for idx, (arr, typ) in enumerate(
        [
            (["2020-06-01 00:00:00"] * 3, pa.string()),
            ([1, 2, 3], pa.int64()),
            ([datetime(2020, 6, 1).date()] * 3, pa.date32()),
        ]
    ):
        p_bad = _write_table(_mutate_col(base, "ts", arr, typ), tmp_path / f"bad_ts_{idx}.parquet")
        with pytest.raises(RawValidationError, match="timestamp"):
            validate_raw([p_bad])

    dirty_ns = pa.array(
        [1_590_969_600_000_000_000, 1_590_969_660_000_000_123, 1_590_969_720_000_000_000],
        type=pa.int64(),
    ).cast(pa.timestamp("ns"))
    p_dirty_ns = _write_table(
        base.set_column(1, pa.field("ts", pa.timestamp("ns")), dirty_ns),
        tmp_path / "dirty_ns.parquet",
    )
    with pytest.raises(RawValidationError, match="sub-microsecond"):
        validate_raw([p_dirty_ns])

    clean_ns = pa.array(
        [1_590_969_600_000_000_000, 1_590_969_660_000_000_000, 1_590_969_720_000_000_000],
        type=pa.int64(),
    ).cast(pa.timestamp("ns", tz="UTC"))
    p_clean_ns = _write_table(
        base.set_column(1, pa.field("ts", pa.timestamp("ns", tz="UTC")), clean_ns),
        tmp_path / "clean_ns.parquet",
    )
    assert validate_raw([p_clean_ns]).total_rows == 3

    p_null_ts = _write_table(
        _mutate_col(base, "ts", [datetime(2020, 6, 1, 0, 0), None, datetime(2020, 6, 1, 0, 2)]),
        tmp_path / "null_ts.parquet",
    )
    with pytest.raises(RawValidationError, match="null"):
        validate_raw([p_null_ts])

    p_utc = _write_table(make_raw_1m(start="2020-06-01 00:00:00", n_minutes=3, ts_tz="UTC"), tmp_path / "utc.parquet")
    assert validate_raw([p_utc]).total_rows == 3


def test_validate_raw_price_ohlc_and_spread_rules(tmp_path: Path) -> None:
    from data_layer.validate_raw import RawValidationError, validate_raw

    p_flat = _write_table(make_raw_1m(start="2020-06-01 00:00:00", n_minutes=3, flat=True), tmp_path / "flat.parquet")
    assert validate_raw([p_flat]).total_rows == 3

    t_cross = make_raw_1m(start="2020-06-01 00:00:00", n_minutes=1, flat=True, spread=0.01)
    assert t_cross.column("bid_high")[0].as_py() < t_cross.column("ask_low")[0].as_py()
    assert validate_raw([_write_table(t_cross, tmp_path / "cross_side.parquet")]).total_rows == 1

    t_ao = _mutate_col(t_cross, "ask_open", [t_cross.column("bid_open")[0].as_py() - 0.001])
    with pytest.raises(RawValidationError, match="price"):
        validate_raw([_write_table(t_ao, tmp_path / "bad_ao.parquet")])

    t_ac = _mutate_col(t_cross, "ask_close", [t_cross.column("bid_close")[0].as_py() - 0.001])
    with pytest.raises(RawValidationError, match="price"):
        validate_raw([_write_table(t_ac, tmp_path / "bad_ac.parquet")])

    t_mh = _mutate_col(t_cross, "mid_high", [t_cross.column("mid_open")[0].as_py() - 0.001])
    with pytest.raises(RawValidationError, match="price"):
        validate_raw([_write_table(t_mh, tmp_path / "bad_mh.parquet")])

    t_ml = _mutate_col(t_cross, "mid_low", [t_cross.column("mid_open")[0].as_py() + 0.001])
    with pytest.raises(RawValidationError, match="price"):
        validate_raw([_write_table(t_ml, tmp_path / "bad_ml.parquet")])

    for name, bad_val in [("zero", 0.0), ("nan", float("nan")), ("inf", float("inf"))]:
        t_bad = _mutate_col(t_cross, "mid_open", [bad_val])
        with pytest.raises(RawValidationError, match="price"):
            validate_raw([_write_table(t_bad, tmp_path / f"bad_mid_{name}.parquet")])


def test_validate_raw_volume_matrix_and_4_condition_warning(tmp_path: Path) -> None:
    from data_layer.validate_raw import RawValidationError, validate_raw

    p_ok = _write_table(
        make_raw_1m(start="2020-06-01 00:00:00", n_minutes=3, flat=True, volume=0.0),
        tmp_path / "vol_ok.parquet",
    )
    assert validate_raw([p_ok]).warnings == []

    t = make_raw_1m(start="2020-06-01 00:00:00", n_minutes=6, flat=True, volume=0.0)
    vols: list[float | None] = [None, float("nan"), 0.0, 0.0, 0.0, 0.0]
    t = _mutate_col(t, "volume", vols)
    bh = t.column("bid_high").to_pylist()
    bh[2] += 0.001
    t = _mutate_col(t, "bid_high", bh)
    bc = t.column("bid_close").to_pylist()
    bh = t.column("bid_high").to_pylist()
    ac = t.column("ask_close").to_pylist()
    ah = t.column("ask_high").to_pylist()
    bc[3] += 0.001
    bh[3] = bc[3]
    ac[3] = bc[3] + 0.0002
    ah[3] = ac[3]
    t = _mutate_col(
        _mutate_col(_mutate_col(_mutate_col(t, "bid_close", bc), "bid_high", bh), "ask_close", ac),
        "ask_high",
        ah,
    )
    mh = t.column("mid_high").to_pylist()
    mh[4] += 0.001
    t = _mutate_col(t, "mid_high", mh)
    mc = t.column("mid_close").to_pylist()
    mh = t.column("mid_high").to_pylist()
    mc[5] += 0.001
    mh[5] = mc[5]
    t = _mutate_col(_mutate_col(t, "mid_close", mc), "mid_high", mh)

    res = validate_raw([_write_table(t, tmp_path / "vol_warn.parquet")])
    assert res.warnings == [{"symbol": "EUR_USD", "code": "volume_null_or_zero_with_move", "count": 6}]

    base = make_raw_1m(start="2020-06-01 00:00:00", n_minutes=2)
    for name, bad_val in [("neg", -123.45), ("pinf", float("inf")), ("ninf", float("-inf"))]:
        p_bad = _write_table(_mutate_col(base, "volume", [bad_val, 1.0]), tmp_path / f"vol_{name}.parquet")
        with pytest.raises(RawValidationError, match="volume") as exc_info:
            validate_raw([p_bad])
        msg = str(exc_info.value)
        assert "-123.45" not in msg
        assert "2020-06-01" not in msg


def test_validate_raw_empty_file_schema(tmp_path: Path) -> None:
    from data_layer.validate_raw import RawValidationError, validate_raw

    empty = make_raw_1m(n_minutes=0)
    p_empty = _write_table(empty, tmp_path / "empty.parquet")
    res = validate_raw([p_empty])
    assert res.total_rows == 0
    assert res.fingerprints == []
    assert res.warnings == []

    p_bad = _write_table(empty.drop(["mid_close"]), tmp_path / "empty_bad.parquet")
    with pytest.raises(RawValidationError, match="column"):
        validate_raw([p_bad])


def test_aggregate_direct_mid_arg_min_arg_max_and_tail_trim(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate

    tbl = make_raw_1m(
        symbols=("EUR_USD",),
        start="2020-06-01 00:00:00",
        n_minutes=63,
        mid_offset=0.0050,
        volume=1.5,
    )
    p = _write_table(tbl, tmp_path / "raw.parquet")
    bars_5m = aggregate([p], "5m")
    bars_1h = aggregate([p], "1h")

    assert bars_5m.num_rows == 12
    assert bars_5m.column("ts")[0].as_py() == datetime(2020, 6, 1, 0, 0)
    assert bars_5m.column("ts")[-1].as_py() == datetime(2020, 6, 1, 0, 55)

    assert bars_5m.column("mid_open")[0].as_py() == tbl.column("mid_open")[0].as_py()
    assert bars_5m.column("mid_close")[0].as_py() == tbl.column("mid_close")[4].as_py()
    assert bars_5m.column("mid_high")[0].as_py() == max(tbl.column("mid_high").to_pylist()[:5])
    assert bars_5m.column("mid_low")[0].as_py() == min(tbl.column("mid_low").to_pylist()[:5])
    recomputed_mid = 0.5 * (bars_5m.column("bid_open")[0].as_py() + bars_5m.column("ask_open")[0].as_py())
    assert abs(bars_5m.column("mid_open")[0].as_py() - recomputed_mid) > 0.004
    assert bars_5m.column("volume")[0].as_py() == pytest.approx(7.5)

    assert bars_1h.num_rows == 1
    assert bars_1h.column("ts")[0].as_py() == datetime(2020, 6, 1, 0, 0)
    assert bars_1h.column("mid_open")[0].as_py() == tbl.column("mid_open")[0].as_py()
    assert bars_1h.column("mid_close")[0].as_py() == tbl.column("mid_close")[59].as_py()
    assert bars_1h.column("volume")[0].as_py() == pytest.approx(90.0)


def test_aggregate_shuffled_input_threads4_bit_equal(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate

    tbl = make_raw_1m(symbols=("EUR_USD",), start="2020-06-01 00:00:00", n_minutes=10)
    vols = [1.0, 1e-16, 1e-16, 0.1, 0.2, 2.0, 0.3, 1e-16, 3.0, 1e-16]
    tbl = _mutate_col(tbl, "volume", vols)
    p_ord = _write_table(tbl, tmp_path / "ord.parquet")

    perm = [9, 2, 7, 0, 5, 1, 8, 3, 6, 4]
    p_shuf1 = _write_table(tbl.take(perm), tmp_path / "shuf1.parquet")
    perm2 = [2, 1, 7, 9, 4, 3, 6, 5, 8, 0]
    p_shuf2 = _write_table(tbl.take(perm2), tmp_path / "shuf2.parquet")

    ref = aggregate([p_ord], "5m", threads=4)
    out1 = aggregate([p_shuf1], "5m", threads=4)
    out2 = aggregate([p_shuf2], "5m", threads=4)
    assert ref.equals(out1)
    assert ref.equals(out2)
    for col in ref.column_names[2:]:
        for a, b, c in zip(
            ref.column(col).to_pylist(),
            out1.column(col).to_pylist(),
            out2.column(col).to_pylist(),
            strict=True,
        ):
            assert _float_bits(a) == _float_bits(b) == _float_bits(c)


def test_aggregate_volume_nan_and_null_become_zero_float64(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate

    tbl = make_raw_1m(symbols=("EUR_USD",), start="2020-06-01 00:00:00", n_minutes=10)
    vols: list[float | None] = [
        float("nan"),
        float("nan"),
        None,
        float("nan"),
        None,
        float("nan"),
        None,
        1.5,
        2.25,
        0.0,
    ]
    tbl = _mutate_col(tbl, "volume", vols)
    p = _write_table(tbl, tmp_path / "nan_vol.parquet")
    out = aggregate([p], "5m")
    assert out.num_rows == 2
    assert pa.types.is_float64(out.schema.field("volume").type)
    assert out.column("volume").null_count == 0
    assert out.column("volume")[0].as_py() == 0.0
    assert not np.isnan(out.column("volume")[0].as_py())
    assert out.column("volume")[1].as_py() == 3.75


def test_aggregate_empty_table_matches_nonempty_schema(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate

    p_non = _write_table(make_raw_1m(start="2020-06-01 00:00:00", n_minutes=5), tmp_path / "non.parquet")
    p_short = _write_table(make_raw_1m(start="2020-06-01 00:00:00", n_minutes=2), tmp_path / "short.parquet")
    p_empty = _write_table(make_raw_1m(n_minutes=0), tmp_path / "empty.parquet")

    non_empty = aggregate([p_non], "5m")
    empty_list = aggregate([], "5m")
    empty_file = aggregate([p_empty], "5m")
    empty_filtered = aggregate([p_non], "5m", symbol="NO_SUCH")
    empty_trimmed = aggregate([p_short], "5m")

    assert non_empty.num_rows == 1
    assert non_empty.schema.field("ts").type == pa.timestamp("us")
    assert non_empty.schema.field("ts").type.tz is None
    assert non_empty.schema.field("symbol").type == pa.string()
    assert non_empty.schema.metadata is None
    for emp in (empty_list, empty_file, empty_filtered, empty_trimmed):
        assert emp.num_rows == 0
        assert emp.schema.equals(non_empty.schema, check_metadata=True)


def test_aggregate_symbol_filter_on_multi_symbol_shard(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate

    tbl = make_raw_1m(symbols=("EUR_USD", "NAS100_USD"), start="2020-06-01 00:00:00", n_minutes=10)
    p = _write_table(tbl, tmp_path / "shard.parquet")
    out = aggregate([p], "5m", symbol="NAS100_USD")
    assert out.num_rows == 2
    assert set(out.column("symbol").to_pylist()) == {"NAS100_USD"}


def test_aggregate_clears_pandas_metadata_and_normalizes_utc_ns(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate
    from data_layer.validate_raw import RawValidationError

    tbl = make_raw_1m(start="2020-06-01 00:00:00", n_minutes=5, ts_unit="ns", ts_tz="UTC")
    tbl = tbl.replace_schema_metadata({b"pandas": b'{"index_columns": []}'})
    p = _write_table(tbl, tmp_path / "legacy_ns.parquet")
    out = aggregate([p], "5m")
    assert out.num_rows == 1
    assert out.schema.field("ts").type == pa.timestamp("us")
    assert out.schema.field("ts").type.tz is None
    assert out.schema.metadata is None
    df = out.to_pandas()
    assert str(df["ts"].dtype) == "datetime64[us]"

    dirty_ns = pa.array(
        [1_590_969_600_000_000_000 + i * 60_000_000_000 + (7 if i == 2 else 0) for i in range(5)],
        type=pa.int64(),
    ).cast(pa.timestamp("ns"))
    p_dirty = _write_table(
        tbl.set_column(1, pa.field("ts", pa.timestamp("ns")), dirty_ns),
        tmp_path / "dirty_ns.parquet",
    )
    with pytest.raises(RawValidationError, match="sub-microsecond"):
        aggregate([p_dirty], "5m")


def test_aggregate_utc_boundary_2020_06_30_2355_no_drift(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate

    ts = [datetime(2020, 6, 30, 23, 55 + i, tzinfo=UTC) for i in range(5)]
    p = _write_table(make_raw_1m(timestamps=ts, ts_tz="UTC"), tmp_path / "edge.parquet")
    out = aggregate([p], "5m")
    assert out.num_rows == 1
    assert out.column("ts")[0].as_py().isoformat() == "2020-06-30T23:55:00"


def test_aggregate_rejects_bad_timeframe_and_missing_column(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate
    from data_layer.validate_raw import RawValidationError

    with pytest.raises(ValueError, match="timeframe"):
        aggregate([], "15m")
    p1 = _write_table(make_raw_1m(start="2020-06-01 00:00:00", n_minutes=5), tmp_path / "f1.parquet")
    p2 = _write_table(make_raw_1m(start="2020-06-02 00:00:00", n_minutes=5).drop(["volume"]), tmp_path / "f2.parquet")
    with pytest.raises(RawValidationError, match="column"):
        aggregate([p1, p2], "5m")


def test_validate_raw_rejects_symlink_junction_missing_and_allows_large_string(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate
    from data_layer.validate_raw import RawValidationError, validate_raw

    real_path = _write_table(make_raw_1m(start="2020-06-01 00:00:00", n_minutes=5), tmp_path / "real.parquet")
    sym_link = tmp_path / "link.parquet"
    sym_link.symlink_to(real_path)
    with pytest.raises(RawValidationError, match="symlink"):
        validate_raw([sym_link])
    with pytest.raises(RawValidationError, match="symlink"):
        aggregate([sym_link], "5m")

    real_dir = tmp_path / "raw_real_dir"
    real_dir.mkdir()
    _write_table(make_raw_1m(start="2020-06-01 00:00:00", n_minutes=5), real_dir / "in_dir.parquet")
    junc_dir = tmp_path / "raw_junc_dir"
    _winapi.CreateJunction(str(real_dir), str(junc_dir))
    assert junc_dir.is_junction()
    with pytest.raises(RawValidationError, match="junction"):
        validate_raw([junc_dir / "in_dir.parquet"])
    with pytest.raises(RawValidationError, match="junction"):
        aggregate([junc_dir / "in_dir.parquet"], "5m")

    with pytest.raises(RawValidationError, match="does not exist"):
        validate_raw([tmp_path / "missing.parquet"])

    tbl = make_raw_1m(start="2020-06-01 00:00:00", n_minutes=5)
    p_large = _write_table(_mutate_col(tbl, "symbol", ["EUR_USD"] * 5, pa.large_string()), tmp_path / "large.parquet")
    assert validate_raw([p_large]).symbols == ["EUR_USD"]
    agg_large = aggregate([p_large], "5m")
    assert agg_large.num_rows == 1
    assert agg_large.schema.field("symbol").type == pa.string()

    p_int_sym = _write_table(_mutate_col(tbl, "symbol", [1] * 5, pa.int64()), tmp_path / "int_sym.parquet")
    with pytest.raises(RawValidationError, match="string"):
        validate_raw([p_int_sym])


def test_validate_raw_bid_ask_failures_and_2025_non_leakage(tmp_path: Path) -> None:
    from data_layer.validate_raw import RawValidationError, validate_raw

    base_2025 = make_raw_1m(start="2025-06-01 00:00:00", n_minutes=2, flat=True)
    bad_cases = [
        ("null_bid", "bid_open", [None, 1.1]),
        ("neg_bid", "bid_open", [-99.99, 1.1]),
        ("ninf_ask", "ask_close", [float("-inf"), 1.1002]),
        ("bid_high_lt_open", "bid_high", [base_2025.column("bid_open")[0].as_py() - 0.001, 1.1]),
        ("ask_low_gt_open", "ask_low", [base_2025.column("ask_open")[0].as_py() + 0.001, 1.1002]),
    ]
    for name, col, vals in bad_cases:
        p = _write_table(_mutate_col(base_2025, col, vals), tmp_path / f"{name}.parquet")
        with pytest.raises(RawValidationError, match="price") as exc_info:
            validate_raw([p])
        msg = str(exc_info.value)
        assert "2025-06-01" not in msg
        assert "-99.99" not in msg


def test_validate_raw_and_aggregate_s_ms_and_clean_naive_ns(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate
    from data_layer.validate_raw import validate_raw

    for unit in ("s", "ms", "ns"):
        tbl = make_raw_1m(start="2020-06-01 00:00:00", n_minutes=5, ts_unit=unit, ts_tz=None)
        p = _write_table(tbl, tmp_path / f"unit_{unit}.parquet")
        res = validate_raw([p])
        assert res.total_rows == 5
        out = aggregate([p], "5m")
        assert out.num_rows == 1
        assert out.schema.field("ts").type == pa.timestamp("us")
        assert out.schema.field("ts").type.tz is None
        assert out.column("ts")[0].as_py() == datetime(2020, 6, 1, 0, 0)


def test_aggregate_multi_symbol_independent_trim_and_sparse_buckets(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate

    eur_ts = [
        datetime(2020, 6, 5, 0, 1),
        datetime(2020, 6, 5, 0, 4),
        datetime(2020, 6, 7, 4, 50),
        datetime(2020, 6, 7, 4, 59),
    ]
    jpy_ts = [
        datetime(2020, 6, 5, 0, 1),
        datetime(2020, 6, 5, 1, 0),
        datetime(2020, 6, 7, 4, 50),
        datetime(2020, 6, 7, 4, 58),
    ]
    t_eur = make_raw_1m(symbols=("EUR_USD",), timestamps=eur_ts, volume=2.0)
    t_jpy = make_raw_1m(symbols=("USD_JPY",), timestamps=jpy_ts, volume=3.0)
    p = _write_table(pa.concat_tables([t_eur, t_jpy]), tmp_path / "multi.parquet")

    bars_5m = aggregate([p], "5m")
    bars_1h = aggregate([p], "1h")

    eur_5m = [r["ts"] for r in bars_5m.to_pylist() if r["symbol"] == "EUR_USD"]
    jpy_5m = [r["ts"] for r in bars_5m.to_pylist() if r["symbol"] == "USD_JPY"]
    assert eur_5m == [
        datetime(2020, 6, 5, 0, 0),
        datetime(2020, 6, 7, 4, 50),
        datetime(2020, 6, 7, 4, 55),
    ]
    assert jpy_5m == [
        datetime(2020, 6, 5, 0, 0),
        datetime(2020, 6, 5, 1, 0),
        datetime(2020, 6, 7, 4, 50),
    ]

    eur_1h = [r["ts"] for r in bars_1h.to_pylist() if r["symbol"] == "EUR_USD"]
    jpy_1h = [r["ts"] for r in bars_1h.to_pylist() if r["symbol"] == "USD_JPY"]
    assert eur_1h == [datetime(2020, 6, 5, 0, 0), datetime(2020, 6, 7, 4, 0)]
    assert jpy_1h == [datetime(2020, 6, 5, 0, 0), datetime(2020, 6, 5, 1, 0)]


# =============================================================================
# Stage 2a: static talib_registry.py
# =============================================================================

_STAGE2A_EXPECTED_EXCLUDED: frozenset[str] = frozenset(
    {
        # Baseline (5)
        "MAXINDEX",
        "MININDEX",
        "MINMAXINDEX",
        "MAVP",
        "ZIGZAG",
        # Running accumulators (9)
        "AD",
        "ASI",
        "CUMSUM",
        "NVI",
        "OBV",
        "PVI",
        "PVT",
        "VWAP",
        "WAD",
        # +-inf / overflow / giant values (6)
        "SORTINO",
        "RVOL",
        "SHARPE",
        "COSH",
        "EXP",
        "SINH",
        # Two-input non-single-instrument operators (6)
        "ADD",
        "SUB",
        "MULT",
        "DIV",
        "BETA",
        "CORREL",
        # Non-decaying trend / Hilbert (6)
        "HT_DCPERIOD",
        "HT_DCPHASE",
        "HT_PHASOR",
        "HT_SINE",
        "HT_TRENDLINE",
        "MAMA",
        # Slow convergence (1)
        "KVO",
    }
)
_STAGE2A_YAML_RESERVED: frozenset[str] = frozenset({"on", "off", "yes", "no", "true", "false", "null"})
_STAGE2A_WIN_RESERVED: frozenset[str] = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_STAGE2A_BASE_COLUMNS: tuple[str, ...] = (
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
_STAGE2A_COL_RE = r"[a-z][a-z0-9_]{0,63}"


def _make_stage2a_ohlcv(n: int, *, seed: int = 42, base: float = 1.1, amp: float = 0.004) -> dict[str, np.ndarray]:
    rng = np.random.default_rng(seed)
    c = np.ascontiguousarray(base + np.cumsum(rng.normal(0.0, amp, n)), dtype=np.float64)
    c = np.maximum(c, 0.2)
    prev_c = np.concatenate(([c[0]], c[:-1]))
    o = np.ascontiguousarray(np.maximum(prev_c + rng.normal(0.0, amp * 0.3, n), 0.2), dtype=np.float64)
    h = np.ascontiguousarray(np.maximum(o, c) + np.abs(rng.normal(0.0, amp * 0.7, n)), dtype=np.float64)
    low = np.ascontiguousarray(
        np.maximum(np.minimum(o, c) - np.abs(rng.normal(0.0, amp * 0.7, n)), 0.05),
        dtype=np.float64,
    )
    v = np.ascontiguousarray(rng.uniform(50.0, 200.0, n), dtype=np.float64)
    return {"open": o, "high": h, "low": low, "close": c, "real": c, "volume": v}


def _make_stage2a_unit_domain(n: int, *, seed: int = 99) -> dict[str, np.ndarray]:
    """Synthetic series strictly inside [0.4, 0.9] so ACOS/ASIN stay in domain [-1, 1]."""
    raw = _make_stage2a_ohlcv(n, seed=seed, base=0.7, amp=0.005)
    out: dict[str, np.ndarray] = {}
    for k, arr in raw.items():
        if k == "volume":
            out[k] = arr
        else:
            out[k] = np.ascontiguousarray(np.clip(arr, 0.4, 0.9), dtype=np.float64)
    return out


def _make_stage2a_adversarial_scenarios() -> dict[str, dict[str, np.ndarray]]:
    walk600 = _make_stage2a_ohlcv(600, seed=101)

    i600 = np.arange(600, dtype=np.float64)
    cm = np.ascontiguousarray(1.1 + 0.001 * i600, dtype=np.float64)
    om = np.ascontiguousarray(cm - 0.0005, dtype=np.float64)
    hm = np.ascontiguousarray(cm + 0.0005, dtype=np.float64)
    lm = np.ascontiguousarray(om - 0.0005, dtype=np.float64)
    vm = np.ascontiguousarray(np.full(600, 100.0), dtype=np.float64)
    mono600 = {"open": om, "high": hm, "low": lm, "close": cm, "real": cm, "volume": vm}

    cf = np.ascontiguousarray(np.full(200, 1.1), dtype=np.float64)
    vf = np.ascontiguousarray(np.full(200, 100.0), dtype=np.float64)
    flat200 = {"open": cf, "high": cf, "low": cf, "close": cf, "real": cf, "volume": vf}

    wz = _make_stage2a_ohlcv(200, seed=202)
    vz = np.ascontiguousarray(np.concatenate((np.zeros(120), np.full(80, 100.0))), dtype=np.float64)
    zernz200 = {**wz, "volume": vz}

    zerov200 = {
        **_make_stage2a_ohlcv(200, seed=303),
        "volume": np.ascontiguousarray(np.zeros(200), dtype=np.float64),
    }

    ig = np.arange(100, dtype=np.float64)
    cg = np.ascontiguousarray(1.1 * (1.001**ig), dtype=np.float64)
    og = np.ascontiguousarray(cg * 0.9999, dtype=np.float64)
    hg = np.ascontiguousarray(cg * 1.0002, dtype=np.float64)
    lg = np.ascontiguousarray(og * 0.9998, dtype=np.float64)
    vg = np.ascontiguousarray(np.full(100, 100.0), dtype=np.float64)
    geo_up100 = {"open": og, "high": hg, "low": lg, "close": cg, "real": cg, "volume": vg}

    return {
        "walk600": walk600,
        "mono600": mono600,
        "flat200": flat200,
        "zernz200": zernz200,
        "zerov200": zerov200,
        "geo_up100": geo_up100,
    }


def _leading_nan_count(arr: np.ndarray) -> int:
    finite_idx = np.flatnonzero(~np.isnan(arr))
    return int(finite_idx[0]) if finite_idx.size else int(arr.shape[0])


def _parse_talib_doc_outputs(func_name: str) -> list[str]:
    import talib

    doc = getattr(talib, func_name).__doc__ or ""
    lines = [ln.strip() for ln in doc.splitlines() if ln.strip()]
    outs: list[str] = []
    in_out = False
    for ln in lines:
        if ln.startswith("Outputs:"):
            in_out = True
            continue
        if in_out:
            outs.append(ln)
    return outs


def test_talib_registry_static_ast_and_no_inf_mask() -> None:
    import ast

    reg_path = Path(__file__).resolve().parent.parent / "data_layer" / "talib_registry.py"
    source = reg_path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    assert "get_functions" not in source
    assert "isinf" not in source
    assert "isfinite" not in source
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            assert not any((isinstance(kw.value, ast.Name) and kw.arg == "metaclass") for kw in node.keywords)
            assert node.decorator_list == []
        if isinstance(node, ast.FunctionDef):
            assert node.decorator_list == []


def test_talib_registry_bidirectional_sets_and_counts() -> None:
    import talib

    from data_layer.talib_registry import (
        BASE_COLUMNS,
        EXCLUDED,
        TALIB_REGISTRY,
        all_column_names,
        iter_entries,
    )

    assert len(EXCLUDED) == 33
    assert EXCLUDED == _STAGE2A_EXPECTED_EXCLUDED
    assert set(TALIB_REGISTRY) & EXCLUDED == set()
    talib_funcs = set(talib.get_functions())
    assert talib_funcs - EXCLUDED == set(TALIB_REGISTRY)
    assert len(TALIB_REGISTRY) == 217
    assert tuple(BASE_COLUMNS) == _STAGE2A_BASE_COLUMNS

    entries = list(iter_entries())
    cols = all_column_names()
    assert len(entries) == 827
    assert len(cols) == 1027
    assert len(BASE_COLUMNS) + len(cols) == 1042
    assert len(BASE_COLUMNS) + 2 * len(cols) == 2069


def test_talib_registry_special_groups_and_naming_rules() -> None:
    import re

    from data_layer.constants import PERIODS as CONST_PERIODS
    from data_layer.talib_registry import BASE_COLUMNS, TALIB_REGISTRY, all_column_names, iter_entries

    assert tuple(CONST_PERIODS) == (6, 12, 24, 48, 60, 120, 240)

    macd_entries = TALIB_REGISTRY["MACD"]
    assert len(macd_entries) == 12
    expected_macd = {(f, s, sig) for f in (6, 12, 24) for s in (12, 24, 48) if f < s for sig in (6, 12)}
    actual_macd = set()
    for e in macd_entries:
        p = dict(e.params)
        f, s, sig = int(p["fastperiod"]), int(p["slowperiod"]), int(p["signalperiod"])
        actual_macd.add((f, s, sig))
        assert [o.column for o in e.outputs] == [
            f"macd_{f}_{s}_{sig}",
            f"macd_signal_{f}_{s}_{sig}",
            f"macd_hist_{f}_{s}_{sig}",
        ]
    assert actual_macd == expected_macd

    stoch_entries = TALIB_REGISTRY["STOCH"]
    assert len(stoch_entries) == 12
    expected_stoch = {(fk, sk, sd) for fk in (6, 12, 24) for sk in (6, 12) for sd in (6, 12)}
    actual_stoch = set()
    for e in stoch_entries:
        p = dict(e.params)
        assert p["slowk_matype"] == 0
        assert p["slowd_matype"] == 0
        fk, sk, sd = int(p["fastk_period"]), int(p["slowk_period"]), int(p["slowd_period"])
        actual_stoch.add((fk, sk, sd))
        assert [o.column for o in e.outputs] == [
            f"stoch_k_{fk}_{sk}_{sd}",
            f"stoch_d_{fk}_{sk}_{sd}",
        ]
    assert actual_stoch == expected_stoch

    ult_entries = TALIB_REGISTRY["ULTOSC"]
    assert len(ult_entries) == 2
    assert [dict(e.params) for e in ult_entries] == [
        {"timeperiod1": 6, "timeperiod2": 12, "timeperiod3": 24},
        {"timeperiod1": 12, "timeperiod2": 24, "timeperiod3": 48},
    ]
    assert [[o.column for o in e.outputs] for e in ult_entries] == [
        ["ultosc_6_12_24"],
        ["ultosc_12_24_48"],
    ]

    cols = all_column_names()
    assert len(cols) == len(set(cols))
    base_set = set(BASE_COLUMNS)
    for col in cols:
        assert re.fullmatch(_STAGE2A_COL_RE, col), f"bad column name: {col!r}"
        assert "." not in col
        assert not col.endswith("_1h")
        assert col not in _STAGE2A_YAML_RESERVED
        assert col not in _STAGE2A_WIN_RESERVED
        assert col not in base_set

    col_set = set(cols)
    for expected_name in (
        "alma_6",
        "t3_240",
        "percentile_120",
        "rsi_12",
        "sarext",
        "fractal_up_2_2",
        "fractal_down_2_2",
    ):
        assert expected_name in col_set

    for e in iter_entries():
        for k, v in e.params:
            if "matype" in k:
                assert isinstance(v, int)
            else:
                assert isinstance(v, int) and v in CONST_PERIODS, f"{e.func} param {k}={v}"


def test_talib_registry_multi_output_dispatch_and_errors() -> None:
    import talib

    from data_layer.talib_registry import TALIB_REGISTRY, compute_entry

    main_data = _make_stage2a_ohlcv(2200, seed=42)
    mono600 = _make_stage2a_adversarial_scenarios()["mono600"]
    multi_count = 0
    for func_name, entries in TALIB_REGISTRY.items():
        doc_outs = _parse_talib_doc_outputs(func_name)
        assert len(doc_outs) >= 1
        if len(doc_outs) > 1:
            multi_count += 1
        for entry in entries:
            assert entry.func == func_name, f"{func_name}: entry.func={entry.func!r} mismatch"
            assert len(entry.outputs) == len(doc_outs), f"{func_name} output arity mismatch"
            assert [o.out_index for o in entry.outputs] == list(range(len(doc_outs)))
            assert [o.output_name for o in entry.outputs] == doc_outs
            if len(doc_outs) > 1:
                args = [np.ascontiguousarray(main_data[r], dtype=np.float64) for r in entry.inputs]
                raw = getattr(talib, entry.func)(*args, **dict(entry.params))
                assert isinstance(raw, tuple) and len(raw) == len(doc_outs)
                got = compute_entry(entry, main_data)
                assert list(got.keys()) == [o.column for o in entry.outputs]
                arrays: list[np.ndarray] = []
                for spec in entry.outputs:
                    expected = np.ascontiguousarray(raw[spec.out_index], dtype=np.float64)
                    actual = got[spec.column]
                    assert np.array_equal(actual, expected, equal_nan=True), (
                        f"{func_name}/{spec.column} mismatch with raw[{spec.out_index}]"
                    )
                    arrays.append(actual)
                assert any(not np.array_equal(arrays[0], arr, equal_nan=True) for arr in arrays[1:]), (
                    f"{func_name}: multi-output columns are all identical"
                )
    assert multi_count == 32

    bb = compute_entry(TALIB_REGISTRY["BBANDS"][0], main_data)
    bb_fin = ~np.isnan(bb["bbands_upper_6"]) & ~np.isnan(bb["bbands_middle_6"]) & ~np.isnan(bb["bbands_lower_6"])
    assert bb_fin.any()
    assert np.all(bb["bbands_upper_6"][bb_fin] >= bb["bbands_middle_6"][bb_fin])
    assert np.all(bb["bbands_middle_6"][bb_fin] >= bb["bbands_lower_6"][bb_fin])
    assert np.any(bb["bbands_upper_6"][bb_fin] > bb["bbands_lower_6"][bb_fin])

    dc = compute_entry(TALIB_REGISTRY["DONCHIAN"][0], main_data)
    dc_fin = ~np.isnan(dc["donchian_upper_6"]) & ~np.isnan(dc["donchian_middle_6"]) & ~np.isnan(dc["donchian_lower_6"])
    assert dc_fin.any()
    assert np.all(dc["donchian_upper_6"][dc_fin] >= dc["donchian_middle_6"][dc_fin])
    assert np.all(dc["donchian_middle_6"][dc_fin] >= dc["donchian_lower_6"][dc_fin])
    assert np.any(dc["donchian_upper_6"][dc_fin] > dc["donchian_lower_6"][dc_fin])

    mm = compute_entry(TALIB_REGISTRY["MINMAX"][0], main_data)
    mm_fin = ~np.isnan(mm["minmax_min_6"]) & ~np.isnan(mm["minmax_max_6"])
    assert mm_fin.any()
    assert np.all(mm["minmax_max_6"][mm_fin] >= mm["minmax_min_6"][mm_fin])
    assert np.any(mm["minmax_max_6"][mm_fin] > mm["minmax_min_6"][mm_fin])

    eri = compute_entry(TALIB_REGISTRY["ERI"][0], main_data)
    eri_fin = ~np.isnan(eri["eri_bull_6"]) & ~np.isnan(eri["eri_bear_6"])
    assert eri_fin.any()
    assert np.all(eri["eri_bull_6"][eri_fin] >= eri["eri_bear_6"][eri_fin])
    assert np.any(eri["eri_bull_6"][eri_fin] > eri["eri_bear_6"][eri_fin])

    macd_entry = next(
        e for e in TALIB_REGISTRY["MACD"] if dict(e.params) == {"fastperiod": 12, "slowperiod": 24, "signalperiod": 12}
    )
    mc = compute_entry(macd_entry, main_data)
    mc_fin = (
        ~np.isnan(mc["macd_12_24_12"])
        & ~np.isnan(mc["macd_signal_12_24_12"])
        & ~np.isnan(mc["macd_hist_12_24_12"])
    )
    assert mc_fin.any()
    assert np.allclose(
        mc["macd_hist_12_24_12"][mc_fin],
        mc["macd_12_24_12"][mc_fin] - mc["macd_signal_12_24_12"][mc_fin],
        rtol=0.0,
        atol=1e-12,
    )

    ar = compute_entry(TALIB_REGISTRY["AROON"][0], mono600)
    assert ar["aroon_up_6"][-1] == 100.0
    assert ar["aroon_down_6"][-1] == 0.0

    st = compute_entry(TALIB_REGISTRY["SUPERTREND"][0], mono600)
    assert st["supertrend_trend_6"][-1] == 1.0
    assert st["supertrend_6"][-1] < mono600["close"][-1]

    vx = compute_entry(TALIB_REGISTRY["VORTEX"][0], mono600)
    assert vx["vortex_plus_6"][-1] > vx["vortex_minus_6"][-1]

    with pytest.raises(KeyError, match="close"):
        compute_entry(TALIB_REGISTRY["ATR"][0], {"high": np.ones(10), "low": np.ones(10)})


def test_talib_registry_hints_and_catalog_map() -> None:
    from data_layer.talib_registry import all_column_names, catalog_talib_map

    cmap = catalog_talib_map()
    assert list(cmap.keys()) == all_column_names()
    for _col, meta in cmap.items():
        assert meta["tf"] == "5m|1h"
        assert isinstance(meta["warmup_bars"], int) and meta["warmup_bars"] >= 0
        if "hint" in meta:
            assert isinstance(meta["hint"], str) and meta["hint"].strip() != ""

    for col in cmap:
        if col.startswith(("roc_", "willr_", "max_", "min_", "mom_", "atr_", "mfi_", "stoch_", "fractal_")):
            assert "hint" in cmap[col] and cmap[col]["hint"], f"missing hint for {col}"
    for col in ("trange", "ema_240", "adx_120", "sarext", "acos", "asin"):
        assert "hint" in cmap[col] and cmap[col]["hint"], f"missing hint for {col}"

    assert "neg" in str(cmap["sarext"]["hint"]).lower() and "short" in str(cmap["sarext"]["hint"]).lower()
    for trig in ("acos", "asin"):
        h = str(cmap[trig]["hint"])
        assert "[-1, 1]" in h
    for frac in ("fractal_up_2_2", "fractal_down_2_2"):
        h = str(cmap[frac]["hint"])
        assert "0.0" in h and "100.0" in h and "+-1" in h


def test_talib_registry_warmup_bars_ge_measured_lookback() -> None:
    from data_layer.talib_registry import TALIB_REGISTRY, compute_entry, iter_entries

    main_data = _make_stage2a_ohlcv(2200, seed=42)
    unit_data = _make_stage2a_unit_domain(2200, seed=99)

    t3_240 = next(e for e in TALIB_REGISTRY["T3"] if dict(e.params)["timeperiod"] == 240)
    assert t3_240.warmup_bars >= 1434

    oob_data = {k: np.full(20, 1.10, dtype=np.float64) for k in ("open", "high", "low", "close", "real", "volume")}
    for trig in ("ACOS", "ASIN"):
        out_oob = compute_entry(TALIB_REGISTRY[trig][0], oob_data)
        for arr in out_oob.values():
            assert np.isnan(arr).all()

    for entry in iter_entries():
        data = unit_data if entry.func in ("ACOS", "ASIN") else main_data
        out = compute_entry(entry, data)
        for col, arr in out.items():
            assert arr.dtype == np.float64, f"{col} dtype={arr.dtype}"
            assert arr.flags["C_CONTIGUOUS"]
            assert not np.isinf(arr).any(), f"{col} produced +/-inf"
            assert np.isfinite(arr).any(), f"{col} had zero finite values (n_fin == 0)"
            lb = _leading_nan_count(arr)
            assert lb < 2200, f"{col} had zero non-NaN values"
            assert entry.warmup_bars >= lb, f"{entry.func}/{col}: warmup_bars={entry.warmup_bars} < lookback={lb}"


def test_talib_registry_all_entries_causal_truncation_and_future_perturbation() -> None:
    from data_layer.talib_registry import compute_entry, iter_entries

    main_data = _make_stage2a_ohlcv(2200, seed=42)
    unit_data = _make_stage2a_unit_domain(2200, seed=99)
    cut = 1700

    main_trunc = {k: np.ascontiguousarray(v[:cut], dtype=np.float64) for k, v in main_data.items()}
    main_pert = {
        k: np.ascontiguousarray(np.where(np.arange(len(v)) >= cut, v * 10.0, v), dtype=np.float64)
        for k, v in main_data.items()
    }
    unit_trunc = {k: np.ascontiguousarray(v[:cut], dtype=np.float64) for k, v in unit_data.items()}
    unit_pert = {
        k: np.ascontiguousarray(np.where(np.arange(len(v)) >= cut, v * 10.0, v), dtype=np.float64)
        for k, v in unit_data.items()
    }

    for entry in iter_entries():
        if entry.func in ("ACOS", "ASIN"):
            d_full, d_trunc, d_pert = unit_data, unit_trunc, unit_pert
        else:
            d_full, d_trunc, d_pert = main_data, main_trunc, main_pert

        out_full = compute_entry(entry, d_full)
        out_trunc = compute_entry(entry, d_trunc)
        out_pert = compute_entry(entry, d_pert)

        for o in entry.outputs:
            col = o.column
            a = out_full[col][:cut]
            b = out_trunc[col]
            c = out_pert[col][:cut]
            mask_a = np.isnan(a)
            assert np.array_equal(mask_a, np.isnan(b)), f"{col} truncation NaN mask mismatch"
            assert np.array_equal(mask_a, np.isnan(c)), f"{col} perturbation NaN mask mismatch"
            fin = ~mask_a
            n_fin = int(np.count_nonzero(fin))
            assert n_fin > 0, f"{col} causal check had n_fin == 0"
            assert float(np.max(np.abs(a[fin] - b[fin]))) == 0.0, f"{col} truncation delta != 0"
            assert float(np.max(np.abs(a[fin] - c[fin]))) == 0.0, f"{col} future x10 delta != 0"


def test_talib_registry_six_adversarial_scenarios_zero_inf_float64() -> None:
    from data_layer.talib_registry import compute_entry, iter_entries

    scenarios = _make_stage2a_adversarial_scenarios()
    scenarios["walk2200"] = _make_stage2a_ohlcv(2200, seed=404)
    cf_long = np.ascontiguousarray(np.full(1600, 1.1), dtype=np.float64)
    vf_long = np.ascontiguousarray(np.full(1600, 100.0), dtype=np.float64)
    scenarios["flat1600"] = {
        "open": cf_long,
        "high": cf_long,
        "low": cf_long,
        "close": cf_long,
        "real": cf_long,
        "volume": vf_long,
    }
    wz_long = _make_stage2a_ohlcv(1600, seed=505)
    scenarios["zerov1600"] = {**wz_long, "volume": np.ascontiguousarray(np.zeros(1600), dtype=np.float64)}
    scenarios["unit_walk2200"] = _make_stage2a_unit_domain(2200, seed=606)
    scenarios["high_price_600"] = _make_stage2a_ohlcv(600, seed=707, base=50000.0, amp=200.0)

    for sname, sdata in scenarios.items():
        for entry in iter_entries():
            out = compute_entry(entry, sdata)
            for col, arr in out.items():
                assert arr.dtype == np.float64, f"{sname}/{col} dtype={arr.dtype}"
                assert arr.flags["C_CONTIGUOUS"], f"{sname}/{col} not contiguous"
                assert not np.isinf(arr).any(), f"{sname}/{col} produced +/-inf"
                if sname == "walk2200" and entry.func not in ("ACOS", "ASIN"):
                    assert np.isfinite(arr).any(), f"{sname}/{col} had zero finite values"
                if sname == "unit_walk2200" and entry.func in ("ACOS", "ASIN"):
                    assert np.isfinite(arr).any(), f"{sname}/{col} had zero finite values"


def test_talib_registry_fractal_triggers_nonzero_100() -> None:
    from data_layer.talib_registry import TALIB_REGISTRY, compute_entry

    data = _make_stage2a_ohlcv(2200, seed=42)
    out = compute_entry(TALIB_REGISTRY["FRACTAL"][0], data)
    assert set(out.keys()) == {"fractal_up_2_2", "fractal_down_2_2"}
    for col in ("fractal_up_2_2", "fractal_down_2_2"):
        arr = out[col]
        assert arr.dtype == np.float64
        uniq = set(np.unique(arr).tolist())
        assert uniq <= {0.0, 100.0}
        assert np.count_nonzero(arr == 100.0) > 0, f"{col} never triggered 100.0"

    peak_out = compute_entry(
        TALIB_REGISTRY["FRACTAL"][0],
        {
            "high": np.array([1.0, 2.0, 5.0, 2.0, 1.0], dtype=np.float64),
            "low": np.array([0.5, 0.5, 0.5, 0.5, 0.5], dtype=np.float64),
        },
    )
    assert np.array_equal(peak_out["fractal_up_2_2"], np.array([0.0, 0.0, 0.0, 0.0, 100.0]))
    assert np.array_equal(peak_out["fractal_down_2_2"], np.array([0.0, 0.0, 0.0, 0.0, 0.0]))

    trough_out = compute_entry(
        TALIB_REGISTRY["FRACTAL"][0],
        {
            "high": np.array([5.0, 5.0, 5.0, 5.0, 5.0], dtype=np.float64),
            "low": np.array([4.0, 3.0, 1.0, 3.0, 4.0], dtype=np.float64),
        },
    )
    assert np.array_equal(trough_out["fractal_up_2_2"], np.array([0.0, 0.0, 0.0, 0.0, 0.0]))
    assert np.array_equal(trough_out["fractal_down_2_2"], np.array([0.0, 0.0, 0.0, 0.0, 100.0]))


def test_compute_entry_noncontiguous_int64_and_dispatch_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    import talib

    from data_layer.talib_registry import TALIB_REGISTRY, OutputSpec, RegistryEntry, compute_entry

    int_prices = np.array([10, 12, 11, 13, 15, 14, 16, 18, 17, 19], dtype=np.int64)
    sma_entry = TALIB_REGISTRY["SMA"][0]
    sma_out = compute_entry(sma_entry, {"real": int_prices})["sma_6"]
    sma_ref = np.ascontiguousarray(talib.SMA(int_prices.astype(np.float64), timeperiod=6), dtype=np.float64)
    assert sma_out.dtype == np.float64 and sma_out.flags["C_CONTIGUOUS"]
    assert np.array_equal(sma_out, sma_ref, equal_nan=True)

    base = _make_stage2a_ohlcv(120, seed=12)
    strided_real = base["real"][::2]
    assert not strided_real.flags["C_CONTIGUOUS"]
    macd_entry = TALIB_REGISTRY["MACD"][0]
    macd_out = compute_entry(macd_entry, {"real": strided_real})
    macd_raw = talib.MACD(np.ascontiguousarray(strided_real, dtype=np.float64), **dict(macd_entry.params))
    for spec in macd_entry.outputs:
        arr = macd_out[spec.column]
        assert arr.dtype == np.float64 and arr.flags["C_CONTIGUOUS"]
        assert np.array_equal(arr, np.ascontiguousarray(macd_raw[spec.out_index], dtype=np.float64), equal_nan=True)

    dummy_in = {"real": np.ones(10, dtype=np.float64)}
    bad_single_idx = RegistryEntry("SMA", (("timeperiod", 6),), ("real",), (OutputSpec(1, "real", "x"),), 5)
    with pytest.raises(ValueError, match="invalid single output index"):
        compute_entry(bad_single_idx, dummy_in)

    bad_multi_idx = RegistryEntry(
        "MACD",
        (("fastperiod", 6), ("slowperiod", 12), ("signalperiod", 6)),
        ("real",),
        (OutputSpec(0, "macd", "a"), OutputSpec(2, "macdsignal", "b")),
        16,
    )
    monkeypatch.setattr(talib, "MACD", lambda *_a, **_kw: (np.ones(10), np.ones(10)))
    with pytest.raises(ValueError, match="output index 2 out of range"):
        compute_entry(bad_multi_idx, dummy_in)

    monkeypatch.setattr(talib, "MACD", lambda *_a, **_kw: np.ones(10))
    with pytest.raises(ValueError, match="expected 3 outputs, got single"):
        compute_entry(macd_entry, dummy_in)

    monkeypatch.setattr(talib, "SMA", lambda *_a, **_kw: (np.ones(10), np.ones(10)))
    with pytest.raises(ValueError, match="expected single ndarray output, got tuple of 2"):
        compute_entry(sma_entry, dummy_in)


# =============================================================================
# Stage 2b: open_duckdb(database, read_only), Gate 1/2, features, build, cli
# =============================================================================


def _make_stage2b_md(
    name: str = "demo_feat",
    *,
    timeframe: str = "5m",
    periods: list[int] | None = None,
    depends_on: list[str] | None = None,
    outputs: list[str] | None = None,
    warmup_bars: int = 24,
    note: str | None = "zero denom returns 0.0",
    extra_yaml: str = "",
) -> str:
    p_list = [24] if periods is None else periods
    d_list = ["mid_close"] if depends_on is None else depends_on
    o_list = [name] if outputs is None else outputs
    deg_block = f'degenerate_fill:\n  note: "{note}"\n' if note is not None else "degenerate_fill: {}\n"
    return (
        "```yaml\n"
        f'name: "{name}"\n'
        f'timeframe: "{timeframe}"\n'
        f"periods: {json.dumps(p_list)}\n"
        f"depends_on: {json.dumps(d_list)}\n"
        f"outputs: {json.dumps(o_list)}\n"
        f"warmup_bars: {warmup_bars}\n"
        f"{deg_block}"
        f"{extra_yaml}"
        "```\n\n"
        "## Math\nDemo.\n"
    )


def _make_stage2b_py(
    body: str,
    *,
    name: str = "demo_feat",
    timeframe: str = "5m",
    periods: list[int] | None = None,
    depends_on: list[str] | None = None,
    outputs: list[str] | None = None,
    warmup_bars: int = 24,
    imports: str = "import numpy as np\nimport pandas as pd\n",
) -> str:
    p_list = [24] if periods is None else periods
    d_list = ["mid_close"] if depends_on is None else depends_on
    o_list = [name] if outputs is None else outputs
    return (
        f"{imports}\n"
        "META = {\n"
        f'    "name": {name!r},\n'
        f'    "timeframe": {timeframe!r},\n'
        f'    "periods": {p_list!r},\n'
        f'    "depends_on": {d_list!r},\n'
        f'    "outputs": {o_list!r},\n'
        f'    "warmup_bars": {warmup_bars!r},\n'
        "}\n\n"
        "def compute(df):\n"
        f"{body}\n"
    )


def _make_stage2b_dirs(tmp_path: Path) -> tuple[Path, Path, Path, Path, Path, Path]:
    raw_dir = tmp_path / "raw_parquet"
    wide_dir = tmp_path / "wide_parquet"
    duckdb_dir = tmp_path / "duckdb"
    blind_rep_dir = tmp_path / "blind_reports"
    ws_dir = tmp_path / "workspace"
    req_lock = tmp_path / "requirements.lock"
    for d in (raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir / "custom_features"):
        d.mkdir(parents=True, exist_ok=True)
    req_lock.write_text("duckdb==2.0.1\n", encoding="utf-8", newline="\n")
    return raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock


def _make_stage2b_cfg(
    raw_dir: Path,
    wide_dir: Path,
    duckdb_dir: Path,
    blind_rep_dir: Path,
    par_url: str = FAKE_NEW_URL,
) -> object:
    from data_layer.config import Config, OciConfig, PathsConfig

    return Config(
        oci=OciConfig(par_url=par_url, backup_prefix="quant_v4_backup/"),
        paths=PathsConfig(
            raw_parquet_dir=raw_dir,
            wide_parquet_dir=wide_dir,
            duckdb_dir=duckdb_dir,
            blind_reports_dir=blind_rep_dir,
        ),
    )


def _write_stage2b_custom(
    custom_dir: Path,
    name: str,
    body: str,
    *,
    timeframe: str = "5m",
    periods: list[int] | None = None,
    depends_on: list[str] | None = None,
    outputs: list[str] | None = None,
    warmup_bars: int = 0,
    note: str = "demo custom note",
) -> tuple[Path, Path]:
    md_p = custom_dir / f"{name}.md"
    py_p = custom_dir / f"{name}.py"
    md_p.write_text(
        _make_stage2b_md(
            name,
            timeframe=timeframe,
            periods=periods,
            depends_on=depends_on,
            outputs=outputs,
            warmup_bars=warmup_bars,
            note=note,
        ),
        encoding="utf-8",
        newline="\n",
    )
    py_p.write_text(
        _make_stage2b_py(
            body,
            name=name,
            timeframe=timeframe,
            periods=periods,
            depends_on=depends_on,
            outputs=outputs,
            warmup_bars=warmup_bars,
        ),
        encoding="utf-8",
        newline="\n",
    )
    return md_p, py_p


def _read_id_strict(path: Path) -> str:
    return path.read_bytes().decode("utf-8")


def _stage2b_fake_git_hash() -> str:
    return "a" * 40


def test_open_duckdb_file_read_only_and_symlink_junction_rejected(tmp_path: Path) -> None:
    import duckdb

    from data_layer.duckdb_util import open_duckdb

    db_path = tmp_path / "test_ro.duckdb"
    with open_duckdb(database=db_path) as con:
        con.execute("CREATE TABLE items (id INT)")
        con.execute("INSERT INTO items VALUES (42)")

    with open_duckdb(database=db_path, read_only=True) as con:
        row = con.execute("SELECT id FROM items").fetchone()
        assert row is not None and row[0] == 42
        with pytest.raises(duckdb.InvalidInputException, match="read-only"):
            con.execute("INSERT INTO items VALUES (99)")

    sym_db = tmp_path / "sym.duckdb"
    sym_db.symlink_to(db_path)
    with pytest.raises(ValueError, match="symlink"):
        with open_duckdb(database=sym_db, read_only=True):
            pass

    real_dir = tmp_path / "real_db_dir"
    real_dir.mkdir()
    junc_dir = tmp_path / "junc_db_dir"
    _winapi.CreateJunction(str(real_dir), str(junc_dir))
    assert junc_dir.is_junction()
    with pytest.raises(ValueError, match="junction"):
        with open_duckdb(database=junc_dir / "x.duckdb"):
            pass


def test_stage2b_gate1_line_budget_and_node_limit() -> None:
    import inspect

    from data_layer import gates

    visitor_lines = inspect.getsourcelines(gates._Gate1Visitor)[0]
    prescan_lines = inspect.getsourcelines(gates._prescan_forbidden_text)[0]
    assert len(visitor_lines) <= 120
    assert len(prescan_lines) <= 10

    big_body = "\n".join(f"    x{i} = df['mid_close'] + {i}.0" for i in range(60))
    big_body += "\n    return pd.DataFrame({'demo_feat': x0})"
    res = gates.check_gate1(_make_stage2b_py(big_body))
    assert not res.ok
    assert res.failed_gate == "gate_1"
    assert res.reason is not None and "node count" in res.reason


@pytest.mark.parametrize(
    ("imports", "body"),
    [
        ("import numpy as np\nimport pandas as pd\n", "    # blind comment\n    return df"),
        ("import numpy as np\nimport pandas as pd\n", "    s = '--dump-trades'\n    return df"),
        ("import scipy.signal\n", "    return df"),
        ("from numpy import *\n", "    return df"),
        ("from .helper import x\n", "    return df"),
        ("import numpy as np\n", "    a = np.empty(3)\n    return a"),
        ("import numpy as np\n", "    a = np.empty_like(df['mid_close'].to_numpy())\n    return a"),
        ("import numpy as np\n", "    a = np.memmap('x')\n    return a"),
        ("import talib\n", "    return talib.MAXINDEX(df['mid_close'].to_numpy())"),
        ("import talib\n", "    return talib.abstract.SMA"),
        ("import pandas as pd\n", "    return df['mid_close'].cumsum()"),
        ("import pandas as pd\n", "    return df.resample('1h').last()"),
        ("import pandas as pd\n", "    return df['mid_close'].shift(-1)"),
        ("import pandas as pd\n", "    k = 1\n    return df['mid_close'].shift(k)"),
        ("import pandas as pd\n", "    kw = {'periods': -1}\n    return df['mid_close'].shift(**kw)"),
        ("import pandas as pd\n", "    return df['mid_close'].fillna(method='bfill')"),
        ("import pandas as pd\n", "    return df['mid_close'].rolling(6, center=True).mean()"),
        ("import pandas as pd\n", "    kw = {'center': True}\n    return df['mid_close'].rolling(6, **kw).mean()"),
        ("import pandas as pd\n", "    return df['mid_close'][::-1]"),
        ("import pandas as pd\n", "    return df._hidden"),
        ("import pandas as pd\n", "    return df.to_csv('x.csv')"),
        ("import pandas as pd\n", "    return pd.read_csv('x.csv')"),
        ("import numpy as np\n", "    return load('x.npy')"),
    ],
)
def test_stage2b_gate1_red_cases(imports: str, body: str) -> None:
    from data_layer.gates import check_gate1

    src = _make_stage2b_py(body, imports=imports)
    res = check_gate1(src)
    assert not res.ok, f"expected Gate 1 rejection for: {imports} / {body}"
    assert res.failed_gate == "gate_1"


def test_stage2b_gate1_allows_clean_to_methods() -> None:
    from data_layer.gates import check_gate1

    body = (
        "    arr = df['mid_close'].to_numpy()\n"
        "    _ = df['mid_close'].to_list()\n"
        "    _ = df.to_dict()\n"
        "    return pd.Series(arr, index=df.index).to_frame(name='demo_feat')"
    )
    res = check_gate1(_make_stage2b_py(body))
    assert res.ok, res.reason


@pytest.mark.parametrize(
    "bad_name",
    [
        "0x1f", "on", "off", "yes", "no", "true", "false", "null",
        "con", "prn", "aux", "nul", "com1", "com9", "lpt1", "lpt9",
        "BadCase", "a.b",
    ],
)
def test_stage2b_gate2_rejects_reserved_yaml_and_windows_device_names(bad_name: str) -> None:
    from data_layer.gates import check_gate2
    from data_layer.talib_registry import all_column_names

    talib_cols = frozenset(all_column_names())
    md = _make_stage2b_md(bad_name, outputs=[bad_name])
    py = _make_stage2b_py("    return df", name=bad_name, outputs=[bad_name])
    res = check_gate2(md, py, feature_name=bad_name, existing_talib_cols=talib_cols)
    assert not res.ok
    assert res.failed_gate == "gate_2"


def test_stage2b_gate2_contract_and_param_red_cases() -> None:
    from data_layer.gates import check_gate2
    from data_layer.talib_registry import all_column_names

    talib_cols = frozenset(all_column_names())

    # 1. Missing YAML fence
    r_fence = check_gate2(
        "no fence", _make_stage2b_py("    return df"), feature_name="demo_feat", existing_talib_cols=talib_cols
    )
    assert not r_fence.ok and r_fence.failed_gate == "md_schema"

    # 2. Duplicate YAML key
    r_dup = check_gate2(
        _make_stage2b_md(extra_yaml='name: "demo_feat"\n'),
        _make_stage2b_py("    return df"),
        feature_name="demo_feat",
        existing_talib_cols=talib_cols,
    )
    assert not r_dup.ok and r_dup.failed_gate == "md_schema"

    # 3. Missing degenerate_fill.note
    r_note = check_gate2(
        _make_stage2b_md(note="   "),
        _make_stage2b_py("    return df"),
        feature_name="demo_feat",
        existing_talib_cols=talib_cols,
    )
    assert not r_note.ok and r_note.failed_gate == "md_schema"

    # 4. META mismatch
    r_mm = check_gate2(
        _make_stage2b_md(warmup_bars=12),
        _make_stage2b_py("    return df", warmup_bars=24),
        feature_name="demo_feat",
        existing_talib_cols=talib_cols,
    )
    assert not r_mm.ok and r_mm.failed_gate == "meta_mismatch"

    # 5. Output ending with _1h
    r_1h = check_gate2(
        _make_stage2b_md(outputs=["foo_1h"]),
        _make_stage2b_py("    return df", outputs=["foo_1h"]),
        feature_name="demo_feat",
        existing_talib_cols=talib_cols,
    )
    assert not r_1h.ok and r_1h.failed_gate == "gate_2"

    # 6. Output colliding with TA-Lib / base / existing custom
    for out_name in ("mid_close", "rsi_12", "existing_c"):
        r_col = check_gate2(
            _make_stage2b_md(outputs=[out_name]),
            _make_stage2b_py("    return df", outputs=[out_name]),
            feature_name="demo_feat",
            existing_talib_cols=talib_cols,
            existing_custom_cols=frozenset({"existing_c"}),
        )
        assert not r_col.ok and r_col.failed_gate == "gate_2"

    # 7. depends_on nesting custom / ts / symbol / 1h requesting _1h
    for bad_dep, tf in [("ts", "5m"), ("symbol", "5m"), ("other_custom", "5m"), ("rsi_12_1h", "1h")]:
        r_dep = check_gate2(
            _make_stage2b_md(timeframe=tf, depends_on=[bad_dep]),
            _make_stage2b_py("    return df", timeframe=tf, depends_on=[bad_dep]),
            feature_name="demo_feat",
            existing_talib_cols=talib_cols,
        )
        assert not r_dep.ok and r_dep.failed_gate == "gate_2"

    # 8. ewm(adjust=True), shift > warmup_bars, talib non-period kwarg
    r_ewm = check_gate2(
        _make_stage2b_md(),
        _make_stage2b_py("    return df['mid_close'].ewm(span=24, adjust=True).mean()"),
        feature_name="demo_feat",
        existing_talib_cols=talib_cols,
    )
    assert not r_ewm.ok and r_ewm.failed_gate == "gate_2"

    r_shift = check_gate2(
        _make_stage2b_md(warmup_bars=6),
        _make_stage2b_py("    return df['mid_close'].shift(12)", warmup_bars=6),
        feature_name="demo_feat",
        existing_talib_cols=talib_cols,
    )
    assert not r_shift.ok and r_shift.failed_gate == "gate_2"

    r_talib = check_gate2(
        _make_stage2b_md(),
        _make_stage2b_py("    return talib.EMA(df['mid_close'].to_numpy(), timeperiod=15)", imports="import talib\n"),
        feature_name="demo_feat",
        existing_talib_cols=talib_cols,
    )
    assert not r_talib.ok and r_talib.failed_gate == "gate_2"


def test_stage2b_validate_feature_paths_symlink_junction_and_reserved(tmp_path: Path) -> None:
    from data_layer.gates import GateValidationError, validate_custom_features_dir, validate_feature_paths
    from data_layer.talib_registry import all_column_names

    talib_cols = frozenset(all_column_names())

    # Reserved Windows device name
    with pytest.raises(GateValidationError, match="invalid feature name"):
        validate_feature_paths(tmp_path, "con")

    # Symlink file
    real_dir = tmp_path / "real_cf"
    real_dir.mkdir()
    md_real, py_real = _write_stage2b_custom(real_dir, "ok_feat", "    return df")
    sym_dir = tmp_path / "sym_cf"
    sym_dir.mkdir()
    (sym_dir / "ok_feat.md").symlink_to(md_real)
    (sym_dir / "ok_feat.py").write_text(py_real.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    with pytest.raises(GateValidationError, match="symlink"):
        validate_feature_paths(sym_dir, "ok_feat")

    # NTFS Junction ancestor
    junc_dir = tmp_path / "junc_cf"
    _winapi.CreateJunction(str(real_dir), str(junc_dir))
    assert junc_dir.is_junction()
    with pytest.raises(GateValidationError, match="junction"):
        validate_feature_paths(junc_dir, "ok_feat")
    with pytest.raises(GateValidationError, match="junction"):
        validate_custom_features_dir(junc_dir, existing_talib_cols=talib_cols)

    # Unpaired file
    unpaired_dir = tmp_path / "unpaired_cf"
    unpaired_dir.mkdir()
    (unpaired_dir / "lone_feat.md").write_text(_make_stage2b_md("lone_feat"), encoding="utf-8", newline="\n")
    with pytest.raises(GateValidationError, match="unpaired"):
        validate_custom_features_dir(unpaired_dir, existing_talib_cols=talib_cols)


def test_stage2b_build_base_zero_custom_empty_exclude_and_no_double_copy(tmp_path: Path) -> None:
    import yaml

    from data_layer.build import run_build_base
    from data_layer.duckdb_util import open_duckdb
    from data_layer.validate_raw import BASE_NUMERIC_COLUMNS

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock = _make_stage2b_dirs(tmp_path)
    raw_file = _write_table(
        make_raw_1m(symbols=("AUD_USD", "EUR_USD"), start="2020-06-29 22:00:00", n_minutes=60 * 6),
        raw_dir / "sample.parquet",
    )
    assert raw_file.is_file()

    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)
    res, code = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code == 0, res.reason
    d = res.to_dict()
    assert set(d.keys()) == {"status", "base_build_id", "build_id", "catalog_path", "stage", "warnings", "reason"}
    assert d["status"] == "ok"
    json.dumps(d, allow_nan=False)

    # No .tmp residue (default_* written directly without double copy)
    assert not list(wide_dir.glob("*.tmp"))

    # 3 ID files strictly 12 lowercase hex with NO trailing whitespace / CR / LF
    base_id = _read_id_strict(wide_dir / "BASE_BUILD_ID")
    custom_base_id = _read_id_strict(wide_dir / "CUSTOM_BASE_BUILD_ID")
    build_id = _read_id_strict(wide_dir / "BUILD_ID")
    for val in (base_id, custom_base_id, build_id):
        assert len(val) == 12
        assert val == val.strip()
        assert all(ch in "0123456789abcdef" for ch in val)
    assert custom_base_id == base_id
    assert res.base_build_id == base_id
    assert res.build_id == build_id

    # 0 custom features -> 0-row (symbol: string, ts: timestamp[us]), metadata=None
    for cname in ("custom_1h.parquet", "custom_5m.parquet"):
        tbl = pq.read_table(wide_dir / cname)
        assert tbl.num_rows == 0
        assert tbl.schema.names == ["symbol", "ts"]
        assert tbl.schema.field("symbol").type == pa.string()
        assert tbl.schema.field("ts").type == pa.timestamp("us")
        assert tbl.schema.field("ts").type.tz is None
        assert tbl.schema.metadata is None

    # Default schema checks + null_count > 0 for warmup indicators
    d5 = pq.read_table(wide_dir / "default_5m.parquet")
    d1 = pq.read_table(wide_dir / "default_1h.parquet")
    assert d5.schema.metadata is None
    assert d1.schema.metadata is None
    assert d5.column("sma_240").null_count > 0

    # catalog.yaml checks
    cat = yaml.safe_load((ws_dir / "catalog.yaml").read_text(encoding="utf-8"))
    assert cat["base_build_id"] == base_id
    assert cat["build_id"] == build_id
    assert cat["base_columns"] == list(BASE_NUMERIC_COLUMNS)
    assert cat["symbols"] == ["AUD_USD", "EUR_USD"]
    assert cat["custom"] == {}

    # train.duckdb & blind.duckdb views with empty EXCLUDE query
    for db_name in ("train.duckdb", "blind.duckdb"):
        with open_duckdb(database=duckdb_dir / db_name, read_only=True) as con:
            meta_row = con.execute("SELECT build_id FROM build_meta").fetchone()
            assert meta_row is not None and meta_row[0] == build_id
            cols_5m = [r[0] for r in con.execute("DESCRIBE features_5m").fetchall()]
            cols_1h = [r[0] for r in con.execute("DESCRIBE features_1h").fetchall()]
            assert len(cols_5m) == 2069
            assert len(cols_1h) == 1042


def test_stage2b_asof_oracle_and_single_sided_custom_features(tmp_path: Path) -> None:
    from data_layer.build import run_build_base, run_build_custom
    from data_layer.duckdb_util import open_duckdb

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock = _make_stage2b_dirs(tmp_path)
    _write_table(
        make_raw_1m(symbols=("AUD_USD", "EUR_USD"), start="2020-06-30 16:00:00", n_minutes=60 * 12),
        raw_dir / "sample.parquet",
    )
    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)

    # First build with ONLY custom_1h (0 custom_5m)
    _write_stage2b_custom(
        ws_dir / "custom_features",
        "h1_only",
        "    return pd.DataFrame({'h1_only': df['mid_close'].to_numpy() * 2.0}, index=df.index)",
        timeframe="1h",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["h1_only"],
        warmup_bars=0,
    )
    res1, code1 = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code1 == 0, res1.reason
    c5_h1only = pq.read_table(wide_dir / "custom_5m.parquet")
    assert "h1_only_1h" in c5_h1only.column_names
    assert "mid_close" not in c5_h1only.column_names
    assert "rsi_12" not in c5_h1only.column_names

    # Direct physical Parquet row-order check (symbol, ts) strictly ascending
    for pq_name in ("default_1h.parquet", "default_5m.parquet", "custom_1h.parquet", "custom_5m.parquet"):
        phys = pq.read_table(wide_dir / pq_name, columns=["symbol", "ts"]).to_pylist()
        keys = [(r["symbol"], r["ts"]) for r in phys]
        assert keys == sorted(keys), f"{pq_name} physical row order is not sorted by (symbol, ts)"
        assert len(keys) == len(set(keys)), f"{pq_name} has duplicate (symbol, ts) keys"

    # Verify ASOF oracle at 00:50 / 00:55 / 01:00 / 01:05 for BOTH default sma_6_1h and custom h1_only_1h
    # Pre-TRAIN_START 23:00 warmup bar lives in parquet wide tables, not in train.duckdb features_1h view.
    d1_tbl = pq.read_table(wide_dir / "default_1h.parquet").to_pandas()
    d1_eur = d1_tbl[d1_tbl["symbol"] == "EUR_USD"]
    c1_eur = pq.read_table(wide_dir / "custom_1h.parquet").to_pandas()
    c1_eur = c1_eur[c1_eur["symbol"] == "EUR_USD"]
    h1_merged = d1_eur.merge(c1_eur, on=["symbol", "ts"], how="left")
    h1_map = {
        r.ts.to_pydatetime(): (float(r.sma_6), float(r.h1_only))
        for r in h1_merged.itertuples(index=False)
    }

    with open_duckdb(database=duckdb_dir / "train.duckdb", read_only=True) as con:
        train_h1_ts = {
            r[0] for r in con.execute("SELECT ts FROM features_1h WHERE symbol='EUR_USD' ORDER BY ts").fetchall()
        }
        t_23 = datetime(2020, 6, 30, 23, 0)
        t_00 = datetime(2020, 7, 1, 0, 0)
        assert t_23 not in train_h1_ts
        assert t_00 in train_h1_ts
        assert np.isfinite(h1_map[t_23][0]) and np.isfinite(h1_map[t_00][0])
        assert h1_map[t_23][0] != h1_map[t_00][0]
        m5_rows = con.execute(
            "SELECT ts, sma_6_1h, h1_only_1h FROM features_5m "
            "WHERE symbol='EUR_USD' AND ts IN ("
            "TIMESTAMP '2020-07-01 00:50:00', TIMESTAMP '2020-07-01 00:55:00', "
            "TIMESTAMP '2020-07-01 01:00:00', TIMESTAMP '2020-07-01 01:05:00') ORDER BY ts"
        ).fetchall()
        assert len(m5_rows) == 4
        # 00:50 closes at 00:55 < 01:00 -> sees 23:00 warmup bar
        assert m5_rows[0][1] is not None and m5_rows[0][1] == pytest.approx(h1_map[t_23][0])
        assert m5_rows[0][2] == pytest.approx(h1_map[t_23][1])
        # 00:55, 01:00, 01:05 close at >= 01:00 -> all see 00:00 bar
        for r in m5_rows[1:]:
            assert r[1] is not None and r[1] == pytest.approx(h1_map[t_00][0])
            assert r[2] == pytest.approx(h1_map[t_00][1])

    # Now switch to ONLY custom_5m (0 custom_1h) and run build-custom
    for p in (ws_dir / "custom_features").glob("h1_only.*"):
        p.unlink()
    _write_stage2b_custom(
        ws_dir / "custom_features",
        "m5_only",
        "    return pd.DataFrame({'m5_only': df['mid_close'].to_numpy() + 1.0}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["m5_only"],
        warmup_bars=0,
    )
    res2, code2 = run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code2 == 0, res2.reason
    c1_m5only = pq.read_table(wide_dir / "custom_1h.parquet")
    assert c1_m5only.num_rows == 0
    assert c1_m5only.schema.names == ["symbol", "ts"]
    c5_m5only = pq.read_table(wide_dir / "custom_5m.parquet")
    assert c5_m5only.column_names == ["symbol", "ts", "m5_only"]


def test_stage2b_build_custom_zero_talib_and_blind_branch_a_and_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yaml

    from data_layer import build as build_mod
    from data_layer import features as features_mod

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock = _make_stage2b_dirs(tmp_path)
    _write_table(
        make_raw_1m(symbols=("AUD_USD", "EUR_USD"), start="2020-06-30 22:00:00", n_minutes=60 * 6),
        raw_dir / "sample.parquet",
    )
    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)

    res1, code1 = build_mod.run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code1 == 0, res1.reason
    d5_path = wide_dir / "default_5m.parquet"
    d1_path = wide_dir / "default_1h.parquet"
    blind_path = duckdb_dir / "blind.duckdb"
    d5_before = (d5_path.stat().st_ino, d5_path.stat().st_mtime_ns, d5_path.stat().st_size)
    d1_before = (d1_path.stat().st_ino, d1_path.stat().st_mtime_ns, d1_path.stat().st_size)
    blind_before = (blind_path.stat().st_ino, blind_path.stat().st_mtime_ns)
    base_id_before = _read_id_strict(wide_dir / "BASE_BUILD_ID")
    build_id_before = _read_id_strict(wide_dir / "BUILD_ID")

    _write_stage2b_custom(
        ws_dir / "custom_features",
        "fast_feat",
        "    return pd.DataFrame({'fast_feat': df['mid_close'].to_numpy() * 3.0}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["fast_feat"],
        warmup_bars=0,
    )

    def _boom(*_a: object, **_kw: object) -> None:
        raise AssertionError("build-custom must NOT call validate_raw/aggregate/talib/build_default_features")

    monkeypatch.setattr(build_mod, "validate_raw", _boom)
    monkeypatch.setattr(build_mod, "build_default_features", _boom)
    monkeypatch.setattr(features_mod, "aggregate", _boom)
    monkeypatch.setattr(features_mod, "compute_entry", _boom)

    res2, code2 = build_mod.run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code2 == 0, res2.reason
    assert (d5_path.stat().st_ino, d5_path.stat().st_mtime_ns, d5_path.stat().st_size) == d5_before
    assert (d1_path.stat().st_ino, d1_path.stat().st_mtime_ns, d1_path.stat().st_size) == d1_before
    assert (blind_path.stat().st_ino, blind_path.stat().st_mtime_ns) == blind_before
    assert _read_id_strict(wide_dir / "BASE_BUILD_ID") == base_id_before
    assert _read_id_strict(wide_dir / "CUSTOM_BASE_BUILD_ID") == base_id_before
    assert _read_id_strict(wide_dir / "BUILD_ID") != build_id_before

    # Catalog metadata mismatch -> fast fail telling user to re-run build-base
    cat_path = ws_dir / "catalog.yaml"
    cat = yaml.safe_load(cat_path.read_text(encoding="utf-8"))
    orig_tree = cat["git_tree"]
    cat["git_tree"] = "b" * 40
    cat_path.write_text(yaml.safe_dump(cat, sort_keys=False), encoding="utf-8", newline="\n")
    res_bad_tree, code_bad_tree = build_mod.run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_bad_tree != 0
    assert res_bad_tree.reason is not None and "build-base" in res_bad_tree.reason

    # Symbols mismatch -> fast fail telling user to re-run build-base
    cat["git_tree"] = orig_tree
    cat["symbols"] = ["AUD_USD"]
    cat_path.write_text(yaml.safe_dump(cat, sort_keys=False), encoding="utf-8", newline="\n")
    res_bad_sym, code_bad_sym = build_mod.run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_bad_sym != 0
    assert res_bad_sym.reason is not None and "build-base" in res_bad_sym.reason


def test_stage2b_custom_inf_not_masked_and_preflight_preserves_old(tmp_path: Path) -> None:
    from data_layer.build import run_build_base, run_build_custom

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock = _make_stage2b_dirs(tmp_path)
    _write_table(
        make_raw_1m(symbols=("EUR_USD",), start="2025-01-02 00:00:00", n_minutes=60 * 3),
        raw_dir / "post.parquet",
    )
    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)

    res_ok, code_ok = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_ok == 0, res_ok.reason
    old_build_id = _read_id_strict(wide_dir / "BUILD_ID")

    # Add inf-producing custom feature -> must fail with feature+symbol, no 2025 leak, keep old BUILD_ID
    inf_body = (
        "    arr = df['mid_close'].to_numpy()\n"
        "    arr = arr / 0.0\n"
        "    return pd.DataFrame({'inf_feat': arr}, index=df.index)"
    )
    _write_stage2b_custom(
        ws_dir / "custom_features",
        "inf_feat",
        inf_body,
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["inf_feat"],
        warmup_bars=0,
    )
    res_inf, code_inf = run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_inf == 1
    assert res_inf.reason is not None
    assert "inf_feat" in res_inf.reason
    assert "EUR_USD" in res_inf.reason
    assert "2025-01-02" not in res_inf.reason
    assert _read_id_strict(wide_dir / "BUILD_ID") == old_build_id
    assert not list(wide_dir.glob("*.tmp"))


def test_stage2b_build_base_lock_and_git_guards_and_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from data_layer import build as build_mod
    from data_layer.duckdb_util import file_lock

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock = _make_stage2b_dirs(tmp_path)
    _write_table(
        make_raw_1m(symbols=("EUR_USD",), start="2020-06-30 22:00:00", n_minutes=60 * 3),
        raw_dir / "r.parquet",
    )
    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)

    # First good build
    res0, code0 = build_mod.run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code0 == 0, res0.reason
    old_bid = _read_id_strict(wide_dir / "BUILD_ID")

    # Lock contention -> fast fail exit 2, old BUILD_ID intact
    with file_lock(wide_dir / "build.lock"):
        res_lock, code_lock = build_mod.run_build_base(
            cfg,  # type: ignore[arg-type]
            repo_root=tmp_path,
            workspace_root=ws_dir,
            git_hash=_stage2b_fake_git_hash(),
            requirements_lock_path=req_lock,
        )
    assert code_lock == 2
    assert res_lock.reason is not None and "lock" in res_lock.reason.lower()
    assert _read_id_strict(wide_dir / "BUILD_ID") == old_bid

    # Non-git repo cwd -> exit 2
    res_nogit, code_nogit = build_mod.run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        requirements_lock_path=req_lock,
    )
    assert code_nogit == 2
    assert res_nogit.reason is not None

    # Write-phase failure -> deletes all 3 ID files, no fake BUILD_ID
    def _fail_default(*_a: object, **_kw: object) -> None:
        raise RuntimeError("boom during default write")

    monkeypatch.setattr(build_mod, "build_default_features", _fail_default)
    res_wf, code_wf = build_mod.run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_wf != 0
    assert not (wide_dir / "BASE_BUILD_ID").exists()
    assert not (wide_dir / "CUSTOM_BASE_BUILD_ID").exists()
    assert not (wide_dir / "BUILD_ID").exists()


def test_stage2b_cli_rejects_par_url_and_token(capsys: pytest.CaptureFixture[str]) -> None:
    from data_layer.cli import main

    for bad_flag in ("--par-url", "--token"):
        with pytest.raises(SystemExit, match="2"):
            main(["build-base", bad_flag, FAKE_NEW_URL])
        err = capsys.readouterr().err
        assert "objectstorage." not in err


@pytest.mark.parametrize(
    ("imports", "body"),
    [
        ("import pandas as pd\n", "    return df['mid_close'].rolling(6, *[None, True]).mean()"),
        ("import pandas as pd\n", "    return df['mid_close'].shift(*[-1])"),
        ("import pandas as pd\n", "    return df['mid_close'].diff(*[-1])"),
        ("import pandas as pd\n", "    return df['mid_close'].pct_change(*[-1])"),
        ("import pandas as pd\n", "    return df['mid_close'].fillna(*[None, 'bfill'])"),
        ("import numpy as np\n", "    return np.cumulative_sum(df['mid_close'].to_numpy())"),
        ("import numpy as np\n", "    return np.cumulative_prod(df['mid_close'].to_numpy())"),
        ("import numpy as np\n", "    return np.fliplr(df[['mid_close']].to_numpy())"),
        ("import numpy as np\n", "    return np.sort_complex(df['mid_close'].to_numpy())"),
    ],
)
def test_stage2b_audit_r1_gate1_starred_and_prefix_bans(imports: str, body: str) -> None:
    from data_layer.gates import check_gate1

    res = check_gate1(_make_stage2b_py(body, imports=imports))
    assert not res.ok
    assert res.failed_gate == "gate_1"


@pytest.mark.parametrize(
    ("imports", "body"),
    [
        ("import pandas as pd\n", "    return df['mid_close'].rolling(6, *[None, True]).mean()"),
        ("import pandas as pd\n", "    return df['mid_close'].ewm(*[6], adjust=False).mean()"),
        ("import pandas as pd\n", "    return df['mid_close'].shift(*[-1])"),
        ("import talib\n", "    return talib.SMA(df['mid_close'].to_numpy(), *[6])"),
    ],
)
def test_stage2b_audit_r1_gate2_rejects_starred(imports: str, body: str) -> None:
    import ast

    from data_layer.gates import _check_gate2_calls

    tree = ast.parse(_make_stage2b_py(body, imports=imports, periods=[6]))
    err = _check_gate2_calls(tree, warmup_bars=6, allowed_periods=frozenset({6}))
    assert err is not None
    assert "*" in err


# =============================================================================
# Stage 2c: Pure-Windows Gate 3/4 sandbox, check-feature CLI, and INV-L1
# =============================================================================


def _make_stage2c_dataset(tmp_path: Path) -> tuple[object, Path, Path, Path, Path, Path]:
    """Build a 2-symbol train/blind dataset with enough 1h & 5m bars for Gate 3/4."""
    from data_layer.build import run_build_base

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock = _make_stage2b_dirs(tmp_path)
    (ws_dir / "_drafts").mkdir(parents=True, exist_ok=True)
    # 7 days from 2020-06-29 00:00 -> 48h pre-train warmup + 120 1h train bars + 1440 5m train bars
    _write_table(
        make_raw_1m(symbols=("AUD_USD", "EUR_USD"), start="2020-06-29 00:00:00", n_minutes=60 * 168),
        raw_dir / "s2c.parquet",
    )
    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)
    res, code = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code == 0, res.reason
    return cfg, wide_dir, duckdb_dir, ws_dir, req_lock, raw_dir


def _assert_4key_json(res: object) -> dict[str, object]:
    d = res.to_dict()  # type: ignore[attr-defined]
    assert set(d.keys()) == {"status", "feature", "failed_gate", "reason"}
    raw = json.dumps(d, allow_nan=False, ensure_ascii=False)
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    return parsed


@pytest.mark.parametrize(
    ("name", "tf", "periods", "deps", "outputs", "warmup", "imports", "body"),
    [
        (
            "pos_m5_roc",
            "5m",
            [6],
            ["mid_close"],
            ["pos_m5_roc"],
            6,
            "import numpy as np\nimport pandas as pd\n",
            "    s = df['mid_close']\n"
            "    out = (s / s.shift(6)) - 1.0\n"
            "    return pd.DataFrame({'pos_m5_roc': out.to_numpy(dtype=np.float64)}, index=df.index)",
        ),
        (
            "pos_m5_ema_spread",
            "5m",
            [12],
            ["mid_close"],
            ["pos_m5_ema_spread"],
            0,
            "import numpy as np\nimport pandas as pd\n",
            "    s = df['mid_close']\n"
            "    ema = s.ewm(span=12, adjust=False).mean()\n"
            "    return pd.DataFrame({'pos_m5_ema_spread': (s - ema).to_numpy(dtype=np.float64)}, index=df.index)",
        ),
        (
            "pos_m5_rolling_z",
            "5m",
            [12],
            ["mid_close"],
            ["pos_m5_rolling_z"],
            12,
            "import numpy as np\nimport pandas as pd\n",
            "    s = df['mid_close']\n"
            "    mu = s.rolling(12).mean()\n"
            "    sd = s.rolling(12).std()\n"
            "    z = ((s - mu) / sd.replace(0.0, np.nan)).fillna(0.0)\n"
            "    return pd.DataFrame({'pos_m5_rolling_z': z.to_numpy(dtype=np.float64)}, index=df.index)",
        ),
        (
            "pos_m5_talib_rsi",
            "5m",
            [6],
            ["mid_close"],
            ["pos_m5_talib_rsi"],
            6,
            "import numpy as np\nimport pandas as pd\nimport talib\n",
            "    r = talib.RSI(df['mid_close'].to_numpy(dtype=np.float64), timeperiod=6)\n"
            "    return pd.DataFrame({'pos_m5_talib_rsi': np.ascontiguousarray(r, dtype=np.float64)}, index=df.index)",
        ),
        (
            "pos_m5_multi_out",
            "5m",
            [6],
            ["mid_high", "mid_low"],
            ["band_hi", "band_lo"],
            6,
            "import numpy as np\nimport pandas as pd\n",
            "    hi = df['mid_high'].rolling(6).max().to_numpy(dtype=np.float64)\n"
            "    lo = df['mid_low'].rolling(6).min().to_numpy(dtype=np.float64)\n"
            "    return pd.DataFrame({'band_hi': hi, 'band_lo': lo}, index=df.index)",
        ),
        (
            "pos_m5_dep_h1",
            "5m",
            [6],
            ["mid_close", "rsi_12_1h"],
            ["pos_m5_dep_h1"],
            0,
            "import numpy as np\nimport pandas as pd\n",
            "    v = df['mid_close'].to_numpy(dtype=np.float64) * "
            "(df['rsi_12_1h'].to_numpy(dtype=np.float64) / 100.0)\n"
            "    return pd.DataFrame({'pos_m5_dep_h1': v}, index=df.index)",
        ),
        (
            "pos_h1_range",
            "1h",
            [6],
            ["mid_high", "mid_low", "mid_close"],
            ["pos_h1_range"],
            0,
            "import numpy as np\nimport pandas as pd\n",
            "    val = (df['mid_high'] - df['mid_low']) / df['mid_close']\n"
            "    return pd.DataFrame({'pos_h1_range': val.to_numpy(dtype=np.float64)}, index=df.index)",
        ),
        (
            "pos_h1_ema_shift",
            "1h",
            [6],
            ["mid_close"],
            ["pos_h1_ema_shift"],
            1,
            "import numpy as np\nimport pandas as pd\n",
            "    ema = df['mid_close'].ewm(span=6, adjust=False).mean()\n"
            "    val = ema - ema.shift(1)\n"
            "    return pd.DataFrame({'pos_h1_ema_shift': val.to_numpy(dtype=np.float64)}, index=df.index)",
        ),
    ],
)
def test_stage2c_check_feature_eight_positive_cases(
    tmp_path: Path,
    name: str,
    tf: str,
    periods: list[int],
    deps: list[str],
    outputs: list[str],
    warmup: int,
    imports: str,
    body: str,
) -> None:
    from data_layer.gates import check_feature

    cfg, _wide_dir, _duckdb_dir, ws_dir, _req, _raw = _make_stage2c_dataset(tmp_path)
    drafts = ws_dir / "_drafts"
    custom = ws_dir / "custom_features"
    (drafts / f"{name}.md").write_text(
        _make_stage2b_md(name, timeframe=tf, periods=periods, depends_on=deps, outputs=outputs, warmup_bars=warmup),
        encoding="utf-8",
        newline="\n",
    )
    (drafts / f"{name}.py").write_text(
        _make_stage2b_py(
            body,
            name=name,
            timeframe=tf,
            periods=periods,
            depends_on=deps,
            outputs=outputs,
            warmup_bars=warmup,
            imports=imports,
        ),
        encoding="utf-8",
        newline="\n",
    )

    res, code = check_feature(
        name,
        cfg=cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
    )
    d = _assert_4key_json(res)
    assert code == 0, d
    assert d["status"] == "pass"
    assert d["failed_gate"] is None
    assert not (drafts / f"{name}.md").exists()
    assert not (drafts / f"{name}.py").exists()
    assert (custom / f"{name}.md").is_file()
    assert (custom / f"{name}.py").is_file()


@pytest.mark.parametrize(
    ("name", "warmup", "body", "expected_gate", "expected_code"),
    [
        (
            "neg_const",
            0,
            "    return pd.DataFrame({'neg_const': np.full(len(df), 1.0, dtype=np.float64)}, index=df.index)",
            "gate_3",
            1,
        ),
        (
            "neg_bool",
            0,
            "    return pd.DataFrame({'neg_bool': (df['mid_close'] > 1.0)}, index=df.index)",
            "gate_3",
            1,
        ),
        (
            "neg_float32",
            0,
            "    arr = df['mid_close'].to_numpy(dtype=np.float32)\n"
            "    return pd.DataFrame({'neg_float32': arr}, index=df.index)",
            "gate_3",
            1,
        ),
        (
            "neg_int64",
            0,
            "    arr = np.full(len(df), 1, dtype=np.int64)\n"
            "    return pd.DataFrame({'neg_int64': arr}, index=df.index)",
            "gate_3",
            1,
        ),
        (
            "neg_nullable_f64",
            0,
            "    s = pd.Series(df['mid_close'].to_numpy(dtype=np.float64), dtype='Float64', index=df.index)\n"
            "    return pd.DataFrame({'neg_nullable_f64': s}, index=df.index)",
            "gate_3",
            1,
        ),
        (
            "neg_nan_after_warmup",
            6,
            "    arr = df['mid_close'].to_numpy(dtype=np.float64).copy()\n"
            "    arr[10] = np.nan\n"
            "    return pd.DataFrame({'neg_nan_after_warmup': arr}, index=df.index)",
            "gate_3",
            1,
        ),
        (
            "neg_inf",
            0,
            "    arr = df['mid_close'].to_numpy(dtype=np.float64) / 0.0\n"
            "    return pd.DataFrame({'neg_inf': arr}, index=df.index)",
            "gate_3",
            1,
        ),
        (
            "neg_lookahead_z",
            0,
            "    s = df['mid_close']\n"
            "    z = (s - s.mean()) / s.std()\n"
            "    return pd.DataFrame({'neg_lookahead_z': z.to_numpy(dtype=np.float64)}, index=df.index)",
            "gate_4",
            1,
        ),
        (
            "neg_trunc_mismatch",
            0,
            "    arr = df['mid_close'].to_numpy(dtype=np.float64) + float(len(df)) * 0.001\n"
            "    return pd.DataFrame({'neg_trunc_mismatch': arr}, index=df.index)",
            "gate_4",
            1,
        ),
        (
            "neg_perturb_leak",
            0,
            "    arr = df['mid_close'].to_numpy(dtype=np.float64).copy()\n"
            "    arr[0] = arr[-1]\n"
            "    return pd.DataFrame({'neg_perturb_leak': arr}, index=df.index)",
            "gate_4",
            1,
        ),
        (
            "neg_insufficient",
            700,
            "    return pd.DataFrame({'neg_insufficient': df['mid_close'].to_numpy(dtype=np.float64)}, index=df.index)",
            "insufficient_sample",
            2,
        ),
        (
            "neg_blind_comment",
            0,
            "    # blind reference\n"
            "    v = df['mid_close'].to_numpy(dtype=np.float64)\n"
            "    return pd.DataFrame({'neg_blind_comment': v}, index=df.index)",
            "gate_1",
            1,
        ),
        (
            "neg_resample",
            0,
            "    return df.resample('1h').last()",
            "gate_1",
            1,
        ),
        (
            "neg_cow_trap",
            0,
            "    out = pd.DataFrame({'neg_cow_trap': np.zeros(len(df), dtype=np.float64)}, index=df.index)\n"
            "    out['neg_cow_trap'].iloc[:] = df['mid_close'].to_numpy(dtype=np.float64)\n"
            "    return out",
            "gate_3",
            1,
        ),
        (
            "neg_sysexit",
            0,
            "    raise SystemExit(0)",
            "gate_1",
            1,
        ),
    ],
)
def test_stage2c_check_feature_negative_cases_stay_in_drafts(
    tmp_path: Path,
    name: str,
    warmup: int,
    body: str,
    expected_gate: str,
    expected_code: int,
) -> None:
    from data_layer.gates import check_feature

    cfg, _wide_dir, _duckdb_dir, ws_dir, _req, _raw = _make_stage2c_dataset(tmp_path)
    drafts = ws_dir / "_drafts"
    custom = ws_dir / "custom_features"
    _write_stage2b_custom(
        drafts,
        name,
        body,
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=[name],
        warmup_bars=warmup,
    )

    res, code = check_feature(
        name,
        cfg=cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
    )
    d = _assert_4key_json(res)
    assert code == expected_code, d
    assert d["status"] == "fail"
    assert d["failed_gate"] == expected_gate
    assert (drafts / f"{name}.md").is_file()
    assert (drafts / f"{name}.py").is_file()
    assert not (custom / f"{name}.md").exists()
    assert not (custom / f"{name}.py").exists()


def test_stage2c_timeout_print_pollution_env_and_path_guards(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from data_layer.gates import _build_minimal_env, _run_gate3_gate4_sandbox, check_feature

    cfg, _wide_dir, _duckdb_dir, ws_dir, _req, _raw = _make_stage2c_dataset(tmp_path)
    drafts = ws_dir / "_drafts"
    custom = ws_dir / "custom_features"

    # 1. Gate 1 rejects while True and print(); sandbox worker also kills timeout and ignores print noise
    _write_stage2b_custom(
        drafts,
        "neg_timeout",
        "    while True:\n        pass",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["neg_timeout"],
        warmup_bars=0,
    )
    res_to_g1, code_to_g1 = check_feature(
        "neg_timeout",
        cfg=cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
    )
    assert code_to_g1 == 1
    assert _assert_4key_json(res_to_g1)["failed_gate"] == "gate_1"
    assert (drafts / "neg_timeout.py").is_file()

    sb_samples = [("EUR_USD", {"mid_close": np.linspace(1.0, 1.2, 200, dtype=np.float64)})]
    to_meta = {"name": "neg_timeout", "depends_on": ["mid_close"], "outputs": ["neg_timeout"], "warmup_bars": 0}
    t0 = time.monotonic()
    sb_to = _run_gate3_gate4_sandbox(
        (drafts / "neg_timeout.py").read_bytes(),
        to_meta,
        sb_samples,
        timeout_s=0.5,
    )
    assert (time.monotonic() - t0) < 5.0
    assert not sb_to.ok and sb_to.failed_gate == "gate_3"

    # 2. Gate 1 rejects print(), while sandbox worker ignores stdout pollution cleanly
    _write_stage2b_custom(
        drafts,
        "neg_print_g1",
        "    print('NOT VALID JSON {{{{', flush=True)\n"
        "    v = df['mid_close'].to_numpy(dtype=np.float64) * 2.0\n"
        "    return pd.DataFrame({'neg_print_g1': v}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["neg_print_g1"],
        warmup_bars=0,
    )
    res_pr_g1, code_pr_g1 = check_feature(
        "neg_print_g1",
        cfg=cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
    )
    assert code_pr_g1 == 1
    assert _assert_4key_json(res_pr_g1)["failed_gate"] == "gate_1"

    pr_meta = {"name": "neg_print_g1", "depends_on": ["mid_close"], "outputs": ["neg_print_g1"], "warmup_bars": 0}
    sb_pr = _run_gate3_gate4_sandbox(
        (drafts / "neg_print_g1.py").read_bytes(),
        pr_meta,
        sb_samples,
    )
    assert sb_pr.ok, sb_pr.reason

    # 3. Promote clean feature, then same-name file already in custom_features -> exit 2
    _write_stage2b_custom(
        drafts,
        "pos_clean_dup",
        "    v = df['mid_close'].to_numpy(dtype=np.float64) * 2.0\n"
        "    return pd.DataFrame({'pos_clean_dup': v}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["pos_clean_dup"],
        warmup_bars=0,
    )
    res_ok, code_ok = check_feature(
        "pos_clean_dup",
        cfg=cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
    )
    assert code_ok == 0, res_ok.reason
    assert _assert_4key_json(res_ok)["status"] == "pass"

    _write_stage2b_custom(
        drafts,
        "pos_clean_dup",
        "    v = df['mid_close'].to_numpy(dtype=np.float64) * 2.0\n"
        "    return pd.DataFrame({'pos_clean_dup': v}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["pos_clean_dup"],
        warmup_bars=0,
    )
    res_dup, code_dup = check_feature(
        "pos_clean_dup",
        cfg=cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
    )
    assert code_dup == 2
    assert _assert_4key_json(res_dup)["status"] == "fail"

    # 4. Output column collides with existing custom column -> exit 2
    _write_stage2b_custom(
        drafts,
        "col_clash",
        "    v = df['mid_close'].to_numpy(dtype=np.float64) * 3.0\n"
        "    return pd.DataFrame({'pos_clean_dup': v}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["pos_clean_dup"],
        warmup_bars=0,
    )
    res_cl, code_cl = check_feature(
        "col_clash",
        cfg=cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
    )
    assert code_cl == 2
    assert _assert_4key_json(res_cl)["status"] == "fail"

    # 5. minimal_env excludes QUANT_CONFIG and GEMINI_API_KEY
    monkeypatch.setenv("QUANT_CONFIG", str(tmp_path / "secret_cfg.yml"))
    monkeypatch.setenv("GEMINI_API_KEY", "fake_gemini_secret_key")
    env = _build_minimal_env(tmp_path / "sb_tmp")
    assert "QUANT_CONFIG" not in env
    assert "GEMINI_API_KEY" not in env
    assert env["OPENBLAS_NUM_THREADS"] == "1"
    assert env["OMP_NUM_THREADS"] == "1"
    assert env["MKL_NUM_THREADS"] == "1"
    assert env["NUMEXPR_NUM_THREADS"] == "1"
    assert env["PYTHONUTF8"] == "1"
    assert env["PYTHONNOUSERSITE"] == "1"

    # 6. Symlink and NTFS junction in _drafts/ -> exit 2
    real_dir = tmp_path / "real_src_feat"
    real_dir.mkdir()
    rmd, rpy = _write_stage2b_custom(
        real_dir,
        "sym_feat",
        "    return pd.DataFrame({'sym_feat': df['mid_close'].to_numpy(dtype=np.float64)}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["sym_feat"],
        warmup_bars=0,
    )
    (drafts / "sym_feat.md").symlink_to(rmd)
    (drafts / "sym_feat.py").write_text(rpy.read_text(encoding="utf-8"), encoding="utf-8", newline="\n")
    res_sym, code_sym = check_feature(
        "sym_feat",
        cfg=cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
    )
    assert code_sym == 2
    assert "symlink" in res_sym.reason.lower()

    junc_ws = tmp_path / "junc_ws"
    junc_ws.mkdir()
    _winapi.CreateJunction(str(drafts), str(junc_ws / "_drafts"))
    (junc_ws / "custom_features").mkdir()
    res_junc, code_junc = check_feature(
        "neg_timeout",
        cfg=cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=junc_ws,
    )
    assert code_junc == 2
    assert "junction" in res_junc.reason.lower()
    assert custom.is_dir()


@pytest.mark.parametrize("bad_name", ["0x1f", "on", "con", "nul", "com1", "../bad", "Foo"])
def test_stage2c_check_feature_bad_names_and_cli_flags(
    bad_name: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from data_layer.cli import main

    exit_code = main(["check-feature", bad_name])
    assert exit_code == 2
    out = capsys.readouterr().out
    parsed = json.loads(out)
    assert set(parsed.keys()) == {"status", "feature", "failed_gate", "reason"}
    assert parsed["status"] == "fail"

    for bad_flag in ("--par-url", "--token", "--workspace-root"):
        with pytest.raises(SystemExit, match="2"):
            main(["check-feature", "ok_feat", bad_flag, FAKE_NEW_URL])
        err = capsys.readouterr().err
        assert "objectstorage." not in err


def test_stage2c_inv_l1_build_custom_preserves_default_and_old_cols_bit_equal(tmp_path: Path) -> None:
    """INV-L1: adding 1 5m + 1 1h custom feature and running only build-custom preserves default_* bit-for-bit."""
    from data_layer.build import run_build_custom
    from data_layer.duckdb_util import open_duckdb

    cfg, wide_dir, duckdb_dir, ws_dir, req_lock, _raw = _make_stage2c_dataset(tmp_path)
    d5_path = wide_dir / "default_5m.parquet"
    d1_path = wide_dir / "default_1h.parquet"
    blind_path = duckdb_dir / "blind.duckdb"
    train_path = duckdb_dir / "train.duckdb"

    d5_before = (d5_path.stat().st_ino, d5_path.stat().st_mtime_ns, d5_path.stat().st_size)
    d1_before = (d1_path.stat().st_ino, d1_path.stat().st_mtime_ns, d1_path.stat().st_size)
    blind_before = (blind_path.stat().st_ino, blind_path.stat().st_mtime_ns)
    base_id_before = _read_id_strict(wide_dir / "BASE_BUILD_ID")
    build_id_before = _read_id_strict(wide_dir / "BUILD_ID")

    with open_duckdb(database=train_path, read_only=True) as con:
        old_5m = con.sql("SELECT * FROM features_5m ORDER BY symbol, ts").to_arrow_table()
        old_1h = con.sql("SELECT * FROM features_1h ORDER BY symbol, ts").to_arrow_table()

    assert old_5m.num_rows > 0 and old_5m.num_columns > 0
    assert old_1h.num_rows > 0 and old_1h.num_columns > 0

    _write_stage2b_custom(
        ws_dir / "custom_features",
        "inv_m5",
        "    return pd.DataFrame({'inv_m5': df['mid_close'].to_numpy(dtype=np.float64) * 1.5}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["inv_m5"],
        warmup_bars=0,
    )
    _write_stage2b_custom(
        ws_dir / "custom_features",
        "inv_h1",
        "    return pd.DataFrame({'inv_h1': df['mid_close'].to_numpy(dtype=np.float64) * 2.5}, index=df.index)",
        timeframe="1h",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["inv_h1"],
        warmup_bars=0,
    )

    res, code = run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code == 0, res.reason

    assert (d5_path.stat().st_ino, d5_path.stat().st_mtime_ns, d5_path.stat().st_size) == d5_before
    assert (d1_path.stat().st_ino, d1_path.stat().st_mtime_ns, d1_path.stat().st_size) == d1_before
    assert (blind_path.stat().st_ino, blind_path.stat().st_mtime_ns) == blind_before
    assert _read_id_strict(wide_dir / "BASE_BUILD_ID") == base_id_before
    assert _read_id_strict(wide_dir / "CUSTOM_BASE_BUILD_ID") == base_id_before
    assert _read_id_strict(wide_dir / "BUILD_ID") != build_id_before

    with open_duckdb(database=train_path, read_only=True) as con:
        new_5m = con.sql("SELECT * FROM features_5m ORDER BY symbol, ts").to_arrow_table()
        new_1h = con.sql("SELECT * FROM features_1h ORDER BY symbol, ts").to_arrow_table()

    assert new_5m.num_rows == old_5m.num_rows
    assert new_1h.num_rows == old_1h.num_rows
    assert "inv_m5" in new_5m.column_names
    assert "inv_h1_1h" in new_5m.column_names
    assert "inv_h1" in new_1h.column_names

    def _assert_tables_bit_equal(label: str, old_tbl: pa.Table, new_tbl: pa.Table) -> None:
        for col in old_tbl.column_names:
            o_arr = old_tbl.column(col).combine_chunks()
            n_arr = new_tbl.column(col).combine_chunks()
            if pa.types.is_float64(o_arr.type):
                o_null = o_arr.is_null().to_numpy(zero_copy_only=False)
                n_null = n_arr.is_null().to_numpy(zero_copy_only=False)
                assert np.array_equal(o_null, n_null), f"INV-L1 null mask failed on {label}.{col}"
                o_bits = np.asarray(o_arr.to_numpy(zero_copy_only=False), dtype=np.float64).view(np.uint64)
                n_bits = np.asarray(n_arr.to_numpy(zero_copy_only=False), dtype=np.float64).view(np.uint64)
                fin = ~o_null
                assert np.array_equal(o_bits[fin], n_bits[fin]), f"INV-L1 uint64 bit-equal failed on {label}.{col}"
            else:
                assert o_arr.equals(n_arr), f"INV-L1 equal failed on {label}.{col}"

    for tbl_name, old_tbl, new_tbl in (("features_5m", old_5m, new_5m), ("features_1h", old_1h, new_1h)):
        _assert_tables_bit_equal(tbl_name, old_tbl, new_tbl)

    # Confirm uint64 check distinguishes -0.0 and +0.0
    neg_zero = pa.array([-0.0], type=pa.float64())
    pos_zero = pa.array([0.0], type=pa.float64())
    assert neg_zero.equals(pos_zero)
    assert not np.array_equal(
        np.asarray(neg_zero.to_numpy(zero_copy_only=False), dtype=np.float64).view(np.uint64),
        np.asarray(pos_zero.to_numpy(zero_copy_only=False), dtype=np.float64).view(np.uint64),
    )

    # Second consecutive append round verifies multi-round INV-L1 and blind.duckdb metadata sync
    _write_stage2b_custom(
        ws_dir / "custom_features",
        "inv_m5_r2",
        "    return pd.DataFrame({'inv_m5_r2': df['mid_close'].to_numpy(dtype=np.float64) * 4.5}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["inv_m5_r2"],
        warmup_bars=0,
    )
    res_r2, code_r2 = run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_r2 == 0, res_r2.reason
    assert (blind_path.stat().st_ino, blind_path.stat().st_mtime_ns) == blind_before
    with open_duckdb(database=train_path, read_only=True) as con:
        r2_5m = con.sql("SELECT * FROM features_5m ORDER BY symbol, ts").to_arrow_table()
    assert "inv_m5_r2" in r2_5m.column_names
    _assert_tables_bit_equal("features_5m_r2", new_5m, r2_5m)
    with open_duckdb(database=blind_path, read_only=True) as con:
        blind_cols_5m = [str(r[0]) for r in con.execute("DESCRIBE features_5m").fetchall()]
        blind_cols_1h = [str(r[0]) for r in con.execute("DESCRIBE features_1h").fetchall()]
    assert "inv_m5" in blind_cols_5m
    assert "inv_m5_r2" in blind_cols_5m
    assert "inv_h1_1h" in blind_cols_5m
    assert "inv_h1" in blind_cols_1h

    print(
        f"INV-L1 verified: features_5m={old_5m.num_columns}cols/{old_5m.num_rows}rows, "
        f"features_1h={old_1h.num_columns}cols/{old_1h.num_rows}rows"
    )


def test_stage2c_build_custom_only_reruns_gate1_gate2(tmp_path: Path) -> None:
    """build-custom rejects Gate 1 violations but allows Gate-3-only violations (e.g. constant column)."""
    from data_layer.build import run_build_custom

    cfg, _wide_dir, _duckdb_dir, ws_dir, req_lock, _raw = _make_stage2c_dataset(tmp_path)
    custom = ws_dir / "custom_features"

    # Constant column (Gate 3 violation only, passes Gate 1/2) -> build-custom succeeds
    _write_stage2b_custom(
        custom,
        "const_ok_bc",
        "    return pd.DataFrame({'const_ok_bc': np.full(len(df), 5.0, dtype=np.float64)}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["const_ok_bc"],
        warmup_bars=0,
    )
    res_c, code_c = run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_c == 0, res_c.reason

    # Gate 1 violation -> build-custom fails
    _write_stage2b_custom(
        custom,
        "bad_g1_bc",
        "    # blind mention\n"
        "    return pd.DataFrame({'bad_g1_bc': df['mid_close'].to_numpy(dtype=np.float64)}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["bad_g1_bc"],
        warmup_bars=0,
    )
    res_g1, code_g1 = run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_g1 == 1
    assert res_g1.reason is not None and "gate_1" in res_g1.reason


# =============================================================================
# layer1-v1.1 security and reliability hardening regression tests
# =============================================================================


@pytest.mark.parametrize(
    ("imports", "body"),
    [
        ("from numpy.f2py import os\n", "    return df"),
        ("import numpy as np\n", "    return fp.subprocess.run(['x'])"),
        ("import pandas as pd\n", "    return pd.core.generic.pickle"),
        ("import numpy as np\n", "    arr = df['mid_close'].to_numpy()\n    arr.dump('x')\n    return df"),
        ("import talib.func\n", "    return df"),
        ("import talib.stream\n", "    return df"),
        ("import pandas.io\n", "    return df"),
        (
            "import talib\n",
            "    t = talib\n    return t.SMA(df['mid_close'].to_numpy(), timeperiod=6)",
        ),
        ("import numpy as np\n", "    return np.add.accumulate(df['mid_close'].to_numpy())"),
        ("import pandas as pd\n", "    return df['mid_close'].transform('cumsum')"),
        ("import numpy as np\n", "    return np.arange(len(df))"),
        ("import pandas as pd\n", "    for i in range(3):\n        x = i\n    return df"),
        ("import pandas as pd\n", "    while False:\n        pass\n    return df"),
        ("import numpy as np\n", "    return df.to_numpy()[::-1, 0]"),
        ("import pandas as pd\n", "    return df.gi_frame"),
        ("import pandas as pd\n", "    return df.cr_frame"),
        ("import pandas as pd\n", "    return df.ag_frame"),
        ("import pandas as pd\n", "    return df.f_builtins"),
        ("import pandas as pd\n", "    return df.f_globals"),
        ("import pandas as pd\n", "    return df.f_back"),
        ("import pandas as pd\n", "    d = {'k': len}\n    return d['k'](df)"),
        ("import pandas as pd\n", "    d = {'k': len}\n    f = d['k']\n    return f(df)"),
        ("import pandas as pd\n", "    print(df)\n    return df"),
        ("import pandas as pd\n", "    return df['mid_close'].fillna(0.0, 'bfill')"),
        ("import pandas as pd\n", "    return df['mid_close'].diff(*[-1])"),
    ],
)
def test_v11_gate1_bypass_matrix_rejected(imports: str, body: str) -> None:
    from data_layer.gates import check_gate1

    res = check_gate1(_make_stage2b_py(body, imports=imports))
    assert not res.ok, f"expected Gate 1 rejection for: {imports} / {body}"
    assert res.failed_gate == "gate_1"


def test_v11_gate1_allows_harmless_diff() -> None:
    from data_layer.gates import check_gate1

    py_df = _make_stage2b_py(
        "    return pd.DataFrame({'demo_feat': df['mid_close'].diff(1)}, index=df.index)",
        periods=[6],
        warmup_bars=1,
    )
    assert check_gate1(py_df).ok

    py_np = _make_stage2b_py(
        "    arr = df['mid_close'].to_numpy()\n"
        "    d = np.diff(arr)\n"
        "    return pd.DataFrame({'demo_feat': d}, index=df.index)",
        periods=[6],
        warmup_bars=1,
    )
    assert check_gate1(py_np).ok


def test_v11_gate2_hardening(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from data_layer import gates
    from data_layer.talib_registry import all_column_names

    talib_cols = frozenset(all_column_names())
    md = _make_stage2b_md(periods=[6], warmup_bars=6)

    # talib.SMA(x) missing explicit timeperiod
    r_missing = gates.check_gate2(
        md,
        _make_stage2b_py(
            "    return talib.SMA(df['mid_close'].to_numpy())",
            imports="import talib\n",
            periods=[6],
            warmup_bars=6,
        ),
        feature_name="demo_feat",
        existing_talib_cols=talib_cols,
    )
    assert not r_missing.ok and r_missing.failed_gate == "gate_2"

    # _talib_sig_params returning None fails closed
    monkeypatch.setattr(gates, "_talib_sig_params", lambda _fn: None)
    r_fail_closed = gates.check_gate2(
        md,
        _make_stage2b_py(
            "    return talib.SMA(df['mid_close'].to_numpy(), timeperiod=6)",
            imports="import talib\n",
            periods=[6],
            warmup_bars=6,
        ),
        feature_name="demo_feat",
        existing_talib_cols=talib_cols,
    )
    assert not r_fail_closed.ok and r_fail_closed.failed_gate == "gate_2"
    monkeypatch.undo()

    # ewm(min_periods=...) and ewm(ignore_na=...) rejected
    for kw in ("min_periods=1", "ignore_na=True"):
        r_ewm = gates.check_gate2(
            md,
            _make_stage2b_py(
                f"    return df['mid_close'].ewm(span=6, adjust=False, {kw}).mean()",
                periods=[6],
                warmup_bars=6,
            ),
            feature_name="demo_feat",
            existing_talib_cols=talib_cols,
        )
        assert not r_ewm.ok and r_ewm.failed_gate == "gate_2"

    # fillna positional method rejected
    r_fill = gates.check_gate2(
        md,
        _make_stage2b_py("    return df['mid_close'].fillna(0.0, 'bfill')", periods=[6], warmup_bars=6),
        feature_name="demo_feat",
        existing_talib_cols=talib_cols,
    )
    assert not r_fill.ok and r_fill.failed_gate == "gate_2"

    # Module shape checks: extra global, helper def, class, compute default arg
    bad_shapes = [
        "CACHE = {}\n" + _make_stage2b_py("    return df", periods=[6], warmup_bars=6),
        "def helper(x):\n    return x\n" + _make_stage2b_py("    return df", periods=[6], warmup_bars=6),
        "class Helper:\n    pass\n" + _make_stage2b_py("    return df", periods=[6], warmup_bars=6),
        _make_stage2b_py("    return df", periods=[6], warmup_bars=6).replace(
            "def compute(df):", "def compute(df, k=1):"
        ),
    ]
    for bad_py in bad_shapes:
        r_shape = gates.check_gate2(md, bad_py, feature_name="demo_feat", existing_talib_cols=talib_cols)
        assert not r_shape.ok

    # Non-UTF-8 custom file raises GateValidationError
    cf_dir = tmp_path / "cf_bad_utf8"
    cf_dir.mkdir()
    (cf_dir / "bad_enc.md").write_text(
        _make_stage2b_md("bad_enc", periods=[6], warmup_bars=0), encoding="utf-8", newline="\n"
    )
    (cf_dir / "bad_enc.py").write_bytes(b"\xff\xfe\x00\x00")
    with pytest.raises(gates.GateValidationError, match="UTF-8"):
        gates.validate_custom_features_dir(cf_dir, existing_talib_cols=talib_cols)


def test_v11_validate_custom_dir_rejects_pycache_junction(tmp_path: Path) -> None:
    from data_layer.gates import GateValidationError, validate_custom_features_dir
    from data_layer.talib_registry import all_column_names

    real_cache = tmp_path / "real_cache"
    real_cache.mkdir()
    cf_dir = tmp_path / "cf_junc"
    cf_dir.mkdir()
    _winapi.CreateJunction(str(real_cache), str(cf_dir / "__pycache__"))
    with pytest.raises(GateValidationError, match="junction"):
        validate_custom_features_dir(cf_dir, existing_talib_cols=frozenset(all_column_names()))


def test_v11_gate4_even_odd_pair_lookahead_rejected_and_ema_rsi_pass(tmp_path: Path) -> None:
    from data_layer.gates import check_feature

    cfg, _wide_dir, _duckdb_dir, ws_dir, _req, _raw = _make_stage2c_dataset(tmp_path)
    drafts = ws_dir / "_drafts"

    # Even/odd adjacent pair lookahead -> caught by deterministic adjacent even/odd cuts
    _write_stage2b_custom(
        drafts,
        "neg_pair_la",
        "    arr = df['mid_close'].to_numpy(dtype=np.float64).copy()\n"
        "    arr[0::2] = df['mid_close'].shift(-1).fillna(0.0).to_numpy(dtype=np.float64)[0::2]\n"
        "    return pd.DataFrame({'neg_pair_la': arr}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["neg_pair_la"],
        warmup_bars=0,
    )
    res_pair_g1, code_pair_g1 = check_feature(
        "neg_pair_la", cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
    )
    assert code_pair_g1 == 1 and res_pair_g1.failed_gate == "gate_1"

    # Pure parity branch lookahead that passes Gate 1 -> MUST be rejected at Gate 4
    _write_stage2b_custom(
        drafts,
        "neg_parity_g4",
        "    arr = df['mid_close'].to_numpy(dtype=np.float64).copy()\n"
        "    arr = arr + (0.001 if (len(df) % 2 == 0) else -0.001)\n"
        "    return pd.DataFrame({'neg_parity_g4': arr}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["neg_parity_g4"],
        warmup_bars=0,
    )
    res_parity, code_parity = check_feature(
        "neg_parity_g4", cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
    )
    assert code_parity == 1 and res_parity.failed_gate == "gate_4"

    # Direct slice-based even/odd swap passes Gate 1 -> MUST be rejected at Gate 4
    _write_stage2b_custom(
        drafts,
        "neg_swap_g4",
        "    raw = df['mid_close'].to_numpy(dtype=np.float64)\n"
        "    out = raw.copy()\n"
        "    m = len(raw) - (len(raw) % 2)\n"
        "    out[:m:2] = raw[1:m:2]\n"
        "    return pd.DataFrame({'neg_swap_g4': out}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["neg_swap_g4"],
        warmup_bars=0,
    )
    res_swap, code_swap = check_feature(
        "neg_swap_g4", cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
    )
    assert code_swap == 1 and res_swap.failed_gate == "gate_4"

    # Valid EMA and talib.RSI pass cleanly (no false-positive left-end mismatch)
    _write_stage2b_custom(
        drafts,
        "pos_ema_ok",
        "    ema = df['mid_close'].ewm(span=6, adjust=False).mean().to_numpy(dtype=np.float64)\n"
        "    return pd.DataFrame({'pos_ema_ok': ema}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["pos_ema_ok"],
        warmup_bars=0,
    )
    res_ema, code_ema = check_feature(
        "pos_ema_ok", cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
    )
    assert code_ema == 0, res_ema.reason

    (drafts / "pos_rsi_ok.md").write_text(
        _make_stage2b_md("pos_rsi_ok", timeframe="5m", periods=[6], warmup_bars=6),
        encoding="utf-8",
        newline="\n",
    )
    (drafts / "pos_rsi_ok.py").write_text(
        _make_stage2b_py(
            "    r = talib.RSI(df['mid_close'].to_numpy(dtype=np.float64), timeperiod=6)\n"
            "    return pd.DataFrame({'pos_rsi_ok': np.ascontiguousarray(r, dtype=np.float64)}, index=df.index)",
            name="pos_rsi_ok",
            timeframe="5m",
            periods=[6],
            warmup_bars=6,
            imports="import numpy as np\nimport pandas as pd\nimport talib\n",
        ),
        encoding="utf-8",
        newline="\n",
    )
    res_rsi, code_rsi = check_feature(
        "pos_rsi_ok", cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
    )
    assert code_rsi == 0, res_rsi.reason


def test_v11_build_custom_subprocess_isolation_causal_timeout_print_env_and_all_null(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from data_layer.build import run_build_base, run_build_custom
    from data_layer.features import CustomFeatureSpec, FeatureError, build_custom_features

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock = _make_stage2b_dirs(tmp_path)
    _write_table(
        make_raw_1m(symbols=("EUR_USD",), start="2025-01-02 00:00:00", n_minutes=60 * 12),
        raw_dir / "post.parquet",
    )
    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)
    res0, code0 = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code0 == 0, res0.reason

    d5 = wide_dir / "default_5m.parquet"
    d1 = wide_dir / "default_1h.parquet"

    # 1. Full-length len(df) > N lookahead branch caught in build_custom_features
    la_py = tmp_path / "la_feat.py"
    la_src = _make_stage2b_py(
        "    arr = df['mid_close'].to_numpy(dtype=np.float64).copy()\n"
        "    if len(df) > 100:\n"
        "        arr[0] = arr[-1]\n"
        "    return pd.DataFrame({'la_feat': arr}, index=df.index)",
        name="la_feat",
        periods=[6],
        warmup_bars=0,
    )
    la_bytes = la_src.encode("utf-8")
    la_py.write_bytes(la_bytes)
    la_spec = CustomFeatureSpec(
        name="la_feat",
        timeframe="5m",
        periods=(6,),
        depends_on=("mid_close",),
        outputs=("la_feat",),
        warmup_bars=0,
        note="n/a",
        py_path=la_py,
        md_path=la_py,
        py_bytes=la_bytes,
    )
    with pytest.raises(FeatureError, match="CausalLeakError"):
        build_custom_features(d5, d1, ["EUR_USD"], [la_spec], wide_parquet_dir=wide_dir)

    # 2. Timeout killed quickly
    to_py = tmp_path / "to_feat.py"
    to_bytes = _make_stage2b_py(
        "    while True:\n        pass", name="to_feat", periods=[6], warmup_bars=0
    ).encode("utf-8")
    to_py.write_bytes(to_bytes)
    to_spec = CustomFeatureSpec(
        name="to_feat",
        timeframe="5m",
        periods=(6,),
        depends_on=("mid_close",),
        outputs=("to_feat",),
        warmup_bars=0,
        note="n/a",
        py_path=to_py,
        md_path=to_py,
        py_bytes=to_bytes,
    )
    t0 = time.monotonic()
    with pytest.raises(FeatureError, match="timed out"):
        build_custom_features(d5, d1, ["EUR_USD"], [to_spec], wide_parquet_dir=wide_dir, custom_timeout_s=0.5)
    assert (time.monotonic() - t0) < 5.0

    # 3. print(df.tail(3)) does not leak 2025+ data or corrupt single-line 7-key JSON; QUANT_CONFIG invisible
    monkeypatch.setenv("QUANT_CONFIG", str(tmp_path / "secret_cfg.yml"))
    pr_py = tmp_path / "pr_feat.py"
    pr_bytes = _make_stage2b_py(
        "    import os\n"
        "    print('PRINT_LEAK_SENTINEL_2025', df.tail(3), flush=True)\n"
        "    v = df['mid_close'].to_numpy(dtype=np.float64)\n"
        "    if 'QUANT_CONFIG' in os.environ:\n"
        "        raise RuntimeError('env leaked')\n"
        "    return pd.DataFrame({'pr_feat': v}, index=df.index)",
        name="pr_feat",
        periods=[6],
        warmup_bars=0,
    ).encode("utf-8")
    pr_py.write_bytes(pr_bytes)
    pr_spec = CustomFeatureSpec(
        name="pr_feat",
        timeframe="5m",
        periods=(6,),
        depends_on=("mid_close",),
        outputs=("pr_feat",),
        warmup_bars=0,
        note="n/a",
        py_path=pr_py,
        md_path=pr_py,
        py_bytes=pr_bytes,
    )
    pr_res = build_custom_features(d5, d1, ["EUR_USD"], [pr_spec], wide_parquet_dir=wide_dir)
    assert pr_res.rows_5m > 0
    captured = capsys.readouterr()
    assert "PRINT_LEAK_SENTINEL_2025" not in captured.out
    assert "PRINT_LEAK_SENTINEL_2025" not in captured.err
    monkeypatch.delenv("QUANT_CONFIG", raising=False)

    # 4. All-NULL custom column succeeds with non-blocking custom_all_null warning
    _write_stage2b_custom(
        ws_dir / "custom_features",
        "null_feat",
        "    return pd.DataFrame({'null_feat': np.full(len(df), np.nan, dtype=np.float64)}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["null_feat"],
        warmup_bars=0,
    )
    res_null, code_null = run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_null == 0, res_null.reason
    assert any(w.get("code") == "custom_all_null" and w.get("column") == "null_feat" for w in res_null.warnings)
    line = json.dumps(res_null.to_dict(), allow_nan=False, ensure_ascii=True)
    assert "\n" not in line and len(json.loads(line)) == 7


def test_v11_pure_nan_volume_and_raw_filename_redaction(tmp_path: Path) -> None:
    from data_layer.aggregate import aggregate
    from data_layer.validate_raw import RawValidationError, validate_raw

    # Pure NaN volume with no None (both mixed finite and pure-NaN files)
    tbl = make_raw_1m(symbols=("EUR_USD",), start="2020-06-01 00:00:00", n_minutes=10)
    tbl_mix = _mutate_col(tbl, "volume", [float("nan")] * 5 + [1.0, 2.0, 3.0, 4.0, 5.0])
    p_mix = _write_table(tbl_mix, tmp_path / "nan_mix.parquet")
    assert validate_raw([p_mix]).total_rows == 10
    agg_mix = aggregate([p_mix], "5m")
    assert agg_mix.column("volume")[0].as_py() == 0.0
    assert agg_mix.column("volume")[1].as_py() == 15.0

    tbl_all = _mutate_col(tbl, "volume", [float("nan")] * 10)
    p_all = _write_table(tbl_all, tmp_path / "nan_all.parquet")
    assert validate_raw([p_all]).total_rows == 10
    agg_all = aggregate([p_all], "5m")
    assert agg_all.column("volume").to_pylist() == [0.0, 0.0]

    # Error message must NOT echo raw filename containing month
    bad_tbl = _mutate_col(tbl, "volume", [-1.0] + [1.0] * 9)
    p_month = _write_table(bad_tbl, tmp_path / "2025_03_eur.parquet")
    with pytest.raises(RawValidationError, match="raw_file\\[0\\]") as exc_info:
        validate_raw([p_month])
    assert "2025_03_eur.parquet" not in str(exc_info.value)


def test_v11_base_build_id_changes_on_internal_mid_close_mutation(tmp_path: Path) -> None:
    from data_layer.build import run_build_base

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock = _make_stage2b_dirs(tmp_path)
    tbl = make_raw_1m(symbols=("EUR_USD",), start="2020-06-30 22:00:00", n_minutes=60 * 3)
    raw_file = raw_dir / "sample.parquet"
    _write_table(tbl, raw_file)
    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)

    res1, code1 = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code1 == 0, res1.reason

    mids = tbl.column("mid_close").to_pylist()
    mids[len(mids) // 2] += 0.0001
    # Keep high/low enclosing mid_close so validation still passes
    highs = tbl.column("mid_high").to_pylist()
    highs[len(mids) // 2] = max(highs[len(mids) // 2], mids[len(mids) // 2])
    tbl2 = _mutate_col(_mutate_col(tbl, "mid_close", mids), "mid_high", highs)
    _write_table(tbl2, raw_file)

    res2, code2 = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code2 == 0, res2.reason
    assert res2.base_build_id != res1.base_build_id
    assert res2.build_id != res1.build_id


def test_v11_toctou_no_pycache_and_concurrent_check_feature_collision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import concurrent.futures

    from data_layer import gates

    cfg, wide_dir, _duckdb_dir, ws_dir, _req, _raw = _make_stage2c_dataset(tmp_path)
    drafts = ws_dir / "_drafts"
    custom = ws_dir / "custom_features"

    # 1. TOCTOU rewrite of draft during Gate 3/4 must NOT pollute promoted custom_features/
    _write_stage2b_custom(
        drafts,
        "toctou_feat",
        "    return pd.DataFrame({'toctou_feat': df['mid_close'].to_numpy(dtype=np.float64) * 2.0}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["toctou_feat"],
        warmup_bars=0,
    )
    orig_bytes = (drafts / "toctou_feat.py").read_bytes()
    orig_sandbox = gates._run_gate3_gate4_sandbox

    def _mutate_during_sandbox(*args: object, **kwargs: object) -> gates.GateResult:
        out = orig_sandbox(*args, **kwargs)  # type: ignore[arg-type]
        (drafts / "toctou_feat.py").write_text("# MUTATED AFTER GATE 1/2\n", encoding="utf-8", newline="\n")
        return out

    monkeypatch.setattr(gates, "_run_gate3_gate4_sandbox", _mutate_during_sandbox)
    res_t, code_t = gates.check_feature(
        "toctou_feat", cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
    )
    assert code_t == 0, res_t.reason
    assert (custom / "toctou_feat.py").read_bytes() == orig_bytes
    assert not (custom / "__pycache__").exists()
    assert not (drafts / "__pycache__").exists()
    assert (wide_dir / "custom_promote.lock").exists()
    monkeypatch.undo()

    # 2. Concurrent check-feature targeting the same output column -> exactly 1 pass (0), 1 reject (2)
    for fname in ("race_a", "race_b"):
        _write_stage2b_custom(
            drafts,
            fname,
            "    return pd.DataFrame({'shared_race_col': df['mid_close'].to_numpy(dtype=np.float64) * 3.0}, "
            "index=df.index)",
            timeframe="5m",
            periods=[6],
            depends_on=["mid_close"],
            outputs=["shared_race_col"],
            warmup_bars=0,
        )

    def _run_one(name: str) -> tuple[gates.CheckFeatureResult, int]:
        return gates.check_feature(
            name, cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(_run_one, ("race_a", "race_b")))
    codes = sorted(code for _r, code in results)
    assert codes == [0, 2], results


def test_v11_two_symbol_sampling_rejects_only_long_eur_degenerate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from data_layer import gates
    from data_layer.build import run_build_base
    from data_layer.duckdb_util import open_duckdb

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock = _make_stage2b_dirs(tmp_path)
    (ws_dir / "_drafts").mkdir(parents=True, exist_ok=True)
    # AUD_USD crosses TRAIN_START and stays strictly shorter than EUR_USD
    t_aud = make_raw_1m(symbols=("AUD_USD",), start="2020-06-29 00:00:00", n_minutes=5 * 700, base_price=0.70)
    t_eur = make_raw_1m(symbols=("EUR_USD",), start="2020-06-29 00:00:00", n_minutes=5 * 1300, base_price=1.20)
    _write_table(pa.concat_tables([t_aud, t_eur]), raw_dir / "two_sym.parquet")
    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)
    res0, code0 = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code0 == 0, res0.reason

    with open_duckdb(database=duckdb_dir / "train.duckdb", read_only=True) as con:
        rows = con.execute("SELECT symbol, COUNT(*) FROM features_5m GROUP BY symbol ORDER BY symbol").fetchall()
    counts = {str(sym): int(cnt) for sym, cnt in rows}
    assert 0 < counts.get("AUD_USD", 0) < counts.get("EUR_USD", 0), counts

    seen_symbols: list[str] = []
    orig_sandbox = gates._run_gate3_gate4_sandbox

    def _spy_sandbox(py_bytes: bytes, meta: dict[str, object], samples: object, **kwargs: object) -> gates.GateResult:
        seen_symbols.extend(str(sym) for sym, _cols in samples)  # type: ignore[attr-defined]
        return orig_sandbox(py_bytes, meta, samples, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(gates, "_run_gate3_gate4_sandbox", _spy_sandbox)

    # Degenerate only on EUR_USD (mid_close > 1.0) -> Gate 3 MUST still reject it
    _write_stage2b_custom(
        ws_dir / "_drafts",
        "eur_deg",
        "    s = df['mid_close'].to_numpy(dtype=np.float64)\n"
        "    out = np.where(s > 1.0, 1.0, s)\n"
        "    return pd.DataFrame({'eur_deg': out}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["eur_deg"],
        warmup_bars=0,
    )
    res, code = gates.check_feature(
        "eur_deg", cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
    )
    assert seen_symbols == ["AUD_USD", "EUR_USD"]
    assert code == 1 and res.failed_gate == "gate_3"


def test_v11_config_hardening_redact_and_invalid_feature_par_url(tmp_path: Path) -> None:
    from data_layer.config import REPO_ROOT, OciConfig
    from data_layer.gates import check_feature

    # OciConfig repr hides par_url
    oci = OciConfig(par_url=FAKE_NEW_URL, backup_prefix="b/")
    assert "secret_token_456" not in repr(oci)
    assert "objectstorage" not in repr(oci)

    # redact() is case-insensitive and handles split HTTPSConnectionPool URL
    upper_url = FAKE_NEW_URL.replace("https://", "HTTPS://").replace("objectstorage", "OBJECTSTORAGE")
    assert "secret_token_456" not in redact(f"err {upper_url}", "")
    split_err = (
        "HTTPSConnectionPool(host='objectstorage.ap-sydney-1.oraclecloud.com', port=443): "
        "Max retries exceeded with url: /p/secret_split_tok/n/ns/b/bkt/o/x"
    )
    cleaned_split = redact(split_err, "")
    assert "secret_split_tok" not in cleaned_split
    assert "<REDACTED_PAR_URL>" in cleaned_split

    # check-feature <PAR_URL> never echoes URL in feature or reason
    res_bad, code_bad = check_feature(FAKE_NEW_URL)
    assert code_bad == 2
    assert res_bad.feature == "<invalid>"
    assert "secret_token_456" not in json.dumps(res_bad.to_dict())
    assert "objectstorage" not in json.dumps(res_bad.to_dict())

    # Overlapping / contained dirs rejected
    p = tmp_path / "config.yml"
    p.write_text(
        _valid_yaml(
            raw_dir="D:/qp_test/a",
            wide_dir="D:/qp_test/a/sub",
            duckdb_dir="D:/qp_test/c",
            blind_dir="D:/qp_test/d",
        ),
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(ConfigError, match="overlap"):
        load_config(p)

    # Repo-root overlap rejected
    p.write_text(
        _valid_yaml(raw_dir=(REPO_ROOT / "data_layer").as_posix()),
        encoding="utf-8",
        newline="\n",
    )
    with pytest.raises(ConfigError, match="repository root"):
        load_config(p)

    # UNC paths rejected (single-quoted in YAML so backslashes stay literal)
    for unc in (r"\\server\share\raw", "//server/share/raw"):
        p.write_text(
            _valid_yaml(raw_dir="__UNC__").replace('"__UNC__"', f"'{unc}'"),
            encoding="utf-8",
            newline="\n",
        )
        with pytest.raises(ConfigError, match="UNC"):
            load_config(p)

    # UTF-16 config rejected
    p.write_bytes(_valid_yaml().encode("utf-16"))
    with pytest.raises(ConfigError, match="UTF-8"):
        load_config(p)

    # Invalid YAML calendar date 2020-13-45 rejected
    p.write_text(_valid_yaml().replace('"quant_v4_backup/"', "2020-13-45"), encoding="utf-8", newline="\n")
    with pytest.raises(ConfigError, match="invalid YAML"):
        load_config(p)

    # conftest guard_quant_config also validates paths.* inside existing temp config.yml
    cfg_leak = tmp_path / "leak.yml"
    cfg_leak.write_text(_valid_yaml(raw_dir="D:/quant_data/raw_parquet"), encoding="utf-8", newline="\n")
    with pytest.raises(RuntimeError, match="RealHomeInTests"):
        guard_quant_config(str(cfg_leak), tmp_path)


def test_v11_open_duckdb_temp_directory_junction_rejected(tmp_path: Path) -> None:
    from data_layer.duckdb_util import open_duckdb

    real_dir = tmp_path / "real_tmp"
    real_dir.mkdir()
    junc_dir = tmp_path / "junc_tmp"
    _winapi.CreateJunction(str(real_dir), str(junc_dir))
    assert junc_dir.is_junction()
    with pytest.raises(ValueError, match="junction"):
        with open_duckdb(temp_directory=junc_dir):
            pass


def test_v11_file_lock_non_contention_oserror_and_bad_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import msvcrt

    from data_layer.duckdb_util import file_lock

    lock_path = tmp_path / "err.lock"
    for bad_t in (float("nan"), float("inf"), float("-inf"), -1.0, True):
        with pytest.raises(ValueError, match="timeout_s"):
            with file_lock(lock_path, timeout_s=bad_t):  # type: ignore[arg-type]
                pass

    calls = 0

    def _bad_fd(*_a: object) -> None:
        nonlocal calls
        calls += 1
        raise OSError(errno.EBADF, "bad file descriptor")

    monkeypatch.setattr(msvcrt, "locking", _bad_fd)
    t0 = time.monotonic()
    with pytest.raises(OSError, match="bad file descriptor"):
        with file_lock(lock_path, non_blocking=False, timeout_s=5.0):
            pass
    assert calls == 1
    assert (time.monotonic() - t0) < 0.5


def test_v11_build_base_span_guard_and_custom_failure_recovery(tmp_path: Path) -> None:
    from data_layer.build import run_build_base, run_build_custom

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock = _make_stage2b_dirs(tmp_path)
    raw_file = raw_dir / "span.parquet"
    # Good initial build
    _write_table(
        make_raw_1m(symbols=("EUR_USD",), start="2020-06-30 22:00:00", n_minutes=60 * 3),
        raw_file,
    )
    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)
    res0, code0 = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code0 == 0, res0.reason
    orig_bid = _read_id_strict(wide_dir / "BUILD_ID")

    # Less than 1 complete 1h bar -> rejected pre-delete with stage="aggregate"
    short_raw = tmp_path / "short_raw"
    short_raw.mkdir()
    _write_table(
        make_raw_1m(symbols=("EUR_USD",), start="2020-06-30 22:00:00", n_minutes=30),
        short_raw / "short.parquet",
    )
    short_cfg = _make_stage2b_cfg(short_raw, wide_dir, duckdb_dir, blind_rep_dir)
    res_short, code_short = run_build_base(
        short_cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_short == 1 and res_short.stage == "aggregate"
    assert _read_id_strict(wide_dir / "BUILD_ID") == orig_bid

    # Late custom failure keeps BASE_BUILD_ID and removes BUILD_ID; removing bad feature allows build-custom recovery
    _write_stage2b_custom(
        ws_dir / "custom_features",
        "bad_inf",
        "    return pd.DataFrame({'bad_inf': df['mid_close'].to_numpy() / 0.0}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["bad_inf"],
        warmup_bars=0,
    )
    res_fail, code_fail = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_fail == 1 and res_fail.stage == "custom"
    assert (wide_dir / "BASE_BUILD_ID").is_file()
    assert not (wide_dir / "BUILD_ID").exists()

    for p in (ws_dir / "custom_features").glob("bad_inf.*"):
        p.unlink()
    res_rec, code_rec = run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_rec == 0, res_rec.reason
    assert _read_id_strict(wide_dir / "BUILD_ID") == orig_bid


def test_v11_lock_cleanup_blind_repair_replace_fail_and_base_meta(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    from data_layer import build as build_mod
    from data_layer.duckdb_util import open_duckdb

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, req_lock = _make_stage2b_dirs(tmp_path)
    _write_table(
        make_raw_1m(symbols=("EUR_USD",), start="2020-06-30 22:00:00", n_minutes=60 * 3),
        raw_dir / "r.parquet",
    )
    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)
    res0, code0 = build_mod.run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code0 == 0, res0.reason

    # catalog.yaml has no &id anchor and matches base_meta.json
    cat_text = (ws_dir / "catalog.yaml").read_text(encoding="utf-8")
    assert "&id" not in cat_text
    base_meta_path = wide_dir / "base_meta.json"
    bmeta = json.loads(base_meta_path.read_text(encoding="utf-8"))
    assert bmeta["base_build_id"] == res0.base_build_id
    assert len(bmeta["raw_fingerprint_sha256"]) == 64

    # Corrupt raw_fingerprint_sha256 in base_meta.json -> build-custom fails fast
    bad_bmeta = dict(bmeta, raw_fingerprint_sha256="not_hex")
    base_meta_path.write_text(json.dumps(bad_bmeta), encoding="utf-8", newline="\n")
    res_bm, code_bm = build_mod.run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_bm == 2 and res_bm.reason is not None and "raw_fingerprint_sha256" in res_bm.reason
    base_meta_path.write_text(json.dumps(bmeta), encoding="utf-8", newline="\n")

    # Half-baked 0-byte blind.duckdb is atomically repaired on run_build_base
    blind_db = duckdb_dir / "blind.duckdb"
    blind_db.write_bytes(b"")
    res_rep, code_rep = build_mod.run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_rep == 0, res_rep.reason
    with open_duckdb(database=blind_db, read_only=True) as con:
        views = {
            str(r[0])
            for r in con.execute(
                "SELECT view_name FROM duckdb_views() WHERE NOT internal AND schema_name = 'main'"
            ).fetchall()
        }
    assert {"features_5m", "features_1h", "build_meta"} <= views

    # PermissionError during cleanup must NOT mask original failure or break 7-key JSON
    lock_held_during_cleanup: list[bool] = []
    orig_unlink = build_mod._unlink_best_effort

    def _spy_cleanup(targets: object, stream: object) -> None:
        from data_layer.duckdb_util import file_lock

        try:
            with file_lock(wide_dir / "build.lock", non_blocking=True):
                lock_held_during_cleanup.append(False)
        except TimeoutError:
            lock_held_during_cleanup.append(True)
        # Simulate PermissionError inside unlink without masking original error
        orig_unlink_method = Path.unlink

        def _perm_boom(self_p: Path, missing_ok: bool = False) -> None:
            if self_p.name == "BUILD_ID":
                raise PermissionError("locked")
            orig_unlink_method(self_p, missing_ok=missing_ok)

        monkeypatch.setattr(Path, "unlink", _perm_boom)
        try:
            orig_unlink(targets, stream)  # type: ignore[arg-type]
        finally:
            monkeypatch.setattr(Path, "unlink", orig_unlink_method)

    def _boom_default(*_a: object, **_kw: object) -> None:
        raise RuntimeError("original default boom")

    monkeypatch.setattr(build_mod, "_unlink_best_effort", _spy_cleanup)
    monkeypatch.setattr(build_mod, "build_default_features", _boom_default)
    res_cl, code_cl = build_mod.run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_cl == 1
    assert res_cl.reason is not None and "original default boom" in res_cl.reason
    assert lock_held_during_cleanup == [True]
    json.dumps(res_cl.to_dict(), allow_nan=False, ensure_ascii=True)
    monkeypatch.undo()

    # Rebuild cleanly, then simulate os.replace failure during build-custom commit -> BUILD_ID absent
    res_ok2, code_ok2 = build_mod.run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_ok2 == 0, res_ok2.reason

    def _replace_boom(_src: object, _dst: object) -> None:
        raise OSError("replace denied")

    monkeypatch.setattr(os, "replace", _replace_boom)
    res_rp, code_rp = build_mod.run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_rp == 2
    assert not (wide_dir / "BUILD_ID").exists()


def test_v11_check_feature_invalid_3id_matrix(tmp_path: Path) -> None:
    from data_layer.gates import check_feature

    cfg, wide_dir, _duckdb_dir, ws_dir, _req, _raw = _make_stage2c_dataset(tmp_path)
    drafts = ws_dir / "_drafts"
    _write_stage2b_custom(
        drafts,
        "id_check_feat",
        "    return pd.DataFrame({'id_check_feat': df['mid_close'].to_numpy(dtype=np.float64) * 2.0}, index=df.index)",
        timeframe="5m",
        periods=[6],
        depends_on=["mid_close"],
        outputs=["id_check_feat"],
        warmup_bars=0,
    )
    orig_base = (wide_dir / "BASE_BUILD_ID").read_bytes()
    orig_cbase = (wide_dir / "CUSTOM_BASE_BUILD_ID").read_bytes()
    orig_bid = (wide_dir / "BUILD_ID").read_bytes()

    bad_ids = [
        orig_bid + b"\r",
        orig_bid + b"\n",
        orig_bid + b"\t",
        orig_bid + b"a",
        orig_bid.upper(),
    ]
    for bad in bad_ids:
        (wide_dir / "BUILD_ID").write_bytes(bad)
        res, code = check_feature(
            "id_check_feat", cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
        )
        assert code == 2 and res.failed_gate == "internal_error"

    # Mismatched CUSTOM_BASE_BUILD_ID
    (wide_dir / "BUILD_ID").write_bytes(orig_bid)
    (wide_dir / "CUSTOM_BASE_BUILD_ID").write_bytes(b"0" * 12)
    res_cb, code_cb = check_feature(
        "id_check_feat", cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
    )
    assert code_cb == 2 and res_cb.failed_gate == "internal_error"

    # Mismatched build_meta (build_meta.build_id != BUILD_ID)
    from data_layer.duckdb_util import open_duckdb

    (wide_dir / "CUSTOM_BASE_BUILD_ID").write_bytes(orig_cbase)
    (wide_dir / "BASE_BUILD_ID").write_bytes(orig_base)
    (wide_dir / "BUILD_ID").write_bytes(orig_bid)
    with open_duckdb(database=_duckdb_dir / "train.duckdb", read_only=False) as con:
        con.execute("CREATE OR REPLACE VIEW build_meta AS SELECT 'deadbeef0000' AS build_id")
    res_mm, code_mm = check_feature(
        "id_check_feat", cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
    )
    assert code_mm == 2 and res_mm.failed_gate == "internal_error"
    assert res_mm.reason is not None and "build_meta" in res_mm.reason


def test_v11_real_temp_git_repo_dirty_guards(tmp_path: Path) -> None:
    from data_layer.build import run_build_base

    repo = tmp_path / "repo"
    (repo / "data_layer").mkdir(parents=True)
    (repo / "data_layer" / "__init__.py").write_text("", encoding="utf-8", newline="\n")
    req = repo / "requirements.lock"
    req.write_text("duckdb==2.0.1\n", encoding="utf-8", newline="\n")

    def _git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, encoding="utf-8")

    _git("init")
    _git("config", "user.email", "test@example.com")
    _git("config", "user.name", "Test User")
    _git("add", "data_layer/__init__.py", "requirements.lock")
    _git("commit", "-m", "init")

    raw_dir, wide_dir, duckdb_dir, blind_rep_dir, ws_dir, _old_req = _make_stage2b_dirs(tmp_path / "data")
    _write_table(
        make_raw_1m(symbols=("EUR_USD",), start="2020-06-30 22:00:00", n_minutes=60 * 3),
        raw_dir / "r.parquet",
    )
    cfg = _make_stage2b_cfg(raw_dir, wide_dir, duckdb_dir, blind_rep_dir)

    # Clean repo passes
    res_clean, code_clean = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=repo,
        workspace_root=ws_dir,
        requirements_lock_path=req,
    )
    assert code_clean == 0, res_clean.reason

    # Dirty data_layer/ rejected
    (repo / "data_layer" / "__init__.py").write_text("# dirty\n", encoding="utf-8", newline="\n")
    res_dl, code_dl = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=repo,
        workspace_root=ws_dir,
        requirements_lock_path=req,
    )
    assert code_dl == 2 and res_dl.reason is not None and "uncommitted" in res_dl.reason
    (repo / "data_layer" / "__init__.py").write_text("", encoding="utf-8", newline="\n")

    # Dirty requirements.lock rejected
    req.write_text("duckdb==2.0.1\n# dirty\n", encoding="utf-8", newline="\n")
    res_rq, code_rq = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=repo,
        workspace_root=ws_dir,
        requirements_lock_path=req,
    )
    assert code_rq == 2 and res_rq.reason is not None and "uncommitted" in res_rq.reason


def test_v11_cli_cp1252_emits_ascii_escaped_json() -> None:
    env = {"SYSTEMROOT": "C:\\Windows", "PYTHONIOENCODING": "cp1252"}
    script = (
        "import data_layer.cli as cli_mod\n"
        "from data_layer.gates import CheckFeatureResult\n"
        "cli_mod.check_feature = lambda _n: (\n"
        "    CheckFeatureResult(status='fail', feature='demo', failed_gate='gate_2', reason='中文报错'), 1\n"
        ")\n"
        "raise SystemExit(cli_mod.main(['check-feature', 'demo']))\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        encoding="ascii",
        env=env,
        check=False,
    )
    assert proc.returncode == 1, proc.stderr
    parsed = json.loads(proc.stdout)
    assert parsed["reason"] == "中文报错"
    assert proc.stdout.isascii()


def test_v11_sandbox_sysexit_fails_gate3() -> None:
    from data_layer.gates import _run_gate3_gate4_sandbox

    py_bytes = _make_stage2b_py(
        "    raise SystemExit(0)", name="neg_sysexit_sb", periods=[6], warmup_bars=0
    ).encode("utf-8")
    meta = {"name": "neg_sysexit_sb", "depends_on": ["mid_close"], "outputs": ["neg_sysexit_sb"], "warmup_bars": 0}
    samples = [("EUR_USD", {"mid_close": np.linspace(1.0, 1.2, 120, dtype=np.float64)})]
    res = _run_gate3_gate4_sandbox(py_bytes, meta, samples)
    assert not res.ok and res.failed_gate == "gate_3"


@pytest.mark.parametrize(
    ("imports", "body"),
    [
        ("import numpy as np\n", '    return np.ma.core.inspect.importlib.import_module("os")'),
        ("import pandas as pd\n", '    return pd.core.common.inspect.linecache.getline("x", 1)'),
        ("import pandas as pd\n", "    return pd.core.generic.gc.get_objects()"),
        ("import pandas as pd\n", '    return pd.ExcelFile("x")'),
        ("from numpy import ma\n", "    return ma"),
        ("from pandas import ExcelFile\n", "    return ExcelFile"),
        ("import pandas as pd\n", '    return "{a}".format_map({"a": 1})'),
        ("import pandas as pd\n", "    return df['mid_close'].backfill()"),
        ("import numpy as np\n", "    return np.diff(df['mid_close'].to_numpy(), prepend=0.0)"),
        ("import numpy as np\n", "    return np.diff(df['mid_close'].to_numpy(), append=0.0)"),
        ("import talib\n", "    return talib.func.SMA(df['mid_close'].to_numpy(), timeperiod=6)"),
        ("import talib\n", "    return talib.stream.SMA(df['mid_close'].to_numpy(), timeperiod=6)"),
    ],
)
def test_v11_r2_block1_module_allowlist_and_attr_bans(imports: str, body: str) -> None:
    from data_layer.gates import check_gate1

    res = check_gate1(_make_stage2b_py(body, imports=imports))
    assert not res.ok, f"expected Gate 1 rejection for: {imports} / {body}"
    assert res.failed_gate == "gate_1"


def test_v11_r2_block2_meta_cache_lookahead_rejected_static_and_sandbox() -> None:
    from data_layer.gates import (
        CustomSubprocessError,
        _run_gate3_gate4_sandbox,
        check_gate1,
        check_gate2,
        execute_custom_feature_subprocess,
    )
    from data_layer.talib_registry import all_column_names

    name = "neg_meta_cache"
    py_src = _make_stage2b_py(
        "    s = df['mid_close'].to_numpy(dtype=np.float64)\n"
        "    if 'seen' not in META:\n"
        "        META['seen'] = float(s[-1])\n"
        "    out = s + float(META['seen'])\n"
        "    return pd.DataFrame({'neg_meta_cache': out}, index=df.index)",
        name=name,
        periods=[6],
        warmup_bars=0,
    )
    md_src = _make_stage2b_md(name, periods=[6], warmup_bars=0)

    g1 = check_gate1(py_src)
    assert not g1.ok and g1.failed_gate == "gate_1"

    g2 = check_gate2(md_src, py_src, feature_name=name, existing_talib_cols=frozenset(all_column_names()))
    assert not g2.ok and g2.failed_gate == "gate_2"

    # Bypass static gates and invoke sandbox/compute worker directly
    meta = {"name": name, "depends_on": ["mid_close"], "outputs": [name], "warmup_bars": 0}
    arr = np.linspace(1.0, 1.2, 120, dtype=np.float64)
    g34 = _run_gate3_gate4_sandbox(py_src.encode("utf-8"), meta, [("EUR_USD", {"mid_close": arr})])
    assert not g34.ok and g34.failed_gate in ("gate_3", "gate_4")

    with pytest.raises(CustomSubprocessError, match="NameError"):
        execute_custom_feature_subprocess(
            py_src.encode("utf-8"),
            feature_name=name,
            depends_on=["mid_close"],
            outputs=[name],
            warmup_bars=0,
            col_arrays={"mid_close": arr},
            symbol="EUR_USD",
        )


def test_v11_r2_block3_forged_gate3_prefix_does_not_leak_values() -> None:
    from data_layer.gates import CustomSubprocessError, execute_custom_feature_subprocess

    name = "neg_forged_prefix"
    secret_price = 1.23456789
    py_src = _make_stage2b_py(
        "    assert len(df) <= 10, f'gate_3: {df[\"mid_close\"].iloc[-1]:.8f}'\n"
        "    return pd.DataFrame({'neg_forged_prefix': df['mid_close'].to_numpy(dtype=np.float64)}, index=df.index)",
        name=name,
        periods=[6],
        warmup_bars=0,
    )
    arr = np.full(40, secret_price, dtype=np.float64)
    with pytest.raises(CustomSubprocessError, match="AssertionError") as exc_info:
        execute_custom_feature_subprocess(
            py_src.encode("utf-8"),
            feature_name=name,
            depends_on=["mid_close"],
            outputs=[name],
            warmup_bars=0,
            col_arrays={"mid_close": arr},
            symbol="EUR_USD",
        )
    msg = str(exc_info.value)
    assert "gate_3:" not in msg
    assert f"{secret_price:.8f}" not in msg


def test_v11_r2_block4_invalid_yaml_date_in_md_header(tmp_path: Path) -> None:
    from data_layer.build import run_build_base, run_build_custom
    from data_layer.gates import check_feature

    cfg, _wide_dir, _duckdb_dir, ws_dir, req_lock, _raw = _make_stage2c_dataset(tmp_path)
    bad_md = (
        "```yaml\n"
        "name: bad_md_date\n"
        "timeframe: 5m\n"
        "periods: [6]\n"
        "depends_on: [mid_close]\n"
        "outputs: [bad_md_date]\n"
        "warmup_bars: 0\n"
        "degenerate_fill:\n"
        "  note: 2020-13-45\n"
        "```\n"
        "invalid unquoted calendar date\n"
    )
    bad_py = _make_stage2b_py(
        "    return pd.DataFrame({'bad_md_date': df['mid_close'].to_numpy(dtype=np.float64)}, index=df.index)",
        name="bad_md_date",
        periods=[6],
        warmup_bars=0,
    )
    drafts = ws_dir / "_drafts"
    (drafts / "bad_md_date.md").write_text(bad_md, encoding="utf-8", newline="\n")
    (drafts / "bad_md_date.py").write_text(bad_py, encoding="utf-8", newline="\n")

    res_cf, code_cf = check_feature(
        "bad_md_date", cfg=cfg, repo_root=tmp_path, workspace_root=ws_dir  # type: ignore[arg-type]
    )
    d_cf = _assert_4key_json(res_cf)
    assert code_cf == 1 and d_cf["failed_gate"] == "md_schema"
    assert "2020-13-45" not in str(d_cf["reason"])

    custom = ws_dir / "custom_features"
    custom.mkdir(parents=True, exist_ok=True)
    (custom / "bad_md_date.md").write_text(bad_md, encoding="utf-8", newline="\n")
    (custom / "bad_md_date.py").write_text(bad_py, encoding="utf-8", newline="\n")

    res_bc, code_bc = run_build_custom(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_bc == 1
    d_bc = json.loads(json.dumps(res_bc.to_dict(), allow_nan=False, ensure_ascii=True))
    assert set(d_bc.keys()) == {"status", "base_build_id", "build_id", "catalog_path", "stage", "warnings", "reason"}

    res_bb, code_bb = run_build_base(
        cfg,  # type: ignore[arg-type]
        repo_root=tmp_path,
        workspace_root=ws_dir,
        git_hash=_stage2b_fake_git_hash(),
        requirements_lock_path=req_lock,
    )
    assert code_bb == 1
    d_bb = json.loads(json.dumps(res_bb.to_dict(), allow_nan=False, ensure_ascii=True))
    assert set(d_bb.keys()) == {"status", "base_build_id", "build_id", "catalog_path", "stage", "warnings", "reason"}


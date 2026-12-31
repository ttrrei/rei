"""Dual-command Layer 1 build orchestration: build-base and build-custom (Windows v4.0.0)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import TextIO

import duckdb
import pyarrow as pa
import talib
import yaml

from data_layer.config import (
    REPO_ROOT,
    Config,
    ConfigError,
    _StrictConfigLoader,
    file_digest,
    load_config,
    redact,
)
from data_layer.constants import BLIND_START, DATA_START, PERIODS, TRAIN_START
from data_layer.duckdb_util import DEFAULT_MEMORY_LIMIT, DEFAULT_THREADS, _quote_literal, file_lock, open_duckdb
from data_layer.features import (
    DEFAULT_CUSTOM_TIMEOUT_S,
    CustomFeatureSpec,
    FeatureError,
    build_custom_features,
    build_default_features,
)
from data_layer.gates import GateValidationError, validate_custom_features_dir
from data_layer.talib_registry import all_column_names, catalog_talib_map
from data_layer.validate_raw import (
    BASE_NUMERIC_COLUMNS,
    RawValidationError,
    SymbolFingerprint,
    validate_raw,
)

_GIT_HEX40_RE = re.compile(r"[0-9a-f]{40}")
_BUILD_ID_RE = re.compile(r"[0-9a-f]{12}")
_SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
_REQUIRED_VIEWS = frozenset({"features_5m", "features_1h", "build_meta"})
_BASE_META_NAME = "base_meta.json"
_MIN_FREE_BYTES = 1024 * 1024


class BuildError(RuntimeError):
    """Raised on Layer 1 build pipeline failures with explicit stage and exit code."""

    def __init__(self, message: str, *, stage: str | None = None, exit_code: int = 1) -> None:
        super().__init__(message)
        self.stage = stage
        self.exit_code = exit_code


@dataclass(frozen=True)
class BuildResult:
    """Strict 7-key JSON contract returned by build-base and build-custom CLI."""

    status: str
    base_build_id: str | None
    build_id: str | None
    catalog_path: str | None
    stage: str | None
    warnings: list[dict[str, object]]
    reason: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "base_build_id": self.base_build_id,
            "build_id": self.build_id,
            "catalog_path": self.catalog_path,
            "stage": self.stage,
            "warnings": self.warnings,
            "reason": self.reason,
        }


def _reject_symlink_or_junction(path: Path, label: str) -> None:
    abs_path = Path(os.path.abspath(str(path)))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink():
            raise BuildError(f"{label} must not be or traverse a symlink", stage=None, exit_code=2)
        if candidate.is_junction():
            raise BuildError(f"{label} must not be or traverse an NTFS junction", stage=None, exit_code=2)


def _read_id_file(path: Path) -> str:
    """Read an ID file preserving exact bytes (never swallows CR/LF via universal newlines)."""
    return path.read_bytes().decode("utf-8")


def _write_id_file(path: Path, value: str) -> None:
    if _BUILD_ID_RE.fullmatch(value) is None:
        raise BuildError(f"refusing to write invalid build id to {path.name}", stage=None, exit_code=1)
    with path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(value)


def _safe_unlink(path: Path) -> None:
    _reject_symlink_or_junction(path, path.name)
    path.unlink(missing_ok=True)


def _talib_version_string() -> str:
    """Defensively decode talib.__ta_version__ (bytes/bytearray/str) and extract first token."""
    raw = getattr(talib, "__ta_version__", None)
    if isinstance(raw, (bytes, bytearray)):
        text = raw.decode("utf-8", errors="replace")
    elif isinstance(raw, str):
        text = raw
    else:
        text = ""
    stripped = text.strip()
    c_ver = stripped.split()[0] if stripped else "unknown"
    return f"{talib.__version__} (C {c_ver})"


def _resolve_git_tree(repo_root: Path) -> str:
    """Verify data_layer/ and requirements.lock are clean and return HEAD:data_layer 40-char hex hash."""
    try:
        st = subprocess.run(
            ["git", "status", "--porcelain", "--", "data_layer", "requirements.lock"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except OSError as exc:
        raise BuildError(f"failed to invoke git status: {exc}", stage=None, exit_code=2) from None
    if st.returncode != 0:
        raise BuildError("git status failed on data_layer/requirements.lock", stage=None, exit_code=2)
    if st.stdout.strip():
        raise BuildError("data_layer/ or requirements.lock has uncommitted changes", stage=None, exit_code=2)
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD:data_layer"],
            cwd=repo_root,
            text=True,
            encoding="utf-8",
            stderr=subprocess.PIPE,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        raise BuildError("git rev-parse HEAD:data_layer failed (missing commit?)", stage=None, exit_code=2) from None
    if _GIT_HEX40_RE.fullmatch(out) is None:
        raise BuildError("invalid git tree hash for HEAD:data_layer", stage=None, exit_code=2)
    return out


def _compute_raw_fingerprint(
    fingerprints: Sequence[SymbolFingerprint],
    raw_files: Sequence[Path],
) -> str:
    file_digests = [[rf.name, file_digest(rf)] for rf in sorted(raw_files, key=lambda p: p.name)]
    sym_payload = [
        [fp.symbol, fp.rows, fp.min_ts.isoformat(), fp.max_ts.isoformat()]
        for fp in sorted(fingerprints, key=lambda x: x.symbol)
    ]
    payload = {"files": file_digests, "symbols": sym_payload}
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _compute_custom_hash(custom_features: Sequence[CustomFeatureSpec]) -> str:
    h = hashlib.sha256()
    for cf in sorted(custom_features, key=lambda c: c.name):
        md_digest = (
            hashlib.sha256(cf.md_bytes).hexdigest() if cf.md_bytes is not None else file_digest(cf.md_path)
        )
        py_digest = (
            hashlib.sha256(cf.py_bytes).hexdigest() if cf.py_bytes is not None else file_digest(cf.py_path)
        )
        h.update(f"{cf.md_path.name}:{md_digest}\n".encode())
        h.update(f"{cf.py_path.name}:{py_digest}\n".encode())
    return h.hexdigest()


def _compute_base_build_id(
    raw_fp_sha256: str,
    git_tree: str,
    talib_version: str,
    req_lock_sha256: str,
) -> str:
    combined = "\n".join([raw_fp_sha256, git_tree, talib_version, req_lock_sha256])
    return hashlib.sha256(combined.encode("utf-8")).hexdigest()[:12]


def _compute_composite_build_id(base_build_id: str, custom_sha256: str) -> str:
    combined = "\n".join([base_build_id, custom_sha256])
    return hashlib.sha256(combined.encode("utf-8")).hexdigest()[:12]


def _read_parquet_symbols(parquet_path: Path, *, memory_limit: str, threads: int, temp_directory: Path) -> set[str]:
    q_path = _quote_literal(parquet_path.resolve().as_posix())
    with open_duckdb(memory_limit=memory_limit, threads=threads, temp_directory=temp_directory) as con:
        rows = con.execute(f"SELECT DISTINCT symbol FROM read_parquet({q_path})").fetchall()
    return {str(r[0]) for r in rows}


def _create_views(
    db_path: Path,
    *,
    default_5m_path: Path,
    default_1h_path: Path,
    custom_5m_path: Path,
    custom_1h_path: Path,
    build_id_path: Path,
    where_clause: str,
    memory_limit: str,
    threads: int,
    temp_directory: Path | str | None = None,
) -> None:
    """Create fixed 2-table LEFT JOIN views and build_meta view inside db_path."""
    q_d5 = _quote_literal(default_5m_path.resolve().as_posix())
    q_d1 = _quote_literal(default_1h_path.resolve().as_posix())
    q_c5 = _quote_literal(custom_5m_path.resolve().as_posix())
    q_c1 = _quote_literal(custom_1h_path.resolve().as_posix())
    q_bid = _quote_literal(build_id_path.resolve().as_posix())
    with open_duckdb(
        db_path,
        read_only=False,
        memory_limit=memory_limit,
        threads=threads,
        temp_directory=temp_directory,
    ) as con:
        con.execute(
            f"CREATE OR REPLACE VIEW features_5m AS "
            f"SELECT d.*, c.* EXCLUDE (symbol, ts) "
            f"FROM read_parquet({q_d5}) d "
            f"LEFT JOIN read_parquet({q_c5}) c "
            f"ON d.symbol = c.symbol AND d.ts = c.ts "
            f"WHERE {where_clause}"
        )
        con.execute(
            f"CREATE OR REPLACE VIEW features_1h AS "
            f"SELECT d.*, c.* EXCLUDE (symbol, ts) "
            f"FROM read_parquet({q_d1}) d "
            f"LEFT JOIN read_parquet({q_c1}) c "
            f"ON d.symbol = c.symbol AND d.ts = c.ts "
            f"WHERE {where_clause}"
        )
        con.execute(
            f"CREATE OR REPLACE VIEW build_meta AS "
            f"SELECT trim(t.content) AS build_id "
            f"FROM read_text({q_bid}) AS t "
            f"WHERE (SELECT count(*) FROM glob({q_bid})) > 0 "
            f"AND trim(t.content) <> ''"
        )


def _verify_duckdb_views(
    db_path: Path,
    *,
    memory_limit: str,
    threads: int,
    temp_directory: Path | str | None = None,
) -> None:
    """Verify all 3 required views exist using metadata only (never queries data rows)."""
    with open_duckdb(
        db_path,
        read_only=True,
        memory_limit=memory_limit,
        threads=threads,
        temp_directory=temp_directory,
    ) as con:
        rows = con.execute(
            "SELECT view_name FROM duckdb_views() WHERE NOT internal AND schema_name = 'main'"
        ).fetchall()
    present = {str(r[0]) for r in rows}
    missing = sorted(_REQUIRED_VIEWS - present)
    if missing:
        raise BuildError(f"{db_path.name} missing required view(s): {missing}", stage="view", exit_code=1)


def _is_corrupt_duckdb_error(exc: BaseException) -> bool:
    if isinstance(exc, (BuildError, duckdb.CatalogException, duckdb.BinderException, duckdb.InvalidInputException)):
        return True
    if isinstance(exc, duckdb.IOException):
        msg = str(exc).lower()
        return "not a valid duckdb" in msg or "corrupt" in msg
    return False


def _write_duckdb_atomic(
    db_path: Path,
    *,
    default_5m_path: Path,
    default_1h_path: Path,
    custom_5m_path: Path,
    custom_1h_path: Path,
    build_id_path: Path,
    where_clause: str,
    memory_limit: str,
    threads: int,
    temp_directory: Path | str | None = None,
) -> None:
    """Create views in <db>.tmp, verify metadata read-only, then os.replace onto <db>."""
    tmp_db = db_path.with_name(f"{db_path.name}.tmp")
    tmp_wal = db_path.with_name(f"{db_path.name}.tmp.wal")
    target_wal = db_path.with_name(f"{db_path.name}.wal")
    for p in (tmp_db, tmp_wal, target_wal):
        _reject_symlink_or_junction(p, p.name)
    _safe_unlink(tmp_db)
    _safe_unlink(tmp_wal)
    _create_views(
        tmp_db,
        default_5m_path=default_5m_path,
        default_1h_path=default_1h_path,
        custom_5m_path=custom_5m_path,
        custom_1h_path=custom_1h_path,
        build_id_path=build_id_path,
        where_clause=where_clause,
        memory_limit=memory_limit,
        threads=threads,
        temp_directory=temp_directory,
    )
    _verify_duckdb_views(tmp_db, memory_limit=memory_limit, threads=threads, temp_directory=temp_directory)
    _safe_unlink(target_wal)
    os.replace(tmp_db, db_path)


def _write_base_meta(
    meta_path: Path,
    *,
    base_build_id: str,
    git_tree: str,
    talib_version: str,
    raw_fp_sha256: str,
    req_lock_sha256: str,
    symbols: Sequence[str],
) -> None:
    doc = {
        "base_build_id": base_build_id,
        "git_tree": git_tree,
        "talib_version": talib_version,
        "raw_fingerprint_sha256": raw_fp_sha256,
        "requirements_lock_sha256": req_lock_sha256,
        "symbols": list(symbols),
    }
    tmp_path = meta_path.with_name(f"{meta_path.name}.tmp")
    _reject_symlink_or_junction(tmp_path, tmp_path.name)
    text = json.dumps(doc, allow_nan=False, ensure_ascii=True, indent=2) + "\n"
    with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp_path, meta_path)


def _load_base_meta(meta_path: Path) -> dict[str, object]:
    if not meta_path.is_file():
        raise BuildError("base_meta.json missing; run build-base first", stage=None, exit_code=2)
    try:
        raw_text = meta_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise BuildError("base_meta.json must be valid UTF-8; run build-base first", stage=None, exit_code=2) from None
    except OSError as exc:
        raise BuildError(f"failed to read base_meta.json: {type(exc).__name__}", stage=None, exit_code=2) from None
    try:
        meta = json.loads(raw_text)
    except json.JSONDecodeError:
        raise BuildError("base_meta.json is invalid JSON; run build-base first", stage=None, exit_code=2) from None
    if not isinstance(meta, dict):
        raise BuildError("base_meta.json root must be an object; run build-base first", stage=None, exit_code=2)
    raw_fp = meta.get("raw_fingerprint_sha256")
    if not isinstance(raw_fp, str) or _SHA256_HEX_RE.fullmatch(raw_fp) is None:
        raise BuildError(
            "base_meta.json raw_fingerprint_sha256 invalid; run build-base first",
            stage=None,
            exit_code=2,
        )
    return meta


def _load_catalog_strict(catalog_path: Path) -> dict[str, object]:
    if not catalog_path.is_file():
        raise BuildError("catalog.yaml missing; run build-base first", stage=None, exit_code=2)
    try:
        raw_text = catalog_path.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        raise BuildError("catalog.yaml must be valid UTF-8; run build-base first", stage=None, exit_code=2) from None
    except OSError as exc:
        raise BuildError(f"failed to read catalog.yaml: {type(exc).__name__}", stage=None, exit_code=2) from None
    try:
        cat = yaml.load(raw_text, Loader=_StrictConfigLoader)
    except (ConfigError, yaml.YAMLError, ValueError):
        raise BuildError("catalog.yaml is invalid; run build-base first", stage=None, exit_code=2) from None
    if not isinstance(cat, dict):
        raise BuildError("catalog.yaml is invalid; run build-base first", stage=None, exit_code=2)
    raw_fp = cat.get("raw_fingerprint_sha256")
    if not isinstance(raw_fp, str) or _SHA256_HEX_RE.fullmatch(raw_fp) is None:
        raise BuildError(
            "catalog.yaml raw_fingerprint_sha256 invalid; run build-base first",
            stage=None,
            exit_code=2,
        )
    return cat


def _write_catalog(
    catalog_path: Path,
    *,
    base_build_id: str,
    build_id: str,
    git_tree: str,
    talib_version: str,
    raw_fp_sha256: str,
    req_lock_sha256: str,
    symbols: Sequence[str],
    custom_features: Sequence[CustomFeatureSpec],
) -> None:
    custom_map: dict[str, dict[str, object]] = {}
    for cf in sorted(custom_features, key=lambda c: c.name):
        for out in cf.outputs:
            final_col = f"{out}_1h" if cf.timeframe == "1h" else out
            custom_map[final_col] = {
                "tf": cf.timeframe,
                "warmup_bars": cf.warmup_bars,
                "desc": cf.note,
            }
    doc: dict[str, object] = {
        "build_id": build_id,
        "base_build_id": base_build_id,
        "git_tree": git_tree,
        "talib_version": talib_version,
        "raw_fingerprint_sha256": raw_fp_sha256,
        "requirements_lock_sha256": req_lock_sha256,
        "symbols": list(symbols),
        "timeframes": ["5m", "1h"],
        "periods": list(PERIODS),
        "base_columns": list(BASE_NUMERIC_COLUMNS),
        "talib": catalog_talib_map(),
        "custom": custom_map,
    }
    text = yaml.safe_dump(doc, sort_keys=False, allow_unicode=True)
    if "&id" in text:
        raise BuildError("catalog YAML unexpectedly contains anchor", stage="view", exit_code=1)
    tmp_path = catalog_path.with_name(f"{catalog_path.name}.tmp")
    _reject_symlink_or_junction(tmp_path, tmp_path.name)
    with tmp_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)
    os.replace(tmp_path, catalog_path)


def _unlink_best_effort(targets: Sequence[Path | None], stream: TextIO) -> None:
    for p in targets:
        if p is None:
            continue
        try:
            if not p.is_symlink() and not p.is_junction():
                p.unlink(missing_ok=True)
        except OSError as clean_exc:
            stream.write(f"[build] cleanup warning: {type(clean_exc).__name__}\n")
            stream.flush()


def _check_raw_span_and_data_start(
    fingerprints: Sequence[SymbolFingerprint],
    warnings: list[dict[str, object]],
) -> None:
    data_start_dt = datetime.fromisoformat(DATA_START)
    train_start_dt = datetime.fromisoformat(TRAIN_START)
    for fp in fingerprints:
        first_bucket = fp.min_ts.replace(minute=0, second=0, microsecond=0)
        if first_bucket + timedelta(minutes=60) > fp.max_ts + timedelta(minutes=1):
            raise BuildError(
                f"symbol '{fp.symbol}' does not span at least 1 complete 1h bar",
                stage="aggregate",
                exit_code=1,
            )
        if fp.min_ts < data_start_dt:
            warnings.append({"symbol": fp.symbol, "code": "min_ts_before_data_start"})
        elif fp.min_ts > train_start_dt:
            warnings.append({"symbol": fp.symbol, "code": "min_ts_after_train_start"})


def _resolve_git_or_override(actual_repo: Path, git_hash: str | None) -> str:
    if git_hash is None:
        return _resolve_git_tree(actual_repo)
    if not isinstance(git_hash, str) or _GIT_HEX40_RE.fullmatch(git_hash) is None:
        raise BuildError("injected git_hash must be 40-char lowercase hex", stage=None, exit_code=2)
    return git_hash


def _err_result(
    stage: str | None,
    msg: str,
    par_url: str,
    warnings: list[dict[str, object]],
    stream: TextIO,
) -> BuildResult:
    clean = redact(msg, par_url)
    stream.write(f"[build] error stage={stage}: {clean}\n")
    stream.flush()
    return BuildResult(
        status="error",
        base_build_id=None,
        build_id=None,
        catalog_path=None,
        stage=stage,
        warnings=warnings,
        reason=clean,
    )


def run_build_base(
    cfg: Config | None = None,
    *,
    config_path: Path | str | None = None,
    repo_root: Path | None = None,
    workspace_root: Path | None = None,
    git_hash: str | None = None,
    requirements_lock_path: Path | None = None,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    threads: int = DEFAULT_THREADS,
    progress_stream: TextIO | None = None,
    custom_timeout_s: float = DEFAULT_CUSTOM_TIMEOUT_S,
) -> tuple[BuildResult, int]:
    """Full Layer 1 rebuild (no double copy for default_*) chained with isolated custom layer build."""
    actual_repo = REPO_ROOT if repo_root is None else Path(repo_root)
    actual_ws = (actual_repo / "strategy_search") if workspace_root is None else Path(workspace_root)
    actual_lock = (
        (actual_repo / "requirements.lock") if requirements_lock_path is None else Path(requirements_lock_path)
    )
    stream = sys.stderr if progress_stream is None else progress_stream
    par_url = ""
    warnings: list[dict[str, object]] = []
    current_stage: str | None = None
    write_started = False
    base_committed = False
    base_id_path: Path | None = None
    custom_base_id_path: Path | None = None
    build_id_path: Path | None = None
    c1_tmp: Path | None = None
    c5_tmp: Path | None = None
    train_db_tmp: Path | None = None
    train_wal_tmp: Path | None = None
    blind_db_tmp: Path | None = None
    blind_wal_tmp: Path | None = None
    catalog_tmp: Path | None = None
    base_meta_tmp: Path | None = None

    def _cleanup_on_fail() -> None:
        targets: list[Path | None] = [
            c1_tmp,
            c5_tmp,
            train_db_tmp,
            train_wal_tmp,
            blind_db_tmp,
            blind_wal_tmp,
            catalog_tmp,
            base_meta_tmp,
        ]
        if base_committed:
            targets.append(build_id_path)
        elif write_started:
            targets.extend([build_id_path, custom_base_id_path, base_id_path])
        _unlink_best_effort(targets, stream)

    try:
        active_cfg = load_config(config_path) if cfg is None else cfg
        par_url = active_cfg.oci.par_url

        raw_dir = active_cfg.paths.raw_parquet_dir
        wide_dir = active_cfg.paths.wide_parquet_dir
        duckdb_dir = active_cfg.paths.duckdb_dir
        for d in (raw_dir, wide_dir, duckdb_dir, actual_ws):
            _reject_symlink_or_junction(d, d.name)
        if not raw_dir.is_dir():
            raise BuildError("raw_parquet_dir does not exist", stage="raw_validate", exit_code=2)
        wide_dir.mkdir(parents=True, exist_ok=True)
        duckdb_dir.mkdir(parents=True, exist_ok=True)
        actual_ws.mkdir(parents=True, exist_ok=True)
        duckdb_tmp = wide_dir / "duckdb_tmp"

        lock_path = wide_dir / "build.lock"
        lock_ctx = file_lock(lock_path, non_blocking=True)
        try:
            lock_ctx.__enter__()
        except TimeoutError:
            raise BuildError("another build holds build.lock", stage=None, exit_code=2) from None
        except ValueError as exc:
            raise BuildError(str(exc), stage=None, exit_code=2) from None
    except ConfigError as exc:
        return _err_result(None, str(exc), par_url, warnings, stream), 2
    except BuildError as exc:
        return _err_result(exc.stage, str(exc), par_url, warnings, stream), exc.exit_code
    except OSError as exc:
        return _err_result(current_stage, f"IO error: {exc}", par_url, warnings, stream), 2
    except (UnicodeDecodeError, MemoryError, RecursionError) as exc:
        return _err_result(current_stage, f"runtime error: {type(exc).__name__}", par_url, warnings, stream), 2

    try:
        try:
            git_tree = _resolve_git_or_override(actual_repo, git_hash)
            _reject_symlink_or_junction(actual_lock, "requirements.lock")
            if not actual_lock.is_file():
                raise BuildError("requirements.lock is missing", stage=None, exit_code=2)
            req_lock_sha256 = file_digest(actual_lock)

            current_stage = "raw_validate"
            raw_files = sorted(raw_dir.glob("*.parquet"), key=lambda p: p.name)
            for rf in raw_files:
                _reject_symlink_or_junction(rf, rf.name)
            val = validate_raw(
                raw_files,
                memory_limit=memory_limit,
                threads=threads,
                temp_directory=duckdb_tmp,
            )
            if not raw_files or not val.symbols:
                raise RawValidationError("no raw Parquet rows found (empty raw_parquet_dir)")
            warnings = list(val.warnings)

            current_stage = "aggregate"
            _check_raw_span_and_data_start(val.fingerprints, warnings)

            custom_dir = actual_ws / "custom_features"
            talib_cols = frozenset(all_column_names())
            custom_features = validate_custom_features_dir(custom_dir, existing_talib_cols=talib_cols)

            d5_path = wide_dir / "default_5m.parquet"
            d1_path = wide_dir / "default_1h.parquet"
            c5_path = wide_dir / "custom_5m.parquet"
            c1_path = wide_dir / "custom_1h.parquet"
            c5_tmp = wide_dir / "custom_5m.parquet.tmp"
            c1_tmp = wide_dir / "custom_1h.parquet.tmp"
            base_id_path = wide_dir / "BASE_BUILD_ID"
            custom_base_id_path = wide_dir / "CUSTOM_BASE_BUILD_ID"
            build_id_path = wide_dir / "BUILD_ID"
            base_meta_path = wide_dir / _BASE_META_NAME
            base_meta_tmp = wide_dir / f"{_BASE_META_NAME}.tmp"
            train_db = duckdb_dir / "train.duckdb"
            train_db_tmp = duckdb_dir / "train.duckdb.tmp"
            train_wal_tmp = duckdb_dir / "train.duckdb.tmp.wal"
            train_wal = duckdb_dir / "train.duckdb.wal"
            blind_db = duckdb_dir / "blind.duckdb"
            blind_db_tmp = duckdb_dir / "blind.duckdb.tmp"
            blind_wal_tmp = duckdb_dir / "blind.duckdb.tmp.wal"
            catalog_path = actual_ws / "catalog.yaml"
            catalog_tmp = actual_ws / "catalog.yaml.tmp"
            all_targets = (
                d5_path,
                d1_path,
                c5_path,
                c1_path,
                c5_tmp,
                c1_tmp,
                base_id_path,
                custom_base_id_path,
                build_id_path,
                base_meta_path,
                base_meta_tmp,
                train_db,
                train_db_tmp,
                train_wal_tmp,
                train_wal,
                blind_db,
                blind_db_tmp,
                blind_wal_tmp,
                catalog_path,
                catalog_tmp,
            )
            for p in all_targets:
                _reject_symlink_or_junction(p, p.name)

            raw_resolved = {rf.resolve() for rf in raw_files}
            target_resolved = {p.resolve() for p in all_targets}
            if raw_resolved & target_resolved:
                raise BuildError("raw_files overlap output files", stage=None, exit_code=2)

            total_raw_bytes = sum(rf.stat().st_size for rf in raw_files)
            free_bytes = shutil.disk_usage(wide_dir).free
            required_bytes = max(_MIN_FREE_BYTES, total_raw_bytes * 2)
            if free_bytes < required_bytes:
                raise BuildError(
                    f"insufficient disk space in wide_parquet_dir (free={free_bytes}, need>={required_bytes})",
                    stage=None,
                    exit_code=2,
                )

            # Write phase: delete 3 ID files first, then old default_* (no double copy)
            write_started = True
            current_stage = "features"
            _safe_unlink(build_id_path)
            _safe_unlink(custom_base_id_path)
            _safe_unlink(base_id_path)
            _safe_unlink(d1_path)
            _safe_unlink(d5_path)

            def_res = build_default_features(
                raw_files,
                val.symbols,
                wide_parquet_dir=wide_dir,
                memory_limit=memory_limit,
                threads=threads,
                temp_directory=duckdb_tmp,
                progress_stream=stream,
            )

            current_stage = "merge"
            syms_raw = set(val.symbols)
            syms_5m = _read_parquet_symbols(
                def_res.default_5m_path, memory_limit=memory_limit, threads=threads, temp_directory=duckdb_tmp
            )
            syms_1h = _read_parquet_symbols(
                def_res.default_1h_path, memory_limit=memory_limit, threads=threads, temp_directory=duckdb_tmp
            )
            if not (syms_raw == syms_5m == syms_1h):
                raise BuildError(
                    f"symbol coverage mismatch: raw={sorted(syms_raw)} 5m={sorted(syms_5m)} 1h={sorted(syms_1h)}",
                    stage="merge",
                    exit_code=1,
                )

            raw_fp_sha256 = _compute_raw_fingerprint(val.fingerprints, raw_files)
            talib_version = _talib_version_string()
            base_build_id = _compute_base_build_id(raw_fp_sha256, git_tree, talib_version, req_lock_sha256)
            _write_base_meta(
                base_meta_path,
                base_build_id=base_build_id,
                git_tree=git_tree,
                talib_version=talib_version,
                raw_fp_sha256=raw_fp_sha256,
                req_lock_sha256=req_lock_sha256,
                symbols=val.symbols,
            )
            _write_id_file(base_id_path, base_build_id)
            base_committed = True

            # Chain custom layer build (.tmp -> validate -> os.replace -> CUSTOM_BASE_BUILD_ID)
            current_stage = "custom"
            cus_res = build_custom_features(
                def_res.default_5m_path,
                def_res.default_1h_path,
                val.symbols,
                custom_features,
                wide_parquet_dir=wide_dir,
                memory_limit=memory_limit,
                threads=threads,
                temp_directory=duckdb_tmp,
                progress_stream=stream,
                custom_timeout_s=custom_timeout_s,
            )
            warnings.extend(cus_res.warnings)
            os.replace(cus_res.custom_1h_path, c1_path)
            os.replace(cus_res.custom_5m_path, c5_path)
            _write_id_file(custom_base_id_path, base_build_id)

            custom_sha256 = _compute_custom_hash(custom_features)
            build_id = _compute_composite_build_id(base_build_id, custom_sha256)

            # Atomically rebuild train.duckdb; create or repair blind.duckdb if absent/corrupt (Branch A)
            current_stage = "view"
            train_where = f"d.ts >= {_quote_literal(TRAIN_START)} AND d.ts < {_quote_literal(BLIND_START)}"
            _write_duckdb_atomic(
                train_db,
                default_5m_path=d5_path,
                default_1h_path=d1_path,
                custom_5m_path=c5_path,
                custom_1h_path=c1_path,
                build_id_path=build_id_path,
                where_clause=train_where,
                memory_limit=memory_limit,
                threads=threads,
                temp_directory=duckdb_tmp,
            )

            need_blind_rebuild = not blind_db.exists()
            if not need_blind_rebuild:
                try:
                    _verify_duckdb_views(
                        blind_db,
                        memory_limit=memory_limit,
                        threads=threads,
                        temp_directory=duckdb_tmp,
                    )
                except (BuildError, duckdb.Error) as blind_exc:
                    if _is_corrupt_duckdb_error(blind_exc):
                        need_blind_rebuild = True
                    else:
                        raise
            if need_blind_rebuild:
                blind_where = f"d.ts >= {_quote_literal(BLIND_START)}"
                _write_duckdb_atomic(
                    blind_db,
                    default_5m_path=d5_path,
                    default_1h_path=d1_path,
                    custom_5m_path=c5_path,
                    custom_1h_path=c1_path,
                    build_id_path=build_id_path,
                    where_clause=blind_where,
                    memory_limit=memory_limit,
                    threads=threads,
                    temp_directory=duckdb_tmp,
                )

            _write_catalog(
                catalog_path,
                base_build_id=base_build_id,
                build_id=build_id,
                git_tree=git_tree,
                talib_version=talib_version,
                raw_fp_sha256=raw_fp_sha256,
                req_lock_sha256=req_lock_sha256,
                symbols=val.symbols,
                custom_features=custom_features,
            )

            # LAST step: write composite BUILD_ID
            _write_id_file(build_id_path, build_id)

            return (
                BuildResult(
                    status="ok",
                    base_build_id=base_build_id,
                    build_id=build_id,
                    catalog_path=str(catalog_path),
                    stage=None,
                    warnings=warnings,
                    reason=None,
                ),
                0,
            )
        except ConfigError as exc:
            _cleanup_on_fail()
            return _err_result(None, str(exc), par_url, warnings, stream), 2
        except BuildError as exc:
            _cleanup_on_fail()
            return _err_result(exc.stage, str(exc), par_url, warnings, stream), exc.exit_code
        except RawValidationError as exc:
            _cleanup_on_fail()
            return _err_result("raw_validate", str(exc), par_url, warnings, stream), 1
        except GateValidationError as exc:
            _cleanup_on_fail()
            return _err_result("features", f"{exc.failed_gate}: {exc}", par_url, warnings, stream), 1
        except FeatureError as exc:
            _cleanup_on_fail()
            return _err_result(exc.stage, str(exc), par_url, warnings, stream), 1
        except (duckdb.Error, pa.ArrowException, yaml.YAMLError) as exc:
            _cleanup_on_fail()
            return _err_result(current_stage, str(exc), par_url, warnings, stream), 1
        except OSError as exc:
            _cleanup_on_fail()
            return _err_result(current_stage, f"IO error: {exc}", par_url, warnings, stream), 2
        except subprocess.SubprocessError as exc:
            _cleanup_on_fail()
            return _err_result(None, f"subprocess error: {exc}", par_url, warnings, stream), 2
        except (UnicodeDecodeError, MemoryError, RecursionError) as exc:
            _cleanup_on_fail()
            return _err_result(current_stage, f"runtime error: {type(exc).__name__}", par_url, warnings, stream), 2
        except RuntimeError as exc:
            _cleanup_on_fail()
            return _err_result(current_stage, str(exc), par_url, warnings, stream), 1
    finally:
        lock_ctx.__exit__(None, None, None)


def run_build_custom(
    cfg: Config | None = None,
    *,
    config_path: Path | str | None = None,
    repo_root: Path | None = None,
    workspace_root: Path | None = None,
    git_hash: str | None = None,
    requirements_lock_path: Path | None = None,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    threads: int = DEFAULT_THREADS,
    progress_stream: TextIO | None = None,
    custom_timeout_s: float = DEFAULT_CUSTOM_TIMEOUT_S,
) -> tuple[BuildResult, int]:
    """Fast path: recompute custom_*.parquet only without touching raw_parquet, default_*, or DuckDB files."""
    actual_repo = REPO_ROOT if repo_root is None else Path(repo_root)
    actual_ws = (actual_repo / "strategy_search") if workspace_root is None else Path(workspace_root)
    actual_lock = (
        (actual_repo / "requirements.lock") if requirements_lock_path is None else Path(requirements_lock_path)
    )
    stream = sys.stderr if progress_stream is None else progress_stream
    par_url = ""
    warnings: list[dict[str, object]] = []
    current_stage: str | None = None
    commit_started = False
    build_id_path: Path | None = None
    c1_tmp: Path | None = None
    c5_tmp: Path | None = None
    catalog_tmp: Path | None = None

    def _cleanup_on_fail() -> None:
        targets: list[Path | None] = [c1_tmp, c5_tmp, catalog_tmp]
        if commit_started:
            targets.append(build_id_path)
        _unlink_best_effort(targets, stream)

    try:
        active_cfg = load_config(config_path) if cfg is None else cfg
        par_url = active_cfg.oci.par_url

        wide_dir = active_cfg.paths.wide_parquet_dir
        duckdb_dir = active_cfg.paths.duckdb_dir
        for d in (wide_dir, duckdb_dir, actual_ws):
            _reject_symlink_or_junction(d, d.name)
        wide_dir.mkdir(parents=True, exist_ok=True)
        actual_ws.mkdir(parents=True, exist_ok=True)
        duckdb_tmp = wide_dir / "duckdb_tmp"

        lock_path = wide_dir / "build.lock"
        lock_ctx = file_lock(lock_path, non_blocking=True)
        try:
            lock_ctx.__enter__()
        except TimeoutError:
            raise BuildError("another build holds build.lock", stage=None, exit_code=2) from None
        except ValueError as exc:
            raise BuildError(str(exc), stage=None, exit_code=2) from None
    except ConfigError as exc:
        return _err_result(None, str(exc), par_url, warnings, stream), 2
    except BuildError as exc:
        return _err_result(exc.stage, str(exc), par_url, warnings, stream), exc.exit_code
    except OSError as exc:
        return _err_result(current_stage, f"IO error: {exc}", par_url, warnings, stream), 2
    except (UnicodeDecodeError, MemoryError, RecursionError) as exc:
        return _err_result(current_stage, f"runtime error: {type(exc).__name__}", par_url, warnings, stream), 2

    try:
        try:
            git_tree = _resolve_git_or_override(actual_repo, git_hash)
            _reject_symlink_or_junction(actual_lock, "requirements.lock")
            if not actual_lock.is_file():
                raise BuildError("requirements.lock is missing", stage=None, exit_code=2)
            req_lock_sha256 = file_digest(actual_lock)
            talib_version = _talib_version_string()

            d5_path = wide_dir / "default_5m.parquet"
            d1_path = wide_dir / "default_1h.parquet"
            c5_path = wide_dir / "custom_5m.parquet"
            c1_path = wide_dir / "custom_1h.parquet"
            c5_tmp = wide_dir / "custom_5m.parquet.tmp"
            c1_tmp = wide_dir / "custom_1h.parquet.tmp"
            base_id_path = wide_dir / "BASE_BUILD_ID"
            custom_base_id_path = wide_dir / "CUSTOM_BASE_BUILD_ID"
            build_id_path = wide_dir / "BUILD_ID"
            base_meta_path = wide_dir / _BASE_META_NAME
            train_db = duckdb_dir / "train.duckdb"
            catalog_path = actual_ws / "catalog.yaml"
            catalog_tmp = actual_ws / "catalog.yaml.tmp"
            for p in (
                d5_path,
                d1_path,
                c5_path,
                c1_path,
                c5_tmp,
                c1_tmp,
                base_id_path,
                custom_base_id_path,
                build_id_path,
                base_meta_path,
                train_db,
                catalog_path,
                catalog_tmp,
            ):
                _reject_symlink_or_junction(p, p.name)

            if not base_id_path.is_file() or not d5_path.is_file() or not d1_path.is_file():
                raise BuildError("default layer missing; run build-base first", stage=None, exit_code=2)
            if not train_db.is_file():
                raise BuildError("train.duckdb missing; run build-base first", stage=None, exit_code=2)
            base_build_id = _read_id_file(base_id_path)
            if _BUILD_ID_RE.fullmatch(base_build_id) is None:
                raise BuildError("BASE_BUILD_ID is invalid; run build-base first", stage=None, exit_code=2)

            bmeta = _load_base_meta(base_meta_path)
            cat = _load_catalog_strict(catalog_path)

            if (
                bmeta.get("base_build_id") != base_build_id
                or bmeta.get("git_tree") != git_tree
                or bmeta.get("requirements_lock_sha256") != req_lock_sha256
                or bmeta.get("talib_version") != talib_version
                or cat.get("base_build_id") != base_build_id
                or cat.get("git_tree") != git_tree
                or cat.get("requirements_lock_sha256") != req_lock_sha256
                or cat.get("talib_version") != talib_version
                or cat.get("raw_fingerprint_sha256") != bmeta.get("raw_fingerprint_sha256")
            ):
                raise BuildError(
                    "default layer metadata mismatch (git_tree/requirements.lock/talib_version/base_meta); "
                    "run build-base",
                    stage=None,
                    exit_code=2,
                )

            bmeta_symbols = bmeta.get("symbols")
            cat_symbols = cat.get("symbols")
            if (
                not isinstance(bmeta_symbols, list)
                or not all(isinstance(s, str) for s in bmeta_symbols)
                or not isinstance(cat_symbols, list)
                or not all(isinstance(s, str) for s in cat_symbols)
                or set(bmeta_symbols) != set(cat_symbols)
            ):
                raise BuildError("base_meta.json/catalog.yaml symbols invalid; run build-base", stage=None, exit_code=2)

            syms_5m = _read_parquet_symbols(
                d5_path, memory_limit=memory_limit, threads=threads, temp_directory=duckdb_tmp
            )
            syms_1h = _read_parquet_symbols(
                d1_path, memory_limit=memory_limit, threads=threads, temp_directory=duckdb_tmp
            )
            expected_syms = set(cat_symbols)
            if not (expected_syms == syms_5m == syms_1h):
                raise BuildError(
                    "default layer symbols mismatch with catalog.yaml; run build-base",
                    stage=None,
                    exit_code=2,
                )

            custom_dir = actual_ws / "custom_features"
            talib_cols = frozenset(all_column_names())
            custom_features = validate_custom_features_dir(custom_dir, existing_talib_cols=talib_cols)

            current_stage = "custom"
            cus_res = build_custom_features(
                d5_path,
                d1_path,
                sorted(expected_syms),
                custom_features,
                wide_parquet_dir=wide_dir,
                memory_limit=memory_limit,
                threads=threads,
                temp_directory=duckdb_tmp,
                progress_stream=stream,
                custom_timeout_s=custom_timeout_s,
            )
            warnings.extend(cus_res.warnings)

            custom_sha256 = _compute_custom_hash(custom_features)
            new_build_id = _compute_composite_build_id(base_build_id, custom_sha256)

            # Commit phase: delete BUILD_ID -> os.replace -> CUSTOM_BASE_BUILD_ID -> catalog.yaml -> BUILD_ID
            commit_started = True
            _safe_unlink(build_id_path)
            os.replace(cus_res.custom_1h_path, c1_path)
            os.replace(cus_res.custom_5m_path, c5_path)
            _write_id_file(custom_base_id_path, base_build_id)

            _write_catalog(
                catalog_path,
                base_build_id=base_build_id,
                build_id=new_build_id,
                git_tree=git_tree,
                talib_version=talib_version,
                raw_fp_sha256=str(bmeta["raw_fingerprint_sha256"]),
                req_lock_sha256=req_lock_sha256,
                symbols=sorted(expected_syms),
                custom_features=custom_features,
            )

            _write_id_file(build_id_path, new_build_id)

            return (
                BuildResult(
                    status="ok",
                    base_build_id=base_build_id,
                    build_id=new_build_id,
                    catalog_path=str(catalog_path),
                    stage=None,
                    warnings=warnings,
                    reason=None,
                ),
                0,
            )
        except ConfigError as exc:
            _cleanup_on_fail()
            return _err_result(None, str(exc), par_url, warnings, stream), 2
        except BuildError as exc:
            _cleanup_on_fail()
            return _err_result(exc.stage, str(exc), par_url, warnings, stream), exc.exit_code
        except GateValidationError as exc:
            _cleanup_on_fail()
            return _err_result("custom", f"{exc.failed_gate}: {exc}", par_url, warnings, stream), 1
        except FeatureError as exc:
            _cleanup_on_fail()
            return _err_result(exc.stage, str(exc), par_url, warnings, stream), 1
        except (duckdb.Error, pa.ArrowException, yaml.YAMLError) as exc:
            _cleanup_on_fail()
            return _err_result(current_stage, str(exc), par_url, warnings, stream), 1
        except OSError as exc:
            _cleanup_on_fail()
            return _err_result(current_stage, f"IO error: {exc}", par_url, warnings, stream), 2
        except subprocess.SubprocessError as exc:
            _cleanup_on_fail()
            return _err_result(None, f"subprocess error: {exc}", par_url, warnings, stream), 2
        except (UnicodeDecodeError, MemoryError, RecursionError) as exc:
            _cleanup_on_fail()
            return _err_result(current_stage, f"runtime error: {type(exc).__name__}", par_url, warnings, stream), 2
        except RuntimeError as exc:
            _cleanup_on_fail()
            return _err_result(current_stage, str(exc), par_url, warnings, stream), 1
    finally:
        lock_ctx.__exit__(None, None, None)

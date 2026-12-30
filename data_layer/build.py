"""Dual-command Layer 1 build orchestration: build-base and build-custom (Windows v4.0.0)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TextIO

import duckdb
import pyarrow as pa
import talib
import yaml

from data_layer.config import REPO_ROOT, Config, ConfigError, file_digest, load_config, redact
from data_layer.constants import BLIND_START, PERIODS, TRAIN_START
from data_layer.duckdb_util import DEFAULT_MEMORY_LIMIT, DEFAULT_THREADS, _quote_literal, file_lock, open_duckdb
from data_layer.features import (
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
EMPTY_EXCLUDE_SUPPORTED = True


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
    """Verify data_layer/ is clean and return HEAD:data_layer 40-char lowercase hex tree hash."""
    try:
        st = subprocess.run(
            ["git", "status", "--porcelain", "data_layer"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
    except OSError as exc:
        raise BuildError(f"failed to invoke git status: {exc}", stage=None, exit_code=2) from None
    if st.returncode != 0:
        raise BuildError("git status failed on data_layer", stage=None, exit_code=2)
    if st.stdout.strip():
        raise BuildError("data_layer/ has uncommitted changes", stage=None, exit_code=2)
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


def _compute_raw_fingerprint(fingerprints: Sequence[SymbolFingerprint]) -> str:
    payload = [
        [fp.symbol, fp.rows, fp.min_ts.isoformat(), fp.max_ts.isoformat()]
        for fp in sorted(fingerprints, key=lambda x: x.symbol)
    ]
    encoded = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _compute_custom_hash(custom_features: Sequence[CustomFeatureSpec]) -> str:
    h = hashlib.sha256()
    for cf in sorted(custom_features, key=lambda c: c.name):
        for p in (cf.md_path, cf.py_path):
            h.update(f"{p.name}:{file_digest(p)}\n".encode())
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
) -> None:
    """Create fixed 2-table LEFT JOIN views and build_meta view inside db_path."""
    q_d5 = _quote_literal(default_5m_path.resolve().as_posix())
    q_d1 = _quote_literal(default_1h_path.resolve().as_posix())
    q_c5 = _quote_literal(custom_5m_path.resolve().as_posix())
    q_c1 = _quote_literal(custom_1h_path.resolve().as_posix())
    q_bid = _quote_literal(build_id_path.resolve().as_posix())
    with open_duckdb(db_path, read_only=False, memory_limit=memory_limit, threads=threads) as con:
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
    with catalog_path.open("w", encoding="utf-8", newline="\n") as fh:
        fh.write(text)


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
) -> tuple[BuildResult, int]:
    """Full Layer 1 rebuild (no double copy for default_*) chained with custom layer build."""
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
    base_id_path: Path | None = None
    custom_base_id_path: Path | None = None
    build_id_path: Path | None = None
    c1_tmp: Path | None = None
    c5_tmp: Path | None = None

    def _cleanup_on_fail() -> None:
        for tmp_p in (c1_tmp, c5_tmp):
            if tmp_p is not None and not tmp_p.is_symlink() and not tmp_p.is_junction():
                tmp_p.unlink(missing_ok=True)
        if write_started:
            for id_p in (build_id_path, custom_base_id_path, base_id_path):
                if id_p is not None and not id_p.is_symlink() and not id_p.is_junction():
                    id_p.unlink(missing_ok=True)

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
        try:
            lock_ctx = file_lock(lock_path, non_blocking=True)
            lock_ctx.__enter__()
        except TimeoutError:
            raise BuildError("another build holds build.lock", stage=None, exit_code=2) from None
        except ValueError as exc:
            raise BuildError(str(exc), stage=None, exit_code=2) from None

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
            train_db = duckdb_dir / "train.duckdb"
            train_wal = duckdb_dir / "train.duckdb.wal"
            blind_db = duckdb_dir / "blind.duckdb"
            catalog_path = actual_ws / "catalog.yaml"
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
                train_db,
                train_wal,
                blind_db,
                catalog_path,
            ):
                _reject_symlink_or_junction(p, p.name)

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

            raw_fp_sha256 = _compute_raw_fingerprint(val.fingerprints)
            talib_version = _talib_version_string()
            base_build_id = _compute_base_build_id(raw_fp_sha256, git_tree, talib_version, req_lock_sha256)
            _write_id_file(base_id_path, base_build_id)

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
            )
            os.replace(cus_res.custom_1h_path, c1_path)
            os.replace(cus_res.custom_5m_path, c5_path)
            _write_id_file(custom_base_id_path, base_build_id)

            custom_sha256 = _compute_custom_hash(custom_features)
            build_id = _compute_composite_build_id(base_build_id, custom_sha256)

            # Rebuild train.duckdb; create blind.duckdb only if absent (Branch A)
            current_stage = "view"
            _safe_unlink(train_db)
            _safe_unlink(train_wal)
            train_where = f"d.ts >= {_quote_literal(TRAIN_START)} AND d.ts < {_quote_literal(BLIND_START)}"
            _create_views(
                train_db,
                default_5m_path=d5_path,
                default_1h_path=d1_path,
                custom_5m_path=c5_path,
                custom_1h_path=c1_path,
                build_id_path=build_id_path,
                where_clause=train_where,
                memory_limit=memory_limit,
                threads=threads,
            )
            if not blind_db.exists():
                blind_where = f"d.ts >= {_quote_literal(BLIND_START)}"
                _create_views(
                    blind_db,
                    default_5m_path=d5_path,
                    default_1h_path=d1_path,
                    custom_5m_path=c5_path,
                    custom_1h_path=c1_path,
                    build_id_path=build_id_path,
                    where_clause=blind_where,
                    memory_limit=memory_limit,
                    threads=threads,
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
        finally:
            lock_ctx.__exit__(None, None, None)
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
    except RuntimeError as exc:
        _cleanup_on_fail()
        return _err_result(current_stage, str(exc), par_url, warnings, stream), 1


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

    def _cleanup_on_fail() -> None:
        for tmp_p in (c1_tmp, c5_tmp):
            if tmp_p is not None and not tmp_p.is_symlink() and not tmp_p.is_junction():
                tmp_p.unlink(missing_ok=True)
        if commit_started and build_id_path is not None:
            if not build_id_path.is_symlink() and not build_id_path.is_junction():
                build_id_path.unlink(missing_ok=True)

    try:
        active_cfg = load_config(config_path) if cfg is None else cfg
        par_url = active_cfg.oci.par_url

        wide_dir = active_cfg.paths.wide_parquet_dir
        for d in (wide_dir, actual_ws):
            _reject_symlink_or_junction(d, d.name)
        wide_dir.mkdir(parents=True, exist_ok=True)
        actual_ws.mkdir(parents=True, exist_ok=True)
        duckdb_tmp = wide_dir / "duckdb_tmp"

        lock_path = wide_dir / "build.lock"
        try:
            lock_ctx = file_lock(lock_path, non_blocking=True)
            lock_ctx.__enter__()
        except TimeoutError:
            raise BuildError("another build holds build.lock", stage=None, exit_code=2) from None
        except ValueError as exc:
            raise BuildError(str(exc), stage=None, exit_code=2) from None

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
            catalog_path = actual_ws / "catalog.yaml"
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
                catalog_path,
            ):
                _reject_symlink_or_junction(p, p.name)

            if not base_id_path.is_file() or not d5_path.is_file() or not d1_path.is_file():
                raise BuildError("default layer missing; run build-base first", stage=None, exit_code=2)
            base_build_id = _read_id_file(base_id_path)
            if _BUILD_ID_RE.fullmatch(base_build_id) is None:
                raise BuildError("BASE_BUILD_ID is invalid; run build-base first", stage=None, exit_code=2)

            if not catalog_path.is_file():
                raise BuildError("catalog.yaml missing; run build-base first", stage=None, exit_code=2)
            cat = yaml.safe_load(catalog_path.read_text(encoding="utf-8"))
            if not isinstance(cat, dict):
                raise BuildError("catalog.yaml is invalid; run build-base first", stage=None, exit_code=2)

            if (
                cat.get("base_build_id") != base_build_id
                or cat.get("git_tree") != git_tree
                or cat.get("requirements_lock_sha256") != req_lock_sha256
                or cat.get("talib_version") != talib_version
            ):
                raise BuildError(
                    "default layer metadata mismatch (git_tree/requirements.lock/talib_version); run build-base",
                    stage=None,
                    exit_code=2,
                )

            cat_symbols = cat.get("symbols")
            if not isinstance(cat_symbols, list) or not all(isinstance(s, str) for s in cat_symbols):
                raise BuildError("catalog.yaml symbols invalid; run build-base", stage=None, exit_code=2)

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
            )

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
                raw_fp_sha256=str(cat.get("raw_fingerprint_sha256", "")),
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
        finally:
            lock_ctx.__exit__(None, None, None)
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
    except RuntimeError as exc:
        _cleanup_on_fail()
        return _err_result(current_stage, str(exc), par_url, warnings, stream), 1

"""Fixed multi-island CLI runner for Layer 2 (run-train and run-blind)."""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import math
import os
import re
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath
from typing import Any, NoReturn

import duckdb
import numpy as np
import yaml

from backtest_engine.config import REPO_ROOT, ConfigError, load_config, redact
from backtest_engine.duckdb_util import _quote_ident, file_lock, open_duckdb
from backtest_engine.matcher import TradeRecord, match_signals
from backtest_engine.metrics import compute_report_metrics
from backtest_engine.signals import evaluate_direction_signals
from backtest_engine.yaml_rules import (
    DEFAULT_TIMEFRAME,
    MAX_YAML_BYTES,
    TIMEFRAMES,
    StrategyRule,
    YamlRuleError,
    parse_strategy_yaml,
)

_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_HEX12_RE = re.compile(r"^[0-9a-f]{12}$")
_NONNEG_INT_RE = re.compile(r"^[0-9]+$")
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:$")

_RESERVED_YAML_WORDS = frozenset({"on", "off", "yes", "no", "true", "false", "null"})
_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_MERGE_TAG = "tag:yaml.org,2002:merge"
_BOOL_TAG = "tag:yaml.org,2002:bool"
_NULL_TAG = "tag:yaml.org,2002:null"
_INT_TAG = "tag:yaml.org,2002:int"
_FLOAT_TAG = "tag:yaml.org,2002:float"
_STRICT_INT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)$")

_CSV_COLUMNS: tuple[str, ...] = (
    "symbol",
    "direction",
    "entry_ts",
    "exit_ts",
    "entry_price",
    "exit_price",
    "raw_return",
    "hold_bars",
    "exit_reason",
)

_MAX_STDOUT_BYTES = 1024


class _RunnerError(RuntimeError):
    def __init__(self, error_kind: str, message: str, *, strategy_id: str | None = None) -> None:
        super().__init__(message)
        self.error_kind = error_kind
        self.strategy_id = strategy_id


class _StrictMetaLoader(yaml.SafeLoader):  # type: ignore[misc]  # PyYAML has no stubs
    """Lightweight Strict SafeLoader used to pre-read timeframe from single raw_bytes snapshot."""

    def compose_node(self, parent: yaml.Node | None, index: object) -> yaml.Node | None:
        if self.check_event(yaml.AliasEvent):
            raise YamlRuleError("YAML alias is not allowed") from None
        event = self.peek_event()
        if getattr(event, "anchor", None) is not None:
            raise YamlRuleError("YAML anchor is not allowed") from None
        if isinstance(event, yaml.ScalarEvent):
            is_implicit = any(event.implicit)
        elif isinstance(event, (yaml.SequenceStartEvent, yaml.MappingStartEvent)):
            is_implicit = bool(event.implicit)
        else:
            is_implicit = True
        if event.tag is not None and not is_implicit:
            raise YamlRuleError("explicit YAML tag is not allowed") from None
        return super().compose_node(parent, index)

    def construct_scalar(self, node: yaml.ScalarNode) -> object:
        if node.style is None:
            if node.tag in (_BOOL_TAG, _NULL_TAG) or node.value.lower() in _RESERVED_YAML_WORDS:
                raise YamlRuleError("unquoted YAML reserved word is not allowed") from None
            if node.tag == _INT_TAG and not _STRICT_INT_RE.fullmatch(node.value):
                raise YamlRuleError("non-decimal or underscored integer literal is not allowed") from None
            if node.tag == _FLOAT_TAG and (":" in node.value or "_" in node.value):
                raise YamlRuleError("sexagesimal or underscored float literal is not allowed") from None
        return super().construct_scalar(node)

    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Any, Any]:
        mapping: dict[Any, Any] = {}
        for key_node, value_node in node.value:
            if key_node.tag == _MERGE_TAG:
                raise YamlRuleError("YAML merge key '<<' is not allowed") from None
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, str):
                raise YamlRuleError("YAML mapping keys must be strings") from None
            if key in mapping:
                raise YamlRuleError(f"duplicate YAML key is not allowed: {key!r}") from None
            mapping[key] = self.construct_object(value_node, deep=deep)
        return mapping


def _norm_zero(val: float) -> float:
    return 0.0 if val == 0.0 else float(val)


def _sanitize_str(text: str, par_url: str) -> str:
    safe = text.encode("utf-8", errors="backslashreplace").decode("utf-8")
    return redact(safe, par_url)


def _truncate_redacted(val: object, par_url: str, limit: int = 64) -> str | None:
    if val is None:
        return None
    return _sanitize_str(str(val), par_url)[:limit]


def _to_json_line(payload: dict[str, object], par_url: str) -> str:
    clean = _sanitize_obj(payload, par_url)
    line = json.dumps(clean, ensure_ascii=True, allow_nan=False, separators=(",", ":"))
    if len((line + "\n").encode("utf-8")) >= _MAX_STDOUT_BYTES:
        fallback: dict[str, object] = {
            "status": _truncate_redacted(payload.get("status", "error"), par_url, 16) or "error",
            "error_kind": _truncate_redacted(payload.get("error_kind"), par_url, 64),
            "direction": _truncate_redacted(payload.get("direction"), par_url, 64),
            "run_id": _truncate_redacted(payload.get("run_id"), par_url, 64),
            "iter": payload.get("iter"),
            "strategy_id": _truncate_redacted(payload.get("strategy_id"), par_url, 64),
            "error_message": "message truncated",
        }
        line = json.dumps(
            _sanitize_obj(fallback, par_url),
            ensure_ascii=True,
            allow_nan=False,
            separators=(",", ":"),
        )
        if len((line + "\n").encode("utf-8")) >= _MAX_STDOUT_BYTES:
            minimal = {
                "status": _truncate_redacted(payload.get("status", "error"), par_url, 16) or "error",
                "error_kind": _truncate_redacted(payload.get("error_kind"), par_url, 64),
                "error_message": "message truncated",
            }
            line = json.dumps(
                _sanitize_obj(minimal, par_url),
                ensure_ascii=True,
                allow_nan=False,
                separators=(",", ":"),
            )
    return line


def _sanitize_obj(obj: object, par_url: str = "") -> object:
    if obj is None or isinstance(obj, bool):
        return obj
    if isinstance(obj, (np.bool_,)):
        return bool(obj)
    if isinstance(obj, (int, np.integer)):
        return int(obj)
    if isinstance(obj, (float, np.floating)):
        fval = float(obj)
        if not math.isfinite(fval):
            return None
        return _norm_zero(fval)
    if isinstance(obj, datetime):
        dt = obj.astimezone(UTC).replace(tzinfo=None) if obj.tzinfo is not None else obj
        return dt.isoformat(timespec="seconds")
    if isinstance(obj, str):
        return _sanitize_str(obj, par_url)
    if isinstance(obj, Path):
        return _sanitize_str(obj.as_posix(), par_url)
    if isinstance(obj, dict):
        return {_sanitize_str(str(k), par_url): _sanitize_obj(v, par_url) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_obj(v, par_url) for v in obj]
    return _sanitize_str(str(obj), par_url)


def _assert_no_nonfinite_float(obj: object) -> None:
    if isinstance(obj, float) and not math.isfinite(obj):
        raise _RunnerError("internal", "non-finite float detected in serialized report")
    if isinstance(obj, dict):
        for v in obj.values():
            _assert_no_nonfinite_float(v)
    elif isinstance(obj, list):
        for v in obj:
            _assert_no_nonfinite_float(v)


def _dump_report_exclusive(path: Path, report: dict[str, object], par_url: str) -> None:
    sanitized = _sanitize_obj(report, par_url)
    dumped = yaml.safe_dump(sanitized, sort_keys=False, allow_unicode=True)
    round_trip = yaml.safe_load(dumped)
    _assert_no_nonfinite_float(round_trip)

    _check_safe_path(path, "report path")
    path.parent.mkdir(parents=True, exist_ok=True)
    _check_safe_path(path, "report path")
    with path.open("x", encoding="utf-8", newline="\n") as fh:
        fh.write(dumped)


def _check_safe_path(
    path: Path,
    label: str,
    *,
    base_dir: Path | None = None,
    error_kind: str = "yaml_schema",
) -> Path:
    raw = str(path)
    if "\x00" in raw:
        raise _RunnerError(error_kind, f"{label} must not contain NUL bytes")
    if raw.startswith(("\\\\", "//")):
        raise _RunnerError(error_kind, f"{label} must not be a UNC path")
    abs_path = Path(os.path.abspath(raw))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink():
            raise _RunnerError(error_kind, f"{label} must not be or traverse a symlink")
        if candidate.is_junction():
            raise _RunnerError(error_kind, f"{label} must not be or traverse an NTFS junction")
    resolved = abs_path.resolve()
    if base_dir is not None:
        base_resolved = base_dir.resolve()
        if not resolved.is_relative_to(base_resolved):
            raise _RunnerError(error_kind, f"{label} escapes allowed directory")
    return resolved


def _validate_ident(value: str, label: str) -> str:
    if not isinstance(value, str) or not _IDENT_RE.fullmatch(value):
        raise _RunnerError("yaml_schema", f"{label} must match [a-z][a-z0-9_]{{0,63}}: {value!r}")
    if value in _RESERVED_YAML_WORDS:
        raise _RunnerError("yaml_schema", f"{label} must not be a PyYAML reserved word: {value!r}")
    if value in _WINDOWS_RESERVED_NAMES:
        raise _RunnerError("yaml_schema", f"{label} must not be a Windows reserved device name: {value!r}")
    return value


def _validate_strategy_filename(name: str) -> str:
    if not isinstance(name, str) or not name or "\x00" in name:
        raise _RunnerError("yaml_schema", "strategy must be a valid .yaml basename")
    if "/" in name or "\\" in name or ".." in name or ":" in name:
        raise _RunnerError("yaml_schema", f"strategy must be a plain .yaml basename: {name!r}")
    if not name.endswith(".yaml"):
        raise _RunnerError("yaml_schema", f"strategy must end with .yaml: {name!r}")
    stem = name[:-5]
    _validate_ident(stem, "strategy stem")
    return name


def _validate_abs_drive_path(raw: str | Path, label: str, *, base_dir: Path) -> Path:
    s = str(raw)
    if "\x00" in s:
        raise _RunnerError("yaml_schema", f"{label} must not contain NUL bytes")
    if s.startswith(("\\\\", "//")):
        raise _RunnerError("yaml_schema", f"{label} must not be a UNC path")
    wp = PureWindowsPath(s)
    if not _WINDOWS_DRIVE_RE.fullmatch(wp.drive) or not wp.is_absolute():
        raise _RunnerError("yaml_schema", f"{label} must be an absolute path with drive letter")
    for part in wp.parts[1:]:
        if ":" in part:
            raise _RunnerError("yaml_schema", f"{label} must not contain alternate data stream syntax")
        if part.endswith((".", " ")):
            raise _RunnerError("yaml_schema", f"{label} path segments must not end with a dot or space")
        if part.split(".", 1)[0].lower() in _WINDOWS_RESERVED_NAMES:
            raise _RunnerError("yaml_schema", f"{label} must not use a Windows reserved device name")
    p = Path(s)
    if not p.is_absolute():
        raise _RunnerError("yaml_schema", f"{label} must be an absolute path with drive letter")
    resolved = _check_safe_path(p, label, base_dir=base_dir)
    if resolved == base_dir.resolve():
        raise _RunnerError("yaml_schema", f"{label} must point to a file inside the allowed directory")
    return resolved


def _reject_forbidden_blind_path(path: Path, base_dir: Path, label: str) -> None:
    if path.name.lower() in ("trials.jsonl", "trials.jsonl.lock"):
        raise _RunnerError("yaml_schema", f"{label} must not be named trials.jsonl or trials.jsonl.lock")
    for part in path.resolve().relative_to(base_dir.resolve()).parts:
        if part.lower() == "reports":
            raise _RunnerError("yaml_schema", f"{label} must not contain a reports directory segment")


def _read_hex12_strict(path: Path, label: str) -> str:
    _check_safe_path(path, label, error_kind="dataset_unavailable")
    if not path.is_file():
        raise _RunnerError("dataset_unavailable", f"missing required ID file: {label}")
    try:
        raw_bytes = path.read_bytes()
        text = raw_bytes.decode("utf-8")
    except (OSError, UnicodeDecodeError):
        raise _RunnerError("dataset_unavailable", f"unreadable required ID file: {label}") from None
    if not _HEX12_RE.fullmatch(text):
        raise _RunnerError("dataset_unavailable", f"invalid ID format in {label}")
    return text


def _verify_three_ids(wide_dir: Path, db_path: Path) -> tuple[str, str, str]:
    _check_safe_path(db_path, "duckdb path", error_kind="dataset_unavailable")
    if not db_path.is_file():
        raise _RunnerError("dataset_unavailable", f"database file not found: {db_path.name}")
    base_id = _read_hex12_strict(wide_dir / "BASE_BUILD_ID", "BASE_BUILD_ID")
    custom_base_id = _read_hex12_strict(wide_dir / "CUSTOM_BASE_BUILD_ID", "CUSTOM_BASE_BUILD_ID")
    build_id = _read_hex12_strict(wide_dir / "BUILD_ID", "BUILD_ID")
    if custom_base_id != base_id:
        raise _RunnerError("dataset_unavailable", "CUSTOM_BASE_BUILD_ID does not match BASE_BUILD_ID")
    return base_id, custom_base_id, build_id


def _read_strategy_bytes(path: Path, base_dir: Path) -> tuple[bytes, str]:
    resolved = _check_safe_path(path, "strategy path", base_dir=base_dir)
    try:
        st = resolved.lstat()
    except OSError:
        raise _RunnerError("yaml_schema", "strategy YAML file does not exist or cannot be inspected") from None
    if st.st_size > MAX_YAML_BYTES:
        raise _RunnerError("yaml_schema", f"strategy YAML exceeds max size of {MAX_YAML_BYTES} bytes")
    try:
        with resolved.open("rb") as fh:
            raw_bytes = fh.read(MAX_YAML_BYTES + 1)
    except OSError:
        raise _RunnerError("yaml_schema", "strategy YAML file could not be read") from None
    if len(raw_bytes) > MAX_YAML_BYTES:
        raise _RunnerError("yaml_schema", f"strategy YAML exceeds max size of {MAX_YAML_BYTES} bytes")
    sha12 = hashlib.sha256(raw_bytes).hexdigest()[:12]
    return raw_bytes, sha12


def _preread_timeframe(raw_bytes: bytes) -> str:
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise _RunnerError("yaml_schema", "strategy YAML must be valid UTF-8") from None
    try:
        loaded = yaml.load(text, Loader=_StrictMetaLoader)
    except YamlRuleError as exc:
        raise _RunnerError("yaml_schema", str(exc)) from None
    except (yaml.YAMLError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise _RunnerError("yaml_schema", "failed to parse strategy YAML") from None
    if not isinstance(loaded, dict):
        raise _RunnerError("yaml_schema", "strategy YAML root must be a mapping")
    if "timeframe" not in loaded:
        return DEFAULT_TIMEFRAME
    tf = loaded["timeframe"]
    if not isinstance(tf, str) or tf not in TIMEFRAMES:
        raise _RunnerError("yaml_schema", f"timeframe must be one of {sorted(TIMEFRAMES)}")
    return tf


def _empty_report(
    *,
    direction: str,
    run_id: str,
    iter_num: int | None,
    dataset: str,
    status: str,
    error_kind: str | None,
    error_message: str | None,
    strategy_id: str | None = None,
    base_build_id: str | None = None,
    build_id: str | None = None,
) -> dict[str, object]:
    return {
        "status": status,
        "error_kind": error_kind,
        "error_message": error_message,
        "direction": direction,
        "run_id": run_id,
        "iter": iter_num,
        "strategy_id": strategy_id,
        "dataset": dataset,
        "base_build_id": base_build_id,
        "build_id": build_id,
        "cost_model": "spread_only",
        "actual_start_ts": None,
        "actual_end_ts": None,
        "signal_warnings": [],
        "overall": None,
        "by_direction": None,
        "by_year": {},
        "by_symbol": {},
    }


def _reject_json_constant(val: str) -> NoReturn:
    raise ValueError(f"non-standard JSON constant rejected: {val}")


def _append_trial_locked(run_dir: Path, row: dict[str, object], par_url: str) -> None:
    trials_path = run_dir / "trials.jsonl"
    lock_path = run_dir / "trials.jsonl.lock"
    _check_safe_path(trials_path, "trials.jsonl")
    _check_safe_path(lock_path, "trials.jsonl.lock")

    line_obj = _sanitize_obj(row, par_url)
    line = json.dumps(line_obj, ensure_ascii=True, allow_nan=False, separators=(",", ":")) + "\n"

    with file_lock(lock_path, non_blocking=False, timeout_s=30.0):
        if trials_path.exists():
            data = trials_path.read_bytes()
            if len(data) > 0:
                if not data.endswith(b"\n"):
                    raise _RunnerError("internal", "trials.jsonl is missing trailing newline")
                try:
                    existing_text = data.decode("utf-8")
                except UnicodeDecodeError:
                    raise _RunnerError("internal", "trials.jsonl contains invalid UTF-8") from None
                if "\r" in existing_text:
                    raise _RunnerError("internal", "trials.jsonl contains CR character")
                for raw_line in existing_text.split("\n")[:-1]:
                    if not raw_line.strip():
                        raise _RunnerError("internal", "trials.jsonl contains an empty line")
                    try:
                        parsed = json.loads(raw_line, parse_constant=_reject_json_constant)
                    except (json.JSONDecodeError, ValueError):
                        raise _RunnerError("internal", "trials.jsonl contains a corrupt JSON line") from None
                    if not isinstance(parsed, dict):
                        raise _RunnerError("internal", "trials.jsonl line is not a JSON object")
        with trials_path.open("a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)


def _execute_backtest(
    *,
    db_path: Path,
    wide_dir: Path,
    build_id: str,
    raw_bytes: bytes,
    timeframe: str,
) -> tuple[StrategyRule, dict[str, object], str | None, str | None, list[dict[str, object]]]:
    view_name = f"features_{timeframe}"
    try:
        ctx = open_duckdb(db_path, temp_directory=wide_dir / "duckdb_tmp")
        con = ctx.__enter__()
    except (duckdb.Error, ValueError, OSError):
        raise _RunnerError("dataset_unavailable", "failed to open database") from None

    try:
        try:
            meta_rows = con.execute("SELECT build_id FROM build_meta").fetchall()
        except duckdb.Error:
            raise _RunnerError("dataset_unavailable", "failed to read build_meta view") from None
        if len(meta_rows) != 1 or meta_rows[0][0] != build_id:
            raise _RunnerError("dataset_unavailable", "build_meta build_id mismatch")

        try:
            desc_rows = con.execute(f"DESCRIBE {view_name}").fetchall()
        except duckdb.Error:
            raise _RunnerError("dataset_unavailable", f"failed to describe {view_name}") from None
        valid_columns = [str(r[0]) for r in desc_rows]

        try:
            rule = parse_strategy_yaml(raw_bytes, valid_columns=valid_columns)
        except YamlRuleError as exc:
            raise _RunnerError(exc.error_kind, str(exc)) from None

        proj_cols = rule.projection_columns
        quoted_cols = ", ".join(_quote_ident(c) for c in proj_cols)
        select_sql = f"SELECT {quoted_cols} FROM {view_name} WHERE symbol = ? ORDER BY ts"

        all_trades: list[TradeRecord] = []
        all_warnings: list[dict[str, object]] = []
        reentry_by_dir: dict[str, int] = {"long": 0, "short": 0}
        enabled_dirs: list[str] = []
        if rule.long is not None:
            enabled_dirs.append("long")
        if rule.short is not None:
            enabled_dirs.append("short")

        min_ts: datetime | None = None
        max_ts: datetime | None = None

        for sym in rule.symbols:
            try:
                rows = con.execute(select_sql, [sym]).fetchall()
            except duckdb.Error:
                raise _RunnerError(
                    "dataset_unavailable",
                    f"failed to query {view_name} for {sym}",
                    strategy_id=rule.strategy_id,
                ) from None
            if not rows:
                raise _RunnerError(
                    "dataset_unavailable",
                    f"no rows returned for symbol {sym}",
                    strategy_id=rule.strategy_id,
                )

            col_data: dict[str, list[object]] = {c: [] for c in proj_cols}
            for row in rows:
                for idx, c in enumerate(proj_cols):
                    col_data[c].append(row[idx])

            ts_list = col_data["ts"]
            first_ts = ts_list[0]
            last_ts = ts_list[-1]
            if isinstance(first_ts, datetime):
                min_ts = first_ts if min_ts is None else min(min_ts, first_ts)
            if isinstance(last_ts, datetime):
                max_ts = last_ts if max_ts is None else max(max_ts, last_ts)

            try:
                arrays: dict[str, np.ndarray] = {}
                for c in proj_cols:
                    if c in ("ts", "symbol"):
                        continue
                    arrays[c] = np.array(
                        [np.nan if v is None else float(v) for v in col_data[c]],  # type: ignore[arg-type]
                        dtype=np.float64,
                    )

                quote_kwargs = {
                    "bid_open": arrays["bid_open"],
                    "bid_high": arrays["bid_high"],
                    "bid_low": arrays["bid_low"],
                    "bid_close": arrays["bid_close"],
                    "ask_open": arrays["ask_open"],
                    "ask_high": arrays["ask_high"],
                    "ask_low": arrays["ask_low"],
                    "ask_close": arrays["ask_close"],
                }

                if rule.long is not None:
                    e_sig, x_sig, warns = evaluate_direction_signals(rule.long, arrays, direction="long")
                    all_warnings.extend(warns)
                    sym_trades, re_cnt = match_signals(
                        symbol=sym,
                        ts=ts_list,
                        **quote_kwargs,
                        entry_sig=e_sig,
                        exit_sig=x_sig,
                        direction="long",
                        timeframe=rule.timeframe,
                        stop_loss_pct=rule.stop_loss_pct,
                        stop_is_system=rule.stop_is_system,
                        take_profit_pct=rule.take_profit_pct,
                        max_hold_bars=rule.max_hold_bars,
                    )
                    all_trades.extend(sym_trades)
                    reentry_by_dir["long"] += re_cnt

                if rule.short is not None:
                    e_sig, x_sig, warns = evaluate_direction_signals(rule.short, arrays, direction="short")
                    all_warnings.extend(warns)
                    sym_trades, re_cnt = match_signals(
                        symbol=sym,
                        ts=ts_list,
                        **quote_kwargs,
                        entry_sig=e_sig,
                        exit_sig=x_sig,
                        direction="short",
                        timeframe=rule.timeframe,
                        stop_loss_pct=rule.stop_loss_pct,
                        stop_is_system=rule.stop_is_system,
                        take_profit_pct=rule.take_profit_pct,
                        max_hold_bars=rule.max_hold_bars,
                    )
                    all_trades.extend(sym_trades)
                    reentry_by_dir["short"] += re_cnt
            except (ValueError, TypeError, OverflowError) as exc:
                raise _RunnerError("internal", str(exc), strategy_id=rule.strategy_id) from None
    finally:
        ctx.__exit__(None, None, None)

    try:
        metrics = compute_report_metrics(
            all_trades,
            symbols=rule.symbols,
            enabled_directions=enabled_dirs,
            reentry_by_direction=reentry_by_dir,
        )
    except (ValueError, TypeError, OverflowError) as exc:
        raise _RunnerError("internal", str(exc), strategy_id=rule.strategy_id) from None
    metrics["__trades__"] = all_trades
    start_s = min_ts.isoformat(timespec="seconds") if min_ts is not None else None
    end_s = max_ts.isoformat(timespec="seconds") if max_ts is not None else None
    return rule, metrics, start_s, end_s, all_warnings


def run_train(
    *,
    direction: str,
    run_id: str,
    strategy: str,
    iter_num: int,
    hypothesis: str,
    config_path: Path | str | None = None,
    workspace_root: Path | None = None,
) -> tuple[int, str]:
    """Execute one training backtest inside an isolated direction/run directory."""
    par_url = ""
    try:
        cfg = load_config(config_path)
        par_url = cfg.oci.par_url
    except ConfigError as exc:
        return 1, _to_json_line(
            {
                "status": "error",
                "error_kind": "dataset_unavailable",
                "error_message": str(exc),
                "direction": direction,
                "run_id": run_id,
                "iter": iter_num,
                "strategy_id": None,
            },
            par_url,
        )

    try:
        _validate_ident(direction, "direction")
        _validate_ident(run_id, "run_id")
        _validate_strategy_filename(strategy)
        if isinstance(iter_num, bool) or type(iter_num) is not int or iter_num < 0:
            raise _RunnerError("yaml_schema", "iter must be a non-negative integer")
        if not isinstance(hypothesis, str) or not hypothesis.strip():
            raise _RunnerError("yaml_schema", "hypothesis must be a non-empty string")
    except _RunnerError as exc:
        return 1, _to_json_line(
            {
                "status": "error",
                "error_kind": exc.error_kind,
                "error_message": str(exc),
                "direction": direction,
                "run_id": run_id,
                "iter": iter_num,
                "strategy_id": None,
            },
            par_url,
        )

    ws_root = REPO_ROOT if workspace_root is None else workspace_root
    run_dir = ws_root / "strategy_search" / "directions" / direction / run_id
    strat_dir = run_dir / "strategies"
    strat_path = strat_dir / strategy
    reports_dir = run_dir / "reports"
    report_path = reports_dir / f"iter_{iter_num:04d}.yaml"
    rel_report_posix = f"strategy_search/directions/{direction}/{run_id}/reports/iter_{iter_num:04d}.yaml"

    try:
        _check_safe_path(run_dir, "run directory", base_dir=ws_root)
        _check_safe_path(report_path, "report path", base_dir=ws_root)
    except _RunnerError as exc:
        return 1, _to_json_line(
            {
                "status": "error",
                "error_kind": exc.error_kind,
                "error_message": str(exc),
                "direction": direction,
                "run_id": run_id,
                "iter": iter_num,
                "strategy_id": None,
            },
            par_url,
        )

    if report_path.exists():
        return 1, _to_json_line(
            {
                "status": "error",
                "error_kind": "internal",
                "error_message": f"report already exists: {rel_report_posix}",
                "direction": direction,
                "run_id": run_id,
                "iter": iter_num,
                "strategy_id": None,
            },
            par_url,
        )

    base_id: str | None = None
    build_id: str | None = None
    strategy_id: str | None = None
    strategy_sha12: str | None = None
    enabled_dirs: list[str] = []
    report: dict[str, object]
    trial_row: dict[str, object]
    rc = 0

    try:
        db_path = cfg.paths.duckdb_dir / "train.duckdb"
        base_id, _custom_base_id, build_id = _verify_three_ids(cfg.paths.wide_parquet_dir, db_path)
        raw_bytes, strategy_sha12 = _read_strategy_bytes(strat_path, strat_dir)
        timeframe = _preread_timeframe(raw_bytes)
        rule, metrics, start_s, end_s, warnings = _execute_backtest(
            db_path=db_path,
            wide_dir=cfg.paths.wide_parquet_dir,
            build_id=build_id,
            raw_bytes=raw_bytes,
            timeframe=timeframe,
        )
        strategy_id = rule.strategy_id
        if rule.long is not None:
            enabled_dirs.append("long")
        if rule.short is not None:
            enabled_dirs.append("short")
        overall = metrics["overall"]
        assert isinstance(overall, dict)
        report = {
            "status": "ok",
            "error_kind": None,
            "error_message": None,
            "direction": direction,
            "run_id": run_id,
            "iter": iter_num,
            "strategy_id": strategy_id,
            "dataset": "train",
            "base_build_id": base_id,
            "build_id": build_id,
            "cost_model": "spread_only",
            "actual_start_ts": start_s,
            "actual_end_ts": end_s,
            "signal_warnings": warnings,
            "overall": overall,
            "by_direction": metrics["by_direction"],
            "by_year": metrics["by_year"],
            "by_symbol": metrics["by_symbol"],
        }
        trial_row = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "direction": direction,
            "run_id": run_id,
            "iter": iter_num,
            "directions": enabled_dirs,
            "strategy_id": strategy_id,
            "strategy_sha256": strategy_sha12,
            "base_build_id": base_id,
            "build_id": build_id,
            "status": "ok",
            "trade_count": overall["trade_count"],
            "total_return_sum": overall["total_return_sum"],
            "win_rate": overall["win_rate"],
            "profit_factor": overall["profit_factor"],
            "max_drawdown_ledger": overall["max_drawdown_ledger"],
            "hypothesis": redact(hypothesis, par_url),
            "report_path": rel_report_posix,
        }
    except _RunnerError as exc:
        rc = 1
        if strategy_id is None and exc.strategy_id is not None:
            strategy_id = exc.strategy_id
        err_msg = redact(str(exc), par_url)
        report = _empty_report(
            direction=direction,
            run_id=run_id,
            iter_num=iter_num,
            dataset="train",
            status="error",
            error_kind=exc.error_kind,
            error_message=err_msg,
            strategy_id=strategy_id,
            base_build_id=base_id,
            build_id=build_id,
        )
        trial_row = {
            "ts": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "direction": direction,
            "run_id": run_id,
            "iter": iter_num,
            "directions": [],
            "strategy_id": strategy_id,
            "strategy_sha256": strategy_sha12,
            "base_build_id": base_id,
            "build_id": build_id,
            "status": "error",
            "trade_count": None,
            "total_return_sum": None,
            "win_rate": None,
            "profit_factor": None,
            "max_drawdown_ledger": None,
            "hypothesis": redact(hypothesis, par_url),
            "report_path": rel_report_posix,
        }

    try:
        _dump_report_exclusive(report_path, report, par_url)
    except FileExistsError:
        return 1, _to_json_line(
            {
                "status": "error",
                "error_kind": "internal",
                "error_message": f"report already exists: {rel_report_posix}",
                "direction": direction,
                "run_id": run_id,
                "iter": iter_num,
                "strategy_id": strategy_id,
            },
            par_url,
        )
    except (_RunnerError, OSError, yaml.YAMLError, UnicodeEncodeError) as exc:
        return 1, _to_json_line(
            {
                "status": "error",
                "error_kind": "internal",
                "error_message": redact(str(exc), par_url),
                "direction": direction,
                "run_id": run_id,
                "iter": iter_num,
                "strategy_id": strategy_id,
            },
            par_url,
        )

    try:
        _append_trial_locked(run_dir, trial_row, par_url)
    except (_RunnerError, OSError, TimeoutError, ValueError) as exc:
        return 1, _to_json_line(
            {
                "status": "error",
                "error_kind": "internal",
                "error_message": f"orphan report {rel_report_posix}: {redact(str(exc), par_url)}",
                "direction": direction,
                "run_id": run_id,
                "iter": iter_num,
                "strategy_id": strategy_id,
                "report_path": rel_report_posix,
            },
            par_url,
        )

    return rc, _to_json_line(
        {
            "status": report["status"],
            "error_kind": report["error_kind"],
            "direction": direction,
            "run_id": run_id,
            "iter": iter_num,
            "strategy_id": strategy_id,
            "base_build_id": base_id,
            "build_id": build_id,
            "trade_count": trial_row["trade_count"],
            "report_path": rel_report_posix,
        },
        par_url,
    )


def run_blind(
    *,
    direction: str,
    run_id: str,
    strategy: str,
    out_report: Path | str,
    dump_trades: Path | str | None = None,
    config_path: Path | str | None = None,
    workspace_root: Path | None = None,
) -> tuple[int, str]:
    """Execute one manual blind backtest locked inside blind_reports_dir without writing trials.jsonl."""
    par_url = ""
    try:
        cfg = load_config(config_path)
        par_url = cfg.oci.par_url
    except ConfigError as exc:
        return 1, _to_json_line(
            {
                "status": "error",
                "error_kind": "dataset_unavailable",
                "error_message": str(exc),
                "direction": direction,
                "run_id": run_id,
                "strategy_id": None,
            },
            par_url,
        )

    try:
        _validate_ident(direction, "direction")
        _validate_ident(run_id, "run_id")
        _validate_strategy_filename(strategy)
        blind_dir = cfg.paths.blind_reports_dir
        out_rep_path = _validate_abs_drive_path(out_report, "out-report", base_dir=blind_dir)
        _reject_forbidden_blind_path(out_rep_path, blind_dir, "out-report")
        dump_path: Path | None = None
        if dump_trades is not None:
            dump_path = _validate_abs_drive_path(dump_trades, "dump-trades", base_dir=blind_dir)
            _reject_forbidden_blind_path(dump_path, blind_dir, "dump-trades")
            if dump_path == out_rep_path:
                raise _RunnerError("yaml_schema", "out-report and dump-trades must be different paths")
        if out_rep_path.exists():
            raise _RunnerError("internal", "out-report already exists")
        if dump_path is not None and dump_path.exists():
            raise _RunnerError("internal", "dump-trades already exists")
    except _RunnerError as exc:
        return 1, _to_json_line(
            {
                "status": "error",
                "error_kind": exc.error_kind,
                "error_message": str(exc),
                "direction": direction,
                "run_id": run_id,
                "strategy_id": None,
            },
            par_url,
        )

    ws_root = REPO_ROOT if workspace_root is None else workspace_root
    strat_dir = ws_root / "strategy_search" / "directions" / direction / run_id / "strategies"
    strat_path = strat_dir / strategy

    base_id: str | None = None
    build_id: str | None = None
    strategy_id: str | None = None
    trades_out: list[TradeRecord] = []
    rc = 0
    report: dict[str, object]

    try:
        db_path = cfg.paths.duckdb_dir / "blind.duckdb"
        base_id, _custom_base_id, build_id = _verify_three_ids(cfg.paths.wide_parquet_dir, db_path)
        raw_bytes, _sha12 = _read_strategy_bytes(strat_path, strat_dir)
        timeframe = _preread_timeframe(raw_bytes)
        rule, metrics, start_s, end_s, warnings = _execute_backtest(
            db_path=db_path,
            wide_dir=cfg.paths.wide_parquet_dir,
            build_id=build_id,
            raw_bytes=raw_bytes,
            timeframe=timeframe,
        )
        strategy_id = rule.strategy_id
        trades_obj = metrics.pop("__trades__")
        assert isinstance(trades_obj, list)
        trades_out = trades_obj
        report = {
            "status": "ok",
            "error_kind": None,
            "error_message": None,
            "direction": direction,
            "run_id": run_id,
            "iter": None,
            "strategy_id": strategy_id,
            "dataset": "blind",
            "base_build_id": base_id,
            "build_id": build_id,
            "cost_model": "spread_only",
            "actual_start_ts": start_s,
            "actual_end_ts": end_s,
            "signal_warnings": warnings,
            "overall": metrics["overall"],
            "by_direction": metrics["by_direction"],
            "by_year": metrics["by_year"],
            "by_symbol": metrics["by_symbol"],
        }
    except _RunnerError as exc:
        rc = 1
        if strategy_id is None and exc.strategy_id is not None:
            strategy_id = exc.strategy_id
        report = _empty_report(
            direction=direction,
            run_id=run_id,
            iter_num=None,
            dataset="blind",
            status="error",
            error_kind=exc.error_kind,
            error_message=redact(str(exc), par_url),
            strategy_id=strategy_id,
            base_build_id=base_id,
            build_id=build_id,
        )

    try:
        _dump_report_exclusive(out_rep_path, report, par_url)
        if dump_path is not None and rc == 0:
            _check_safe_path(dump_path, "dump-trades", base_dir=cfg.paths.blind_reports_dir)
            dump_path.parent.mkdir(parents=True, exist_ok=True)
            with dump_path.open("x", encoding="utf-8", newline="") as fh:
                writer = csv.writer(fh, lineterminator="\n")
                writer.writerow(_CSV_COLUMNS)
                for t in trades_out:
                    writer.writerow(
                        [
                            t.symbol,
                            t.direction,
                            t.entry_ts.isoformat(timespec="seconds"),
                            t.exit_ts.isoformat(timespec="seconds"),
                            repr(t.entry_price),
                            repr(t.exit_price),
                            repr(t.raw_return),
                            t.hold_bars,
                            t.exit_reason,
                        ]
                    )
    except (FileExistsError, _RunnerError, OSError, yaml.YAMLError, UnicodeEncodeError) as exc:
        return 1, _to_json_line(
            {
                "status": "error",
                "error_kind": "internal",
                "error_message": redact(str(exc), par_url),
                "direction": direction,
                "run_id": run_id,
                "strategy_id": strategy_id,
            },
            par_url,
        )

    ov = report.get("overall")
    tc = ov.get("trade_count") if isinstance(ov, dict) else None
    return rc, _to_json_line(
        {
            "status": report["status"],
            "error_kind": report["error_kind"],
            "direction": direction,
            "run_id": run_id,
            "strategy_id": strategy_id,
            "base_build_id": base_id,
            "build_id": build_id,
            "trade_count": tc,
        },
        par_url,
    )


class _RedactingArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        clean = redact(message, "")
        sys.stderr.write(f"error: {clean}\n")
        raise SystemExit(2)


def _parse_nonneg_int_arg(raw: str) -> int:
    if not _NONNEG_INT_RE.fullmatch(raw):
        raise argparse.ArgumentTypeError("iter must be a non-negative decimal integer")
    return int(raw)


def _build_parser() -> argparse.ArgumentParser:
    parser = _RedactingArgumentParser(prog="python -m backtest_engine.runner", add_help=False)
    sub = parser.add_subparsers(dest="command", required=True)

    p_train = sub.add_parser("run-train", add_help=False)
    p_train.add_argument("--direction", required=True)
    p_train.add_argument("--run", required=True, dest="run_id")
    p_train.add_argument("--strategy", required=True)
    p_train.add_argument("--iter", required=True, type=_parse_nonneg_int_arg, dest="iter_num")
    p_train.add_argument("--hypothesis", required=True)

    p_blind = sub.add_parser("run-blind", add_help=False)
    p_blind.add_argument("--direction", required=True)
    p_blind.add_argument("--run", required=True, dest="run_id")
    p_blind.add_argument("--strategy", required=True)
    p_blind.add_argument("--out-report", required=True, dest="out_report")
    p_blind.add_argument("--dump-trades", default=None, dest="dump_trades")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    try:
        parser = _build_parser()
        args = parser.parse_args(argv)
        if args.command == "run-train":
            rc, line = run_train(
                direction=args.direction,
                run_id=args.run_id,
                strategy=args.strategy,
                iter_num=args.iter_num,
                hypothesis=args.hypothesis,
            )
        else:
            rc, line = run_blind(
                direction=args.direction,
                run_id=args.run_id,
                strategy=args.strategy,
                out_report=args.out_report,
                dump_trades=args.dump_trades,
            )
    except (MemoryError, RecursionError, UnicodeDecodeError) as exc:
        rc = 1
        line = _to_json_line(
            {
                "status": "error",
                "error_kind": "internal",
                "error_message": type(exc).__name__,
            },
            "",
        )
    sys.stdout.write(line + "\n")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())

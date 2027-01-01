"""Strict YAML strategy rule parser and validator for Layer 2 (no data_layer/duckdb imports)."""

from __future__ import annotations

import difflib
import math
import os
import re
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

MAX_YAML_BYTES: int = 16 * 1024
MAX_DIRECTION_NODES: int = 8
MAX_RULE_DEPTH: int = 3

DEFAULT_TIMEFRAME: str = "5m"
TIMEFRAMES: frozenset[str] = frozenset({"5m", "1h"})

STOP_LOSS_PCT_WHITELIST: tuple[float, ...] = (0.002, 0.005, 0.01, 0.015, 0.02)
DEFAULT_STOP_LOSS_PCT: float = 0.02
TAKE_PROFIT_PCT_WHITELIST: tuple[float, ...] = (0.002, 0.005, 0.01, 0.015, 0.02, 0.03, 0.05)
MAX_HOLD_BARS_WHITELIST: tuple[int, ...] = (6, 12, 24, 48, 60, 120, 240)

QUOTE_COLUMNS: tuple[str, ...] = (
    "bid_open",
    "bid_high",
    "bid_low",
    "bid_close",
    "ask_open",
    "ask_high",
    "ask_low",
    "ask_close",
)
REQUIRED_BASE_COLUMNS: tuple[str, ...] = ("ts", "symbol", *QUOTE_COLUMNS)

LOGICAL_OPS: frozenset[str] = frozenset({"and", "or"})
COMPARE_OPS: frozenset[str] = frozenset(
    {
        "equal",
        "greater",
        "greater_equal",
        "less",
        "less_equal",
        "cross_above",
        "cross_below",
    }
)

_MERGE_TAG = "tag:yaml.org,2002:merge"
_BOOL_TAG = "tag:yaml.org,2002:bool"
_NULL_TAG = "tag:yaml.org,2002:null"
_INT_TAG = "tag:yaml.org,2002:int"
_FLOAT_TAG = "tag:yaml.org,2002:float"
_STRICT_INT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)$")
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

_IDENT_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SYMBOL_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
_NUMERIC_STR_RE = re.compile(r"^[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?$")

_TOP_LEVEL_KEYS = frozenset(
    {
        "strategy_id",
        "timeframe",
        "symbols",
        "stop_loss_pct",
        "take_profit_pct",
        "max_hold_bars",
        "long",
        "short",
    }
)
_DIRECTION_KEYS = frozenset({"entry", "exit"})
_FORBIDDEN_OPERAND_COLUMNS = frozenset({"ts", "symbol"})


class YamlRuleError(ValueError):
    """Raised when a strategy YAML violates syntax, schema, complexity, or feature registration rules."""

    def __init__(self, message: str, *, error_kind: str = "yaml_schema") -> None:
        super().__init__(message)
        self.error_kind = error_kind


@dataclass(frozen=True)
class CompareNode:
    op: str
    left: str
    right_column: str | None = None
    right_value: float | None = None


@dataclass(frozen=True)
class LogicNode:
    op: str
    children: tuple[RuleNode, ...]


RuleNode = CompareNode | LogicNode


@dataclass(frozen=True)
class DirectionRule:
    entry: RuleNode
    exit: RuleNode


@dataclass(frozen=True)
class StrategyRule:
    strategy_id: str
    timeframe: str
    symbols: tuple[str, ...]
    stop_loss_pct: float
    stop_is_system: bool
    take_profit_pct: float | None
    max_hold_bars: int | None
    long: DirectionRule | None
    short: DirectionRule | None
    referenced_columns: tuple[str, ...]
    projection_columns: tuple[str, ...]


class _StrictYamlLoader(yaml.SafeLoader):  # type: ignore[misc]  # PyYAML has no stubs
    """SafeLoader rejecting duplicate keys, anchors, aliases, merge keys, and unquoted reserved words."""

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


def _reject_unsafe_path(path: Path | str) -> Path:
    raw = str(path)
    if "\x00" in raw:
        raise YamlRuleError("strategy YAML path must not contain NUL bytes")
    if raw.startswith(("\\\\", "//")):
        raise YamlRuleError("strategy YAML path must not be a UNC path")
    abs_path = Path(os.path.abspath(raw))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink():
            raise YamlRuleError("strategy YAML path must not be or traverse a symlink")
        if candidate.is_junction():
            raise YamlRuleError("strategy YAML path must not be or traverse an NTFS junction")
    return abs_path


def _validate_strategy_id(value: object) -> str:
    if not isinstance(value, str):
        raise YamlRuleError("strategy_id must be a string")
    if not _IDENT_RE.fullmatch(value):
        raise YamlRuleError(f"strategy_id does not match [a-z][a-z0-9_]{{0,63}}: {value!r}")
    if value in _RESERVED_YAML_WORDS:
        raise YamlRuleError(f"strategy_id must not be a PyYAML reserved word: {value!r}")
    if value in _WINDOWS_RESERVED_NAMES:
        raise YamlRuleError(f"strategy_id must not be a Windows reserved device name: {value!r}")
    return value


def _validate_timeframe(value: object) -> str:
    if not isinstance(value, str) or value not in TIMEFRAMES:
        raise YamlRuleError(f"timeframe must be one of {sorted(TIMEFRAMES)}, got {value!r}")
    return value


def _validate_symbols(value: object) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        raise YamlRuleError("symbols must be a non-empty list")
    seen: set[str] = set()
    out: list[str] = []
    for item in value:
        if not isinstance(item, str) or not _SYMBOL_RE.fullmatch(item):
            raise YamlRuleError(f"invalid symbol: {item!r}")
        if item in seen:
            raise YamlRuleError(f"duplicate symbol is not allowed: {item!r}")
        seen.add(item)
        out.append(item)
    return tuple(out)


def _validate_pct_whitelist(value: object, field: str, whitelist: tuple[float, ...]) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise YamlRuleError(f"{field} must be a numeric value in {list(whitelist)}")
    try:
        fval = float(value)
    except OverflowError:
        raise YamlRuleError(f"{field} must be finite") from None
    if not math.isfinite(fval):
        raise YamlRuleError(f"{field} must be finite")
    if fval not in whitelist:
        raise YamlRuleError(f"{field} must be in {list(whitelist)}, got {fval!r}")
    return fval


def _validate_max_hold_bars(value: object) -> int:
    if isinstance(value, bool) or type(value) is not int:
        raise YamlRuleError(f"max_hold_bars must be an integer in {list(MAX_HOLD_BARS_WHITELIST)}")
    if value not in MAX_HOLD_BARS_WHITELIST:
        raise YamlRuleError(f"max_hold_bars must be in {list(MAX_HOLD_BARS_WHITELIST)}, got {value!r}")
    return value


def _validate_column(
    col: object,
    valid_set: frozenset[str],
    suggestion_pool: list[str],
    referenced: set[str],
) -> str:
    if not isinstance(col, str) or not col:
        raise YamlRuleError("rule column operand must be a non-empty string")
    if col in _FORBIDDEN_OPERAND_COLUMNS:
        raise YamlRuleError(f"rule operand must not reference forbidden column {col!r}")
    if col not in valid_set:
        suggestions = difflib.get_close_matches(col, suggestion_pool, n=3)
        hint = f" (did you mean: {', '.join(suggestions)})" if suggestions else ""
        raise YamlRuleError(
            f"feature_not_registered: {col!r}{hint}",
            error_kind="feature_not_registered",
        )
    referenced.add(col)
    return col


def _parse_rule_node(
    raw: object,
    valid_set: frozenset[str],
    suggestion_pool: list[str],
    referenced: set[str],
) -> tuple[RuleNode, int, int]:
    """Parse a single rule node and return (node, node_count, depth)."""
    if not isinstance(raw, dict) or len(raw) != 1:
        raise YamlRuleError("rule node must be a single-key mapping")
    (op, payload), = raw.items()
    if op in LOGICAL_OPS:
        if not isinstance(payload, list) or len(payload) < 2:
            raise YamlRuleError(f"logical operator {op!r} requires a list of at least 2 child nodes")
        children: list[RuleNode] = []
        total_nodes = 1
        max_child_depth = 0
        for item in payload:
            child_node, child_nodes, child_depth = _parse_rule_node(item, valid_set, suggestion_pool, referenced)
            children.append(child_node)
            total_nodes += child_nodes
            if child_depth > max_child_depth:
                max_child_depth = child_depth
        return LogicNode(op=op, children=tuple(children)), total_nodes, 1 + max_child_depth
    if op in COMPARE_OPS:
        if not isinstance(payload, list) or len(payload) != 2:
            raise YamlRuleError(f"comparison operator {op!r} requires exactly 2 operands")
        left_raw, right_raw = payload
        left_col = _validate_column(left_raw, valid_set, suggestion_pool, referenced)
        if isinstance(right_raw, str):
            if _NUMERIC_STR_RE.fullmatch(right_raw):
                raise YamlRuleError(
                    f"second operand of {op!r} must be a numeric literal (e.g. 1.0e-5) or column name, "
                    f"got string {right_raw!r}"
                )
            right_col = _validate_column(right_raw, valid_set, suggestion_pool, referenced)
            return CompareNode(op=op, left=left_col, right_column=right_col, right_value=None), 1, 1
        if isinstance(right_raw, bool) or not isinstance(right_raw, (int, float)):
            raise YamlRuleError(
                f"second operand of {op!r} must be a column name or finite int/float, got {type(right_raw).__name__}"
            )
        try:
            fval = float(right_raw)
        except OverflowError:
            raise YamlRuleError(f"second operand of {op!r} must be finite") from None
        if not math.isfinite(fval):
            raise YamlRuleError(f"second operand of {op!r} must be finite")
        return CompareNode(op=op, left=left_col, right_column=None, right_value=fval), 1, 1
    raise YamlRuleError(f"unsupported rule operator: {op!r}")


def _parse_direction(
    name: str,
    raw: object,
    valid_set: frozenset[str],
    suggestion_pool: list[str],
    referenced: set[str],
) -> DirectionRule:
    if not isinstance(raw, dict):
        raise YamlRuleError(f"{name} section must be a mapping")
    keys = set(raw.keys())
    unknown = sorted(keys - _DIRECTION_KEYS)
    if unknown:
        raise YamlRuleError(f"unknown key(s) in {name}: {unknown}")
    missing = sorted(_DIRECTION_KEYS - keys)
    if missing:
        raise YamlRuleError(f"missing required key(s) in {name}: {missing}")
    entry_node, entry_nodes, entry_depth = _parse_rule_node(
        raw["entry"], valid_set, suggestion_pool, referenced
    )
    exit_node, exit_nodes, exit_depth = _parse_rule_node(
        raw["exit"], valid_set, suggestion_pool, referenced
    )
    total_nodes = entry_nodes + exit_nodes
    if total_nodes > MAX_DIRECTION_NODES:
        raise YamlRuleError(
            f"{name} exceeds max rule node count ({total_nodes} > {MAX_DIRECTION_NODES})"
        )
    if entry_depth > MAX_RULE_DEPTH:
        raise YamlRuleError(f"{name}.entry exceeds max depth ({entry_depth} > {MAX_RULE_DEPTH})")
    if exit_depth > MAX_RULE_DEPTH:
        raise YamlRuleError(f"{name}.exit exceeds max depth ({exit_depth} > {MAX_RULE_DEPTH})")
    return DirectionRule(entry=entry_node, exit=exit_node)


def parse_strategy_yaml(raw: str | bytes, *, valid_columns: Collection[str]) -> StrategyRule:
    """Parse and validate strategy YAML content against the Layer 2 contract."""
    if isinstance(raw, str):
        raw_bytes = raw.encode("utf-8")
    elif isinstance(raw, bytes):
        raw_bytes = raw
    else:
        raise YamlRuleError("strategy YAML input must be str or bytes")

    if len(raw_bytes) > MAX_YAML_BYTES:
        raise YamlRuleError(f"strategy YAML exceeds max size of {MAX_YAML_BYTES} bytes")

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError:
        raise YamlRuleError("strategy YAML must be valid UTF-8") from None

    try:
        loaded = yaml.load(text, Loader=_StrictYamlLoader)
    except YamlRuleError:
        raise
    except (yaml.YAMLError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise YamlRuleError("failed to parse strategy YAML") from None

    if not isinstance(loaded, dict):
        raise YamlRuleError("strategy YAML root must be a mapping")

    keys = set(loaded.keys())
    unknown = sorted(keys - _TOP_LEVEL_KEYS)
    if unknown:
        raise YamlRuleError(f"unknown top-level key(s): {unknown}")

    for req in ("strategy_id", "symbols"):
        if req not in loaded:
            raise YamlRuleError(f"missing required top-level key: {req!r}")

    strategy_id = _validate_strategy_id(loaded["strategy_id"])
    timeframe = _validate_timeframe(loaded["timeframe"]) if "timeframe" in loaded else DEFAULT_TIMEFRAME
    symbols = _validate_symbols(loaded["symbols"])

    if "stop_loss_pct" in loaded:
        stop_loss_pct = _validate_pct_whitelist(
            loaded["stop_loss_pct"], "stop_loss_pct", STOP_LOSS_PCT_WHITELIST
        )
        stop_is_system = False
    else:
        stop_loss_pct = DEFAULT_STOP_LOSS_PCT
        stop_is_system = True

    take_profit_pct = (
        _validate_pct_whitelist(
            loaded["take_profit_pct"], "take_profit_pct", TAKE_PROFIT_PCT_WHITELIST
        )
        if "take_profit_pct" in loaded
        else None
    )
    max_hold_bars = _validate_max_hold_bars(loaded["max_hold_bars"]) if "max_hold_bars" in loaded else None

    if "long" not in loaded and "short" not in loaded:
        raise YamlRuleError("at least one of 'long' or 'short' must be enabled")

    valid_set = frozenset(valid_columns)
    suggestion_pool = sorted(valid_set - _FORBIDDEN_OPERAND_COLUMNS)
    referenced: set[str] = set()

    try:
        long_rule = (
            _parse_direction("long", loaded["long"], valid_set, suggestion_pool, referenced)
            if "long" in loaded
            else None
        )
        short_rule = (
            _parse_direction("short", loaded["short"], valid_set, suggestion_pool, referenced)
            if "short" in loaded
            else None
        )
    except YamlRuleError:
        raise
    except (yaml.YAMLError, ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
        raise YamlRuleError("failed to parse strategy rule node") from None

    extra_cols = tuple(sorted(referenced - set(REQUIRED_BASE_COLUMNS)))
    projection_columns = (*REQUIRED_BASE_COLUMNS, *extra_cols)

    return StrategyRule(
        strategy_id=strategy_id,
        timeframe=timeframe,
        symbols=symbols,
        stop_loss_pct=stop_loss_pct,
        stop_is_system=stop_is_system,
        take_profit_pct=take_profit_pct,
        max_hold_bars=max_hold_bars,
        long=long_rule,
        short=short_rule,
        referenced_columns=tuple(sorted(referenced)),
        projection_columns=projection_columns,
    )


def load_strategy_yaml(path: Path | str, *, valid_columns: Collection[str]) -> StrategyRule:
    """Safely read a strategy YAML file (blocking symlinks, junctions, UNC, NUL, and >16KB) and validate it."""
    safe_path = _reject_unsafe_path(path)
    try:
        st = safe_path.lstat()
    except OSError:
        raise YamlRuleError("strategy YAML file could not be inspected") from None
    if st.st_size > MAX_YAML_BYTES:
        raise YamlRuleError(f"strategy YAML exceeds max size of {MAX_YAML_BYTES} bytes")
    try:
        with safe_path.open("rb") as fh:
            raw_bytes = fh.read(MAX_YAML_BYTES + 1)
    except OSError:
        raise YamlRuleError("strategy YAML file could not be read") from None
    return parse_strategy_yaml(raw_bytes, valid_columns=valid_columns)

"""Pure vectorized boolean signal evaluator for Layer 2 (no NaN Kleene, no t=0 wrap-around)."""

from __future__ import annotations

from collections.abc import Mapping

import numpy as np

from backtest_engine.yaml_rules import CompareNode, DirectionRule, LogicNode, RuleNode


def _collect_columns(node: RuleNode, out: set[str]) -> None:
    if isinstance(node, CompareNode):
        out.add(node.left)
        if node.right_column is not None:
            out.add(node.right_column)
    elif isinstance(node, LogicNode):
        for child in node.children:
            _collect_columns(child, out)


def _uses_cross(node: RuleNode) -> bool:
    if isinstance(node, CompareNode):
        return node.op in ("cross_above", "cross_below")
    return any(_uses_cross(child) for child in node.children)


def _validate_columns(columns: Mapping[str, np.ndarray], required: set[str]) -> int:
    if not columns:
        if required:
            raise ValueError(f"missing required column array(s): {sorted(required)}")
        raise ValueError("columns mapping must not be empty")
    expected_len: int | None = None
    for name, arr in columns.items():
        if not isinstance(arr, np.ndarray):
            raise ValueError(f"column {name!r} must be a numpy.ndarray")
        if arr.ndim != 1:
            raise ValueError(f"column {name!r} must be 1D, got ndim={arr.ndim}")
        if arr.dtype != np.dtype(np.float64):
            raise ValueError(f"column {name!r} must have dtype float64, got {arr.dtype}")
        if expected_len is None:
            expected_len = int(arr.shape[0])
        elif int(arr.shape[0]) != expected_len:
            raise ValueError(
                f"column {name!r} length mismatch: expected {expected_len}, got {int(arr.shape[0])}"
            )
    missing = sorted(required - set(columns.keys()))
    if missing:
        raise ValueError(f"missing required column array(s): {missing}")
    assert expected_len is not None
    return expected_len


def _eval_compare(node: CompareNode, columns: Mapping[str, np.ndarray], n: int) -> np.ndarray:
    left = columns[node.left]
    right: np.ndarray | float
    if node.right_column is not None:
        right = columns[node.right_column]
    else:
        assert node.right_value is not None
        right = node.right_value

    out = np.zeros(n, dtype=bool)
    if n == 0:
        return out

    with np.errstate(invalid="ignore"):
        if node.op == "equal":
            np.equal(left, right, out=out)
        elif node.op == "greater":
            np.greater(left, right, out=out)
        elif node.op == "greater_equal":
            np.greater_equal(left, right, out=out)
        elif node.op == "less":
            np.less(left, right, out=out)
        elif node.op == "less_equal":
            np.less_equal(left, right, out=out)
        elif node.op == "cross_above":
            if n >= 2:
                if isinstance(right, np.ndarray):
                    out[1:] = (left[:-1] <= right[:-1]) & (left[1:] > right[1:])
                else:
                    out[1:] = (left[:-1] <= right) & (left[1:] > right)
        elif node.op == "cross_below":
            if n >= 2:
                if isinstance(right, np.ndarray):
                    out[1:] = (left[:-1] >= right[:-1]) & (left[1:] < right[1:])
                else:
                    out[1:] = (left[:-1] >= right) & (left[1:] < right)
        else:
            raise ValueError(f"unsupported comparison operator: {node.op!r}")
    return out


def _eval_node(node: RuleNode, columns: Mapping[str, np.ndarray], n: int) -> np.ndarray:
    if isinstance(node, CompareNode):
        return _eval_compare(node, columns, n)
    if isinstance(node, LogicNode):
        if not node.children:
            raise ValueError(f"logical operator {node.op!r} has no children")
        acc = _eval_node(node.children[0], columns, n)
        for child in node.children[1:]:
            rhs = _eval_node(child, columns, n)
            if node.op == "and":
                np.logical_and(acc, rhs, out=acc)
            elif node.op == "or":
                np.logical_or(acc, rhs, out=acc)
            else:
                raise ValueError(f"unsupported logical operator: {node.op!r}")
        return acc
    raise ValueError(f"unsupported rule node type: {type(node).__name__}")


def evaluate_rule(node: RuleNode, columns: Mapping[str, np.ndarray]) -> np.ndarray:
    """Evaluate a single parsed RuleNode over aligned 1D float64 arrays into a 1D bool array."""
    required: set[str] = set()
    _collect_columns(node, required)
    n = _validate_columns(columns, required)
    return _eval_node(node, columns, n)


def evaluate_direction_signals(
    direction_rule: DirectionRule,
    columns: Mapping[str, np.ndarray],
    *,
    direction: str = "",
) -> tuple[np.ndarray, np.ndarray, list[dict[str, object]]]:
    """Evaluate entry/exit signals for one direction and return sanitized non-blocking signal_warnings."""
    required: set[str] = set()
    _collect_columns(direction_rule.entry, required)
    _collect_columns(direction_rule.exit, required)
    n = _validate_columns(columns, required)

    entry_sig = _eval_node(direction_rule.entry, columns, n)
    exit_sig = _eval_node(direction_rule.exit, columns, n)

    warnings: list[dict[str, object]] = []
    if n == 0:
        warnings.append({"code": "empty_series", "direction": direction})
    else:
        for col in sorted(required):
            if bool(np.all(np.isnan(columns[col]))):
                warnings.append({"code": "all_nan_column", "column": col, "direction": direction})
        if n == 1 and (_uses_cross(direction_rule.entry) or _uses_cross(direction_rule.exit)):
            warnings.append({"code": "short_series_no_cross", "direction": direction})

    return entry_sig, exit_sig, warnings

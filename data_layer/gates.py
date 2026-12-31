"""Gate 1–4 custom feature validators, pure-Windows sandbox, and check_feature mover."""

from __future__ import annotations

import ast
import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import talib
import yaml

from data_layer.config import REPO_ROOT, Config, ConfigError, _StrictConfigLoader, load_config, redact
from data_layer.constants import PERIODS
from data_layer.duckdb_util import (
    DEFAULT_MEMORY_LIMIT,
    DEFAULT_THREADS,
    _quote_ident,
    _quote_literal,
    file_lock,
    open_duckdb,
)
from data_layer.features import CustomFeatureSpec
from data_layer.talib_registry import BASE_COLUMNS, EXCLUDED, TALIB_REGISTRY, YAML_RESERVED, all_column_names
from data_layer.validate_raw import BASE_NUMERIC_COLUMNS

_BUILD_ID_RE = re.compile(r"[0-9a-f]{12}")
_SANDBOX_MAX_ROWS = 5000
_MIN_NUNIQUE = 8
_DEFAULT_TIMEOUT_S = 30.0
_MINIMAL_ENV_KEYS: tuple[str, ...] = ("SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT", "PATH")

NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
MD_YAML_RE = re.compile(r"\A```yaml[ \t]*\r?\n(.*?)\r?\n```[ \t]*(?:\r?\n|\Z)", re.DOTALL)
ALLOWED_IMPORTS = frozenset({"numpy", "pandas", "talib", "math"})
ALLOWED_TO_METHODS = frozenset({"to_numpy", "to_frame", "to_dict", "to_list"})
MAX_AST_NODES = 300
MAX_WARMUP_BARS = 720

WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)

_MD_KEYS = frozenset({"name", "timeframe", "periods", "depends_on", "outputs", "warmup_bars", "degenerate_fill"})
_META_KEYS = frozenset({"name", "timeframe", "periods", "depends_on", "outputs", "warmup_bars"})
_BASE_ALL_SET = frozenset(BASE_COLUMNS)
_BASE_NUMERIC_SET = frozenset(BASE_NUMERIC_COLUMNS)
_BASE_1H_SET = frozenset(f"{c}_1h" for c in BASE_NUMERIC_COLUMNS)
_SHIFT_FUNCS = frozenset({"shift", "diff", "pct_change"})
_CALL_ONLY_METHODS = frozenset({"rolling", "ewm", "shift", "diff", "pct_change", "fillna"})
_EWM_ALLOWED_KWARGS = frozenset({"span", "adjust"})
_EWM_FORBIDDEN_KWARGS = frozenset({"alpha", "com", "halflife"})
_ALLOWED_BUILTINS = frozenset({"len", "max", "min", "abs", "float", "int", "sum", "round"})
_ALLOWED_NP_ATTRS = frozenset(
    {
        "abs",
        "add",
        "all",
        "any",
        "argmax",
        "argmin",
        "array",
        "asarray",
        "ascontiguousarray",
        "ceil",
        "clip",
        "concatenate",
        "copy",
        "cos",
        "diff",
        "divide",
        "exp",
        "float32",
        "float64",
        "floor",
        "full",
        "full_like",
        "int64",
        "isfinite",
        "isinf",
        "isnan",
        "log",
        "log10",
        "log1p",
        "maximum",
        "mean",
        "median",
        "minimum",
        "multiply",
        "nan",
        "nanmax",
        "nanmean",
        "nanmedian",
        "nanmin",
        "nanpercentile",
        "nanquantile",
        "nanstd",
        "nanvar",
        "ones",
        "ones_like",
        "percentile",
        "power",
        "quantile",
        "ravel",
        "reshape",
        "round",
        "sign",
        "sin",
        "sqrt",
        "square",
        "std",
        "subtract",
        "sum",
        "tan",
        "tanh",
        "var",
        "where",
        "zeros",
        "zeros_like",
    }
)
_ALLOWED_PD_ATTRS = frozenset(
    {
        "DataFrame",
        "Index",
        "RangeIndex",
        "Series",
        "concat",
        "isna",
        "isnull",
        "notna",
        "notnull",
    }
)
_ALLOWED_MATH_ATTRS = frozenset(
    {
        "acos",
        "asin",
        "atan",
        "atan2",
        "ceil",
        "copysign",
        "cos",
        "cosh",
        "erf",
        "erfc",
        "exp",
        "expm1",
        "fabs",
        "floor",
        "fmod",
        "hypot",
        "isfinite",
        "isinf",
        "isnan",
        "ldexp",
        "log",
        "log10",
        "log1p",
        "log2",
        "pi",
        "pow",
        "sin",
        "sinh",
        "sqrt",
        "tan",
        "tanh",
        "trunc",
    }
)
_ALLOWED_MODULE_ATTRS: dict[str, frozenset[str]] = {
    "math": _ALLOWED_MATH_ATTRS,
    "numpy": _ALLOWED_NP_ATTRS,
    "pandas": _ALLOWED_PD_ATTRS,
    "talib": frozenset(TALIB_REGISTRY.keys()),
}

_FORBIDDEN_BUILTINS = frozenset(
    {
        "getattr",
        "setattr",
        "delattr",
        "eval",
        "exec",
        "compile",
        "__import__",
        "open",
        "globals",
        "locals",
        "vars",
        "dir",
        "breakpoint",
        "input",
        "print",
        "type",
        "object",
        "slice",
        "os",
        "subprocess",
        "pickle",
        "f2py",
        "builtins",
        "dump",
        "dumps",
        "load",
        "loads",
    }
)
_UNPREFIXED_NUMPY_IO = frozenset(
    {"save", "savez", "savez_compressed", "savetxt", "load", "loadtxt", "genfromtxt", "fromregex"}
)
_FORBIDDEN_FRAME_ATTRS = frozenset(
    {
        "gi_frame",
        "gi_code",
        "gi_yieldfrom",
        "cr_frame",
        "cr_code",
        "cr_await",
        "ag_frame",
        "ag_code",
        "ag_await",
        "f_builtins",
        "f_globals",
        "f_locals",
        "f_back",
        "f_code",
        "tb_frame",
        "tb_next",
        "func_globals",
        "func_code",
        "func_closure",
        "co_consts",
        "im_func",
        "im_self",
    }
)
_FORBIDDEN_NAMES = frozenset(
    {
        "abstract",
        "empty",
        "empty_like",
        "bfill",
        "ffill",
        "interpolate",
        "roll",
        "eval",
        "query",
        "rank",
        "sort_index",
        "sort_values",
        "flip",
        "flipud",
        "gradient",
        "convolve",
        "cumsum",
        "cumprod",
        "cummax",
        "cummin",
        "nancumsum",
        "nancumprod",
        "accumulate",
        "arange",
        "apply",
        "transform",
        "map",
        "applymap",
        "agg",
        "pipe",
        "expanding",
        "resample",
        "groupby",
        "asfreq",
        "aggregate",
        "random",
        "default_rng",
        "RandomState",
        "seed",
        "time",
        "now",
        "today",
        "uuid",
        "fromfile",
        "io",
        "tofile",
        "memmap",
        "DataSource",
        "npyio",
        "ctypeslib",
        "ctypes",
        "compat",
        "sys",
        "modules",
        "testing",
        "format",
        "format_map",
        "backfill",
        "open_memmap",
        "write_array",
    }
)
_ALL_FORBIDDEN = _FORBIDDEN_BUILTINS | _FORBIDDEN_NAMES | _FORBIDDEN_FRAME_ATTRS | _UNPREFIXED_NUMPY_IO | EXCLUDED

_TALIB_PERIOD_PARAMS = frozenset(
    {
        "atrperiod",
        "averageperiod",
        "bbperiod",
        "channelperiod",
        "cmoperiod",
        "cycleperiod",
        "emaperiod",
        "fastd_period",
        "fastk_period",
        "fastperiod",
        "firstperiod",
        "jawperiod",
        "kcperiod",
        "kijunperiod",
        "lipsperiod",
        "ma1period",
        "ma2period",
        "ma3period",
        "ma4period",
        "maxperiod",
        "minperiod",
        "rankperiod",
        "roc1period",
        "roc2period",
        "roc3period",
        "roc4period",
        "rocperiod",
        "secondperiod",
        "senkoubperiod",
        "signalperiod",
        "slowd_period",
        "slowk_period",
        "slowperiod",
        "sma1period",
        "sma2period",
        "sma3period",
        "sma4period",
        "stddevperiod",
        "stopperiod",
        "streakperiod",
        "teethperiod",
        "tenkanperiod",
        "timeperiod",
        "timeperiod1",
        "timeperiod2",
        "timeperiod3",
        "wmaperiod",
    }
)


class GateValidationError(ValueError):
    """Raised when a custom feature file or directory fails path/Gate 1/Gate 2 validation."""

    def __init__(self, message: str, *, failed_gate: str = "gate_2") -> None:
        super().__init__(message)
        self.failed_gate = failed_gate


class CustomSubprocessError(RuntimeError):
    """Raised when an isolated custom feature compute subprocess fails."""

    def __init__(self, message: str, *, error_type: str = "RuntimeError") -> None:
        super().__init__(message)
        self.error_type = error_type


@dataclass(frozen=True)
class GateResult:
    """Result of Gate 1–4 validation."""

    ok: bool
    failed_gate: str | None = None
    reason: str | None = None
    meta: dict[str, Any] | None = None
    note: str | None = None
    is_custom_conflict: bool = False


@dataclass(frozen=True)
class CheckFeatureResult:
    """Strict 4-key JSON contract returned by check-feature CLI."""

    status: str
    feature: str
    failed_gate: str | None
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "feature": self.feature,
            "failed_gate": self.failed_gate,
            "reason": self.reason,
        }


def _is_strict_int(node: ast.AST) -> int | None:
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def _is_bad_token(name: str) -> bool:
    if name in _ALL_FORBIDDEN or name.startswith(("set_", "read_", "cum", "flip", "sort_")):
        return True
    return name.startswith("to_") and name not in ALLOWED_TO_METHODS


def _prescan_forbidden_text(source: str) -> str | None:
    low = source.lower()
    for tok in ("blind", "--dump-trades"):
        if tok in low:
            return f"forbidden token '{tok}' in source or comment"
    return None


def _check_slice_expr(slice_node: ast.AST) -> str | None:
    if isinstance(slice_node, ast.Tuple):
        for elt in slice_node.elts:
            err = _check_slice_expr(elt)
            if err is not None:
                return err
        return None
    if isinstance(slice_node, ast.Slice) and slice_node.step is not None:
        val = _is_strict_int(slice_node.step)
        if val is None or val <= 0:
            return "slice step must be a positive integer literal"
    return None


def _check_gate1_call(
    node: ast.Call,
    np_aliases: set[str],
    np_diff_aliases: set[str],
    imported_syms: set[str],
) -> str | None:
    if not isinstance(node.func, (ast.Name, ast.Attribute)):
        return "dynamic call target is not allowed"
    if isinstance(node.func, ast.Name):
        if node.func.id not in _ALLOWED_BUILTINS and node.func.id not in imported_syms:
            return f"disallowed call target '{node.func.id}'"
        name = node.func.id
    else:
        name = node.func.attr
    has_varkw = any(kw.arg is None for kw in node.keywords)
    has_vararg = any(isinstance(arg, ast.Starred) for arg in node.args)
    if name == "fillna":
        if has_vararg or has_varkw or len(node.args) > 1 or any(kw.arg == "method" for kw in node.keywords):
            return "fillna(method=...), positional method, *args, and **kwargs are not allowed"
    if name == "rolling":
        if has_vararg or has_varkw:
            return "rolling() *args/**kwargs is not allowed"
        if len(node.args) >= 3 and not (isinstance(node.args[2], ast.Constant) and node.args[2].value is False):
            return "rolling() positional center must be False"
        for kw in node.keywords:
            if kw.arg == "center" and not (isinstance(kw.value, ast.Constant) and kw.value.value is False):
                return "rolling(center=True) is not allowed"
    is_np_diff = (
        name == "diff"
        and isinstance(node.func, ast.Attribute)
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in np_aliases
    ) or (isinstance(node.func, ast.Name) and node.func.id in np_diff_aliases)
    if is_np_diff:
        if has_vararg or has_varkw:
            return "diff() *args/**kwargs is not allowed"
        if any(kw.arg in ("prepend", "append") for kw in node.keywords):
            return "np.diff() prepend/append kwargs are not allowed"
        if len(node.args) >= 2:
            k = _is_strict_int(node.args[1])
            if k is None or k <= 0:
                return "np.diff() n must be a positive integer literal"
        for kw in node.keywords:
            if kw.arg == "n":
                k = _is_strict_int(kw.value)
                if k is None or k <= 0:
                    return "np.diff(n=...) must be a positive integer literal"
    elif name in _SHIFT_FUNCS:
        if has_vararg or has_varkw:
            return f"{name}() *args/**kwargs is not allowed"
        if node.args:
            k = _is_strict_int(node.args[0])
            if k is None or k <= 0:
                return f"{name}() period must be a positive integer literal"
        for kw in node.keywords:
            if kw.arg == "periods":
                k = _is_strict_int(kw.value)
                if k is None or k <= 0:
                    return f"{name}(periods=...) must be a positive integer literal"
    return None


def _collect_gate1_bindings(tree: ast.AST) -> tuple[set[int], set[int], dict[str, str], set[str], set[str], set[str]]:
    call_func_ids: set[int] = set()
    attr_val_ids: set[int] = set()
    mod_aliases: dict[str, str] = {}
    np_aliases: set[str] = set()
    np_diff_aliases: set[str] = set()
    imported_syms: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            call_func_ids.add(id(node.func))
        elif isinstance(node, ast.Attribute):
            attr_val_ids.add(id(node.value))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name in ALLOWED_IMPORTS:
                    bound = alias.asname or alias.name
                    mod_aliases[bound] = alias.name
                    if alias.name == "numpy":
                        np_aliases.add(bound)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module in ALLOWED_IMPORTS:
            for alias in node.names:
                bound = alias.asname or alias.name
                imported_syms.add(bound)
                if node.module == "numpy" and alias.name == "diff":
                    np_diff_aliases.add(bound)
    return call_func_ids, attr_val_ids, mod_aliases, np_aliases, np_diff_aliases, imported_syms


def _has_meta_ref_in_compute(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.name == "compute":
            for sub in ast.walk(ast.Module(body=node.body, type_ignores=[])):
                if isinstance(sub, ast.Name) and sub.id == "META":
                    return True
    return False


class _Gate1Visitor(ast.NodeVisitor):
    """Single AST NodeVisitor enforcing Gate 1 import, attribute, slice, loop, and call rules."""

    def __init__(
        self,
        call_func_ids: set[int],
        attr_val_ids: set[int],
        mod_aliases: dict[str, str],
        np_aliases: set[str],
        np_diff_aliases: set[str],
        imported_syms: set[str],
    ) -> None:
        self.error: str | None = None
        self.call_func_ids = call_func_ids
        self.attr_val_ids = attr_val_ids
        self.mod_aliases = mod_aliases
        self.np_aliases = np_aliases
        self.np_diff_aliases = np_diff_aliases
        self.imported_syms = imported_syms

    def _fail(self, msg: str) -> None:
        if self.error is None:
            self.error = msg

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            if alias.name not in ALLOWED_IMPORTS:
                self._fail(f"disallowed import '{alias.name}'")
            if alias.asname and (alias.asname.startswith("_") or _is_bad_token(alias.asname)):
                self._fail(f"forbidden import alias '{alias.asname}'")
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.level > 0 or not node.module or node.module not in ALLOWED_IMPORTS:
            self._fail(f"disallowed import from '{node.module or ''}'")
            return
        allowed_syms = _ALLOWED_MODULE_ATTRS[node.module]
        for alias in node.names:
            if alias.name == "*" or alias.name.startswith("_") or _is_bad_token(alias.name):
                self._fail(f"forbidden imported symbol '{alias.name}'")
            elif alias.name not in allowed_syms:
                self._fail(f"disallowed imported symbol '{alias.name}' from '{node.module}'")
            if alias.asname and (alias.asname.startswith("_") or _is_bad_token(alias.asname)):
                self._fail(f"forbidden import alias '{alias.asname}'")
        self.generic_visit(node)

    def visit_Name(self, node: ast.Name) -> None:
        if node.id.startswith("__") or _is_bad_token(node.id):
            self._fail(f"forbidden identifier '{node.id}'")
        elif node.id in self.mod_aliases and not (isinstance(node.ctx, ast.Load) and id(node) in self.attr_val_ids):
            self._fail(f"module alias '{node.id}' must only be accessed as an attribute target")
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr.startswith("_") or _is_bad_token(node.attr):
            self._fail(f"forbidden attribute '{node.attr}'")
        elif isinstance(node.value, ast.Name) and node.value.id in self.mod_aliases:
            mod_name = self.mod_aliases[node.value.id]
            if node.attr not in _ALLOWED_MODULE_ATTRS[mod_name]:
                self._fail(f"disallowed attribute '{node.attr}' on module '{mod_name}'")
        elif node.attr in _CALL_ONLY_METHODS and id(node) not in self.call_func_ids:
            self._fail(f"method '{node.attr}' must be called directly")
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        err = _check_slice_expr(node.slice)
        if err is not None:
            self._fail(err)
        self.generic_visit(node)

    def visit_For(self, node: ast.For) -> None:
        self._fail("for loop is not allowed")

    def visit_AsyncFor(self, node: ast.AsyncFor) -> None:
        self._fail("async for loop is not allowed")

    def visit_While(self, node: ast.While) -> None:
        self._fail("while loop is not allowed")

    def visit_Call(self, node: ast.Call) -> None:
        err = _check_gate1_call(node, self.np_aliases, self.np_diff_aliases, self.imported_syms)
        if err is not None:
            self._fail(err)
        self.generic_visit(node)


def check_gate1(source: str) -> GateResult:
    """Run Gate 1 text prescan and AST allow/deny checks without executing code."""
    prescan_err = _prescan_forbidden_text(source)
    if prescan_err is not None:
        return GateResult(ok=False, failed_gate="gate_1", reason=prescan_err)
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return GateResult(ok=False, failed_gate="gate_1", reason=f"syntax error: {exc.msg}")
    node_count = sum(1 for _ in ast.walk(tree))
    if node_count > MAX_AST_NODES:
        return GateResult(
            ok=False,
            failed_gate="gate_1",
            reason=f"AST node count {node_count} exceeds limit {MAX_AST_NODES}",
        )
    if _has_meta_ref_in_compute(tree):
        return GateResult(ok=False, failed_gate="gate_1", reason="META must not be referenced inside compute()")
    bindings = _collect_gate1_bindings(tree)
    visitor = _Gate1Visitor(*bindings)
    visitor.visit(tree)
    if visitor.error is not None:
        return GateResult(ok=False, failed_gate="gate_1", reason=visitor.error)
    return GateResult(ok=True)


def _strict_equal(a: object, b: object) -> bool:
    if type(a) is not type(b):
        return False
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_strict_equal(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict) and isinstance(b, dict):
        if set(a.keys()) != set(b.keys()):
            return False
        return all(_strict_equal(a[k], b[k]) for k in a)
    return a == b


def _is_valid_name(name: object) -> bool:
    if not isinstance(name, str):
        return False
    if NAME_RE.fullmatch(name) is None:
        return False
    return name not in YAML_RESERVED and name not in WINDOWS_RESERVED_NAMES


def _reject_symlink_or_junction(path: Path, label: str) -> None:
    """Complete ancestors via os.path.abspath and reject symlinks and NTFS junctions."""
    abs_path = Path(os.path.abspath(str(path)))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink():
            raise GateValidationError(f"{label} must not be or traverse a symlink", failed_gate="gate_2")
        if candidate.is_junction():
            raise GateValidationError(f"{label} must not be or traverse an NTFS junction", failed_gate="gate_2")


def _parse_md_header(md_text: str) -> tuple[dict[str, Any] | None, str | None, str | None]:
    m = MD_YAML_RE.match(md_text)
    if m is None:
        return None, None, "markdown must start with a ```yaml fenced block"
    try:
        parsed = yaml.load(m.group(1), Loader=_StrictConfigLoader)
    except (ConfigError, yaml.YAMLError, ValueError) as exc:
        return None, None, f"invalid markdown YAML header: {type(exc).__name__}"
    if not isinstance(parsed, dict):
        return None, None, "markdown YAML header root must be a mapping"
    keys = set(parsed.keys())
    if keys != _MD_KEYS:
        missing = sorted(_MD_KEYS - keys)
        extra = sorted(keys - _MD_KEYS)
        return None, None, f"markdown YAML keys mismatch (missing={missing}, extra={extra})"
    deg = parsed["degenerate_fill"]
    if not isinstance(deg, dict):
        return None, None, "degenerate_fill must be a mapping"
    note = deg.get("note")
    if not isinstance(note, str) or not note.strip():
        return None, None, "degenerate_fill.note must be a non-empty string"
    return {k: parsed[k] for k in _META_KEYS}, note, None


def _extract_py_meta(tree: ast.Module) -> tuple[dict[str, Any] | None, str | None]:
    meta_nodes: list[ast.AST] = []
    compute_defs: list[ast.FunctionDef] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.Import, ast.ImportFrom)):
            continue
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            t = stmt.targets[0]
            if isinstance(t, ast.Name) and t.id == "META":
                meta_nodes.append(stmt.value)
                continue
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.target.id == "META":
            if stmt.value is not None:
                meta_nodes.append(stmt.value)
                continue
        elif isinstance(stmt, ast.FunctionDef) and stmt.name == "compute":
            compute_defs.append(stmt)
            continue
        return None, f"disallowed top-level statement '{type(stmt).__name__}'"
    if len(meta_nodes) != 1:
        return None, "source must define exactly one top-level META dict"
    if len(compute_defs) != 1:
        return None, "source must define exactly one top-level compute(df)"
    fn = compute_defs[0]
    args = fn.args
    if (
        fn.decorator_list
        or args.posonlyargs
        or len(args.args) != 1
        or args.vararg is not None
        or args.kwonlyargs
        or args.kwarg is not None
        or args.defaults
        or args.kw_defaults
    ):
        return None, "compute(df) must accept exactly one positional parameter with no defaults or decorators"
    try:
        meta_val = ast.literal_eval(meta_nodes[0])
    except (ValueError, TypeError, SyntaxError):
        return None, "META must be a Python literal dictionary"
    if not isinstance(meta_val, dict):
        return None, "META must be a dictionary"
    if set(meta_val.keys()) != _META_KEYS:
        return None, "META must contain the exact 6 required keys"
    return meta_val, None


def _talib_sig_params(func_name: str) -> list[tuple[str, str]] | None:
    fn = getattr(talib, func_name, None)
    doc = getattr(fn, "__doc__", None) if callable(fn) else None
    if not isinstance(doc, str) or not doc:
        return None
    first = doc.splitlines()[0]
    m = re.search(r"\((.*)\)", first)
    if m is None:
        return None
    params: list[tuple[str, str]] = []
    for raw in m.group(1).split(","):
        tok = raw.strip().split("=")[0].strip()
        if not tok:
            continue
        parts = tok.split()
        if len(parts) >= 2:
            params.append((parts[0], parts[1]))
    return params


def _check_gate2_calls(
    tree: ast.Module,
    *,
    warmup_bars: int,
    allowed_periods: frozenset[int],
) -> str | None:
    talib_aliases: set[str] = set()
    talib_fn_aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "talib":
                    talib_aliases.add(alias.asname or "talib")
        elif isinstance(node, ast.ImportFrom) and node.module == "talib":
            for alias in node.names:
                talib_fn_aliases[alias.asname or alias.name] = alias.name

    call_func_ids = {id(n.func) for n in ast.walk(tree) if isinstance(n, ast.Call)}
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id in talib_aliases
            and id(node) not in call_func_ids
        ):
            return f"talib.{node.attr}: must be called directly"
        if isinstance(node, ast.Name) and node.id in talib_fn_aliases and id(node) not in call_func_ids:
            return f"talib.{talib_fn_aliases[node.id]}: must be called directly"

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue

        talib_func: str | None = None
        if (
            isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in talib_aliases
        ):
            talib_func = node.func.attr
        elif isinstance(node.func, ast.Name) and node.func.id in talib_fn_aliases:
            talib_func = talib_fn_aliases[node.func.id]

        if talib_func is not None:
            if any(isinstance(arg, ast.Starred) for arg in node.args):
                return f"talib.{talib_func}: *args is not allowed"
            if talib_func not in TALIB_REGISTRY:
                return f"talib.{talib_func}: disallowed or excluded TA-Lib function"
            sig = _talib_sig_params(talib_func)
            if sig is None:
                return f"talib.{talib_func}: unable to inspect signature (fail-closed)"
            passed_kw_names: set[str] = set()
            for kw in node.keywords:
                if kw.arg is None:
                    return f"talib.{talib_func}: **kwargs is not allowed"
                if kw.arg not in _TALIB_PERIOD_PARAMS:
                    return f"talib.{talib_func}: non-period kwarg '{kw.arg}' is not allowed"
                val = _is_strict_int(kw.value)
                if val is None or val not in allowed_periods:
                    return f"talib.{talib_func}: period '{kw.arg}' must be an int literal in PERIODS"
                passed_kw_names.add(kw.arg)
            passed_pos_names: set[str] = set()
            for idx, arg in enumerate(node.args):
                if idx >= len(sig):
                    return f"talib.{talib_func}: too many positional arguments"
                ptype, pname = sig[idx]
                if ptype == "ndarray":
                    continue
                if pname not in _TALIB_PERIOD_PARAMS:
                    return f"talib.{talib_func}: non-period argument '{pname}' is not allowed"
                val = _is_strict_int(arg)
                if val is None or val not in allowed_periods:
                    return f"talib.{talib_func}: positional period '{pname}' must be an int literal in PERIODS"
                if pname in passed_kw_names:
                    return f"talib.{talib_func}: duplicate period argument '{pname}'"
                passed_pos_names.add(pname)
            for ptype, pname in sig:
                if ptype != "ndarray" and pname in _TALIB_PERIOD_PARAMS:
                    if pname not in passed_pos_names and pname not in passed_kw_names:
                        return (
                            f"talib.{talib_func}: period '{pname}' must be explicitly passed "
                            f"as an int literal in PERIODS"
                        )
            continue

        call_name = (
            node.func.attr
            if isinstance(node.func, ast.Attribute)
            else (node.func.id if isinstance(node.func, ast.Name) else "")
        )

        if call_name == "fillna":
            if any(isinstance(arg, ast.Starred) for arg in node.args):
                return "fillna() *args is not allowed"
            if any(kw.arg is None or kw.arg == "method" for kw in node.keywords) or len(node.args) > 1:
                return "fillna() method argument is not allowed"

        elif call_name == "rolling":
            if any(isinstance(arg, ast.Starred) for arg in node.args):
                return "rolling() *args is not allowed"
            if any(kw.arg is None for kw in node.keywords):
                return "rolling() **kwargs is not allowed"
            if len(node.args) >= 3 and not (isinstance(node.args[2], ast.Constant) and node.args[2].value is False):
                return "rolling() positional center must be False"
            win_node: ast.AST | None = node.args[0] if node.args else None
            for kw in node.keywords:
                if kw.arg == "window":
                    win_node = kw.value
            if win_node is None:
                return "rolling() requires window=<PERIODS>"
            val = _is_strict_int(win_node)
            if val is None or val not in allowed_periods:
                return "rolling() window must be an int literal in PERIODS"

        elif call_name == "ewm":
            if any(isinstance(arg, ast.Starred) for arg in node.args):
                return "ewm() *args is not allowed"
            if node.args:
                return "ewm() positional arguments are not allowed; pass span=<PERIODS>, adjust=False"
            kw_map: dict[str, ast.AST] = {}
            for kw in node.keywords:
                if kw.arg is None:
                    return "ewm() **kwargs is not allowed"
                if kw.arg in _EWM_FORBIDDEN_KWARGS:
                    return f"ewm() parameter '{kw.arg}' is not allowed; use span=<PERIODS>, adjust=False"
                if kw.arg not in _EWM_ALLOWED_KWARGS:
                    return f"ewm() parameter '{kw.arg}' is not allowed"
                kw_map[kw.arg] = kw.value
            if "span" not in kw_map:
                return "ewm() requires span=<PERIODS>"
            span_val = _is_strict_int(kw_map["span"])
            if span_val is None or span_val not in allowed_periods:
                return "ewm(span=...) must be an int literal in PERIODS"
            adj = kw_map.get("adjust")
            if not (isinstance(adj, ast.Constant) and adj.value is False):
                return "ewm() requires adjust=False"

        elif call_name == "shift":
            if any(isinstance(arg, ast.Starred) for arg in node.args):
                return "shift() *args is not allowed"
            if any(kw.arg is None for kw in node.keywords):
                return "shift() **kwargs is not allowed"
            k_node: ast.AST | None = node.args[0] if node.args else None
            for kw in node.keywords:
                if kw.arg == "periods":
                    k_node = kw.value
            if k_node is None:
                k_val = 1
            else:
                k_int = _is_strict_int(k_node)
                if k_int is None or k_int <= 0:
                    return "shift() period must be a positive integer literal"
                k_val = k_int
            if k_val > warmup_bars:
                return f"shift({k_val}) exceeds warmup_bars={warmup_bars}"

    return None


def check_gate2(
    md_text: str,
    py_source: str,
    *,
    feature_name: str,
    existing_talib_cols: frozenset[str],
    existing_custom_cols: frozenset[str] = frozenset(),
    allowed_periods: Iterable[int] = PERIODS,
) -> GateResult:
    """Run Gate 2 contract, naming, dependency, and parameter whitelist checks without executing code."""
    md_six, note, md_err = _parse_md_header(md_text)
    if md_err is not None or md_six is None or note is None:
        return GateResult(ok=False, failed_gate="md_schema", reason=md_err)

    try:
        tree = ast.parse(py_source)
    except SyntaxError as exc:
        return GateResult(ok=False, failed_gate="gate_2", reason=f"syntax error: {exc.msg}")

    py_meta, meta_err = _extract_py_meta(tree)
    if meta_err is not None or py_meta is None:
        return GateResult(ok=False, failed_gate="meta_mismatch", reason=meta_err)

    if not _strict_equal(md_six, py_meta):
        return GateResult(ok=False, failed_gate="meta_mismatch", reason="markdown YAML 6 keys do not match META")

    allowed_p = frozenset(allowed_periods)
    name = py_meta["name"]
    if not _is_valid_name(name) or name != feature_name:
        return GateResult(ok=False, failed_gate="gate_2", reason=f"invalid or mismatched feature name: {name!r}")

    timeframe = py_meta["timeframe"]
    if not isinstance(timeframe, str) or timeframe not in ("5m", "1h"):
        return GateResult(ok=False, failed_gate="gate_2", reason=f"invalid timeframe: {timeframe!r}")

    periods = py_meta["periods"]
    if not isinstance(periods, list) or not all(type(p) is int and p in allowed_p for p in periods):
        return GateResult(ok=False, failed_gate="gate_2", reason="periods must be a list of ints in PERIODS")

    warmup_bars = py_meta["warmup_bars"]
    if type(warmup_bars) is not int or warmup_bars < 0 or warmup_bars > MAX_WARMUP_BARS:
        return GateResult(
            ok=False,
            failed_gate="gate_2",
            reason=f"warmup_bars must be an integer in [0, {MAX_WARMUP_BARS}]",
        )

    outputs = py_meta["outputs"]
    if not isinstance(outputs, list) or not outputs:
        return GateResult(ok=False, failed_gate="gate_2", reason="outputs must be a non-empty list")
    if not all(isinstance(o, str) for o in outputs):
        return GateResult(ok=False, failed_gate="gate_2", reason="outputs must contain only strings")
    if len(set(outputs)) != len(outputs):
        return GateResult(ok=False, failed_gate="gate_2", reason="outputs must contain unique names")

    talib_1h_cols = frozenset(f"{c}_1h" for c in existing_talib_cols)
    for out in outputs:
        if not _is_valid_name(out):
            return GateResult(ok=False, failed_gate="gate_2", reason=f"invalid output name: {out!r}")
        if out.endswith("_1h"):
            return GateResult(ok=False, failed_gate="gate_2", reason=f"output '{out}' must not end with '_1h'")
        if out in _BASE_ALL_SET or out in _BASE_1H_SET:
            return GateResult(ok=False, failed_gate="gate_2", reason=f"output '{out}' collides with base column")
        if out in existing_talib_cols or out in talib_1h_cols:
            return GateResult(ok=False, failed_gate="gate_2", reason=f"output '{out}' collides with TA-Lib column")
        if out in existing_custom_cols or f"{out}_1h" in existing_custom_cols:
            return GateResult(
                ok=False,
                failed_gate="gate_2",
                reason=f"output '{out}' collides with custom feature",
                is_custom_conflict=True,
            )

    depends_on = py_meta["depends_on"]
    if not isinstance(depends_on, list) or not depends_on or not all(isinstance(d, str) for d in depends_on):
        return GateResult(ok=False, failed_gate="gate_2", reason="depends_on must be a non-empty list of strings")

    allowed_deps = _BASE_NUMERIC_SET | existing_talib_cols
    if timeframe == "5m":
        allowed_deps = allowed_deps | talib_1h_cols
    for dep in depends_on:
        if dep in ("ts", "symbol"):
            return GateResult(ok=False, failed_gate="gate_2", reason=f"depends_on must not include '{dep}'")
        if dep not in allowed_deps:
            return GateResult(ok=False, failed_gate="gate_2", reason=f"disallowed dependency '{dep}' for {timeframe}")

    if _has_meta_ref_in_compute(tree):
        return GateResult(ok=False, failed_gate="gate_2", reason="META must not be referenced inside compute()")

    call_err = _check_gate2_calls(tree, warmup_bars=warmup_bars, allowed_periods=allowed_p)
    if call_err is not None:
        return GateResult(ok=False, failed_gate="gate_2", reason=call_err)

    return GateResult(ok=True, meta=py_meta, note=note)


def validate_feature_paths(base_dir: Path, feature_name: str) -> tuple[Path, Path]:
    """Validate parent directory, feature name, and paired .md/.py paths against symlinks and junctions."""
    if not _is_valid_name(feature_name):
        raise GateValidationError(f"invalid feature name: {feature_name!r}", failed_gate="gate_2")
    _reject_symlink_or_junction(base_dir, f"directory '{base_dir.name}'")
    base_resolved = Path(os.path.abspath(str(base_dir))).resolve()
    md_path = base_dir / f"{feature_name}.md"
    py_path = base_dir / f"{feature_name}.py"
    for p in (md_path, py_path):
        _reject_symlink_or_junction(p, f"feature file '{p.name}'")
        if not p.resolve().is_relative_to(base_resolved):
            raise GateValidationError(f"feature path escapes base directory: {p.name}", failed_gate="gate_2")
        if not p.is_file():
            raise GateValidationError(f"unpaired feature files: missing {p.name}", failed_gate="gate_2")
    return md_path, py_path


def validate_custom_features_dir(
    custom_dir: Path,
    *,
    existing_talib_cols: frozenset[str],
) -> list[CustomFeatureSpec]:
    """Re-run Gate 1 and Gate 2 only on all paired files under custom_features/."""
    _reject_symlink_or_junction(custom_dir, "custom_features directory")
    if not custom_dir.exists():
        return []
    if not custom_dir.is_dir():
        raise GateValidationError("custom_features path is not a directory", failed_gate="gate_2")

    stems: dict[str, set[str]] = {}
    for entry in sorted(custom_dir.iterdir(), key=lambda p: p.name):
        _reject_symlink_or_junction(entry, f"custom_features entry '{entry.name}'")
        if entry.name in (".gitkeep", "__pycache__"):
            continue
        if not entry.is_file():
            raise GateValidationError(f"unexpected entry in custom_features: {entry.name}", failed_gate="gate_2")
        if entry.suffix not in (".md", ".py"):
            raise GateValidationError(f"unexpected file type in custom_features: {entry.name}", failed_gate="gate_2")
        stems.setdefault(entry.stem, set()).add(entry.suffix)

    specs: list[CustomFeatureSpec] = []
    seen_custom_cols: set[str] = set()
    for name in sorted(stems.keys()):
        if stems[name] != {".md", ".py"}:
            raise GateValidationError(f"unpaired custom feature files for '{name}'", failed_gate="gate_2")
        md_path, py_path = validate_feature_paths(custom_dir, name)
        try:
            md_bytes = md_path.read_bytes()
            py_bytes = py_path.read_bytes()
            md_text = md_bytes.decode("utf-8")
            py_source = py_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise GateValidationError(f"{name}: feature files must be valid UTF-8", failed_gate="gate_2") from None

        g1 = check_gate1(py_source)
        if not g1.ok:
            raise GateValidationError(f"{name}: {g1.reason}", failed_gate=g1.failed_gate or "gate_1")
        g2 = check_gate2(
            md_text,
            py_source,
            feature_name=name,
            existing_talib_cols=existing_talib_cols,
            existing_custom_cols=frozenset(seen_custom_cols),
        )
        if not g2.ok or g2.meta is None or g2.note is None:
            raise GateValidationError(f"{name}: {g2.reason}", failed_gate=g2.failed_gate or "gate_2")

        meta = g2.meta
        outputs = tuple(str(o) for o in meta["outputs"])
        tf = str(meta["timeframe"])
        for out in outputs:
            seen_custom_cols.add(out)
            if tf == "1h":
                seen_custom_cols.add(f"{out}_1h")
        specs.append(
            CustomFeatureSpec(
                name=name,
                timeframe=tf,
                periods=tuple(int(p) for p in meta["periods"]),
                depends_on=tuple(str(d) for d in meta["depends_on"]),
                outputs=outputs,
                warmup_bars=int(meta["warmup_bars"]),
                note=g2.note,
                py_path=py_path,
                md_path=md_path,
                md_bytes=md_bytes,
                py_bytes=py_bytes,
            )
        )
    return specs


# =============================================================================
# Stage 2c: Pure-Windows Gate 3/4 subprocess sandbox & check_feature()
# =============================================================================

_WORKER_CODE = r"""
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

_WORKER_ERRS = (
    ArithmeticError,
    AssertionError,
    AttributeError,
    ImportError,
    IndexError,
    KeyError,
    LookupError,
    MemoryError,
    NameError,
    NotImplementedError,
    OSError,
    RecursionError,
    RuntimeError,
    SyntaxError,
    TypeError,
    ValueError,
    UnicodeDecodeError,
)


class _SchemaValidationError(ValueError):
    pass


class _MissingComputeError(RuntimeError):
    pass


def _write_result(
    result_path: Path,
    ok: bool,
    failed_gate: str | None,
    reason: str,
    error_type: str | None = None,
) -> None:
    payload = {"ok": bool(ok), "failed_gate": failed_gate, "reason": str(reason)}
    if error_type is not None:
        payload["error_type"] = str(error_type)
    with result_path.open("w", encoding="utf-8", newline="\n") as fh:
        json.dump(payload, fh, allow_nan=False, ensure_ascii=True)


def _validate_df(out: object, outputs: list[str], expected_len: int) -> dict[str, np.ndarray]:
    if not isinstance(out, pd.DataFrame):
        raise _SchemaValidationError("compute(df) must return a pandas DataFrame")
    if list(out.columns) != outputs:
        raise _SchemaValidationError(f"output columns mismatch (expected={outputs}, got={list(out.columns)})")
    if len(out) != expected_len or not out.index.equals(pd.RangeIndex(expected_len)):
        raise _SchemaValidationError(f"output index must align with RangeIndex({expected_len})")
    arrays: dict[str, np.ndarray] = {}
    for col in outputs:
        series = out[col]
        if pd.api.types.is_bool_dtype(series.dtype):
            raise _SchemaValidationError(f"column '{col}' returned bool dtype")
        if series.dtype != np.float64:
            raise _SchemaValidationError(f"column '{col}' returned {series.dtype} (expected float64)")
        arr = np.ascontiguousarray(series.to_numpy(dtype=np.float64), dtype=np.float64)
        if np.isinf(arr).any():
            raise _SchemaValidationError(f"column '{col}' produced inf")
        arrays[col] = arr
    return arrays


def _compile_compute(py_path: Path):
    src_bytes = py_path.read_bytes()
    return compile(src_bytes, "<custom>", "exec")


def _invoke_compute(code, df: pd.DataFrame) -> object:
    ns: dict[str, object] = {}
    exec(code, ns)
    ns.pop("META", None)
    fn = ns.get("compute")
    if not callable(fn):
        raise _MissingComputeError("module does not define callable compute(df)")
    return fn(df)


def _even_odd_pair(warmup_bars: int, n: int, rng: np.random.Generator) -> list[int]:
    lo = warmup_bars + 1
    hi = n - 2
    if lo > hi:
        return [lo] if lo < n else []
    base_cut = int(rng.integers(lo, hi + 1))
    even_cut = base_cut if base_cut % 2 == 0 else (base_cut + 1 if base_cut + 1 <= hi else base_cut - 1)
    pair: list[int] = []
    if lo <= even_cut < n:
        pair.append(even_cut)
    if lo <= even_cut + 1 < n:
        pair.append(even_cut + 1)
    return pair


def _run_compute_mode(code, npz_path: Path, meta: dict[str, object], result_path: Path) -> None:
    depends_on = [str(d) for d in meta["depends_on"]]
    outputs = [str(o) for o in meta["outputs"]]
    warmup_bars = int(meta["warmup_bars"])
    verify_causal = bool(meta.get("verify_causal", True))
    out_npz_path = Path(str(meta["out_npz_path"]))

    with np.load(npz_path, allow_pickle=False) as data:
        cols = {dep: np.ascontiguousarray(data[dep], dtype=np.float64) for dep in depends_on}

    n = len(cols[depends_on[0]])
    df_full = pd.DataFrame({dep: cols[dep].copy() for dep in depends_on}, index=pd.RangeIndex(n))
    full_arrays = _validate_df(_invoke_compute(code, df_full), outputs, n)

    if verify_causal and n > warmup_bars + 1:
        rng = np.random.default_rng(20250101)
        cut_set: set[int] = set(_even_odd_pair(warmup_bars, n, rng))
        for frac in (0.5, 0.8):
            c = int(n * frac)
            if warmup_bars < c < n:
                cut_set.add(c)
        cuts = sorted(cut_set)[:4]
        for cut in cuts:
            df_trunc = pd.DataFrame({dep: cols[dep][:cut].copy() for dep in depends_on}, index=pd.RangeIndex(cut))
            trunc_out = _validate_df(_invoke_compute(code, df_trunc), outputs, cut)
            for col in outputs:
                ref = full_arrays[col][:cut]
                ref_nan = np.isnan(ref)
                cmp_arr = trunc_out[col]
                if not np.array_equal(ref_nan, np.isnan(cmp_arr)):
                    _write_result(result_path, False, "custom", "CausalLeakError", "CausalLeakError")
                    return
                fin = ~ref_nan
                if fin.any():
                    delta = float(np.max(np.abs(ref[fin] - cmp_arr[fin])))
                    if delta != 0.0:
                        _write_result(result_path, False, "custom", "CausalLeakError", "CausalLeakError")
                        return

    np.savez(out_npz_path, **full_arrays)
    _write_result(result_path, True, None, "ok")


def _run_gate_mode(code, npz_path: Path, meta: dict[str, object], result_path: Path) -> None:
    depends_on = [str(d) for d in meta["depends_on"]]
    outputs = [str(o) for o in meta["outputs"]]
    warmup_bars = int(meta["warmup_bars"])
    symbols = [str(s) for s in meta["symbols"]]
    min_nunique = int(meta["min_nunique"])

    samples: list[tuple[str, dict[str, np.ndarray]]] = []
    with np.load(npz_path, allow_pickle=False) as data:
        for idx, sym in enumerate(symbols):
            cols = {dep: np.ascontiguousarray(data[f"s{idx}__{dep}"], dtype=np.float64) for dep in depends_on}
            samples.append((sym, cols))

    for sym, cols in samples:
        n = len(cols[depends_on[0]])
        df_full = pd.DataFrame({dep: cols[dep].copy() for dep in depends_on}, index=pd.RangeIndex(n))
        full_arrays = _validate_df(_invoke_compute(code, df_full), outputs, n)

        for col in outputs:
            tail = full_arrays[col][warmup_bars:]
            if np.isnan(tail).any():
                _write_result(result_path, False, "gate_3", f"{sym}/{col}: NaN after warmup_bars={warmup_bars}")
                return
            nuniq = int(pd.Series(tail).nunique(dropna=True))
            if nuniq <= min_nunique:
                _write_result(
                    result_path,
                    False,
                    "gate_3",
                    f"{sym}/{col}: nunique={nuniq} must be > {min_nunique} after warmup",
                )
                return

        cut_rng = np.random.default_rng(20250101)
        cut_set = {c for c in (max(1, warmup_bars // 2), int(n * 0.3), int(n * 0.6), int(n * 0.9)) if 0 < c < n}
        for c in _even_odd_pair(warmup_bars, n, cut_rng):
            if 0 < c < n:
                cut_set.add(c)
        cuts = sorted(cut_set)
        if not any(c > warmup_bars for c in cuts):
            _write_result(
                result_path,
                False,
                "insufficient_sample",
                f"{sym}: no cut > warmup_bars={warmup_bars}",
            )
            return

        rng = np.random.default_rng(20250101)
        for cut in cuts:
            small_data: dict[str, np.ndarray] = {}
            big_data: dict[str, np.ndarray] = {}
            for dep in depends_on:
                base_arr = cols[dep]
                s_arr = base_arr.copy()
                tail_s = s_arr[cut:]
                fin_s = ~np.isnan(tail_s)
                scale = np.where(np.abs(tail_s) > 0.0, np.abs(tail_s) * 0.01, 0.01)
                perturbed = tail_s + rng.normal(0.0, 1.0, size=len(tail_s)) * scale
                if dep == "volume":
                    perturbed = np.maximum(perturbed, 0.0)
                s_arr[cut:] = np.where(fin_s, perturbed, tail_s)
                small_data[dep] = s_arr

                b_arr = base_arr.copy()
                b_arr[cut:] = b_arr[cut:] * 10.0
                big_data[dep] = b_arr

            small_out = _validate_df(
                _invoke_compute(code, pd.DataFrame(small_data, index=pd.RangeIndex(n))), outputs, n
            )
            big_out = _validate_df(
                _invoke_compute(code, pd.DataFrame(big_data, index=pd.RangeIndex(n))), outputs, n
            )

            for col in outputs:
                ref = full_arrays[col][:cut]
                ref_nan = np.isnan(ref)
                fin = ~ref_nan
                for label, cmp_arr in (("small_perturb", small_out[col][:cut]), ("large_x10", big_out[col][:cut])):
                    if not np.array_equal(ref_nan, np.isnan(cmp_arr)):
                        _write_result(
                            result_path, False, "gate_4", f"{sym}/{col}: {label} NaN mask mismatch at cut={cut}"
                        )
                        return
                    if fin.any():
                        delta = float(np.max(np.abs(ref[fin] - cmp_arr[fin])))
                        if delta != 0.0:
                            _write_result(
                                result_path,
                                False,
                                "gate_4",
                                f"{sym}/{col}: {label} causal leak at cut={cut} (max_delta={delta:.3e})",
                            )
                            return

            if cut > warmup_bars:
                df_trunc = pd.DataFrame(
                    {dep: cols[dep][:cut].copy() for dep in depends_on},
                    index=pd.RangeIndex(cut),
                )
                trunc_out = _validate_df(_invoke_compute(code, df_trunc), outputs, cut)
                for col in outputs:
                    ref = full_arrays[col][:cut]
                    ref_nan = np.isnan(ref)
                    cmp_arr = trunc_out[col]
                    if not np.array_equal(ref_nan, np.isnan(cmp_arr)):
                        _write_result(
                            result_path, False, "gate_4", f"{sym}/{col}: truncation NaN mask mismatch at cut={cut}"
                        )
                        return
                    fin = ~ref_nan
                    n_fin = int(np.count_nonzero(fin))
                    if n_fin <= 0:
                        _write_result(
                            result_path,
                            False,
                            "gate_4",
                            f"{sym}/{col}: truncation has zero finite overlap at cut={cut}",
                        )
                        return
                    delta = float(np.max(np.abs(ref[fin] - cmp_arr[fin])))
                    if delta != 0.0:
                        _write_result(
                            result_path,
                            False,
                            "gate_4",
                            f"{sym}/{col}: truncation causal leak at cut={cut} (max_delta={delta:.3e})",
                        )
                        return

    _write_result(result_path, True, None, "ok")


def main() -> None:
    npz_path = Path(sys.argv[1])
    py_path = Path(sys.argv[2])
    meta_path = Path(sys.argv[3])
    result_path = Path(sys.argv[4])
    mode = "gate"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        mode = str(meta.get("mode", "gate"))
        code = _compile_compute(py_path)
        if mode == "compute":
            _run_compute_mode(code, npz_path, meta, result_path)
        else:
            _run_gate_mode(code, npz_path, meta, result_path)
    except _MissingComputeError:
        if mode == "compute":
            _write_result(result_path, False, "custom", "MissingComputeError", "MissingComputeError")
        else:
            _write_result(result_path, False, "gate_3", "module does not define callable compute(df)")
    except _SchemaValidationError as exc:
        if mode == "compute":
            _write_result(result_path, False, "custom", str(exc), "ValidationError")
        else:
            _write_result(result_path, False, "gate_3", str(exc))
    except _WORKER_ERRS as exc:
        if mode == "compute":
            _write_result(result_path, False, "custom", type(exc).__name__, type(exc).__name__)
        else:
            _write_result(result_path, False, "gate_3", type(exc).__name__)


if __name__ == "__main__":
    main()
"""


def _build_minimal_env(sandbox_tmp: Path) -> dict[str, str]:
    """Build strict minimal Windows environment whitelist for Gate 3/4 subprocess."""
    env: dict[str, str] = {}
    for key in _MINIMAL_ENV_KEYS:
        val = os.environ.get(key)
        if val is not None:
            env[key] = val
    env["TEMP"] = str(sandbox_tmp)
    env["TMP"] = str(sandbox_tmp)
    env["OPENBLAS_NUM_THREADS"] = "1"
    env["OMP_NUM_THREADS"] = "1"
    env["MKL_NUM_THREADS"] = "1"
    env["NUMEXPR_NUM_THREADS"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    return env


def _read_id_strict(path: Path, label: str) -> str:
    """Read a build ID file without .strip() and validate 12 lowercase hex chars."""
    if not path.is_file():
        raise GateValidationError(f"{label} is missing", failed_gate="internal_error")
    try:
        raw = path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise GateValidationError(f"{label} is not valid UTF-8", failed_gate="internal_error") from None
    if _BUILD_ID_RE.fullmatch(raw) is None:
        raise GateValidationError(f"{label} is invalid (must be 12 lowercase hex chars)", failed_gate="internal_error")
    return raw


def _validate_dataset_for_check(
    wide_dir: Path,
    duckdb_dir: Path,
    *,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    threads: int = DEFAULT_THREADS,
) -> Path:
    """Verify wide_dir/duckdb_dir/train.duckdb paths, 3 ID files, and build_meta (never touches blind.duckdb)."""
    _reject_symlink_or_junction(wide_dir, "wide_parquet_dir")
    _reject_symlink_or_junction(duckdb_dir, "duckdb_dir")
    train_db = duckdb_dir / "train.duckdb"
    _reject_symlink_or_junction(train_db, "train.duckdb")

    base_id_path = wide_dir / "BASE_BUILD_ID"
    custom_base_id_path = wide_dir / "CUSTOM_BASE_BUILD_ID"
    build_id_path = wide_dir / "BUILD_ID"
    for p, lbl in (
        (base_id_path, "BASE_BUILD_ID"),
        (custom_base_id_path, "CUSTOM_BASE_BUILD_ID"),
        (build_id_path, "BUILD_ID"),
    ):
        _reject_symlink_or_junction(p, lbl)

    if not train_db.is_file():
        raise GateValidationError("train.duckdb is missing", failed_gate="internal_error")

    base_id = _read_id_strict(base_id_path, "BASE_BUILD_ID")
    custom_base_id = _read_id_strict(custom_base_id_path, "CUSTOM_BASE_BUILD_ID")
    build_id = _read_id_strict(build_id_path, "BUILD_ID")
    if custom_base_id != base_id:
        raise GateValidationError("CUSTOM_BASE_BUILD_ID != BASE_BUILD_ID", failed_gate="internal_error")

    duckdb_tmp = os.path.abspath(str(wide_dir / "duckdb_tmp"))
    try:
        with open_duckdb(
            database=train_db,
            read_only=True,
            memory_limit=memory_limit,
            threads=threads,
            temp_directory=duckdb_tmp,
        ) as con:
            rows = con.execute("SELECT build_id FROM build_meta").fetchall()
    except (duckdb.Error, ValueError, OSError) as exc:
        raise GateValidationError(
            f"failed to read train.duckdb build_meta: {exc}",
            failed_gate="internal_error",
        ) from None

    if len(rows) != 1 or str(rows[0][0]) != build_id:
        raise GateValidationError("build_meta.build_id does not match BUILD_ID", failed_gate="internal_error")
    return train_db


def _sample_train_symbols(
    train_db: Path,
    *,
    timeframe: str,
    depends_on: Sequence[str],
    warmup_bars: int,
    max_rows: int = _SANDBOX_MAX_ROWS,
    memory_limit: str = DEFAULT_MEMORY_LIMIT,
    threads: int = DEFAULT_THREADS,
    temp_directory: Path | str | None = None,
) -> list[tuple[str, dict[str, np.ndarray]]]:
    """Select alpha-first and max-valid-bar symbols from train.duckdb using projection-only SQL."""
    table = "features_5m" if timeframe == "5m" else "features_1h"
    nn_cond = " AND ".join(f"{_quote_ident(d)} IS NOT NULL" for d in depends_on)
    proj_cols = ", ".join(_quote_ident(d) for d in depends_on)

    try:
        with open_duckdb(
            database=train_db,
            read_only=True,
            memory_limit=memory_limit,
            threads=threads,
            temp_directory=temp_directory,
        ) as con:
            alpha_row = con.execute(
                f"SELECT symbol FROM {table} WHERE {nn_cond} GROUP BY symbol ORDER BY symbol ASC LIMIT 1"
            ).fetchone()
            max_row = con.execute(
                f"SELECT symbol, COUNT(*) AS cnt FROM {table} WHERE {nn_cond} "
                f"GROUP BY symbol ORDER BY cnt DESC, symbol ASC LIMIT 1"
            ).fetchone()

            selected: list[str] = []
            for r in (alpha_row, max_row):
                if r is not None:
                    sym = str(r[0])
                    if sym not in selected:
                        selected.append(sym)

            if not selected:
                raise GateValidationError(
                    f"no valid rows in {table} with non-NULL depends_on",
                    failed_gate="insufficient_sample",
                )

            samples: list[tuple[str, dict[str, np.ndarray]]] = []
            for sym in selected:
                q_sym = _quote_literal(sym)
                first_row = con.execute(
                    f"SELECT MIN(ts) FROM {table} WHERE symbol = {q_sym} AND {nn_cond}"
                ).fetchone()
                if first_row is None or first_row[0] is None:
                    raise GateValidationError(
                        f"{sym}: no valid starting timestamp in {table}",
                        failed_gate="insufficient_sample",
                    )
                tbl = con.execute(
                    f"SELECT ts, {proj_cols} FROM {table} "
                    f"WHERE symbol = {q_sym} AND ts >= ? ORDER BY ts LIMIT {max_rows}",
                    [first_row[0]],
                ).to_arrow_table()
                if tbl is None:
                    raise GateValidationError(
                        f"{sym}: empty query result in {table}",
                        failed_gate="insufficient_sample",
                    )
                n = tbl.num_rows
                if n == 0 or int(n * 0.3) <= warmup_bars:
                    raise GateValidationError(
                        f"{sym}: insufficient_sample (n={n}, warmup_bars={warmup_bars})",
                        failed_gate="insufficient_sample",
                    )
                col_map: dict[str, np.ndarray] = {}
                for dep in depends_on:
                    arr = tbl.column(dep).combine_chunks().to_numpy(zero_copy_only=False)
                    col_map[dep] = np.ascontiguousarray(arr, dtype=np.float64)
                samples.append((sym, col_map))
            return samples
    except GateValidationError:
        raise
    except (duckdb.Error, ValueError, OSError) as exc:
        raise GateValidationError(f"failed sampling {table}: {exc}", failed_gate="internal_error") from None


def _validate_timeout(timeout_s: float) -> float:
    if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or not math.isfinite(timeout_s):
        raise ValueError(f"timeout_s must be finite and positive, got {timeout_s!r}")
    if timeout_s <= 0:
        raise ValueError(f"timeout_s must be positive, got {timeout_s!r}")
    return float(timeout_s)


def execute_custom_feature_subprocess(
    py_bytes: bytes,
    *,
    feature_name: str,
    depends_on: Sequence[str],
    outputs: Sequence[str],
    warmup_bars: int,
    col_arrays: dict[str, np.ndarray],
    symbol: str,
    timeout_s: float = 60.0,
    verify_causal: bool = True,
) -> dict[str, np.ndarray]:
    """Execute one custom feature snapshot in an isolated Windows Python subprocess."""
    timeout = _validate_timeout(timeout_s)
    deps = [str(d) for d in depends_on]
    outs = [str(o) for o in outputs]

    with tempfile.TemporaryDirectory(prefix="rei_cf_") as tmp_root:
        root_p = Path(tmp_root)
        sandbox_tmp = root_p / "tmp"
        sandbox_tmp.mkdir(parents=True, exist_ok=True)
        npz_path = root_p / "input.npz"
        out_npz_path = root_p / "output.npz"
        py_snap_path = root_p / "feature.py"
        meta_path = root_p / "meta.json"
        result_path = root_p / "result.json"

        py_snap_path.write_bytes(py_bytes)
        packed = {dep: np.ascontiguousarray(col_arrays[dep], dtype=np.float64) for dep in deps}
        savez_fn: Any = np.savez
        savez_fn(npz_path, **packed)

        meta_payload = {
            "mode": "compute",
            "name": str(feature_name),
            "depends_on": deps,
            "outputs": outs,
            "warmup_bars": int(warmup_bars),
            "verify_causal": bool(verify_causal),
            "out_npz_path": str(out_npz_path),
        }
        with meta_path.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(meta_payload, fh, allow_nan=False, ensure_ascii=True)

        env = _build_minimal_env(sandbox_tmp)
        try:
            cmd = [
                sys.executable,
                "-I",
                "-B",
                "-X",
                "utf8",
                "-c",
                _WORKER_CODE,
                str(npz_path),
                str(py_snap_path),
                str(meta_path),
                str(result_path),
            ]
            proc = subprocess.run(
                cmd,
                timeout=timeout,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                cwd=str(sandbox_tmp),
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise CustomSubprocessError(
                f"custom feature '{feature_name}' timed out after {timeout}s for symbol={symbol}",
                error_type="TimeoutExpired",
            ) from None
        except OSError as exc:
            raise CustomSubprocessError(
                f"custom feature '{feature_name}' subprocess launch failed ({type(exc).__name__}) for symbol={symbol}",
                error_type=type(exc).__name__,
            ) from None

        if not result_path.is_file():
            raise CustomSubprocessError(
                f"custom feature '{feature_name}' subprocess exited without result "
                f"(returncode={proc.returncode}) for symbol={symbol}",
                error_type="SubprocessExitError",
            )
        try:
            payload = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            raise CustomSubprocessError(
                f"custom feature '{feature_name}' produced invalid result.json for symbol={symbol}",
                error_type="ResultDecodeError",
            ) from None
        if not isinstance(payload, dict) or "ok" not in payload:
            raise CustomSubprocessError(
                f"custom feature '{feature_name}' produced malformed result.json for symbol={symbol}",
                error_type="ResultMalformedError",
            )
        if not bool(payload["ok"]):
            err_type = str(payload.get("error_type") or "RuntimeError")
            reason = str(payload.get("reason") or err_type)
            detail = reason if err_type == "ValidationError" else err_type
            raise CustomSubprocessError(
                f"custom feature '{feature_name}' failed ({detail}) for symbol={symbol}",
                error_type=err_type,
            )
        if not out_npz_path.is_file():
            raise CustomSubprocessError(
                f"custom feature '{feature_name}' missing output.npz for symbol={symbol}",
                error_type="OutputMissingError",
            )
        try:
            with np.load(out_npz_path, allow_pickle=False) as out_data:
                result = {col: np.ascontiguousarray(out_data[col], dtype=np.float64).copy() for col in outs}
        except (OSError, KeyError, ValueError) as exc:
            raise CustomSubprocessError(
                f"custom feature '{feature_name}' failed loading output ({type(exc).__name__}) for symbol={symbol}",
                error_type=type(exc).__name__,
            ) from None
        return result


def _run_gate3_gate4_sandbox(
    py_bytes: bytes,
    meta: dict[str, Any],
    samples: Sequence[tuple[str, dict[str, np.ndarray]]],
    *,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> GateResult:
    """Execute Gate 3 and Gate 4 in an isolated pure-Windows Python subprocess using a bytes snapshot."""
    timeout = _validate_timeout(timeout_s)
    depends_on = [str(d) for d in meta["depends_on"]]
    with tempfile.TemporaryDirectory(prefix="rei_gate_") as tmp_root:
        root_p = Path(tmp_root)
        sandbox_tmp = root_p / "tmp"
        sandbox_tmp.mkdir(parents=True, exist_ok=True)
        npz_path = root_p / "sample.npz"
        py_snap_path = root_p / "feature.py"
        meta_path = root_p / "meta.json"
        result_path = root_p / "result.json"

        py_snap_path.write_bytes(py_bytes)

        packed: dict[str, np.ndarray] = {}
        symbols: list[str] = []
        for idx, (sym, cols) in enumerate(samples):
            symbols.append(sym)
            for dep in depends_on:
                packed[f"s{idx}__{dep}"] = np.ascontiguousarray(cols[dep], dtype=np.float64)
        savez_fn: Any = np.savez
        savez_fn(npz_path, **packed)

        meta_payload = {
            "mode": "gate",
            "name": str(meta["name"]),
            "depends_on": depends_on,
            "outputs": [str(o) for o in meta["outputs"]],
            "warmup_bars": int(meta["warmup_bars"]),
            "symbols": symbols,
            "min_nunique": _MIN_NUNIQUE,
        }
        with meta_path.open("w", encoding="utf-8", newline="\n") as fh:
            json.dump(meta_payload, fh, allow_nan=False, ensure_ascii=True)

        env = _build_minimal_env(sandbox_tmp)
        try:
            cmd = [
                sys.executable,
                "-I",
                "-B",
                "-X",
                "utf8",
                "-c",
                _WORKER_CODE,
                str(npz_path),
                str(py_snap_path),
                str(meta_path),
                str(result_path),
            ]
            subprocess.run(
                cmd,
                timeout=timeout,
                capture_output=True,
                text=True,
                encoding="utf-8",
                env=env,
                cwd=str(sandbox_tmp),
                check=False,
            )
        except subprocess.TimeoutExpired:
            return GateResult(ok=False, failed_gate="gate_3", reason=f"sandbox timed out after {timeout}s")
        except OSError as exc:
            return GateResult(ok=False, failed_gate="gate_3", reason=f"sandbox launch failed: {exc}")

        if not result_path.is_file():
            return GateResult(ok=False, failed_gate="gate_3", reason="sandbox exited without writing result.json")
        try:
            payload = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            return GateResult(ok=False, failed_gate="gate_3", reason=f"sandbox result.json invalid: {exc}")
        if not isinstance(payload, dict) or "ok" not in payload:
            return GateResult(ok=False, failed_gate="gate_3", reason="sandbox result.json malformed")

        if bool(payload["ok"]):
            return GateResult(ok=True)
        fg = str(payload.get("failed_gate") or "gate_3")
        reason = str(payload.get("reason") or "sandbox validation failed")
        return GateResult(ok=False, failed_gate=fg, reason=reason)


def _write_exclusive_pair(
    src_md: Path,
    src_py: Path,
    dst_md: Path,
    dst_py: Path,
    md_bytes: bytes,
    py_bytes: bytes,
) -> None:
    """Write validated bytes snapshots exclusively into custom_features/, then remove _drafts/ sources."""
    with dst_md.open("xb") as fh_md:
        fh_md.write(md_bytes)
    try:
        with dst_py.open("xb") as fh_py:
            fh_py.write(py_bytes)
    except OSError:
        try:
            dst_md.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    try:
        src_md.unlink()
        src_py.unlink()
    except OSError:
        for dst in (dst_py, dst_md):
            try:
                dst.unlink(missing_ok=True)
            except OSError:
                pass
        raise


def check_feature(
    feature_name: str,
    *,
    cfg: Config | None = None,
    config_path: Path | str | None = None,
    repo_root: Path | None = None,
    workspace_root: Path | None = None,
    timeout_s: float = _DEFAULT_TIMEOUT_S,
) -> tuple[CheckFeatureResult, int]:
    """Validate _drafts/<name>.{md,py} bytes snapshot through Gates 1–4 and promote exclusively on PASS."""
    par_url = ""
    safe_feat = feature_name if (isinstance(feature_name, str) and _is_valid_name(feature_name)) else "<invalid>"

    def _fail(failed_gate: str, reason: str, code: int) -> tuple[CheckFeatureResult, int]:
        return (
            CheckFeatureResult(
                status="fail",
                feature=redact(safe_feat, par_url),
                failed_gate=redact(failed_gate, par_url),
                reason=redact(reason, par_url),
            ),
            code,
        )

    try:
        if not _is_valid_name(feature_name):
            return _fail("gate_2", "invalid feature name", 2)

        actual_repo = REPO_ROOT if repo_root is None else Path(repo_root)
        actual_ws = (actual_repo / "strategy_search") if workspace_root is None else Path(workspace_root)
        drafts_dir = actual_ws / "_drafts"
        custom_dir = actual_ws / "custom_features"
        for d, lbl in ((actual_ws, "workspace"), (drafts_dir, "_drafts"), (custom_dir, "custom_features")):
            _reject_symlink_or_junction(d, lbl)

        md_path, py_path = validate_feature_paths(drafts_dir, feature_name)

        dst_md = custom_dir / f"{feature_name}.md"
        dst_py = custom_dir / f"{feature_name}.py"
        _reject_symlink_or_junction(dst_md, dst_md.name)
        _reject_symlink_or_junction(dst_py, dst_py.name)
        if dst_md.exists() or dst_py.exists():
            return _fail("gate_2", f"feature '{feature_name}' already exists in custom_features", 2)

        md_bytes = md_path.read_bytes()
        py_bytes = py_path.read_bytes()
        try:
            md_text = md_bytes.decode("utf-8")
            py_source = py_bytes.decode("utf-8")
        except UnicodeDecodeError:
            raise GateValidationError("feature files must be valid UTF-8", failed_gate="gate_2") from None

        g1 = check_gate1(py_source)
        if not g1.ok:
            return _fail(g1.failed_gate or "gate_1", g1.reason or "Gate 1 failed", 1)

        talib_cols = frozenset(all_column_names())
        existing_specs = validate_custom_features_dir(custom_dir, existing_talib_cols=talib_cols)
        existing_custom_cols: set[str] = set()
        for spec in existing_specs:
            for out in spec.outputs:
                existing_custom_cols.add(out)
                if spec.timeframe == "1h":
                    existing_custom_cols.add(f"{out}_1h")

        g2 = check_gate2(
            md_text,
            py_source,
            feature_name=feature_name,
            existing_talib_cols=talib_cols,
            existing_custom_cols=frozenset(existing_custom_cols),
        )
        if not g2.ok or g2.meta is None:
            reason_msg = g2.reason or "Gate 2 failed"
            code = 2 if g2.is_custom_conflict else 1
            return _fail(g2.failed_gate or "gate_2", reason_msg, code)

        active_cfg = load_config(config_path) if cfg is None else cfg
        par_url = active_cfg.oci.par_url

        wide_dir = active_cfg.paths.wide_parquet_dir
        train_db = _validate_dataset_for_check(wide_dir, active_cfg.paths.duckdb_dir)
        duckdb_tmp = os.path.abspath(str(wide_dir / "duckdb_tmp"))
        samples = _sample_train_symbols(
            train_db,
            timeframe=str(g2.meta["timeframe"]),
            depends_on=[str(d) for d in g2.meta["depends_on"]],
            warmup_bars=int(g2.meta["warmup_bars"]),
            temp_directory=duckdb_tmp,
        )

        g34 = _run_gate3_gate4_sandbox(py_bytes, g2.meta, samples, timeout_s=timeout_s)
        if not g34.ok:
            fg = g34.failed_gate or "gate_3"
            exit_c = 2 if fg == "insufficient_sample" else 1
            return _fail(fg, g34.reason or "Gate 3/4 failed", exit_c)

        promote_lock = wide_dir / "custom_promote.lock"
        try:
            with file_lock(promote_lock, non_blocking=False, timeout_s=30.0):
                _reject_symlink_or_junction(dst_md, dst_md.name)
                _reject_symlink_or_junction(dst_py, dst_py.name)
                if dst_md.exists() or dst_py.exists():
                    return _fail("gate_2", f"feature '{feature_name}' already exists in custom_features", 2)

                latest_specs = validate_custom_features_dir(custom_dir, existing_talib_cols=talib_cols)
                latest_cols: set[str] = set()
                for spec in latest_specs:
                    for out in spec.outputs:
                        latest_cols.add(out)
                        if spec.timeframe == "1h":
                            latest_cols.add(f"{out}_1h")
                g2_re = check_gate2(
                    md_text,
                    py_source,
                    feature_name=feature_name,
                    existing_talib_cols=talib_cols,
                    existing_custom_cols=frozenset(latest_cols),
                )
                if not g2_re.ok:
                    code = 2 if g2_re.is_custom_conflict else 1
                    return _fail(g2_re.failed_gate or "gate_2", g2_re.reason or "Gate 2 failed", code)

                custom_dir.mkdir(parents=True, exist_ok=True)
                try:
                    _write_exclusive_pair(md_path, py_path, dst_md, dst_py, md_bytes, py_bytes)
                except FileExistsError:
                    return _fail("gate_2", f"feature '{feature_name}' already exists in custom_features", 2)
        except TimeoutError:
            return _fail("internal_error", "timed out acquiring custom_promote.lock", 2)

        return CheckFeatureResult(status="pass", feature=feature_name, failed_gate=None, reason="ok"), 0
    except ConfigError as exc:
        return _fail("internal_error", str(exc), 2)
    except GateValidationError as exc:
        return _fail(exc.failed_gate, str(exc), 2)
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        return _fail("internal_error", f"IO error: {type(exc).__name__}", 2)

"""Parse, validate, and atomically unpack Web AI replies into strategy_search."""

from __future__ import annotations

import argparse
import ast
import difflib
import errno
import json
import msvcrt
import os
import re
import sys
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

DEFAULT_WORKSPACE = Path(__file__).resolve().parent
_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_REPORT_RE = re.compile(r"iter_(\d{4})\.yaml")
_FENCE_STRIP_RE = re.compile(r"\A```[A-Za-z0-9_-]*[ \t]*\n(.*?)\n```[ \t]*\Z", re.DOTALL)
_MD_YAML_RE = re.compile(r"\A```yaml[ \t]*\n(.*?)\n```[ \t]*(?:\n|\Z)", re.DOTALL)
_MARKER_RE = re.compile(r"^===([A-Z_]+)(?::\s*(.+?))?===$")
_FORBIDDEN_START = "<!-- FORBIDDEN_SUBSTRINGS_START -->"
_FORBIDDEN_END = "<!-- FORBIDDEN_SUBSTRINGS_END -->"

_YAML_RESERVED = frozenset({"on", "off", "yes", "no", "true", "false", "null"})
_WIN_RESERVED = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)
_ALLOWED_STRATEGY_KEYS = frozenset(
    {"strategy_id", "timeframe", "symbols", "stop_loss_pct", "take_profit_pct", "max_hold_bars", "long", "short"}
)
_META_KEYS = frozenset({"name", "timeframe", "periods", "depends_on", "outputs", "warmup_bars"})
_COMPARE_OPS = frozenset({"equal", "greater", "greater_equal", "less", "less_equal", "cross_above", "cross_below"})
_LOGIC_OPS = frozenset({"and", "or"})
_MAX_STRATEGY_BYTES = 16 * 1024
_MAX_DRAFT_BYTES = 64 * 1024
_MAX_HYPOTHESIS_CHARS = 200


@dataclass(frozen=True)
class ParsedReply:
    """Structured sentinel blocks extracted from a Web AI reply."""

    meta: dict[str, str]
    note: dict[str, str] | None
    strategies: dict[str, str]
    draft_mds: dict[str, str]
    draft_pys: dict[str, str]


@dataclass(frozen=True)
class UnpackResult:
    """Summary of an unpack operation (written files, idempotent skips, and safe commands)."""

    written: list[str]
    unchanged_identical: list[str]
    note_status: str | None
    commands: list[str]
    warnings: list[str]
    next_iter: int
    draft_names: list[str]
    strategy_files: list[str]
    blocked_by_new_draft: bool
    hypothesis: str = ""


class _StrictYamlLoader(yaml.SafeLoader):  # type: ignore[misc]  # PyYAML has no stubs
    """SafeLoader rejecting duplicate keys, anchors, aliases, merge tags, and explicit custom tags."""


def _no_alias(self: _StrictYamlLoader, data: Any) -> Any:
    raise yaml.constructor.ConstructorError(None, None, "YAML anchors/aliases are not allowed")


def _construct_strict_mapping(
    self: _StrictYamlLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    if not isinstance(node, yaml.nodes.MappingNode):
        raise yaml.constructor.ConstructorError(None, None, f"expected mapping node, got {node.id}")
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            raise yaml.constructor.ConstructorError(
                None, None, "YAML merge tag '<<' is not allowed", key_node.start_mark
            )
        key = self.construct_object(key_node, deep=deep)
        if not isinstance(key, (str, int, float, bool)) and key is not None:
            raise yaml.constructor.ConstructorError(None, None, "unhashable YAML mapping key", key_node.start_mark)
        if key in mapping:
            raise yaml.constructor.ConstructorError(None, None, f"duplicate YAML key: {key!r}", key_node.start_mark)
        mapping[key] = self.construct_object(value_node, deep=deep)
    return mapping


def _reject_anchor_event(self: _StrictYamlLoader) -> Any:
    event = self.peek_event()
    if getattr(event, "anchor", None) is not None:
        raise yaml.constructor.ConstructorError(None, None, "YAML anchors are not allowed", event.start_mark)
    if isinstance(event, yaml.events.AliasEvent):
        raise yaml.constructor.ConstructorError(None, None, "YAML aliases are not allowed", event.start_mark)
    return yaml.SafeLoader.compose_node(self, None, None)


_StrictYamlLoader.add_constructor("tag:yaml.org,2002:map", _construct_strict_mapping)
_StrictYamlLoader.add_constructor("tag:yaml.org,2002:merge", _no_alias)


def _load_strict_yaml(text: str) -> Any:
    loader = _StrictYamlLoader(text)
    try:
        tokens = list(yaml.scan(text, Loader=yaml.SafeLoader))
        for tok in tokens:
            if isinstance(tok, (yaml.tokens.AnchorToken, yaml.tokens.AliasToken)):
                raise ValueError("YAML anchors/aliases are not allowed")
            if isinstance(tok, yaml.tokens.TagToken):
                raise ValueError(f"explicit YAML tag is not allowed: {tok.value}")
        return loader.get_single_data()
    except yaml.YAMLError as exc:
        raise ValueError(str(exc)) from None
    finally:
        loader.dispose()


def _read_utf8(path: Path) -> str:
    return path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")


def _reject_symlink_or_junction(path: Path, label: str) -> None:
    abs_path = Path(os.path.abspath(str(path)))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink():
            raise ValueError(f"{label} must not be or traverse a symlink")
        if candidate.is_junction():
            raise ValueError(f"{label} must not be or traverse an NTFS junction")


def _ensure_within(path: Path, base: Path, label: str) -> Path:
    _reject_symlink_or_junction(base, f"{label} base")
    _reject_symlink_or_junction(path, label)
    resolved_base = base.resolve()
    resolved_path = path.resolve()
    if not resolved_path.is_relative_to(resolved_base):
        raise ValueError(f"{label} escapes allowed directory")
    return resolved_path


def _validate_ident(name: str, label: str) -> str:
    if "\x00" in name or name != name.strip() or name.endswith("."):
        raise ValueError(f"invalid {label} identifier: {name!r}")
    if any(ch in name for ch in ("/", "\\", ":", "..")):
        raise ValueError(f"invalid {label} path characters: {name!r}")
    if _NAME_RE.fullmatch(name) is None:
        raise ValueError(f"invalid {label} name: {name!r}")
    if name in _YAML_RESERVED or name in _WIN_RESERVED:
        raise ValueError(f"forbidden reserved {label} name: {name!r}")
    return name


def _validate_filename(filename: str, expected_ext: str, label: str) -> str:
    if "\x00" in filename or filename != filename.strip() or filename.endswith("."):
        raise ValueError(f"invalid {label} filename: {filename!r}")
    if any(ch in filename for ch in ("/", "\\", ":", "..")):
        raise ValueError(f"invalid {label} filename path characters: {filename!r}")
    if not filename.endswith(expected_ext):
        raise ValueError(f"{label} filename must end with {expected_ext}: {filename!r}")
    stem = filename[: -len(expected_ext)]
    _validate_ident(stem, label)
    return stem


def _load_forbidden_substrings(prompt_path: Path) -> list[str]:
    if not prompt_path.is_file():
        raise ValueError(f"missing prompt.md for forbidden substring list: {prompt_path}")
    text = _read_utf8(prompt_path)
    start = text.find(_FORBIDDEN_START)
    end = text.find(_FORBIDDEN_END)
    if start == -1 or end == -1 or end <= start:
        raise ValueError("prompt.md missing machine-readable forbidden substrings block")
    block = text[start + len(_FORBIDDEN_START) : end]
    tokens: list[str] = []
    for raw in block.splitlines():
        line = raw.strip()
        if line.startswith("- "):
            tok = line[2:].strip()
            if tok:
                tokens.append(tok)
    if not tokens:
        raise ValueError("prompt.md forbidden substrings block is empty")
    return tokens


def _scan_forbidden(content: str, forbidden: Sequence[str], label: str) -> None:
    low = content.lower()
    for tok in forbidden:
        if tok.lower() in low:
            raise ValueError(f"forbidden substring {tok!r} found in {label}")


def _strip_outer_fence(body: str) -> str:
    m = _FENCE_STRIP_RE.match(body)
    if m is not None:
        return m.group(1)
    return body


def _parse_kv_block(lines: Sequence[str], label: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if ":" not in line:
            raise ValueError(f"invalid key: value line in {label}: {line!r}")
        key, val = line.split(":", 1)
        k = key.strip()
        v = val.strip()
        if not k or k in result:
            raise ValueError(f"invalid or duplicate key {k!r} in {label}")
        result[k] = v
    return result


def parse_reply(text: str) -> ParsedReply:
    """Parse line-sentinel Web AI reply without executing any code."""
    norm = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = norm.split("\n")

    current_kind: str | None = None
    current_target: str | None = None
    current_lines: list[str] = []
    found_end = False

    meta_lines: list[str] | None = None
    note_lines: list[str] | None = None
    strategies: dict[str, str] = {}
    draft_mds: dict[str, str] = {}
    draft_pys: dict[str, str] = {}

    def _flush() -> None:
        nonlocal meta_lines, note_lines
        if current_kind is None:
            return
        body = "\n".join(current_lines).rstrip("\n")
        if current_kind == "META":
            if meta_lines is not None:
                raise ValueError("duplicate ===META=== block")
            meta_lines = list(current_lines)
        elif current_kind == "NOTE":
            if note_lines is not None:
                raise ValueError("duplicate ===NOTE=== block")
            note_lines = list(current_lines)
        elif current_kind == "STRATEGY":
            assert current_target is not None
            if current_target in strategies:
                raise ValueError(f"duplicate strategy block: {current_target}")
            strategies[current_target] = _strip_outer_fence(body) + "\n"
        elif current_kind == "DRAFT_MD":
            assert current_target is not None
            if current_target in draft_mds:
                raise ValueError(f"duplicate draft md block: {current_target}")
            # Never strip outer fence for DRAFT_MD (starts with ```yaml block).
            draft_mds[current_target] = body + "\n"
        elif current_kind == "DRAFT_PY":
            assert current_target is not None
            if current_target in draft_pys:
                raise ValueError(f"duplicate draft py block: {current_target}")
            draft_pys[current_target] = _strip_outer_fence(body) + "\n"

    for line in lines:
        m = _MARKER_RE.fullmatch(line.strip())
        if m is not None:
            kind = m.group(1)
            target = m.group(2).strip() if m.group(2) is not None else None
            if kind == "END":
                _flush()
                found_end = True
                break
            if kind not in ("META", "NOTE", "STRATEGY", "DRAFT_MD", "DRAFT_PY"):
                raise ValueError(f"unknown sentinel marker: ==={kind}===")
            if kind in ("STRATEGY", "DRAFT_MD", "DRAFT_PY") and not target:
                raise ValueError(f"marker ==={kind}=== requires a filename target")
            if kind in ("META", "NOTE") and target is not None:
                raise ValueError(f"marker ==={kind}=== must not have a target")
            _flush()
            current_kind = kind
            current_target = target
            current_lines = []
        elif current_kind is not None:
            current_lines.append(line)

    if not found_end:
        raise ValueError("reply missing terminating ===END=== marker")
    if meta_lines is None:
        raise ValueError("reply missing required ===META=== block")

    meta = _parse_kv_block(meta_lines, "META")
    note = _parse_kv_block(note_lines, "NOTE") if note_lines is not None else None
    return ParsedReply(
        meta=meta,
        note=note,
        strategies=strategies,
        draft_mds=draft_mds,
        draft_pys=draft_pys,
    )


def _derive_valid_columns(catalog: dict[str, Any], timeframe: str) -> set[str]:
    valid: set[str] = {str(c) for c in catalog.get("base_columns", [])}
    talib_map: dict[str, Any] = catalog.get("talib", {})
    custom_map: dict[str, Any] = catalog.get("custom", {})
    if timeframe == "5m":
        for col in talib_map:
            valid.add(str(col))
            valid.add(f"{col}_1h")
        for col in custom_map:
            valid.add(str(col))
    else:
        for col in talib_map:
            valid.add(str(col))
        for col, meta in custom_map.items():
            name = str(col)
            tf = meta.get("tf") if isinstance(meta, dict) else ""
            if tf == "1h":
                valid.add(name[:-3] if name.endswith("_1h") else name)
            elif tf == "5m":
                continue
            else:
                valid.add(name)
    return valid


def _collect_rule_columns(node: Any) -> list[str]:
    cols: list[str] = []
    if not isinstance(node, dict) or len(node) != 1:
        raise ValueError("each rule node must be a single-key mapping")
    op, val = next(iter(node.items()))
    if op in _LOGIC_OPS:
        if not isinstance(val, list) or len(val) < 2:
            raise ValueError(f"logic operator {op!r} requires a list of >=2 children")
        for child in val:
            cols.extend(_collect_rule_columns(child))
    elif op in _COMPARE_OPS:
        if not isinstance(val, list) or len(val) != 2:
            raise ValueError(f"compare operator {op!r} requires exactly 2 operands")
        lhs, rhs = val
        if not isinstance(lhs, str):
            raise ValueError(f"first operand of {op!r} must be a column name")
        cols.append(lhs)
        if isinstance(rhs, str):
            cols.append(rhs)
    else:
        raise ValueError(f"unsupported rule operator: {op!r}")
    return cols


def _validate_strategy(
    filename: str,
    yaml_text: str,
    catalog: dict[str, Any],
    forbidden: Sequence[str],
) -> tuple[str, list[str]]:
    raw_bytes = yaml_text.encode("utf-8")
    if len(raw_bytes) > _MAX_STRATEGY_BYTES:
        raise ValueError(f"strategy {filename} exceeds 16KB size limit")
    _scan_forbidden(yaml_text, forbidden, filename)
    parsed = _load_strict_yaml(yaml_text)
    if not isinstance(parsed, dict):
        raise ValueError(f"strategy {filename} root must be a YAML mapping")
    non_str_keys = [k for k in parsed.keys() if not isinstance(k, str)]
    if non_str_keys:
        raise ValueError(f"strategy {filename} top-level keys must be strings: {non_str_keys!r}")
    extra_keys = sorted(set(parsed.keys()) - _ALLOWED_STRATEGY_KEYS)
    if extra_keys:
        raise ValueError(f"disallowed top-level key(s) in {filename}: {extra_keys}")

    strategy_id = parsed.get("strategy_id")
    if not isinstance(strategy_id, str):
        raise ValueError(f"strategy {filename} missing string strategy_id")
    _validate_ident(strategy_id, "strategy_id")

    tf = parsed.get("timeframe", "5m")
    if tf not in ("5m", "1h"):
        raise ValueError(f"invalid timeframe in {filename}: {tf!r}")

    symbols = parsed.get("symbols")
    allowed_symbols = {str(s) for s in catalog.get("symbols", [])}
    if not isinstance(symbols, list) or not symbols:
        raise ValueError(f"strategy {filename} requires non-empty symbols list")
    for sym in symbols:
        if not isinstance(sym, str) or sym not in allowed_symbols:
            raise ValueError(f"unknown symbol {sym!r} in {filename}")

    ref_cols: list[str] = []
    enabled = 0
    for side in ("long", "short"):
        if side in parsed and parsed[side] is not None:
            enabled += 1
            block = parsed[side]
            if not isinstance(block, dict) or "entry" not in block or "exit" not in block:
                raise ValueError(f"{side} block in {filename} must contain entry and exit")
            ref_cols.extend(_collect_rule_columns(block["entry"]))
            ref_cols.extend(_collect_rule_columns(block["exit"]))
    if enabled == 0:
        raise ValueError(f"strategy {filename} must enable at least one of long or short")

    return tf, ref_cols


def _validate_draft_md(filename: str, md_text: str, forbidden: Sequence[str]) -> None:
    if len(md_text.encode("utf-8")) > _MAX_DRAFT_BYTES:
        raise ValueError(f"draft {filename} exceeds 64KB size limit")
    _scan_forbidden(md_text, forbidden, filename)
    m = _MD_YAML_RE.match(md_text)
    if m is None:
        raise ValueError(f"draft {filename} must start with ```yaml fenced block")
    parsed = _load_strict_yaml(m.group(1))
    if not isinstance(parsed, dict):
        raise ValueError(f"draft {filename} YAML header must be a mapping")


def _validate_draft_py(filename: str, py_text: str, forbidden: Sequence[str]) -> tuple[str, list[str]]:
    if len(py_text.encode("utf-8")) > _MAX_DRAFT_BYTES:
        raise ValueError(f"draft {filename} exceeds 64KB size limit")
    _scan_forbidden(py_text, forbidden, filename)
    try:
        tree = ast.parse(py_text, filename=filename)
    except SyntaxError as exc:
        raise ValueError(f"syntax error in {filename}: {exc.msg}") from None

    meta_val: dict[str, Any] | None = None
    has_compute = False
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            t = stmt.targets[0]
            if isinstance(t, ast.Name) and t.id == "META":
                try:
                    val = ast.literal_eval(stmt.value)
                except (ValueError, TypeError, SyntaxError):
                    raise ValueError(f"META in {filename} must be a literal dict") from None
                if not isinstance(val, dict) or set(val.keys()) != _META_KEYS:
                    raise ValueError(f"META in {filename} must contain exact 6 keys")
                meta_val = val
        elif isinstance(stmt, ast.FunctionDef) and stmt.name == "compute":
            if len(stmt.args.args) == 1 and not stmt.args.vararg and not stmt.args.kwarg:
                has_compute = True
    if meta_val is None:
        raise ValueError(f"draft {filename} missing valid top-level META dict")
    if not has_compute:
        raise ValueError(f"draft {filename} missing top-level def compute(df)")

    tf = str(meta_val.get("timeframe", ""))
    outputs_raw = meta_val.get("outputs")
    if not isinstance(outputs_raw, list) or not all(isinstance(x, str) for x in outputs_raw):
        raise ValueError(f"META.outputs in {filename} must be a list of strings")
    return tf, [str(x) for x in outputs_raw]


@contextmanager
def _msvcrt_lock(lock_path: Path, timeout_s: float = 10.0) -> Iterator[None]:
    _reject_symlink_or_junction(lock_path, "notes.jsonl.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR)
    deadline = time.monotonic() + timeout_s
    acquired = False
    try:
        while True:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                acquired = True
                break
            except OSError as exc:
                if exc.errno not in {errno.EACCES, errno.EDEADLK}:
                    raise
                if time.monotonic() >= deadline:
                    raise ValueError(f"timed out acquiring lock: {lock_path.name}") from None
                time.sleep(0.05)
        yield
    finally:
        if acquired:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


def _compute_next_iter(island_dir: Path) -> int:
    iters: list[int] = []
    reports_dir = island_dir / "reports"
    if reports_dir.is_dir():
        for entry in reports_dir.iterdir():
            if not entry.is_file():
                continue
            m = _REPORT_RE.fullmatch(entry.name)
            if m is None:
                raise ValueError(f"invalid report filename in reports/: {entry.name}")
            iters.append(int(m.group(1)))
    trials_path = island_dir / "trials.jsonl"
    if trials_path.is_file():
        raw_bytes = trials_path.read_bytes()
        if raw_bytes:
            if not raw_bytes.endswith(b"\n"):
                raise ValueError("trials.jsonl missing trailing newline")
            text = raw_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
            for idx, line in enumerate(text.splitlines(), start=1):
                try:
                    obj = json.loads(line, parse_constant=_reject_json_const)
                except (json.JSONDecodeError, ValueError):
                    raise ValueError(f"corrupt JSON in trials.jsonl line {idx}") from None
                val = obj.get("iter") if isinstance(obj, dict) else None
                if type(val) is not int or val < 0:
                    raise ValueError(f"invalid iter in trials.jsonl line {idx}")
                iters.append(val)
    return (max(iters) + 1) if iters else 1


def _reject_json_const(val: str) -> Any:
    raise ValueError(f"non-standard JSON constant {val!r} is not allowed")


def _clean_hypothesis(text: str) -> str:
    flat = re.sub(r"[\x00-\x1f\x7f]+", " ", text).replace('"', "\u201d").strip()
    if len(flat) > _MAX_HYPOTHESIS_CHARS:
        flat = flat[:_MAX_HYPOTHESIS_CHARS]
    return flat


def _safe_ps_single_quote(text: str) -> str:
    flat = re.sub(r"[\x00-\x1f\x7f]+", " ", text).strip()
    flat = flat.translate({0x2018: "'", 0x2019: "'", 0x201A: "'", 0x201B: "'"})
    flat = flat.replace('"', "\u201d")
    if len(flat) > _MAX_HYPOTHESIS_CHARS:
        flat = flat[:_MAX_HYPOTHESIS_CHARS]
    escaped = flat.replace("'", "''")
    return f"'{escaped}'"


def _check_existing_notes(notes_path: Path, iter_num: int, record: dict[str, Any]) -> bool:
    """Validate existing notes.jsonl and return True if an identical record already exists."""
    if not notes_path.exists():
        return False
    raw_bytes = notes_path.read_bytes()
    if not raw_bytes:
        return False
    if not raw_bytes.endswith(b"\n"):
        raise ValueError("notes.jsonl missing trailing newline")
    if b"\r" in raw_bytes:
        raise ValueError("notes.jsonl contains CR characters")
    decoded = raw_bytes.decode("utf-8")
    for idx, line in enumerate(decoded.splitlines(), start=1):
        try:
            obj = json.loads(line, parse_constant=_reject_json_const)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"invalid JSON in notes.jsonl line {idx}: {exc}") from None
        if not isinstance(obj, dict):
            raise ValueError(f"notes.jsonl line {idx} must be a JSON object")
        if type(obj.get("iter")) is int and obj.get("iter") == iter_num:
            if obj == record:
                return True
            raise ValueError(f"notes.jsonl conflict for iter {iter_num}")
    return False


def _prepare_note_record(
    island_dir: Path,
    direction: str,
    run_id: str,
    note_kv: dict[str, str],
) -> tuple[int, dict[str, Any]]:
    iter_raw = note_kv.get("iter")
    if iter_raw is None or not re.fullmatch(r"\d+", iter_raw):
        raise ValueError("NOTE requires integer iter")
    iter_num = int(iter_raw)
    report_path = island_dir / "reports" / f"iter_{iter_num:04d}.yaml"
    if not report_path.is_file():
        raise ValueError(f"NOTE iter {iter_num} has no matching report iter_{iter_num:04d}.yaml")
    attribution = note_kv.get("attribution", "").strip()
    if not attribution:
        raise ValueError("NOTE requires non-empty attribution")

    record: dict[str, Any] = {
        "direction": direction,
        "run_id": run_id,
        "iter": iter_num,
        "attribution": attribution,
    }
    ideas_raw = note_kv.get("feature_ideas", "").strip()
    if ideas_raw:
        record["feature_ideas"] = [item.strip() for item in ideas_raw.split(",") if item.strip()]

    notes_path = island_dir / "notes.jsonl"
    _ensure_within(notes_path, island_dir, "notes.jsonl")
    _check_existing_notes(notes_path, iter_num, record)
    return iter_num, record


def _append_note_locked(island_dir: Path, iter_num: int, record: dict[str, Any]) -> str:
    notes_path = island_dir / "notes.jsonl"
    lock_path = island_dir / "notes.jsonl.lock"
    _ensure_within(notes_path, island_dir, "notes.jsonl")
    with _msvcrt_lock(lock_path):
        if _check_existing_notes(notes_path, iter_num, record):
            return "identical"
        encoded = json.dumps(record, ensure_ascii=False, allow_nan=False) + "\n"
        with notes_path.open("ab") as fh:
            fh.write(encoded.encode("utf-8"))
        return "appended"


def unpack_reply(
    workspace_root: Path,
    direction: str,
    run_id: str,
    reply_text: str,
    *,
    overwrite_draft: bool = False,
    overwrite_strategy: bool = False,
) -> UnpackResult:
    """Validate everything first (all-or-nothing) and write approved files plus optional note."""
    _validate_ident(direction, "direction")
    _validate_ident(run_id, "run_id")

    ws = Path(workspace_root)
    _reject_symlink_or_junction(ws, "workspace_root")

    forbidden = _load_forbidden_substrings(ws / "prompt.md")
    catalog_path = ws / "catalog.yaml"
    if not catalog_path.is_file():
        raise ValueError(f"missing catalog.yaml at {catalog_path}")
    _ensure_within(catalog_path, ws, "catalog.yaml")
    catalog_data = yaml.safe_load(_read_utf8(catalog_path))
    if not isinstance(catalog_data, dict):
        raise ValueError("catalog.yaml root must be a mapping")

    island_dir = ws / "directions" / direction / run_id
    if not island_dir.is_dir():
        raise ValueError(f"island directory does not exist: {direction}/{run_id}")
    _ensure_within(island_dir, ws / "directions", "island")

    drafts_dir = ws / "_drafts"
    _ensure_within(drafts_dir, ws, "_drafts")
    custom_dir = ws / "custom_features"
    _ensure_within(custom_dir, ws, "custom_features")
    strategies_dir = island_dir / "strategies"
    _ensure_within(strategies_dir, island_dir, "strategies")

    parsed = parse_reply(reply_text)
    expected_island = f"{direction}/{run_id}"
    got_island = parsed.meta.get("island")
    if got_island != expected_island:
        raise ValueError(f"island mismatch: META has {got_island!r}, expected {expected_island!r}")

    # Validate draft filenames & pairing
    md_stems = {_validate_filename(fn, ".md", "draft md"): fn for fn in parsed.draft_mds}
    py_stems = {_validate_filename(fn, ".py", "draft py"): fn for fn in parsed.draft_pys}
    all_draft_stems = sorted(set(md_stems) | set(py_stems))

    for stem in all_draft_stems:
        if (custom_dir / f"{stem}.py").exists() or (custom_dir / f"{stem}.md").exists():
            raise ValueError(f"draft {stem!r} collides with existing custom_features/ entry")
        has_md = stem in md_stems
        has_py = stem in py_stems
        if has_md != has_py:
            if not overwrite_draft:
                raise ValueError(f"draft {stem!r} must include both .md and .py as a pair")
            missing_ext = ".py" if has_md else ".md"
            if not (drafts_dir / f"{stem}{missing_ext}").is_file():
                raise ValueError(f"single-side repair requires existing {stem}{missing_ext} in _drafts/")

    # Validate draft contents (zero execution; ast.parse only)
    new_draft_cols_5m: set[str] = set()
    new_draft_cols_1h: set[str] = set()
    for stem in all_draft_stems:
        if stem in md_stems:
            fn = md_stems[stem]
            _validate_draft_md(fn, parsed.draft_mds[fn], forbidden)
        if stem in py_stems:
            fn = py_stems[stem]
            tf, outputs = _validate_draft_py(fn, parsed.draft_pys[fn], forbidden)
            for out_col in outputs:
                if tf == "1h":
                    new_draft_cols_1h.add(out_col)
                    new_draft_cols_5m.add(f"{out_col}_1h")
                else:
                    new_draft_cols_5m.add(out_col)

    # Validate strategies
    meta_strat = parsed.meta.get("strategy_file", "NONE")
    strategy_files = sorted(parsed.strategies.keys())
    if meta_strat == "NONE":
        if strategy_files:
            raise ValueError("META.strategy_file is NONE but ===STRATEGY=== block(s) were provided")
    else:
        _validate_filename(meta_strat, ".yaml", "strategy")
        if strategy_files != [meta_strat]:
            raise ValueError(
                f"META.strategy_file {meta_strat!r} must match ===STRATEGY=== block(s) {strategy_files!r}"
            )
    for fn in strategy_files:
        _validate_filename(fn, ".yaml", "strategy")
    if strategy_files and not parsed.meta.get("hypothesis", "").strip():
        raise ValueError("strategy flow requires non-empty META.hypothesis")

    blocked_by_new_draft = False
    warnings: list[str] = []
    for fn in strategy_files:
        content = parsed.strategies[fn]
        tf, ref_cols = _validate_strategy(fn, content, catalog_data, forbidden)
        valid_cols = _derive_valid_columns(catalog_data, tf)
        draft_cols = new_draft_cols_1h if tf == "1h" else new_draft_cols_5m
        for col in ref_cols:
            if col in valid_cols:
                continue
            if col in draft_cols:
                blocked_by_new_draft = True
                warnings.append(
                    f"strategy {fn} references new draft column {col!r}; run Check-Feature and Build-Custom first"
                )
                continue
            matches = difflib.get_close_matches(col, sorted(valid_cols), n=3, cutoff=0.4)
            hint = f" (did you mean: {', '.join(matches)})" if matches else ""
            raise ValueError(f"unknown column {col!r} in {fn} for timeframe {tf}{hint}")

    # Validate planned writes & conflict checks BEFORE writing anything
    planned: list[tuple[Path, str, bool]] = []
    for stem in all_draft_stems:
        if stem in md_stems:
            fn = md_stems[stem]
            target = drafts_dir / fn
            _ensure_within(target, drafts_dir, fn)
            planned.append((target, parsed.draft_mds[fn], overwrite_draft))
        if stem in py_stems:
            fn = py_stems[stem]
            target = drafts_dir / fn
            _ensure_within(target, drafts_dir, fn)
            planned.append((target, parsed.draft_pys[fn], overwrite_draft))
    for fn in strategy_files:
        target = strategies_dir / fn
        _ensure_within(target, strategies_dir, fn)
        planned.append((target, parsed.strategies[fn], overwrite_strategy))

    to_write: list[tuple[Path, str]] = []
    unchanged_identical: list[str] = []
    for target, content, allow_overwrite in planned:
        new_bytes = content.encode("utf-8")
        if target.exists():
            old_bytes = target.read_bytes()
            if old_bytes == new_bytes:
                unchanged_identical.append(target.name)
                continue
            if not allow_overwrite:
                raise ValueError(f"target already exists with different content (pass overwrite flag): {target.name}")
        to_write.append((target, content))

    # Pre-validate reports/trials.jsonl and note BEFORE writing any file
    next_iter = _compute_next_iter(island_dir)
    prepared_note: tuple[int, dict[str, Any]] | None = None
    if parsed.note is not None:
        prepared_note = _prepare_note_record(island_dir, direction, run_id, parsed.note)

    # Commit validated writes atomically via same-directory .tmp + os.replace
    written: list[str] = []
    for target, content in to_write:
        target.parent.mkdir(parents=True, exist_ok=True)
        _ensure_within(target, target.parent, target.name)
        tmp_path = target.with_name(f".{target.name}.tmp")
        _ensure_within(tmp_path, target.parent, tmp_path.name)
        try:
            tmp_path.write_text(content, encoding="utf-8", newline="\n")
            os.replace(tmp_path, target)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        written.append(target.name)

    note_status: str | None = None
    if prepared_note is not None:
        note_status = _append_note_locked(island_dir, prepared_note[0], prepared_note[1])

    cleaned_hypothesis = _clean_hypothesis(parsed.meta.get("hypothesis", "")) if strategy_files else ""
    commands: list[str] = []
    for stem in all_draft_stems:
        commands.append(f"Check-Feature -Name {_safe_ps_single_quote(stem)}")
    if strategy_files and not blocked_by_new_draft:
        hypothesis = parsed.meta.get("hypothesis", "")
        for fn in strategy_files:
            commands.append(
                f"Run-Train -Direction {_safe_ps_single_quote(direction)} "
                f"-Run {_safe_ps_single_quote(run_id)} "
                f"-Strategy {_safe_ps_single_quote(fn)} "
                f"-Iter {next_iter} "
                f"-Hypothesis {_safe_ps_single_quote(hypothesis)}"
            )

    return UnpackResult(
        written=written,
        unchanged_identical=unchanged_identical,
        note_status=note_status,
        commands=commands,
        warnings=warnings,
        next_iter=next_iter,
        draft_names=all_draft_stems,
        strategy_files=strategy_files,
        blocked_by_new_draft=blocked_by_new_draft,
        hypothesis=cleaned_hypothesis,
    )


def _default_input_path() -> Path:
    temp_dir = os.environ.get("TEMP")
    if not temp_dir:
        raise ValueError("TEMP environment variable is not set")
    return Path(temp_dir) / "rei_web" / "reply.txt"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Unpack and validate a Web AI reply.")
    parser.add_argument("--direction", required=True)
    parser.add_argument("--run", required=True, dest="run_id")
    parser.add_argument("--input", type=Path, default=None, dest="input_path")
    parser.add_argument("--overwrite-draft", action="store_true")
    parser.add_argument("--overwrite-strategy", action="store_true")
    parser.add_argument("--json", action="store_true", dest="as_json")
    parser.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    args = parser.parse_args(argv)

    try:
        in_path = Path(args.input_path) if args.input_path is not None else _default_input_path()
        _reject_symlink_or_junction(in_path, "input path")
        if not in_path.is_file():
            raise ValueError(f"input reply file not found: {in_path}")
        reply_text = _read_utf8(in_path)
        res = unpack_reply(
            args.workspace,
            args.direction,
            args.run_id,
            reply_text,
            overwrite_draft=args.overwrite_draft,
            overwrite_strategy=args.overwrite_strategy,
        )
        if args.as_json:
            payload = {
                "written": res.written,
                "unchanged_identical": res.unchanged_identical,
                "note_status": res.note_status,
                "warnings": res.warnings,
                "next_iter": res.next_iter,
                "draft_names": res.draft_names,
                "strategy_files": res.strategy_files,
                "blocked_by_new_draft": res.blocked_by_new_draft,
                "hypothesis": res.hypothesis,
                "commands": res.commands,
            }
            print(json.dumps(payload, ensure_ascii=True, allow_nan=False))
        else:
            print(f"written={res.written} unchanged={res.unchanged_identical} note={res.note_status}")
            for w in res.warnings:
                print(f"WARNING: {w}")
            for cmd in res.commands:
                print(cmd)
        return 0
    except (ValueError, OSError, yaml.YAMLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

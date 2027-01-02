"""Pack one strategy_search island context into a Web AI prompt text file."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_WORKSPACE = Path(__file__).resolve().parent
PERIODS_7: tuple[int, ...] = (6, 12, 24, 48, 60, 120, 240)
PERIODS_7_SET: frozenset[int] = frozenset(PERIODS_7)
_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_REPORT_RE = re.compile(r"iter_(\d{4})\.yaml")
_FAM_PERIOD_RE = re.compile(r"(.+)_(6|12|24|48|60|120|240)")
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
_MAX_FEEDBACK_BYTES = 16 * 1024


def _read_utf8(path: Path) -> str:
    raw = path.read_text(encoding="utf-8-sig")
    return raw.replace("\r\n", "\n").replace("\r", "\n")


def _reject_symlink_or_junction(path: Path, label: str) -> None:
    abs_path = Path(os.path.abspath(str(path)))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink():
            raise ValueError(f"{label} must not be or traverse a symlink")
        if candidate.is_junction():
            raise ValueError(f"{label} must not be or traverse an NTFS junction")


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


def _ensure_within(path: Path, base: Path, label: str) -> Path:
    _reject_symlink_or_junction(base, f"{label} base")
    _reject_symlink_or_junction(path, label)
    resolved_base = base.resolve()
    resolved_path = path.resolve()
    if not resolved_path.is_relative_to(resolved_base):
        raise ValueError(f"{label} escapes allowed directory")
    return resolved_path


def _parse_json_strict(line: str, src: str, lineno: int) -> dict[str, Any]:
    def _bad_const(val: str) -> Any:
        raise ValueError(f"invalid JSON constant {val!r} in {src} line {lineno}")

    try:
        obj = json.loads(line, parse_constant=_bad_const)
    except json.JSONDecodeError as exc:
        raise ValueError(f"corrupt JSON in {src} line {lineno}: {exc.msg}") from None
    if not isinstance(obj, dict):
        raise ValueError(f"expected JSON object in {src} line {lineno}")
    return obj


def _load_trials(island_dir: Path) -> list[dict[str, Any]]:
    trials_path = island_dir / "trials.jsonl"
    if not trials_path.exists():
        return []
    _ensure_within(trials_path, island_dir, "trials.jsonl")
    raw_bytes = trials_path.read_bytes()
    if not raw_bytes:
        return []
    if not raw_bytes.endswith(b"\n"):
        raise ValueError("trials.jsonl missing trailing newline")
    text = raw_bytes.decode("utf-8-sig")
    if "\r" in text:
        text = text.replace("\r\n", "\n").replace("\r", "\n")
    rows: list[dict[str, Any]] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            raise ValueError(f"trials.jsonl contains blank line at {idx}")
        rows.append(_parse_json_strict(line, "trials.jsonl", idx))
    return rows


def _load_notes(island_dir: Path) -> list[dict[str, Any]]:
    notes_path = island_dir / "notes.jsonl"
    if not notes_path.exists():
        return []
    _ensure_within(notes_path, island_dir, "notes.jsonl")
    raw_bytes = notes_path.read_bytes()
    if not raw_bytes:
        return []
    text = raw_bytes.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
    rows: list[dict[str, Any]] = []
    for idx, line in enumerate(text.splitlines(), start=1):
        if not line.strip():
            continue
        rows.append(_parse_json_strict(line, "notes.jsonl", idx))
    return rows


def _scan_reports(island_dir: Path) -> list[tuple[int, Path]]:
    reports_dir = island_dir / "reports"
    if not reports_dir.exists():
        return []
    _ensure_within(reports_dir, island_dir, "reports")
    items: list[tuple[int, Path]] = []
    for entry in sorted(reports_dir.iterdir()):
        if not entry.is_file():
            continue
        m = _REPORT_RE.fullmatch(entry.name)
        if m is None:
            raise ValueError(f"invalid report filename in reports/: {entry.name}")
        _ensure_within(entry, reports_dir, entry.name)
        items.append((int(m.group(1)), entry))
    items.sort(key=lambda pair: pair[0])
    return items


def _strict_iter(obj: dict[str, Any], label: str) -> int:
    val = obj.get("iter")
    if type(val) is not int or val < 0:
        raise ValueError(f"invalid integer iter in {label}: {val!r}")
    return val


def _format_compact_catalog(catalog: dict[str, Any]) -> str:
    symbols = catalog.get("symbols", [])
    periods = catalog.get("periods", list(PERIODS_7))
    base_cols = catalog.get("base_columns", [])
    talib_map: dict[str, dict[str, Any]] = catalog.get("talib", {})
    custom_map: dict[str, dict[str, Any]] = catalog.get("custom", {})

    lines: list[str] = [
        "[META]",
        f"symbols: {', '.join(str(s) for s in symbols)}",
        f"periods: {', '.join(str(p) for p in periods)}",
        f"base_columns: {', '.join(str(c) for c in base_cols)}",
        "",
        "[TALIB]",
    ]

    groups: dict[str, list[tuple[int, str]]] = defaultdict(list)
    singles: list[str] = []
    for col in sorted(talib_map.keys()):
        m = _FAM_PERIOD_RE.fullmatch(col)
        if m is not None:
            groups[m.group(1)].append((int(m.group(2)), col))
        else:
            singles.append(col)

    emitted: list[str] = []
    for fam, pairs in groups.items():
        found_periods = {p for p, _ in pairs}
        if len(pairs) == len(PERIODS_7) and found_periods == PERIODS_7_SET:
            period_str = ",".join(str(p) for p in PERIODS_7)
            emitted.append(f"{fam}: {period_str}")
        else:
            for _, col in pairs:
                emitted.append(col)
    emitted.extend(singles)
    emitted.sort()
    lines.extend(emitted)

    hints_by_text: dict[str, list[str]] = defaultdict(list)
    for col in sorted(talib_map.keys()):
        meta = talib_map.get(col)
        if isinstance(meta, dict) and meta.get("hint"):
            hints_by_text[str(meta["hint"])].append(col)
    if hints_by_text:
        lines.append("")
        lines.append("[HINTS]")
        for hint_text in sorted(hints_by_text.keys()):
            cols = hints_by_text[hint_text]
            sample = ", ".join(cols[:5]) + (f" (+{len(cols) - 5})" if len(cols) > 5 else "")
            lines.append(f"- {hint_text} [{sample}]")

    lines.append("")
    lines.append("[CUSTOM]")
    if custom_map:
        for col in sorted(custom_map.keys()):
            meta = custom_map.get(col) or {}
            tf = meta.get("tf", "")
            wb = meta.get("warmup_bars", "")
            desc = meta.get("desc", "")
            lines.append(f"{col}: tf={tf}, warmup_bars={wb}, desc={desc}")
    else:
        lines.append("(none)")

    return "\n".join(lines)


def _format_full_catalog(catalog: dict[str, Any]) -> str:
    return "[TALIB]\n" + str(yaml.safe_dump(catalog, sort_keys=False, allow_unicode=True)).rstrip("\n")


def _format_report_summary(iter_num: int, report: dict[str, Any]) -> str:
    status = report.get("status")
    strategy_id = report.get("strategy_id")
    build_id = report.get("build_id")
    lines = [f"--- iter {iter_num} | status={status} | strategy_id={strategy_id} | build_id={build_id} ---"]
    if report.get("error_kind"):
        lines.append(f"error: {report.get('error_kind')} - {report.get('error_message')}")
        return "\n".join(lines)
    overall = report.get("overall")
    if isinstance(overall, dict):
        lines.append(
            "overall: "
            f"n={overall.get('trade_count')}, "
            f"wr={overall.get('win_rate')}, "
            f"sum={overall.get('total_return_sum')}, "
            f"pf={overall.get('profit_factor')}, "
            f"sh={overall.get('sharpe')}, "
            f"dd={overall.get('max_drawdown_ledger')}"
        )
    by_symbol = report.get("by_symbol")
    if isinstance(by_symbol, dict) and by_symbol:
        lines.append("by_symbol:")
        for sym in sorted(by_symbol.keys()):
            row = by_symbol[sym]
            if not isinstance(row, dict):
                continue
            lines.append(
                f"  {sym}: n={row.get('trade_count')}, wr={row.get('win_rate')}, "
                f"sum={row.get('total_return_sum')}, pf={row.get('profit_factor')}, "
                f"sh={row.get('sharpe')}, dd={row.get('max_drawdown_ledger')}, "
                f"stop={row.get('stop_hit_rate')}"
            )
    return "\n".join(lines)


def build_pack_text(
    workspace_root: Path,
    direction: str,
    run_id: str,
    *,
    last: int = 5,
    catalog_mode: str = "compact",
    feedback: str | None = None,
    drafts: Sequence[str] = (),
) -> str:
    """Assemble the complete prompt text for one isolated island without touching external configs."""
    _validate_ident(direction, "direction")
    _validate_ident(run_id, "run_id")
    if catalog_mode not in ("compact", "full", "none"):
        raise ValueError(f"invalid catalog mode: {catalog_mode!r}")
    if last < 0:
        raise ValueError("last must be non-negative")

    ws = Path(workspace_root)
    _reject_symlink_or_junction(ws, "workspace_root")

    prompt_path = ws / "prompt.md"
    if not prompt_path.is_file():
        raise ValueError(f"missing prompt.md at {prompt_path}")
    _ensure_within(prompt_path, ws, "prompt.md")
    prompt_text = _read_utf8(prompt_path)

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

    trials = _load_trials(island_dir)
    notes = _load_notes(island_dir)
    reports = _scan_reports(island_dir)

    report_iters = [n for n, _ in reports]
    trial_iters = [_strict_iter(row, "trials.jsonl") for row in trials]
    all_iters = report_iters + trial_iters
    next_iter = (max(all_iters) + 1) if all_iters else 1
    last_report_iter = max(report_iters) if report_iters else None

    build_id = str(catalog_data.get("build_id", ""))
    base_build_id = str(catalog_data.get("base_build_id", ""))
    prev_build_id = str(trials[-1].get("build_id", "")) if trials else None

    header_lines = [
        f"ISLAND: {direction}/{run_id}",
        f"next_iter: {next_iter}",
        f"last_report_iter: {last_report_iter if last_report_iter is not None else 'none'}",
        f"base_build_id: {base_build_id}",
        f"build_id: {build_id}",
    ]
    if prev_build_id and build_id and prev_build_id != build_id:
        header_lines.append(
            f"WARNING: build_id changed from last trial ({prev_build_id}) to catalog ({build_id}); "
            "do not compare across generations directly."
        )

    sections: list[str] = ["\n".join(header_lines), "", prompt_text.rstrip("\n")]

    if catalog_mode == "compact":
        sections.extend(["", "## Catalog (compact)", _format_compact_catalog(catalog_data)])
    elif catalog_mode == "full":
        sections.extend(["", "## Catalog (full)", _format_full_catalog(catalog_data)])

    if last > 0 and reports:
        sections.extend(["", f"## Recent Reports (last {last})"])
        for iter_num, rpath in reports[-last:]:
            rep = yaml.safe_load(_read_utf8(rpath))
            if isinstance(rep, dict):
                sections.append(_format_report_summary(iter_num, rep))

    if last > 0 and trials:
        sections.extend(["", f"## Recent Trials (last {last})"])
        for row in trials[-last:]:
            sections.append(json.dumps(row, ensure_ascii=False))

    if last > 0 and notes:
        sections.extend(["", f"## Recent Notes (last {last})"])
        for row in notes[-last:]:
            sections.append(json.dumps(row, ensure_ascii=False))

    if feedback is not None:
        fb_norm = feedback.replace("\r\n", "\n").replace("\r", "\n")
        if len(fb_norm.encode("utf-8")) > _MAX_FEEDBACK_BYTES:
            raise ValueError("feedback exceeds 16KB limit")
        sections.extend(["", "## Feedback", fb_norm.rstrip("\n")])

    if drafts:
        drafts_dir = ws / "_drafts"
        if not drafts_dir.is_dir():
            raise ValueError("missing _drafts directory")
        _ensure_within(drafts_dir, ws, "_drafts")
        sections.extend(["", "## Attached Drafts"])
        for name in drafts:
            _validate_ident(name, "draft name")
            for ext in (".md", ".py"):
                dpath = drafts_dir / f"{name}{ext}"
                if dpath.is_file():
                    _ensure_within(dpath, drafts_dir, f"{name}{ext}")
                    sections.append(f"### {name}{ext}")
                    sections.append(_read_utf8(dpath).rstrip("\n"))
                else:
                    raise ValueError(f"draft file not found: {name}{ext}")

    return "\n".join(sections).rstrip("\n") + "\n"


def _default_out_path() -> Path:
    temp_dir = os.environ.get("TEMP")
    if not temp_dir:
        raise ValueError("TEMP environment variable is not set")
    return Path(temp_dir) / "rei_web" / "prompt_in.txt"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Pack strategy_search island context for Web AI.")
    parser.add_argument("--direction", required=True)
    parser.add_argument("--run", required=True, dest="run_id")
    parser.add_argument("--last", type=int, default=5)
    parser.add_argument("--catalog", choices=("compact", "full", "none"), default="compact")
    parser.add_argument("--feedback", type=Path, default=None)
    parser.add_argument("--draft", action="append", default=[], dest="drafts")
    parser.add_argument("--out", type=Path, default=None)
    parser.add_argument("--workspace", type=Path, default=DEFAULT_WORKSPACE)
    args = parser.parse_args(argv)

    try:
        fb_text: str | None = None
        if args.feedback is not None:
            fb_path = Path(args.feedback)
            _reject_symlink_or_junction(fb_path, "feedback file")
            if fb_path.stat().st_size > _MAX_FEEDBACK_BYTES:
                raise ValueError("feedback file exceeds 16KB limit")
            fb_text = _read_utf8(fb_path)

        text = build_pack_text(
            args.workspace,
            args.direction,
            args.run_id,
            last=args.last,
            catalog_mode=args.catalog,
            feedback=fb_text,
            drafts=args.drafts,
        )
        out_path = Path(args.out) if args.out is not None else _default_out_path()
        _reject_symlink_or_junction(out_path, "output path")
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(text, encoding="utf-8", newline="\n")
        print(f"Packed {len(text.encode('utf-8'))} bytes -> {out_path}")
        return 0
    except (ValueError, OSError, yaml.YAMLError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

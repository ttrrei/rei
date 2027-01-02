"""Layer 3 contract tests for strategy_search (Stage 4a manual Web AI loop)."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from data_layer.talib_registry import catalog_talib_map

REPO_ROOT = Path(__file__).resolve().parent.parent
PERIODS_7 = (6, 12, 24, 48, 60, 120, 240)
BASE_COLUMNS_13 = [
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
]

PROMPT_FIXTURE = """# Test Prompt

<!-- FORBIDDEN_SUBSTRINGS_START -->
- blind
- --dump-trades
- QUANT_CONFIG
- config.yml
- read_parquet
- duckdb.connect
<!-- FORBIDDEN_SUBSTRINGS_END -->
"""


def _write_lf(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _sample_catalog_dict(
    *,
    build_id: str = "a1b2c3d4e5f6",
    base_build_id: str = "112233445566",
    talib: dict[str, dict[str, object]] | None = None,
    custom: dict[str, dict[str, object]] | None = None,
) -> dict[str, object]:
    if talib is None:
        talib = {
            "rsi_12": {"tf": "5m|1h", "warmup_bars": 12},
            "rsi_24": {"tf": "5m|1h", "warmup_bars": 24},
            "ema_24": {"tf": "5m|1h", "warmup_bars": 24},
            "max_24": {"tf": "5m|1h", "warmup_bars": 24, "hint": "includes current bar"},
            "bbands_upper_24": {"tf": "5m|1h", "warmup_bars": 23},
            "bbands_middle_24": {"tf": "5m|1h", "warmup_bars": 23},
            "bbands_lower_24": {"tf": "5m|1h", "warmup_bars": 23},
            "sarext": {"tf": "5m|1h", "warmup_bars": 1, "hint": "negative encodes short SAR"},
        }
    if custom is None:
        custom = {
            "my_zscore_24": {"tf": "5m", "warmup_bars": 24, "desc": "5m zscore"},
            "htf_slope_24_1h": {"tf": "1h", "warmup_bars": 24, "desc": "1h slope"},
        }
    return {
        "build_id": build_id,
        "base_build_id": base_build_id,
        "git_tree": "0" * 40,
        "talib_version": "0.8.4 (C 0.8.4)",
        "raw_fingerprint_sha256": "1" * 64,
        "requirements_lock_sha256": "2" * 64,
        "symbols": ["AUD_USD", "EUR_USD"],
        "timeframes": ["5m", "1h"],
        "periods": list(PERIODS_7),
        "base_columns": list(BASE_COLUMNS_13),
        "talib": talib,
        "custom": custom,
    }


def _make_workspace(
    tmp_path: Path,
    *,
    direction: str = "trend",
    run_id: str = "r1",
    catalog: dict[str, object] | None = None,
    prompt_text: str | None = PROMPT_FIXTURE,
) -> Path:
    ws = tmp_path / "strategy_search"
    (ws / "_drafts").mkdir(parents=True, exist_ok=True)
    (ws / "custom_features").mkdir(parents=True, exist_ok=True)
    island = ws / "directions" / direction / run_id
    (island / "strategies").mkdir(parents=True, exist_ok=True)
    (island / "reports").mkdir(parents=True, exist_ok=True)
    if prompt_text is not None:
        _write_lf(ws / "prompt.md", prompt_text)
    if catalog is not None:
        _write_lf(ws / "catalog.yaml", yaml.safe_dump(catalog, sort_keys=False, allow_unicode=True))
    return ws


def _valid_strategy_yaml(
    strategy_id: str = "strat_eur_001",
    *,
    timeframe: str = "5m",
    symbols: list[str] | None = None,
    col: str = "rsi_12",
    extra: str = "",
) -> str:
    syms = symbols if symbols is not None else ["EUR_USD"]
    sym_str = ", ".join(syms)
    return (
        f"strategy_id: {strategy_id}\n"
        f'timeframe: "{timeframe}"\n'
        f"symbols: [{sym_str}]\n"
        "stop_loss_pct: 0.01\n"
        "long:\n"
        "  entry:\n"
        f"    less: [{col}, 30.0]\n"
        "  exit:\n"
        f"    greater: [{col}, 70.0]\n"
        f"{extra}"
    )


def _valid_draft_md(name: str = "my_feat", output: str = "my_feat_24", tf: str = "5m") -> str:
    return (
        "```yaml\n"
        f"name: {name}\n"
        f'timeframe: "{tf}"\n'
        "periods: [24]\n"
        "depends_on: [mid_close]\n"
        f"outputs: [{output}]\n"
        "warmup_bars: 24\n"
        "degenerate_fill:\n"
        '  note: "0/0 returns NaN"\n'
        "```\n"
        "Description text.\n"
    )


def _valid_draft_py(name: str = "my_feat", output: str = "my_feat_24", tf: str = "5m") -> str:
    return (
        "import numpy as np\n"
        "import pandas as pd\n"
        "\n"
        "META = {\n"
        f'    "name": "{name}",\n'
        f'    "timeframe": "{tf}",\n'
        '    "periods": [24],\n'
        '    "depends_on": ["mid_close"],\n'
        f'    "outputs": ["{output}"],\n'
        '    "warmup_bars": 24,\n'
        "}\n"
        "\n"
        "def compute(df):\n"
        f'    return pd.DataFrame({{"{output}": df["mid_close"].diff(24).to_numpy(dtype=np.float64)}})\n'
    )


def _make_reply(
    *,
    island: str = "trend/r1",
    hypothesis: str = "test rsi mean reversion",
    strategy_file: str = "strat_eur_001.yaml",
    strategy_body: str | None = None,
    note_lines: list[str] | None = None,
    draft_mds: dict[str, str] | None = None,
    draft_pys: dict[str, str] | None = None,
    include_end: bool = True,
) -> str:
    parts = [
        "Sure, here is the response!",
        "===META===",
        f"island: {island}",
        f"hypothesis: {hypothesis}",
        f"strategy_file: {strategy_file}",
    ]
    if note_lines is not None:
        parts.append("===NOTE===")
        parts.extend(note_lines)
    if strategy_body is not None:
        parts.append(f"===STRATEGY: {strategy_file}===")
        parts.append(strategy_body.rstrip("\n"))
    for k, v in (draft_mds or {}).items():
        parts.append(f"===DRAFT_MD: {k}===")
        parts.append(v.rstrip("\n"))
    for k, v in (draft_pys or {}).items():
        parts.append(f"===DRAFT_PY: {k}===")
        parts.append(v.rstrip("\n"))
    if include_end:
        parts.append("===END===")
    return "\n".join(parts) + "\n"


def _expand_compact_talib(compact_text: str) -> set[str]:
    """Reconstruct exact talib column names from pack_web compact catalog section."""
    cols: set[str] = set()
    in_talib = False
    for raw in compact_text.splitlines():
        line = raw.strip()
        if line == "[TALIB]":
            in_talib = True
            continue
        if in_talib and line.startswith("[") and line.endswith("]"):
            break
        if not in_talib or not line or line.startswith("#"):
            continue
        if ":" in line:
            fam, rest = line.split(":", 1)
            fam = fam.strip()
            vals = [v.strip() for v in rest.split(",") if v.strip()]
            for v in vals:
                if re.fullmatch(r"\d+", v):
                    cols.add(f"{fam}_{v}")
                else:
                    cols.add(f"{fam}_{v}")
        else:
            cols.add(line)
    return cols


def _pack() -> Any:
    from strategy_search import pack_web

    return pack_web


def _unpack() -> Any:
    from strategy_search import unpack_web

    return unpack_web


# ---------------------------------------------------------------------------
# 1. Real repository prompt.md contract check
# ---------------------------------------------------------------------------


def test_real_prompt_md_has_forbidden_block() -> None:
    prompt_path = REPO_ROOT / "strategy_search" / "prompt.md"
    assert prompt_path.exists(), "strategy_search/prompt.md must exist"
    text = prompt_path.read_text(encoding="utf-8-sig")
    unpack_web = _unpack()
    tokens = unpack_web._load_forbidden_substrings(prompt_path)
    assert len(tokens) >= 4
    low = {t.lower() for t in tokens}
    for required in ("blind", "--dump-trades", "quant_config", "config.yml"):
        assert required in low, f"missing forbidden token '{required}' in prompt.md"
    assert "===META===" in text
    assert "===END===" in text


# ---------------------------------------------------------------------------
# 2. INV-L3: path, name, symlink, junction, forbidden tokens, no-exec, atomicity
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_name",
    [
        "../evil",
        "a/b",
        "a\\b",
        "C:foo",
        "foo:bar",
        "foo\x00bar",
        "foo.",
        "foo ",
        "con",
        "prn",
        "aux",
        "nul",
        "com1",
        "com9",
        "lpt1",
        "lpt9",
        "true",
        "false",
        "null",
        "yes",
        "no",
        "on",
        "off",
        "Upper",
        "1abc",
        "a" * 65,
    ],
)
def test_unpack_rejects_bad_identifier_names(tmp_path: Path, bad_name: str) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    reply = _make_reply(
        strategy_file=f"{bad_name}.yaml",
        strategy_body=_valid_strategy_yaml(),
    )
    with pytest.raises(ValueError, match=r"invalid|forbidden|name|path|identifier"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert list((ws / "directions" / "trend" / "r1" / "strategies").iterdir()) == []


def test_unpack_rejects_symlink_and_junction(tmp_path: Path) -> None:
    import _winapi

    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    outside = tmp_path / "outside"
    outside.mkdir()
    unpack_web = _unpack()

    # Symlink target for _drafts
    drafts_dir = ws / "_drafts"
    drafts_dir.rmdir()
    drafts_dir.symlink_to(outside, target_is_directory=True)
    reply_draft = _make_reply(
        strategy_file="NONE",
        draft_mds={"my_feat.md": _valid_draft_md()},
        draft_pys={"my_feat.py": _valid_draft_py()},
    )
    with pytest.raises(ValueError, match=r"symlink|junction"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply_draft)
    assert list(outside.iterdir()) == []

    # Replace symlink with NTFS junction
    drafts_dir.unlink()
    _winapi.CreateJunction(str(outside), str(drafts_dir))
    assert drafts_dir.is_junction()
    with pytest.raises(ValueError, match=r"symlink|junction"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply_draft)
    assert list(outside.iterdir()) == []


def test_unpack_rejects_forbidden_draft_and_strategy(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    dirty_py = _valid_draft_py() + "\n# touch blind set\n"
    reply = _make_reply(
        strategy_file="NONE",
        draft_mds={"my_feat.md": _valid_draft_md()},
        draft_pys={"my_feat.py": dirty_py},
    )
    with pytest.raises(ValueError, match=r"forbidden"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert list((ws / "_drafts").iterdir()) == []


def test_unpack_fails_closed_when_prompt_missing_or_no_forbidden_block(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict(), prompt_text=None)
    unpack_web = _unpack()
    reply = _make_reply(strategy_file="strat_eur_001.yaml", strategy_body=_valid_strategy_yaml())
    with pytest.raises(ValueError, match=r"prompt\.md|forbidden"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply)

    _write_lf(ws / "prompt.md", "# No forbidden block here\n")
    with pytest.raises(ValueError, match=r"forbidden"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply)


def test_unpack_rejects_orphan_md_or_py_without_overwrite(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    reply_md_only = _make_reply(strategy_file="NONE", draft_mds={"my_feat.md": _valid_draft_md()})
    with pytest.raises(ValueError, match=r"pair|both"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply_md_only)
    reply_py_only = _make_reply(strategy_file="NONE", draft_pys={"my_feat.py": _valid_draft_py()})
    with pytest.raises(ValueError, match=r"pair|both"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply_py_only)


def test_unpack_overwrite_draft_allows_single_side_repair_when_pair_exists(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    _write_lf(ws / "_drafts" / "my_feat.md", _valid_draft_md())
    _write_lf(ws / "_drafts" / "my_feat.py", _valid_draft_py())
    fixed_py = _valid_draft_py().replace("diff(24)", "diff(12)")
    reply = _make_reply(strategy_file="NONE", draft_pys={"my_feat.py": fixed_py})
    res = unpack_web.unpack_reply(ws, "trend", "r1", reply, overwrite_draft=True)
    assert any("my_feat.py" in p for p in res.written)
    assert "diff(12)" in (ws / "_drafts" / "my_feat.py").read_text(encoding="utf-8")


def test_unpack_preserves_md_nested_yaml_fence_and_strips_outer_fence_on_py_and_strategy(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    wrapped_strategy = "```yaml\n" + _valid_strategy_yaml() + "```\n"
    wrapped_py = "```python\n" + _valid_draft_py() + "```\n"
    reply = _make_reply(
        strategy_file="strat_eur_001.yaml",
        strategy_body=wrapped_strategy,
        draft_mds={"my_feat.md": _valid_draft_md()},
        draft_pys={"my_feat.py": wrapped_py},
    )
    unpack_web.unpack_reply(ws, "trend", "r1", reply)
    md_out = (ws / "_drafts" / "my_feat.md").read_text(encoding="utf-8")
    py_out = (ws / "_drafts" / "my_feat.py").read_text(encoding="utf-8")
    st_out = (ws / "directions" / "trend" / "r1" / "strategies" / "strat_eur_001.yaml").read_text(encoding="utf-8")
    assert md_out.startswith("```yaml\n")
    assert not py_out.startswith("```")
    assert not st_out.startswith("```")


def test_unpack_rejects_missing_end_duplicate_and_unknown_marker(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    with pytest.raises(ValueError, match=r"END"):
        unpack_web.parse_reply(
            _make_reply(strategy_file="strat_eur_001.yaml", strategy_body=_valid_strategy_yaml(), include_end=False)
        )
    dup = (
        "===META===\nisland: trend/r1\nhypothesis: h\nstrategy_file: s.yaml\n"
        "===STRATEGY: s.yaml===\n" + _valid_strategy_yaml("s") +
        "===STRATEGY: s.yaml===\n" + _valid_strategy_yaml("s") +
        "===END===\n"
    )
    with pytest.raises(ValueError, match=r"duplicate"):
        unpack_web.parse_reply(dup)
    unk = (
        "===META===\nisland: trend/r1\nhypothesis: h\nstrategy_file: NONE\n"
        "===BOGUS===\nfoo\n===END===\n"
    )
    with pytest.raises(ValueError, match=r"unknown"):
        unpack_web.parse_reply(unk)
    assert list((ws / "directions" / "trend" / "r1" / "strategies").iterdir()) == []


def test_unpack_all_or_nothing_zero_writes_on_error(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    bad_py = _valid_draft_py().replace("def compute(df):", "def broken(df):")
    reply = _make_reply(
        strategy_file="strat_eur_001.yaml",
        strategy_body=_valid_strategy_yaml(),
        draft_mds={"my_feat.md": _valid_draft_md()},
        draft_pys={"my_feat.py": bad_py},
    )
    with pytest.raises(ValueError, match=r"compute"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert list((ws / "directions" / "trend" / "r1" / "strategies").iterdir()) == []
    assert list((ws / "_drafts").iterdir()) == []


def test_unpack_idempotent_and_rejects_conflict_without_overwrite(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    reply = _make_reply(strategy_file="strat_eur_001.yaml", strategy_body=_valid_strategy_yaml())
    res1 = unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert len(res1.written) == 1
    res2 = unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert res2.written == []
    assert len(res2.unchanged_identical) == 1

    modified = _make_reply(
        strategy_file="strat_eur_001.yaml",
        strategy_body=_valid_strategy_yaml().replace("30.0", "25.0"),
    )
    with pytest.raises(ValueError, match=r"exists|overwrite"):
        unpack_web.unpack_reply(ws, "trend", "r1", modified)
    res3 = unpack_web.unpack_reply(ws, "trend", "r1", modified, overwrite_strategy=True)
    assert len(res3.written) == 1


def test_unpack_never_executes_malicious_py(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    sentinel = tmp_path / "pwned.txt"
    evil_py = (
        "import os\n"
        f'META = {{"name": "evil_feat", "timeframe": "5m", "periods": [24], '
        f'"depends_on": ["mid_close"], "outputs": ["evil_out"], "warmup_bars": 24}}\n'
        "def compute(df):\n"
        f'    open({str(sentinel)!r}, "w").write("boom")\n'
        "    return df\n"
    )
    reply = _make_reply(
        strategy_file="NONE",
        draft_mds={"evil_feat.md": _valid_draft_md("evil_feat", "evil_out")},
        draft_pys={"evil_feat.py": evil_py},
    )
    unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert not sentinel.exists()


def test_unpack_rejects_oversized_strategy_and_draft(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    big_strat = _valid_strategy_yaml(extra="# " + "x" * 17000 + "\n")
    with pytest.raises(ValueError, match=r"size|16"):
        unpack_web.unpack_reply(ws, "trend", "r1", _make_reply(strategy_body=big_strat))
    big_md = _valid_draft_md() + ("x" * 66000) + "\n"
    with pytest.raises(ValueError, match=r"size|64"):
        unpack_web.unpack_reply(
            ws,
            "trend",
            "r1",
            _make_reply(
                strategy_file="NONE",
                draft_mds={"my_feat.md": big_md},
                draft_pys={"my_feat.py": _valid_draft_py()},
            ),
        )


def test_unpack_rejects_existing_custom_feature_collision(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    _write_lf(ws / "custom_features" / "my_feat.py", _valid_draft_py())
    reply = _make_reply(
        strategy_file="NONE",
        draft_mds={"my_feat.md": _valid_draft_md()},
        draft_pys={"my_feat.py": _valid_draft_py()},
    )
    with pytest.raises(ValueError, match=r"custom_features"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply)


# ---------------------------------------------------------------------------
# 3. pack_web tests
# ---------------------------------------------------------------------------


def test_pack_compact_catalog_lossless_1027_columns(tmp_path: Path) -> None:
    real_talib = catalog_talib_map()
    assert len(real_talib) == 1027
    cat = _sample_catalog_dict(
        talib=real_talib,
        custom={
            "custom_a_24": {"tf": "5m", "warmup_bars": 24, "desc": "alpha"},
            "custom_b_12_1h": {"tf": "1h", "warmup_bars": 12, "desc": "beta"},
        },
    )
    ws = _make_workspace(tmp_path, catalog=cat)
    pack_web = _pack()
    text = pack_web.build_pack_text(ws, "trend", "r1", catalog_mode="compact")
    reconstructed = _expand_compact_talib(text)
    assert reconstructed == set(real_talib.keys()), (
        f"missing={sorted(set(real_talib.keys()) - reconstructed)[:10]}, "
        f"extra={sorted(reconstructed - set(real_talib.keys()))[:10]}"
    )
    for sample in ("macd_macd_12_26_9", "stoch_slowk_6_3_3", "ultosc_6_12_24", "cdldoji", "fractal_up_2_2", "sarext"):
        if sample in real_talib:
            assert sample in reconstructed
    assert "custom_a_24" in text
    assert "custom_b_12_1h" in text
    assert len(text) < 20000


def test_pack_catalog_modes_full_and_none(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    pack_web = _pack()
    full_text = pack_web.build_pack_text(ws, "trend", "r1", catalog_mode="full")
    none_text = pack_web.build_pack_text(ws, "trend", "r1", catalog_mode="none")
    assert "bbands_upper_24" in full_text
    assert "[TALIB]" not in none_text


def test_pack_island_isolation_no_cross_read(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, direction="alpha", run_id="r1", catalog=_sample_catalog_dict())
    other = ws / "directions" / "beta" / "r2"
    (other / "strategies").mkdir(parents=True, exist_ok=True)
    (other / "reports").mkdir(parents=True, exist_ok=True)
    _write_lf(other / "reports" / "iter_0001.yaml", yaml.safe_dump({"iter": 1, "strategy_id": "secret_other_island"}))
    _write_lf(other / "trials.jsonl", json.dumps({"iter": 1, "hypothesis": "SECRET_BETA_HYPOTHESIS"}) + "\n")
    _write_lf(
        ws / "directions" / "alpha" / "r1" / "reports" / "iter_0001.yaml",
        yaml.safe_dump({"iter": 1, "strategy_id": "alpha_only_strat", "build_id": "a1b2c3d4e5f6"}),
    )
    pack_web = _pack()
    text = pack_web.build_pack_text(ws, "alpha", "r1")
    assert "alpha_only_strat" in text
    assert "secret_other_island" not in text
    assert "SECRET_BETA_HYPOTHESIS" not in text


def test_pack_orphan_safe_next_iter_and_corrupt_trials_error(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    island = ws / "directions" / "trend" / "r1"
    _write_lf(
        island / "reports" / "iter_0003.yaml",
        yaml.safe_dump({"iter": 3, "strategy_id": "orphan_s", "build_id": "a1b2c3d4e5f6"}),
    )
    _write_lf(
        island / "trials.jsonl",
        json.dumps({"iter": 1, "build_id": "a1b2c3d4e5f6", "hypothesis": "h1"}) + "\n",
    )
    pack_web = _pack()
    text = pack_web.build_pack_text(ws, "trend", "r1")
    assert "next_iter: 4" in text

    _write_lf(island / "trials.jsonl", "{broken json\n")
    with pytest.raises(ValueError, match=r"trials\.jsonl|JSON"):
        pack_web.build_pack_text(ws, "trend", "r1")


def test_pack_warns_when_build_id_changed(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict(build_id="bbbbbbbbbbbb"))
    island = ws / "directions" / "trend" / "r1"
    _write_lf(
        island / "trials.jsonl",
        json.dumps({"iter": 1, "build_id": "aaaaaaaaaaaa", "hypothesis": "h1"}) + "\n",
    )
    pack_web = _pack()
    text = pack_web.build_pack_text(ws, "trend", "r1")
    assert "build_id" in text.lower()
    assert "aaaaaaaaaaaa" in text
    assert "bbbbbbbbbbbb" in text


def test_pack_compresses_by_symbol_one_line_each_with_exact_values(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    island = ws / "directions" / "trend" / "r1"
    report = {
        "status": "ok",
        "iter": 1,
        "strategy_id": "s1",
        "build_id": "a1b2c3d4e5f6",
        "overall": {"trade_count": 10, "win_rate": 0.6, "total_return_sum": 0.051234},
        "by_symbol": {
            "EUR_USD": {
                "trade_count": 6,
                "win_rate": 0.6667,
                "total_return_sum": 0.031234,
                "profit_factor": 1.85,
                "sharpe": 0.21,
                "max_drawdown_ledger": 0.015,
                "stop_hit_rate": 0.1667,
            },
            "AUD_USD": {
                "trade_count": 4,
                "win_rate": 0.5,
                "total_return_sum": 0.02,
                "profit_factor": 1.4,
                "sharpe": 0.12,
                "max_drawdown_ledger": 0.01,
                "stop_hit_rate": 0.25,
            },
        },
    }
    _write_lf(island / "reports" / "iter_0001.yaml", yaml.safe_dump(report, sort_keys=False))
    pack_web = _pack()
    text = pack_web.build_pack_text(ws, "trend", "r1")
    eur_lines = [ln for ln in text.splitlines() if ln.strip().startswith("EUR_USD:")]
    assert len(eur_lines) == 1
    assert "0.031234" in eur_lines[0]
    assert "0.1667" in eur_lines[0]


def test_pack_rejects_missing_catalog_prompt_or_island(tmp_path: Path) -> None:
    pack_web = _pack()
    ws_no_cat = _make_workspace(tmp_path / "a", catalog=None)
    with pytest.raises(ValueError, match=r"catalog\.yaml"):
        pack_web.build_pack_text(ws_no_cat, "trend", "r1")

    ws_no_prompt = _make_workspace(tmp_path / "b", catalog=_sample_catalog_dict(), prompt_text=None)
    with pytest.raises(ValueError, match=r"prompt\.md"):
        pack_web.build_pack_text(ws_no_prompt, "trend", "r1")

    ws_ok = _make_workspace(tmp_path / "c", catalog=_sample_catalog_dict())
    with pytest.raises(ValueError, match=r"island|not found|exist"):
        pack_web.build_pack_text(ws_ok, "trend", "missing_run")


def test_pack_includes_feedback_and_draft_and_rejects_oversized_feedback(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    _write_lf(ws / "_drafts" / "my_feat.md", _valid_draft_md())
    _write_lf(ws / "_drafts" / "my_feat.py", _valid_draft_py())
    pack_web = _pack()
    text = pack_web.build_pack_text(ws, "trend", "r1", feedback="gate_3 failed: nan", drafts=("my_feat",))
    assert "gate_3 failed: nan" in text
    assert "my_feat.md" in text
    assert "my_feat.py" in text

    with pytest.raises(ValueError, match=r"feedback|16"):
        pack_web.build_pack_text(ws, "trend", "r1", feedback="x" * 17000)


def test_pack_cli_writes_utf8_lf_to_out(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    out_file = tmp_path / "out" / "prompt_in.txt"
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "strategy_search.pack_web",
            "--workspace",
            str(ws),
            "--direction",
            "trend",
            "--run",
            "r1",
            "--out",
            str(out_file),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    raw = out_file.read_bytes()
    assert b"\r" not in raw
    assert "ISLAND: trend/r1" in raw.decode("utf-8")


# ---------------------------------------------------------------------------
# 4. unpack_web workflows, strategy validation, notes.jsonl, BOM/CRLF, PS escaping
# ---------------------------------------------------------------------------


def test_unpack_island_mismatch_rejected(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    reply = _make_reply(island="other/r9", strategy_body=_valid_strategy_yaml())
    with pytest.raises(ValueError, match=r"island"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply)


def test_unpack_three_normal_flows(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()

    # Flow 1: strategy only
    res1 = unpack_web.unpack_reply(
        ws,
        "trend",
        "r1",
        _make_reply(strategy_file="s1.yaml", strategy_body=_valid_strategy_yaml("s1")),
    )
    assert any("Run-Train" in c for c in res1.commands)
    assert not res1.blocked_by_new_draft

    # Flow 2: draft only (no strategy, no hypothesis required)
    draft_only = (
        "===META===\n"
        "island: trend/r1\n"
        "strategy_file: NONE\n"
        "===DRAFT_MD: d1.md===\n" + _valid_draft_md("d1", "d1_24") +
        "===DRAFT_PY: d1.py===\n" + _valid_draft_py("d1", "d1_24") +
        "===END===\n"
    )
    res2 = unpack_web.unpack_reply(ws, "trend", "r1", draft_only)
    assert any("Check-Feature" in c for c in res2.commands)
    assert not any("Run-Train" in c for c in res2.commands)

    # Flow 3: strategy + draft where strategy references new draft output
    combo = _make_reply(
        strategy_file="s2.yaml",
        strategy_body=_valid_strategy_yaml("s2", col="d2_24"),
        draft_mds={"d2.md": _valid_draft_md("d2", "d2_24")},
        draft_pys={"d2.py": _valid_draft_py("d2", "d2_24")},
    )
    res3 = unpack_web.unpack_reply(ws, "trend", "r1", combo)
    assert res3.blocked_by_new_draft is True
    assert any("Check-Feature" in c for c in res3.commands)
    assert not any("Run-Train" in c for c in res3.commands)
    assert any("Build-Custom" in w for w in res3.warnings)


def test_unpack_strategy_validation_errors(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()

    with pytest.raises(ValueError, match=r"hypothesis|key"):
        unpack_web.unpack_reply(
            ws,
            "trend",
            "r1",
            _make_reply(strategy_body=_valid_strategy_yaml(extra="hypothesis: nope\n")),
        )
    with pytest.raises(ValueError, match=r"symbol|EURUSD"):
        unpack_web.unpack_reply(
            ws,
            "trend",
            "r1",
            _make_reply(strategy_body=_valid_strategy_yaml(symbols=["EURUSD"])),
        )
    dup_yaml = _valid_strategy_yaml() + "stop_loss_pct: 0.02\n"
    with pytest.raises(ValueError, match=r"duplicate"):
        unpack_web.unpack_reply(ws, "trend", "r1", _make_reply(strategy_body=dup_yaml))
    alias_yaml = "a: &x 0.01\n" + _valid_strategy_yaml().replace("0.01", "*x")
    with pytest.raises(ValueError, match=r"anchor|alias|key"):
        unpack_web.unpack_reply(ws, "trend", "r1", _make_reply(strategy_body=alias_yaml))
    with pytest.raises(ValueError, match=r"bbands_upper_24|bbands"):
        unpack_web.unpack_reply(
            ws,
            "trend",
            "r1",
            _make_reply(strategy_body=_valid_strategy_yaml(col="bbands_20")),
        )


def test_unpack_notes_jsonl_idempotent_conflict_missing_newline_and_nan(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    island = ws / "directions" / "trend" / "r1"
    _write_lf(island / "reports" / "iter_0001.yaml", yaml.safe_dump({"iter": 1, "status": "ok"}))
    unpack_web = _unpack()

    reply = _make_reply(
        strategy_file="s1.yaml",
        strategy_body=_valid_strategy_yaml("s1"),
        note_lines=[
            "iter: 1",
            "attribution: stop loss too tight in range",
            "feature_ideas: atr_norm, vol_ratio",
        ],
    )
    res1 = unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert res1.note_status == "appended"
    res2 = unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert res2.note_status == "identical"

    conflict = _make_reply(
        strategy_file="s1.yaml",
        strategy_body=_valid_strategy_yaml("s1"),
        note_lines=["iter: 1", "attribution: different attribution"],
    )
    with pytest.raises(ValueError, match=r"notes\.jsonl|conflict|iter"):
        unpack_web.unpack_reply(ws, "trend", "r1", conflict)

    # Missing trailing newline
    notes_path = island / "notes.jsonl"
    notes_path.write_bytes(b'{"direction":"trend","run_id":"r1","iter":1,"attribution":"a"}')
    reply2 = _make_reply(
        strategy_file="s1.yaml",
        strategy_body=_valid_strategy_yaml("s1"),
        note_lines=["iter: 2", "attribution: next"],
    )
    _write_lf(island / "reports" / "iter_0002.yaml", yaml.safe_dump({"iter": 2, "status": "ok"}))
    with pytest.raises(ValueError, match=r"newline|trailing"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply2)

    # Bare NaN in existing notes.jsonl
    notes_path.write_bytes(b'{"direction":"trend","run_id":"r1","iter":1,"attribution":NaN}\n')
    with pytest.raises(ValueError, match=r"NaN|constant|JSON"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply2)


def test_unpack_reads_bom_and_crlf_normalizes_to_lf(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    reply_path = tmp_path / "reply.txt"
    text = _make_reply(strategy_file="s1.yaml", strategy_body=_valid_strategy_yaml("s1"))
    reply_path.write_bytes(b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode("utf-8"))
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "strategy_search.unpack_web",
            "--workspace",
            str(ws),
            "--direction",
            "trend",
            "--run",
            "r1",
            "--input",
            str(reply_path),
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stderr + proc.stdout
    raw = (ws / "directions" / "trend" / "r1" / "strategies" / "s1.yaml").read_bytes()
    assert b"\r" not in raw
    assert not raw.startswith(b"\xef\xbb\xbf")


def test_unpack_ps51_safe_single_quote_escaping(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    hyp = "it\u2019s $var \"quoted\" `tick` and 'single'"
    res = unpack_web.unpack_reply(
        ws,
        "trend",
        "r1",
        _make_reply(hypothesis=hyp, strategy_file="s1.yaml", strategy_body=_valid_strategy_yaml("s1")),
    )
    cmd = next(c for c in res.commands if "Run-Train" in c)
    assert "-Hypothesis 'it''s $var \u201dquoted\u201d `tick` and ''single'''" in cmd
    assert os.linesep in ("\n", "\r\n")


# ---------------------------------------------------------------------------
# 5. Stage 4a pre-commit regression tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_trials",
    [
        "{corrupt json\n",
        json.dumps({"iter": 1, "hypothesis": "h1"}),
    ],
)
def test_unpack_corrupt_or_unterminated_trials_blocks_writes_and_note(
    tmp_path: Path, bad_trials: str
) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    island = ws / "directions" / "trend" / "r1"
    _write_lf(island / "reports" / "iter_0001.yaml", yaml.safe_dump({"iter": 1, "status": "ok"}))
    (island / "trials.jsonl").write_bytes(bad_trials.encode("utf-8"))
    notes_path = island / "notes.jsonl"
    unpack_web = _unpack()

    reply = _make_reply(
        strategy_file="s1.yaml",
        strategy_body=_valid_strategy_yaml("s1"),
        note_lines=["iter: 1", "attribution: check"],
    )
    with pytest.raises(ValueError, match=r"trials\.jsonl|newline|corrupt|JSON"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert list((island / "strategies").iterdir()) == []
    assert not notes_path.exists()


def test_unpack_target_write_oserror_leaves_notes_untouched_and_no_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    island = ws / "directions" / "trend" / "r1"
    _write_lf(island / "reports" / "iter_0001.yaml", yaml.safe_dump({"iter": 1, "status": "ok"}))
    notes_path = island / "notes.jsonl"
    strategies_dir = island / "strategies"
    unpack_web = _unpack()

    def _fail_replace(src: Any, dst: Any) -> None:
        raise OSError("simulated disk full")

    monkeypatch.setattr(os, "replace", _fail_replace)
    reply = _make_reply(
        strategy_file="s1.yaml",
        strategy_body=_valid_strategy_yaml("s1"),
        note_lines=["iter: 1", "attribution: should not persist"],
    )
    with pytest.raises(OSError, match=r"simulated disk full"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert list(strategies_dir.glob("*.tmp*")) == []
    assert list(strategies_dir.iterdir()) == []
    assert not notes_path.exists()


def test_unpack_meta_strategy_file_and_hypothesis_consistency(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    island = ws / "directions" / "trend" / "r1"
    unpack_web = _unpack()

    none_with_block = (
        "===META===\n"
        "island: trend/r1\n"
        "strategy_file: NONE\n"
        "===STRATEGY: s1.yaml===\n" + _valid_strategy_yaml("s1") + "===END===\n"
    )
    with pytest.raises(ValueError, match=r"strategy_file|NONE|match|consistent"):
        unpack_web.unpack_reply(ws, "trend", "r1", none_with_block)

    mismatched = (
        "===META===\n"
        "island: trend/r1\n"
        "hypothesis: mismatch test\n"
        "strategy_file: s1.yaml\n"
        "===STRATEGY: s2.yaml===\n" + _valid_strategy_yaml("s2") + "===END===\n"
    )
    with pytest.raises(ValueError, match=r"strategy_file|match|consistent"):
        unpack_web.unpack_reply(ws, "trend", "r1", mismatched)

    missing_hyp = (
        "===META===\n"
        "island: trend/r1\n"
        "strategy_file: s1.yaml\n"
        "===STRATEGY: s1.yaml===\n" + _valid_strategy_yaml("s1") + "===END===\n"
    )
    with pytest.raises(ValueError, match=r"hypothesis"):
        unpack_web.unpack_reply(ws, "trend", "r1", missing_hyp)

    blank_hyp = (
        "===META===\n"
        "island: trend/r1\n"
        "hypothesis:   \n"
        "strategy_file: s1.yaml\n"
        "===STRATEGY: s1.yaml===\n" + _valid_strategy_yaml("s1") + "===END===\n"
    )
    with pytest.raises(ValueError, match=r"hypothesis"):
        unpack_web.unpack_reply(ws, "trend", "r1", blank_hyp)

    assert list((island / "strategies").iterdir()) == []


def test_unpack_strategy_non_string_yaml_keys_raise_value_error(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    unpack_web = _unpack()
    bad_yaml = _valid_strategy_yaml(extra="on: 1\nfoo: 2\n")
    with pytest.raises(ValueError, match=r"key|string"):
        unpack_web.unpack_reply(
            ws,
            "trend",
            "r1",
            _make_reply(strategy_file="s1.yaml", strategy_body=bad_yaml),
        )


def test_unpack_note_lock_rejects_symlink_and_junction(tmp_path: Path) -> None:
    import _winapi

    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    island = ws / "directions" / "trend" / "r1"
    _write_lf(island / "reports" / "iter_0001.yaml", yaml.safe_dump({"iter": 1, "status": "ok"}))
    outside_lock = tmp_path / "outside.lock"
    outside_lock.write_bytes(b"")
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    lock_path = island / "notes.jsonl.lock"
    unpack_web = _unpack()
    reply = _make_reply(
        strategy_file="s1.yaml",
        strategy_body=_valid_strategy_yaml("s1"),
        note_lines=["iter: 1", "attribution: lock check"],
    )

    lock_path.symlink_to(outside_lock)
    with pytest.raises(ValueError, match=r"symlink|junction"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply)

    lock_path.unlink()
    _winapi.CreateJunction(str(outside_dir), str(lock_path))
    assert lock_path.is_junction()
    with pytest.raises(ValueError, match=r"symlink|junction"):
        unpack_web.unpack_reply(ws, "trend", "r1", reply)


def test_unpack_note_lock_reraises_non_contention_oserror_immediately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import errno
    import msvcrt
    import time

    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    island = ws / "directions" / "trend" / "r1"
    _write_lf(island / "reports" / "iter_0001.yaml", yaml.safe_dump({"iter": 1, "status": "ok"}))
    unpack_web = _unpack()

    sleep_calls: list[float] = []

    def _fail_lock(fd: int, mode: int, nbytes: int) -> None:
        raise OSError(errno.EBADF, "bad fd")

    def _record_sleep(secs: float) -> None:
        sleep_calls.append(secs)
        raise AssertionError("unexpected retry sleep on non-contention OSError")

    monkeypatch.setattr(msvcrt, "locking", _fail_lock)
    monkeypatch.setattr(time, "sleep", _record_sleep)

    reply = _make_reply(
        strategy_file="s1.yaml",
        strategy_body=_valid_strategy_yaml("s1"),
        note_lines=["iter: 1", "attribution: lock error"],
    )
    with pytest.raises(OSError, match=r"bad fd") as exc_info:
        unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert exc_info.value.errno == errno.EBADF
    assert sleep_calls == []


def test_unpack_note_bool_iter_does_not_collide_with_int_one(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    island = ws / "directions" / "trend" / "r1"
    _write_lf(island / "reports" / "iter_0001.yaml", yaml.safe_dump({"iter": 1, "status": "ok"}))
    notes_path = island / "notes.jsonl"
    notes_path.write_bytes(
        b'{"direction":"trend","run_id":"r1","iter":true,"attribution":"bool row"}\n'
    )
    unpack_web = _unpack()

    reply = _make_reply(
        strategy_file="s1.yaml",
        strategy_body=_valid_strategy_yaml("s1"),
        note_lines=["iter: 1", "attribution: real iter one"],
    )
    res = unpack_web.unpack_reply(ws, "trend", "r1", reply)
    assert res.note_status == "appended"
    lines = notes_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[1])["iter"] == 1


# ---------------------------------------------------------------------------
# 6. Stage 4a-ux: unpack_web --json and UnpackResult.hypothesis tests
# ---------------------------------------------------------------------------

_EXPECTED_UNPACK_JSON_KEYS = frozenset(
    {
        "written",
        "unchanged_identical",
        "note_status",
        "warnings",
        "next_iter",
        "draft_names",
        "strategy_files",
        "blocked_by_new_draft",
        "hypothesis",
        "commands",
    }
)


def _run_unpack_json_cli(
    ws: Path,
    reply_path: Path,
    direction: str = "trend",
    run_id: str = "r1",
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "strategy_search.unpack_web",
            "--workspace",
            str(ws),
            "--direction",
            direction,
            "--run",
            run_id,
            "--input",
            str(reply_path),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )


def test_unpack_json_strategy_flow_and_idempotent(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    reply_path = tmp_path / "reply_strat.txt"
    _write_lf(reply_path, _make_reply(strategy_file="s1.yaml", strategy_body=_valid_strategy_yaml("s1")))

    proc1 = _run_unpack_json_cli(ws, reply_path)
    assert proc1.returncode == 0, proc1.stderr + proc1.stdout
    out_lines = proc1.stdout.splitlines()
    assert len(out_lines) == 1
    assert out_lines[0].isascii()
    data1 = json.loads(out_lines[0])
    assert set(data1.keys()) == _EXPECTED_UNPACK_JSON_KEYS
    assert data1["written"] == ["s1.yaml"]
    assert data1["unchanged_identical"] == []
    assert data1["note_status"] is None
    assert data1["warnings"] == []
    assert data1["next_iter"] == 1
    assert data1["draft_names"] == []
    assert data1["strategy_files"] == ["s1.yaml"]
    assert data1["blocked_by_new_draft"] is False
    assert data1["hypothesis"] == "test rsi mean reversion"
    assert any("Run-Train" in cmd for cmd in data1["commands"])

    proc2 = _run_unpack_json_cli(ws, reply_path)
    assert proc2.returncode == 0, proc2.stderr + proc2.stdout
    data2 = json.loads(proc2.stdout.strip())
    assert data2["written"] == []
    assert data2["unchanged_identical"] == ["s1.yaml"]


def test_unpack_json_draft_only_flow_has_empty_hypothesis(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    reply_path = tmp_path / "reply_draft.txt"
    draft_only = (
        "===META===\n"
        "island: trend/r1\n"
        "strategy_file: NONE\n"
        "===DRAFT_MD: d1.md===\n" + _valid_draft_md("d1", "d1_24") +
        "===DRAFT_PY: d1.py===\n" + _valid_draft_py("d1", "d1_24") +
        "===END===\n"
    )
    _write_lf(reply_path, draft_only)

    proc = _run_unpack_json_cli(ws, reply_path)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    out_lines = proc.stdout.splitlines()
    assert len(out_lines) == 1
    data = json.loads(out_lines[0])
    assert set(data.keys()) == _EXPECTED_UNPACK_JSON_KEYS
    assert sorted(data["written"]) == ["d1.md", "d1.py"]
    assert data["draft_names"] == ["d1"]
    assert data["strategy_files"] == []
    assert data["blocked_by_new_draft"] is False
    assert data["hypothesis"] == ""
    assert any("Check-Feature" in cmd for cmd in data["commands"])
    assert not any("Run-Train" in cmd for cmd in data["commands"])


def test_unpack_json_error_exits_one_with_stderr(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    reply_path = tmp_path / "reply_bad.txt"
    _write_lf(
        reply_path,
        _make_reply(strategy_file="s1.yaml", strategy_body=_valid_strategy_yaml("s1"), include_end=False),
    )

    proc = _run_unpack_json_cli(ws, reply_path)
    assert proc.returncode == 1
    assert proc.stdout == ""
    assert proc.stderr.startswith("ERROR:")


def test_unpack_json_sanitizes_special_chars_and_truncates_hypothesis(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path, catalog=_sample_catalog_dict())
    reply_path = tmp_path / "reply_hyp.txt"
    raw_hyp = '  中文\t"quoted"\x07 ' + ("a" * 240)
    _write_lf(
        reply_path,
        _make_reply(hypothesis=raw_hyp, strategy_file="s1.yaml", strategy_body=_valid_strategy_yaml("s1")),
    )

    proc = _run_unpack_json_cli(ws, reply_path)
    assert proc.returncode == 0, proc.stderr + proc.stdout
    out_lines = proc.stdout.splitlines()
    assert len(out_lines) == 1
    assert out_lines[0].isascii()
    data = json.loads(out_lines[0])
    hyp = data["hypothesis"]
    assert len(hyp) == 200
    assert '"' not in hyp
    assert "\u201dquoted\u201d" in hyp
    assert not any(ord(ch) < 32 or ord(ch) == 127 for ch in hyp)
    assert hyp == hyp.strip()
    assert hyp.startswith("中文")

    # Direct UnpackResult check matches JSON output
    unpack_web = _unpack()
    res = unpack_web.unpack_reply(
        ws,
        "trend",
        "r1",
        _make_reply(hypothesis=raw_hyp, strategy_file="s1.yaml", strategy_body=_valid_strategy_yaml("s1")),
    )
    assert res.hypothesis == hyp



from __future__ import annotations

import _winapi
from pathlib import Path

import numpy as np
import pytest

from backtest_engine.signals import evaluate_direction_signals, evaluate_rule
from backtest_engine.yaml_rules import (
    MAX_HOLD_BARS_WHITELIST,
    MAX_YAML_BYTES,
    REQUIRED_BASE_COLUMNS,
    CompareNode,
    DirectionRule,
    YamlRuleError,
    load_strategy_yaml,
    parse_strategy_yaml,
)
from data_layer.constants import PERIODS

_VALID_COLS: frozenset[str] = frozenset(
    {
        *REQUIRED_BASE_COLUMNS,
        "mid_open",
        "mid_high",
        "mid_low",
        "mid_close",
        "volume",
        "rsi_12",
        "rsi_24",
        "ema_12",
        "ema_24",
        "ema_12_1h",
        "ema_24_1h",
    }
)


def _base_yaml(
    *,
    strategy_id: str = "strat_eurusd_001",
    timeframe: str | None = None,
    symbols: str = '["EUR_USD"]',
    extra_top: str = "",
    long_block: str = (
        "long:\n"
        "  entry:\n"
        "    greater: [rsi_12, 50.0]\n"
        "  exit:\n"
        "    less: [rsi_12, 40.0]\n"
    ),
    short_block: str = "",
) -> str:
    tf_line = f'timeframe: "{timeframe}"\n' if timeframe is not None else ""
    return (
        f'strategy_id: "{strategy_id}"\n'
        f"{tf_line}"
        f"symbols: {symbols}\n"
        f"{extra_top}"
        f"{long_block}"
        f"{short_block}"
    )


def test_cross_layer_periods_match_max_hold_bars() -> None:
    assert MAX_HOLD_BARS_WHITELIST == PERIODS


def test_valid_minimal_strategy_defaults_and_stop_is_system() -> None:
    rule = parse_strategy_yaml(_base_yaml(), valid_columns=_VALID_COLS)
    assert rule.strategy_id == "strat_eurusd_001"
    assert rule.timeframe == "5m"
    assert rule.symbols == ("EUR_USD",)
    assert rule.stop_loss_pct == 0.02
    assert rule.stop_is_system is True
    assert rule.take_profit_pct is None
    assert rule.max_hold_bars is None
    assert rule.long is not None
    assert rule.short is None
    assert rule.referenced_columns == ("rsi_12",)
    assert set(rule.projection_columns) == set(REQUIRED_BASE_COLUMNS) | {"rsi_12"}


def test_explicit_stop_loss_002_sets_stop_is_system_false() -> None:
    text = _base_yaml(extra_top="stop_loss_pct: 0.02\ntake_profit_pct: 0.03\nmax_hold_bars: 24\n")
    rule = parse_strategy_yaml(text, valid_columns=_VALID_COLS)
    assert rule.stop_loss_pct == 0.02
    assert rule.stop_is_system is False
    assert rule.take_profit_pct == 0.03
    assert rule.max_hold_bars == 24


def test_projection_columns_exact_set_with_mid_and_volume_only_when_referenced() -> None:
    text = _base_yaml(
        timeframe="1h",
        long_block=(
            "long:\n"
            "  entry:\n"
            "    and:\n"
            "      - cross_above: [mid_close, ema_12]\n"
            "      - greater: [volume, 0.0]\n"
            "  exit:\n"
            "    less: [rsi_12, 30.0]\n"
        ),
    )
    rule = parse_strategy_yaml(text, valid_columns=_VALID_COLS)
    expected = set(REQUIRED_BASE_COLUMNS) | {"mid_close", "ema_12", "volume", "rsi_12"}
    assert set(rule.projection_columns) == expected
    assert len(rule.projection_columns) == len(expected)
    assert "mid_open" not in rule.projection_columns


def test_projection_excludes_unreferenced_mid_and_volume() -> None:
    text = _base_yaml(
        long_block=(
            "long:\n"
            "  entry:\n"
            "    greater: [rsi_12, 55]\n"
            "  exit:\n"
            "    less: [rsi_12, 45]\n"
        )
    )
    rule = parse_strategy_yaml(text, valid_columns=_VALID_COLS)
    assert "mid_close" not in rule.projection_columns
    assert "volume" not in rule.projection_columns


@pytest.mark.parametrize(
    ("label", "payload"),
    [
        (
            "duplicate_top_key",
            'strategy_id: "a"\nstrategy_id: "b"\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry:\n    greater: [rsi_12, 1]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "duplicate_key_in_list",
            'strategy_id: "a"\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry:\n    and:\n      - greater: [rsi_12, 1]\n        greater: [rsi_24, 2]\n"
            "      - less: [rsi_12, 5]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "anchor_and_alias",
            'strategy_id: "a"\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry: &e\n    greater: [rsi_12, 1]\n  exit: *e\n",
        ),
        (
            "merge_key",
            'strategy_id: "a"\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry:\n    <<: {greater: [rsi_12, 1]}\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "unquoted_reserved_on",
            'strategy_id: on\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry:\n    greater: [rsi_12, 1]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "unquoted_reserved_true",
            'strategy_id: "a"\nsymbols: ["EUR_USD"]\nstop_loss_pct: true\n'
            "long:\n  entry:\n    greater: [rsi_12, 1]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "unquoted_reserved_null",
            'strategy_id: "a"\nsymbols: ["EUR_USD"]\ntake_profit_pct: null\n'
            "long:\n  entry:\n    greater: [rsi_12, 1]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "pyyaml_1e_minus_5_string",
            'strategy_id: "a"\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry:\n    greater: [rsi_12, 1e-5]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "invalid_date_2020_13_45",
            'strategy_id: "a"\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry:\n    greater: [rsi_12, 2020-13-45]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "windows_reserved_con",
            _base_yaml(strategy_id="con"),
        ),
        (
            "windows_reserved_com1",
            _base_yaml(strategy_id="com1"),
        ),
        (
            "unknown_top_key_track_id",
            _base_yaml(extra_top='track_id: "legacy"\n'),
        ),
        (
            "risk_field_inside_direction",
            _base_yaml(
                long_block=(
                    "long:\n"
                    "  stop_loss_pct: 0.01\n"
                    "  entry:\n"
                    "    greater: [rsi_12, 50]\n"
                    "  exit:\n"
                    "    less: [rsi_12, 40]\n"
                )
            ),
        ),
        (
            "not_operator",
            _base_yaml(
                long_block=(
                    "long:\n"
                    "  entry:\n"
                    "    not: {greater: [rsi_12, 50]}\n"
                    "  exit:\n"
                    "    less: [rsi_12, 40]\n"
                )
            ),
        ),
        (
            "empty_logic_list",
            _base_yaml(
                long_block=(
                    "long:\n"
                    "  entry:\n"
                    "    and: []\n"
                    "  exit:\n"
                    "    less: [rsi_12, 40]\n"
                )
            ),
        ),
        (
            "single_child_logic",
            _base_yaml(
                long_block=(
                    "long:\n"
                    "  entry:\n"
                    "    or:\n"
                    "      - greater: [rsi_12, 50]\n"
                    "  exit:\n"
                    "    less: [rsi_12, 40]\n"
                )
            ),
        ),
        (
            "nan_operand",
            _base_yaml(
                long_block=(
                    "long:\n"
                    "  entry:\n"
                    "    greater: [rsi_12, .nan]\n"
                    "  exit:\n"
                    "    less: [rsi_12, 40]\n"
                )
            ),
        ),
        (
            "inf_operand",
            _base_yaml(
                long_block=(
                    "long:\n"
                    "  entry:\n"
                    "    greater: [rsi_12, .inf]\n"
                    "  exit:\n"
                    "    less: [rsi_12, 40]\n"
                )
            ),
        ),
        (
            "float_max_hold_bars",
            _base_yaml(extra_top="max_hold_bars: 6.0\n"),
        ),
        (
            "duplicate_symbols",
            _base_yaml(symbols='["EUR_USD", "EUR_USD"]'),
        ),
        (
            "missing_exit",
            _base_yaml(
                long_block="long:\n  entry:\n    greater: [rsi_12, 50]\n"
            ),
        ),
        (
            "both_directions_missing",
            'strategy_id: "a"\nsymbols: ["EUR_USD"]\n',
        ),
        (
            "forbidden_ts_operand",
            _base_yaml(
                long_block=(
                    "long:\n"
                    "  entry:\n"
                    "    greater: [ts, 0]\n"
                    "  exit:\n"
                    "    less: [rsi_12, 40]\n"
                )
            ),
        ),
        (
            "forbidden_symbol_right_operand",
            _base_yaml(
                long_block=(
                    "long:\n"
                    "  entry:\n"
                    "    equal: [rsi_12, symbol]\n"
                    "  exit:\n"
                    "    less: [rsi_12, 40]\n"
                )
            ),
        ),
        (
            "exceeds_8_nodes",
            _base_yaml(
                long_block=(
                    "long:\n"
                    "  entry:\n"
                    "    and:\n"
                    "      - or:\n"
                    "          - greater: [rsi_12, 10]\n"
                    "          - greater: [rsi_12, 20]\n"
                    "      - or:\n"
                    "          - greater: [rsi_12, 30]\n"
                    "          - greater: [rsi_12, 40]\n"
                    "      - less: [rsi_12, 90]\n"
                    "  exit:\n"
                    "    less: [rsi_12, 5]\n"
                )
            ),
        ),
        (
            "exceeds_depth_3",
            _base_yaml(
                long_block=(
                    "long:\n"
                    "  entry:\n"
                    "    and:\n"
                    "      - or:\n"
                    "          - and:\n"
                    "              - greater: [rsi_12, 10]\n"
                    "              - greater: [rsi_24, 10]\n"
                    "          - less: [rsi_12, 90]\n"
                    "      - greater: [ema_12, ema_24]\n"
                    "  exit:\n"
                    "    less: [rsi_12, 5]\n"
                )
            ),
        ),
    ],
)
def test_yaml_rules_reject_invalid_inputs(label: str, payload: str) -> None:
    with pytest.raises(YamlRuleError, match=".") as exc_info:
        parse_strategy_yaml(payload, valid_columns=_VALID_COLS)
    assert exc_info.value.error_kind == "yaml_schema", f"case={label}"


def test_yaml_rules_reject_invalid_utf8_bytes() -> None:
    with pytest.raises(YamlRuleError, match="UTF-8"):
        parse_strategy_yaml(b"\xff\xfe\x00", valid_columns=_VALID_COLS)


def test_yaml_rules_reject_over_16kb() -> None:
    padding = "#" * (MAX_YAML_BYTES + 1)
    with pytest.raises(YamlRuleError, match="16384"):
        parse_strategy_yaml(_base_yaml() + padding, valid_columns=_VALID_COLS)


def test_yaml_rules_feature_not_registered_with_did_you_mean() -> None:
    text = _base_yaml(
        long_block=(
            "long:\n"
            "  entry:\n"
            "    greater: [rsi_13, 50]\n"
            "  exit:\n"
            "    less: [rsi_12, 40]\n"
        )
    )
    with pytest.raises(YamlRuleError, match="did you mean") as exc_info:
        parse_strategy_yaml(text, valid_columns=_VALID_COLS)
    assert exc_info.value.error_kind == "feature_not_registered"
    msg = str(exc_info.value)
    assert "rsi_12" in msg
    suggestions_part = msg.split("did you mean:", 1)[1].rstrip(")")
    items = [s.strip() for s in suggestions_part.split(",") if s.strip()]
    assert 1 <= len(items) <= 3


def test_yaml_rules_accepts_exact_boundary_8_nodes_depth_3() -> None:
    text = _base_yaml(
        long_block=(
            "long:\n"
            "  entry:\n"
            "    and:\n"
            "      - or:\n"
            "          - greater: [rsi_12, 10]\n"
            "          - greater: [rsi_24, 20]\n"
            "      - or:\n"
            "          - greater: [ema_12, ema_24]\n"
            "          - less: [rsi_12, 90]\n"
            "  exit:\n"
            "    less: [rsi_12, 5]\n"
        )
    )
    rule = parse_strategy_yaml(text, valid_columns=_VALID_COLS)
    assert rule.long is not None


def test_load_strategy_yaml_rejects_symlink(tmp_path: Path) -> None:
    target = tmp_path / "real.yaml"
    target.write_text(_base_yaml(), encoding="utf-8", newline="\n")
    link = tmp_path / "link.yaml"
    link.symlink_to(target)
    with pytest.raises(YamlRuleError, match="symlink"):
        load_strategy_yaml(link, valid_columns=_VALID_COLS)


def test_load_strategy_yaml_rejects_junction(tmp_path: Path) -> None:
    real_dir = tmp_path / "real_dir"
    real_dir.mkdir()
    (real_dir / "s.yaml").write_text(_base_yaml(), encoding="utf-8", newline="\n")
    junc_dir = tmp_path / "junc_dir"
    _winapi.CreateJunction(str(real_dir), str(junc_dir))
    with pytest.raises(YamlRuleError, match="junction"):
        load_strategy_yaml(junc_dir / "s.yaml", valid_columns=_VALID_COLS)


def test_load_strategy_yaml_rejects_unc_and_nul() -> None:
    with pytest.raises(YamlRuleError, match="UNC"):
        load_strategy_yaml(r"\\server\share\s.yaml", valid_columns=_VALID_COLS)
    with pytest.raises(YamlRuleError, match="NUL"):
        load_strategy_yaml("s\x00.yaml", valid_columns=_VALID_COLS)


def test_signals_len_0_1_2_and_t0_no_wraparound() -> None:
    rule = DirectionRule(
        entry=CompareNode(op="cross_above", left="a", right_column="b"),
        exit=CompareNode(op="cross_below", left="a", right_column="b"),
    )

    # len == 0
    e0, x0, w0 = evaluate_direction_signals(
        rule,
        {"a": np.array([], dtype=np.float64), "b": np.array([], dtype=np.float64)},
        direction="long",
    )
    assert e0.shape == (0,) and e0.dtype == np.dtype(bool)
    assert x0.shape == (0,) and x0.dtype == np.dtype(bool)
    assert any(w["code"] == "empty_series" for w in w0)

    # len == 1 (t=0 must be False even if a > b)
    e1, x1, w1 = evaluate_direction_signals(
        rule,
        {"a": np.array([2.0], dtype=np.float64), "b": np.array([1.0], dtype=np.float64)},
        direction="long",
    )
    assert e1.tolist() == [False]
    assert x1.tolist() == [False]
    assert any(w["code"] == "short_series_no_cross" for w in w1)

    # len == 2 (t=0 is False, t=1 crosses strictly)
    e2, x2, _ = evaluate_direction_signals(
        rule,
        {"a": np.array([1.0, 2.0], dtype=np.float64), "b": np.array([1.0, 1.5], dtype=np.float64)},
        direction="long",
    )
    assert e2.tolist() == [False, True]
    assert x2.tolist() == [False, False]


def test_signals_all_compare_ops_and_nan_false() -> None:
    a = np.array([1.0, 2.0, 2.0, 1.0, np.nan, 3.0], dtype=np.float64)
    b = np.array([1.0, 1.5, 2.0, 2.0, 1.0, 2.0], dtype=np.float64)
    cols = {"a": a, "b": b}

    assert evaluate_rule(CompareNode("equal", "a", right_column="b"), cols).tolist() == [
        True,
        False,
        True,
        False,
        False,
        False,
    ]
    assert evaluate_rule(CompareNode("greater", "a", right_column="b"), cols).tolist() == [
        False,
        True,
        False,
        False,
        False,
        True,
    ]
    assert evaluate_rule(CompareNode("greater_equal", "a", right_column="b"), cols).tolist() == [
        True,
        True,
        True,
        False,
        False,
        True,
    ]
    assert evaluate_rule(CompareNode("less", "a", right_column="b"), cols).tolist() == [
        False,
        False,
        False,
        True,
        False,
        False,
    ]
    assert evaluate_rule(CompareNode("less_equal", "a", right_column="b"), cols).tolist() == [
        True,
        False,
        True,
        True,
        False,
        False,
    ]
    assert evaluate_rule(CompareNode("cross_above", "a", right_column="b"), cols).tolist() == [
        False,
        True,
        False,
        False,
        False,
        False,
    ]
    assert evaluate_rule(CompareNode("cross_below", "a", right_column="b"), cols).tolist() == [
        False,
        False,
        False,
        True,
        False,
        False,
    ]


def test_signals_and_or_and_all_nan_warning_sanitized() -> None:
    text = _base_yaml(
        long_block=(
            "long:\n"
            "  entry:\n"
            "    or:\n"
            "      - greater: [rsi_12, 50.0]\n"
            "      - greater: [ema_12, 10.0]\n"
            "  exit:\n"
            "    and:\n"
            "      - less: [rsi_12, 30.0]\n"
            "      - less: [ema_12, 5.0]\n"
        )
    )
    rule = parse_strategy_yaml(text, valid_columns=_VALID_COLS)
    assert rule.long is not None
    cols = {
        "rsi_12": np.array([np.nan, np.nan, np.nan], dtype=np.float64),
        "ema_12": np.array([1.0, 12.0, 4.0], dtype=np.float64),
    }
    entry_sig, exit_sig, warnings = evaluate_direction_signals(rule.long, cols, direction="long")
    assert entry_sig.tolist() == [False, True, False]
    assert exit_sig.tolist() == [False, False, False]
    assert warnings == [{"code": "all_nan_column", "column": "rsi_12", "direction": "long"}]


@pytest.mark.parametrize(
    "bad_cols",
    [
        {"a": np.array([True, False], dtype=bool)},
        {"a": np.array([1.0, 2.0], dtype=np.float32)},
        {"a": np.array([[1.0, 2.0]], dtype=np.float64)},
        {
            "a": np.array([1.0, 2.0], dtype=np.float64),
            "b": np.array([1.0], dtype=np.float64),
        },
    ],
)
def test_signals_rejects_bad_dtype_ndim_or_length(bad_cols: dict[str, np.ndarray]) -> None:
    node = CompareNode(op="greater", left="a", right_value=0.0)
    with pytest.raises(ValueError, match="(dtype|1D|length mismatch)"):
        evaluate_rule(node, bad_cols)


# --- Stage 3a NOTE-4 supplements ---


def test_signals_cross_scalar_right_and_nan_t_minus_1_or_t() -> None:
    a = np.array([5.0, 3.0, 4.0, np.nan, 5.0, 2.0, np.nan, 1.0], dtype=np.float64)
    cols = {"a": a}
    assert evaluate_rule(CompareNode("cross_above", "a", right_value=3.0), cols).tolist() == [
        False,
        False,
        True,
        False,
        False,
        False,
        False,
        False,
    ]
    assert evaluate_rule(CompareNode("cross_below", "a", right_value=3.0), cols).tolist() == [
        False,
        False,
        False,
        False,
        False,
        True,
        False,
        False,
    ]


def test_yaml_rules_short_only_and_dual_direction() -> None:
    short_only = _base_yaml(
        long_block="",
        short_block=(
            "short:\n"
            "  entry:\n"
            "    cross_below: [rsi_12, 70.0]\n"
            "  exit:\n"
            "    greater: [rsi_12, 50.0]\n"
        ),
    )
    r_short = parse_strategy_yaml(short_only, valid_columns=_VALID_COLS)
    assert r_short.long is None
    assert r_short.short is not None

    dual = _base_yaml(
        short_block=(
            "short:\n"
            "  entry:\n"
            "    less: [rsi_24, 30.0]\n"
            "  exit:\n"
            "    greater: [ema_12, ema_24]\n"
        )
    )
    r_dual = parse_strategy_yaml(dual, valid_columns=_VALID_COLS)
    assert r_dual.long is not None
    assert r_dual.short is not None
    assert set(r_dual.referenced_columns) == {"rsi_12", "rsi_24", "ema_12", "ema_24"}


# --- Stage 3b: matcher.py & metrics.py (red-light tests) ---


def _make_ts(n: int, *, step_minutes: int = 5, start: str = "2024-01-01T00:00:00") -> list[object]:
    import pandas as pd

    return list(pd.date_range(start=start, periods=n, freq=f"{step_minutes}min"))


def _make_quotes(
    bid_o: list[float],
    bid_h: list[float],
    bid_l: list[float],
    bid_c: list[float],
    spread: float = 0.0002,
) -> dict[str, np.ndarray]:
    bo = np.array(bid_o, dtype=np.float64)
    bh = np.array(bid_h, dtype=np.float64)
    bl = np.array(bid_l, dtype=np.float64)
    bc = np.array(bid_c, dtype=np.float64)
    return {
        "bid_open": bo,
        "bid_high": bh,
        "bid_low": bl,
        "bid_close": bc,
        "ask_open": bo + spread,
        "ask_high": bh + spread,
        "ask_low": bl + spread,
        "ask_close": bc + spread,
    }


def test_matcher_golden_slice_long_and_trade_record_fields() -> None:
    from dataclasses import fields
    from datetime import datetime

    from backtest_engine.matcher import TradeRecord, match_signals

    ts = _make_ts(4, step_minutes=5)
    q = _make_quotes(
        bid_o=[1.0000, 1.0000, 1.0100, 1.0150],
        bid_h=[1.0010, 1.0050, 1.0120, 1.0160],
        bid_l=[0.9990, 0.9990, 1.0080, 1.0140],
        bid_c=[1.0000, 1.0040, 1.0110, 1.0150],
        spread=0.0010,
    )
    entry_sig = np.array([True, False, False, False], dtype=bool)
    exit_sig = np.array([False, True, False, False], dtype=bool)

    trades, reentry_cnt = match_signals(
        symbol="EUR_USD",
        ts=ts,
        **q,
        entry_sig=entry_sig,
        exit_sig=exit_sig,
        direction="long",
        timeframe="5m",
        stop_loss_pct=0.02,
        stop_is_system=True,
    )
    assert [f.name for f in fields(TradeRecord)] == [
        "symbol",
        "direction",
        "entry_ts",
        "exit_ts",
        "entry_price",
        "exit_price",
        "raw_return",
        "hold_bars",
        "exit_reason",
    ]
    assert len(trades) == 1
    assert reentry_cnt == 0
    t = trades[0]
    assert t.symbol == "EUR_USD"
    assert t.direction == "long"
    assert t.entry_ts == datetime(2024, 1, 1, 0, 5, 0)
    assert t.exit_ts == datetime(2024, 1, 1, 0, 10, 0)
    assert t.entry_ts.tzinfo is None and t.exit_ts.tzinfo is None
    assert t.entry_price == pytest.approx(1.0010, rel=1e-12)
    assert t.exit_price == pytest.approx(1.0100, rel=1e-12)
    assert t.raw_return == pytest.approx((1.0100 - 1.0010) / 1.0010, rel=1e-12)
    assert t.hold_bars == 1
    assert t.exit_reason == "exit_sig"


def test_matcher_long_short_mirror_symmetry() -> None:
    from backtest_engine.matcher import match_signals

    ts = _make_ts(5, step_minutes=5)
    # Mirror bid/ask around 2.0: short_bid = 2.0 - long_ask, short_ask = 2.0 - long_bid
    long_bo = np.array([1.0, 1.0, 1.02, 1.03, 1.01], dtype=np.float64)
    long_bh = np.array([1.01, 1.025, 1.035, 1.035, 1.02], dtype=np.float64)
    long_bl = np.array([0.99, 0.995, 1.015, 1.025, 1.005], dtype=np.float64)
    long_bc = np.array([1.0, 1.02, 1.03, 1.03, 1.01], dtype=np.float64)
    spread = 0.001
    long_ao, long_ah, long_al, long_ac = (
        long_bo + spread,
        long_bh + spread,
        long_bl + spread,
        long_bc + spread,
    )
    entry_sig = np.array([True, False, False, False, False], dtype=bool)
    exit_sig = np.array([False, False, True, False, False], dtype=bool)

    long_trades, long_re = match_signals(
        symbol="EUR_USD",
        ts=ts,
        bid_open=long_bo,
        bid_high=long_bh,
        bid_low=long_bl,
        bid_close=long_bc,
        ask_open=long_ao,
        ask_high=long_ah,
        ask_low=long_al,
        ask_close=long_ac,
        entry_sig=entry_sig,
        exit_sig=exit_sig,
        direction="long",
        stop_loss_pct=0.02,
        stop_is_system=False,
    )
    short_trades, short_re = match_signals(
        symbol="EUR_USD",
        ts=ts,
        bid_open=2.0 - long_ao,
        bid_high=2.0 - long_al,
        bid_low=2.0 - long_ah,
        bid_close=2.0 - long_ac,
        ask_open=2.0 - long_bo,
        ask_high=2.0 - long_bl,
        ask_low=2.0 - long_bh,
        ask_close=2.0 - long_bc,
        entry_sig=entry_sig,
        exit_sig=exit_sig,
        direction="short",
        stop_loss_pct=0.02,
        stop_is_system=False,
    )
    assert long_re == short_re
    assert len(long_trades) == 1 and len(short_trades) == 1
    lt, st = long_trades[0], short_trades[0]
    assert lt.entry_ts == st.entry_ts
    assert lt.exit_ts == st.exit_ts
    assert lt.hold_bars == st.hold_bars
    assert lt.exit_reason == st.exit_reason
    # Entry prices differ by reflection (1.001 vs 0.999), check exact raw_return formula symmetry
    expected_long_r = (long_bo[3] - long_ao[1]) / long_ao[1]
    expected_short_r = ((2.0 - long_ao[1]) - (2.0 - long_bo[3])) / (2.0 - long_ao[1])
    assert lt.raw_return == pytest.approx(expected_long_r, rel=1e-12)
    assert st.raw_return == pytest.approx(expected_short_r, rel=1e-12)
    assert np.sign(lt.raw_return) == np.sign(st.raw_return)


def test_matcher_c03_priority_open_gap_sl_beats_exit_sig() -> None:
    from backtest_engine.matcher import match_signals

    ts = _make_ts(4, step_minutes=5)
    # Entry at bar 1 ask_open=1.0000; SL=0.9800 (2%). Bar 2 opens with gap down bid_open=0.9700
    q = {
        "bid_open": np.array([1.0, 0.999, 0.970, 0.975], dtype=np.float64),
        "bid_high": np.array([1.0, 1.001, 0.975, 0.980], dtype=np.float64),
        "bid_low": np.array([1.0, 0.995, 0.965, 0.970], dtype=np.float64),
        "bid_close": np.array([1.0, 0.998, 0.972, 0.976], dtype=np.float64),
        "ask_open": np.array([1.001, 1.000, 0.971, 0.976], dtype=np.float64),
        "ask_high": np.array([1.001, 1.002, 0.976, 0.981], dtype=np.float64),
        "ask_low": np.array([1.001, 0.996, 0.966, 0.971], dtype=np.float64),
        "ask_close": np.array([1.001, 0.999, 0.973, 0.977], dtype=np.float64),
    }
    trades, reentry_cnt = match_signals(
        symbol="EUR_USD",
        ts=ts,
        **q,
        entry_sig=np.array([True, False, True, False], dtype=bool),
        exit_sig=np.array([False, True, False, False], dtype=bool),
        direction="long",
        stop_loss_pct=0.02,
        stop_is_system=True,
    )
    assert len(trades) == 1
    assert trades[0].exit_reason == "system_stop"
    assert trades[0].exit_price == pytest.approx(0.970, rel=1e-12)
    assert trades[0].exit_ts == ts[2].to_pydatetime()
    assert reentry_cnt == 1


def test_matcher_pending_exit_sig_no_gap_ignores_intraday_sl_tp() -> None:
    from backtest_engine.matcher import match_signals

    ts = _make_ts(3, step_minutes=5)
    # Entry bar 1 ask_open=1.0000, SL=0.9800, TP=1.0200.
    # Bar 2 bid_open=1.0050 (no gap through SL), but intraday low=0.9500 and high=1.0500.
    q = {
        "bid_open": np.array([1.0, 0.999, 1.005], dtype=np.float64),
        "bid_high": np.array([1.0, 1.001, 1.050], dtype=np.float64),
        "bid_low": np.array([1.0, 0.995, 0.950], dtype=np.float64),
        "bid_close": np.array([1.0, 1.000, 1.010], dtype=np.float64),
        "ask_open": np.array([1.001, 1.000, 1.006], dtype=np.float64),
        "ask_high": np.array([1.001, 1.002, 1.051], dtype=np.float64),
        "ask_low": np.array([1.001, 0.996, 0.951], dtype=np.float64),
        "ask_close": np.array([1.001, 1.001, 1.011], dtype=np.float64),
    }
    trades, _ = match_signals(
        symbol="EUR_USD",
        ts=ts,
        **q,
        entry_sig=np.array([True, False, False], dtype=bool),
        exit_sig=np.array([False, True, False], dtype=bool),
        direction="long",
        stop_loss_pct=0.02,
        stop_is_system=False,
        take_profit_pct=0.02,
    )
    assert len(trades) == 1
    assert trades[0].exit_reason == "exit_sig"
    assert trades[0].exit_price == pytest.approx(1.005, rel=1e-12)
    assert trades[0].exit_ts == ts[2].to_pydatetime()


def test_matcher_c03_priority_sl_beats_tp_same_bar_and_hold_bars_1() -> None:
    from backtest_engine.matcher import match_signals

    ts = _make_ts(3, step_minutes=5)
    # Bar 1 enters long at ask_open=1.0000 (hold_bars=1) and immediately hits both SL=0.98 and TP=1.02
    q = {
        "bid_open": np.array([1.0, 0.999, 1.0], dtype=np.float64),
        "bid_high": np.array([1.0, 1.050, 1.0], dtype=np.float64),
        "bid_low": np.array([1.0, 0.950, 1.0], dtype=np.float64),
        "bid_close": np.array([1.0, 1.000, 1.0], dtype=np.float64),
        "ask_open": np.array([1.001, 1.000, 1.001], dtype=np.float64),
        "ask_high": np.array([1.001, 1.051, 1.001], dtype=np.float64),
        "ask_low": np.array([1.001, 0.951, 1.001], dtype=np.float64),
        "ask_close": np.array([1.001, 1.001, 1.001], dtype=np.float64),
    }
    trades, reentry_cnt = match_signals(
        symbol="EUR_USD",
        ts=ts,
        **q,
        entry_sig=np.array([True, True, False], dtype=bool),
        exit_sig=np.array([False, False, False], dtype=bool),
        direction="long",
        stop_loss_pct=0.02,
        stop_is_system=False,
        take_profit_pct=0.02,
    )
    assert len(trades) == 1
    assert trades[0].exit_reason == "stop_loss"
    assert trades[0].hold_bars == 1
    assert trades[0].exit_price == pytest.approx(0.980, rel=1e-12)
    assert trades[0].exit_ts == ts[1].to_pydatetime()
    assert reentry_cnt == 1


def test_matcher_c03_priority_max_hold_bars_beats_eod_close_and_exit_ts_1h() -> None:
    from datetime import datetime

    from backtest_engine.matcher import match_signals

    ts = _make_ts(3, step_minutes=60, start="2024-06-01T00:00:00")
    q = _make_quotes(
        bid_o=[1.0, 1.0, 1.01],
        bid_h=[1.001, 1.005, 1.012],
        bid_l=[0.999, 0.998, 1.008],
        bid_c=[1.0, 1.004, 1.011],
        spread=0.001,
    )
    trades, reentry_cnt = match_signals(
        symbol="GBP_USD",
        ts=ts,
        **q,
        entry_sig=np.array([True, False, True], dtype=bool),
        exit_sig=np.array([False, False, False], dtype=bool),
        direction="long",
        timeframe="1h",
        stop_loss_pct=0.02,
        stop_is_system=True,
        max_hold_bars=2,
    )
    assert len(trades) == 1
    assert trades[0].exit_reason == "max_hold_bars"
    assert trades[0].hold_bars == 2
    assert trades[0].exit_ts == datetime(2024, 6, 1, 3, 0, 0)
    assert reentry_cnt == 1


def test_matcher_eod_close_does_not_increment_reentry_signal_count() -> None:
    from datetime import datetime

    from backtest_engine.matcher import match_signals

    ts = _make_ts(3, step_minutes=5, start="2024-06-01T00:00:00")
    q = _make_quotes(
        bid_o=[1.0, 1.0, 1.0],
        bid_h=[1.001, 1.001, 1.001],
        bid_l=[0.999, 0.999, 0.999],
        bid_c=[1.0, 1.0, 1.0],
        spread=0.001,
    )
    trades, reentry_cnt = match_signals(
        symbol="EUR_USD",
        ts=ts,
        **q,
        entry_sig=np.array([True, False, True], dtype=bool),
        exit_sig=np.array([False, False, False], dtype=bool),
        direction="long",
        timeframe="5m",
        stop_loss_pct=0.02,
        stop_is_system=True,
        max_hold_bars=None,
    )
    assert len(trades) == 1
    assert trades[0].exit_reason == "eod_close"
    assert trades[0].exit_ts == datetime(2024, 6, 1, 0, 15, 0)
    assert reentry_cnt == 0


def test_matcher_tp_fixed_price_and_negative_zero_normalized() -> None:
    import math

    from backtest_engine.matcher import match_signals

    ts = _make_ts(3, step_minutes=5)
    # Long entry at ask_open=1.0000, exit at bid_open=1.0000 -> raw_return=0.0 (+0.0)
    q_zero = {
        "bid_open": np.array([1.0, 0.999, 1.000], dtype=np.float64),
        "bid_high": np.array([1.0, 1.001, 1.001], dtype=np.float64),
        "bid_low": np.array([1.0, 0.998, 0.999], dtype=np.float64),
        "bid_close": np.array([1.0, 1.000, 1.000], dtype=np.float64),
        "ask_open": np.array([1.001, 1.000, 1.001], dtype=np.float64),
        "ask_high": np.array([1.001, 1.002, 1.002], dtype=np.float64),
        "ask_low": np.array([1.001, 0.999, 1.000], dtype=np.float64),
        "ask_close": np.array([1.001, 1.001, 1.001], dtype=np.float64),
    }
    t0, _ = match_signals(
        symbol="EUR_USD",
        ts=ts,
        **q_zero,
        entry_sig=np.array([True, False, False], dtype=bool),
        exit_sig=np.array([False, True, False], dtype=bool),
        direction="long",
    )
    assert len(t0) == 1
    assert t0[0].raw_return == 0.0
    assert math.copysign(1.0, t0[0].raw_return) > 0

    # Short TP fills at fixed P_tp even if ask_low drops far below P_tp
    q_tp = {
        "bid_open": np.array([1.0, 1.000, 0.950], dtype=np.float64),
        "bid_high": np.array([1.0, 1.002, 0.955], dtype=np.float64),
        "bid_low": np.array([1.0, 0.950, 0.940], dtype=np.float64),
        "bid_close": np.array([1.0, 0.960, 0.950], dtype=np.float64),
        "ask_open": np.array([1.001, 1.001, 0.951], dtype=np.float64),
        "ask_high": np.array([1.001, 1.003, 0.956], dtype=np.float64),
        "ask_low": np.array([1.001, 0.951, 0.941], dtype=np.float64),
        "ask_close": np.array([1.001, 0.961, 0.951], dtype=np.float64),
    }
    t_tp, _ = match_signals(
        symbol="EUR_USD",
        ts=ts,
        **q_tp,
        entry_sig=np.array([True, False, False], dtype=bool),
        exit_sig=np.array([False, False, False], dtype=bool),
        direction="short",
        take_profit_pct=0.02,
    )
    assert len(t_tp) == 1
    assert t_tp[0].exit_reason == "take_profit"
    assert t_tp[0].exit_price == pytest.approx(0.980, rel=1e-12)


def test_matcher_len_0_and_len_1_return_empty() -> None:
    from backtest_engine.matcher import match_signals

    empty_f = np.array([], dtype=np.float64)
    empty_b = np.array([], dtype=bool)
    trades0, re0 = match_signals(
        symbol="EUR_USD",
        ts=_make_ts(0),
        bid_open=empty_f,
        bid_high=empty_f,
        bid_low=empty_f,
        bid_close=empty_f,
        ask_open=empty_f,
        ask_high=empty_f,
        ask_low=empty_f,
        ask_close=empty_f,
        entry_sig=empty_b,
        exit_sig=empty_b,
        direction="long",
    )
    assert trades0 == [] and re0 == 0

    q1 = _make_quotes([1.0], [1.001], [0.999], [1.0], spread=0.001)
    trades1, re1 = match_signals(
        symbol="EUR_USD",
        ts=_make_ts(1),
        **q1,
        entry_sig=np.array([True], dtype=bool),
        exit_sig=np.array([False], dtype=bool),
        direction="long",
    )
    assert trades1 == [] and re1 == 0


def test_matcher_precondition_assertions() -> None:
    from backtest_engine.matcher import match_signals

    ts3 = _make_ts(3)
    q3 = _make_quotes([1.0, 1.0, 1.0], [1.001, 1.001, 1.001], [0.999, 0.999, 0.999], [1.0, 1.0, 1.0])
    e3 = np.array([False, False, False], dtype=bool)
    x3 = np.array([False, False, False], dtype=bool)

    base_kw: dict[str, object] = {
        "symbol": "EUR_USD",
        "ts": ts3,
        **q3,
        "entry_sig": e3,
        "exit_sig": x3,
        "direction": "long",
    }

    bad_cases: list[tuple[str, dict[str, object], str]] = [
        ("empty_symbol", {**base_kw, "symbol": ""}, "symbol"),
        ("none_symbol", {**base_kw, "symbol": None}, "symbol"),
        ("unordered_ts", {**base_kw, "ts": [ts3[1], ts3[0], ts3[2]]}, "strictly increasing"),
        ("duplicate_ts", {**base_kw, "ts": [ts3[0], ts3[0], ts3[2]]}, "strictly increasing"),
        ("nan_quote", {**base_kw, "bid_open": np.array([1.0, np.nan, 1.0], dtype=np.float64)}, "finite"),
        ("inf_quote", {**base_kw, "ask_close": np.array([1.001, np.inf, 1.001], dtype=np.float64)}, "finite"),
        ("neg_quote", {**base_kw, "bid_low": np.array([-1.0, 0.999, 0.999], dtype=np.float64)}, "positive"),
        (
            "ask_open_lt_bid_open",
            {**base_kw, "ask_open": np.array([0.999, 1.0002, 1.0002], dtype=np.float64)},
            "ask_open",
        ),
        (
            "ask_close_lt_bid_close",
            {**base_kw, "ask_close": np.array([0.999, 1.0002, 1.0002], dtype=np.float64)},
            "ask_close",
        ),
        ("bid_high_lt_max_oc", {**base_kw, "bid_high": np.array([0.9995, 1.001, 1.001], dtype=np.float64)}, "OHLC"),
        ("bid_low_gt_min_oc", {**base_kw, "bid_low": np.array([1.0005, 0.999, 0.999], dtype=np.float64)}, "OHLC"),
        ("non_bool_sig", {**base_kw, "entry_sig": np.array([0, 1, 0], dtype=np.int64)}, "bool"),
        ("bad_direction", {**base_kw, "direction": "both"}, "direction"),
        ("bad_timeframe", {**base_kw, "timeframe": "15m"}, "timeframe"),
        ("bool_max_hold", {**base_kw, "max_hold_bars": True}, "max_hold_bars"),
        ("zero_max_hold", {**base_kw, "max_hold_bars": 0}, "max_hold_bars"),
        ("neg_max_hold", {**base_kw, "max_hold_bars": -5}, "max_hold_bars"),
        ("zero_sl", {**base_kw, "stop_loss_pct": 0.0}, "stop_loss_pct"),
        ("nan_tp", {**base_kw, "take_profit_pct": float("nan")}, "take_profit_pct"),
    ]
    for _label, kwargs, pattern in bad_cases:
        with pytest.raises(ValueError, match=pattern):
            match_signals(**kwargs)  # type: ignore[arg-type]


def test_metrics_zero_and_one_trade() -> None:
    from datetime import datetime

    from backtest_engine.matcher import TradeRecord
    from backtest_engine.metrics import compute_report_metrics

    empty_rep = compute_report_metrics(
        [],
        symbols=["EUR_USD", "GBP_USD"],
        enabled_directions=["long"],
        reentry_by_direction={"long": 0},
    )
    overall0 = empty_rep["overall"]
    assert isinstance(overall0, dict)
    assert overall0["trade_count"] == 0
    assert overall0["reentry_signal_count"] == 0
    for key in (
        "win_rate",
        "total_return_sum",
        "total_return_compound",
        "avg_return",
        "geo_mean_return",
        "profit_factor",
        "sharpe",
        "max_drawdown_ledger",
        "max_drawdown_combined",
        "avg_hold_bars",
    ):
        assert overall0[key] is None
    assert sum(overall0["exit_reasons"].values()) == 0
    assert empty_rep["by_year"] == {}
    by_dir0 = empty_rep["by_direction"]
    assert by_dir0["long"]["trade_count"] == 0
    assert by_dir0["short"] is None
    by_sym0 = empty_rep["by_symbol"]
    assert set(by_sym0.keys()) == {"EUR_USD", "GBP_USD"}
    assert by_sym0["EUR_USD"]["stop_hit_rate"] is None

    one = TradeRecord(
        symbol="EUR_USD",
        direction="long",
        entry_ts=datetime(2024, 1, 1, 0, 0),
        exit_ts=datetime(2024, 1, 1, 0, 5),
        entry_price=1.0,
        exit_price=1.05,
        raw_return=0.05,
        hold_bars=1,
        exit_reason="take_profit",
    )
    one_rep = compute_report_metrics(
        [one],
        symbols=["EUR_USD", "GBP_USD"],
        enabled_directions=["long"],
    )
    ov1 = one_rep["overall"]
    assert ov1["trade_count"] == 1
    assert ov1["sharpe"] is None
    assert ov1["profit_factor"] == 999.0
    assert ov1["win_rate"] == 1.0
    assert ov1["total_return_sum"] == pytest.approx(0.05, rel=1e-12)
    assert ov1["total_return_compound"] == pytest.approx(0.05, rel=1e-12)
    assert ov1["geo_mean_return"] == pytest.approx(0.05, rel=1e-12)
    assert one_rep["by_symbol"]["GBP_USD"]["trade_count"] == 0
    assert one_rep["by_symbol"]["GBP_USD"]["stop_hit_rate"] is None


def test_metrics_extreme_returns_no_warnings_and_equal_sharpe_none() -> None:
    import math
    import warnings
    from datetime import datetime

    from backtest_engine.matcher import TradeRecord
    from backtest_engine.metrics import summarize_trades

    def _tr(r: float, idx: int, reason: str = "exit_sig") -> TradeRecord:
        return TradeRecord(
            symbol="EUR_USD",
            direction="long",
            entry_ts=datetime(2024, 1, 1, 0, idx),
            exit_ts=datetime(2024, 1, 1, 1, idx),
            entry_price=1.0,
            exit_price=1.0,
            raw_return=r,
            hold_bars=1,
            exit_reason=reason,
        )

    with warnings.catch_warnings():
        warnings.simplefilter("error")
        # -0.0 -> 0.0 and all flat
        m_flat = summarize_trades([_tr(-0.0, 0), _tr(0.0, 1)])
        assert math.copysign(1.0, m_flat["total_return_sum"]) > 0
        assert m_flat["profit_factor"] is None
        assert m_flat["sharpe"] is None
        assert m_flat["max_drawdown_ledger"] == 0.0

        # 1 + r <= 0 -> compound == -1.0, geo_mean == None, no log1p RuntimeWarning
        m_bust = summarize_trades([_tr(0.1, 0), _tr(-1.0, 1)])
        assert m_bust["total_return_compound"] == -1.0
        assert m_bust["geo_mean_return"] is None

        # sum(log1p(r)) > 709 -> both compound and geo_mean are None
        m_huge = summarize_trades([_tr(1.0e200, 0), _tr(1.0e200, 1)])
        assert m_huge["total_return_compound"] is None
        assert m_huge["geo_mean_return"] is None

        # All losing -> profit_factor == 0.0
        m_loss = summarize_trades([_tr(-0.02, 0), _tr(-0.03, 1)])
        assert m_loss["profit_factor"] == 0.0

        # Equal non-zero returns -> sharpe is None (float64 residual guard)
        m_eq = summarize_trades([_tr(0.05, 0), _tr(0.05, 1), _tr(0.05, 2)])
        assert m_eq["sharpe"] is None

    # Non-finite r raises ValueError
    with pytest.raises(ValueError, match="finite"):
        summarize_trades([_tr(float("nan"), 0)])


def test_metrics_by_year_resets_c0_and_deterministic_combined_order() -> None:
    from datetime import datetime

    from backtest_engine.matcher import TradeRecord
    from backtest_engine.metrics import compute_report_metrics

    t1 = TradeRecord("EUR_USD", "long", datetime(2023, 12, 1), datetime(2023, 12, 2), 1.0, 1.0, 0.10, 2, "take_profit")
    t2 = TradeRecord("EUR_USD", "long", datetime(2024, 1, 1), datetime(2024, 1, 2), 1.0, 1.0, -0.05, 2, "stop_loss")
    t3 = TradeRecord("AUD_USD", "short", datetime(2024, 1, 1), datetime(2024, 1, 2), 1.0, 1.0, 0.02, 1, "system_stop")
    t4 = TradeRecord("EUR_USD", "short", datetime(2024, 1, 1), datetime(2024, 1, 2), 1.0, 1.0, 0.04, 1, "exit_sig")

    rep_a = compute_report_metrics(
        [t4, t1, t3, t2],
        symbols=["EUR_USD", "AUD_USD", "USD_JPY"],
        enabled_directions=["long", "short"],
    )
    rep_b = compute_report_metrics(
        [t1, t2, t3, t4],
        symbols=["EUR_USD", "AUD_USD", "USD_JPY"],
        enabled_directions=["long", "short"],
    )
    assert rep_a == rep_b
    ov = rep_a["overall"]
    assert ov["max_drawdown_ledger"] == ov["max_drawdown_combined"]
    assert sum(ov["exit_reasons"].values()) == ov["trade_count"] == 4

    # In 2024 sorted order: AUD_USD/short (+0.02), EUR_USD/long (-0.05), EUR_USD/short (+0.04)
    # C_0=0 -> C_1=0.02 (peak 0.02) -> C_2=-0.03 (DD 0.05) -> C_3=0.01 (DD 0.01)
    by_year = rep_a["by_year"]
    assert set(by_year.keys()) == {"2023", "2024"}
    assert by_year["2023"]["max_drawdown_ledger"] == 0.0
    assert by_year["2024"]["max_drawdown_ledger"] == pytest.approx(0.05, rel=1e-12)

    # stop_hit_rate = (stop_loss + system_stop) / trade_count
    by_sym = rep_a["by_symbol"]
    assert by_sym["EUR_USD"]["stop_hit_rate"] == pytest.approx(1.0 / 3.0, rel=1e-12)
    assert by_sym["AUD_USD"]["stop_hit_rate"] == pytest.approx(1.0, rel=1e-12)
    assert by_sym["USD_JPY"]["trade_count"] == 0
    assert by_sym["USD_JPY"]["stop_hit_rate"] is None

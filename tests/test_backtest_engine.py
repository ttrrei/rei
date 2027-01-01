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


# --- Stage 3c: config.py, duckdb_util.py & runner.py (red-light tests) ---

_FAKE_PAR_HOST = "objectstorage.ap-sydney-1.oraclecloud.com"
_FAKE_PAR_URL = "https://" + _FAKE_PAR_HOST + "/p/SECRETTOKEN123/n/ns/b/bk/o/"


def _make_stage3c_config_text(
    base: Path,
    *,
    par_url: str = _FAKE_PAR_URL,
    backup_prefix: str = "quant_v4_backup/",
    raw_dir: Path | None = None,
    wide_dir: Path | None = None,
    duck_dir: Path | None = None,
    blind_dir: Path | None = None,
) -> str:
    r = (raw_dir or (base / "raw_parquet")).as_posix()
    w = (wide_dir or (base / "wide_parquet")).as_posix()
    d = (duck_dir or (base / "duckdb")).as_posix()
    b = (blind_dir or (base / "blind_reports")).as_posix()
    return (
        "oci:\n"
        f'  par_url: "{par_url}"\n'
        f'  backup_prefix: "{backup_prefix}"\n'
        "paths:\n"
        f'  raw_parquet_dir: "{r}"\n'
        f'  wide_parquet_dir: "{w}"\n'
        f'  duckdb_dir: "{d}"\n'
        f'  blind_reports_dir: "{b}"\n'
    )


def _setup_stage3c_env(
    tmp_path: Path,
    *,
    base_id: str = "112233445566",
    custom_base_id: str | None = None,
    build_id: str = "a1b2c3d4e5f6",
    build_meta_id: str | None = None,
    build_meta_rows: int = 1,
    include_eur: bool = True,
    include_gbp: bool = True,
    write_build_files: bool = True,
    blind_db: bool = False,
) -> dict[str, Path]:
    import duckdb

    data_root = tmp_path / "data"
    raw_dir = data_root / "raw_parquet"
    wide_dir = data_root / "wide_parquet"
    duck_dir = data_root / "duckdb"
    blind_dir = data_root / "blind_reports"
    for p in (raw_dir, wide_dir, duck_dir, blind_dir):
        p.mkdir(parents=True, exist_ok=True)

    cfg_path = data_root / "config.yml"
    cfg_path.write_text(_make_stage3c_config_text(data_root), encoding="utf-8", newline="\n")

    if write_build_files:
        (wide_dir / "BASE_BUILD_ID").write_bytes(base_id.encode("utf-8"))
        (wide_dir / "CUSTOM_BASE_BUILD_ID").write_bytes(
            (base_id if custom_base_id is None else custom_base_id).encode("utf-8")
        )
        (wide_dir / "BUILD_ID").write_bytes(build_id.encode("utf-8"))

    # Tiny parquet backing files created inside tmp_path (no real quant data).
    con = duckdb.connect(":memory:")
    try:
        rows_5m: list[tuple[object, ...]] = []
        if include_eur:
            rows_5m.extend(
                [
                    (
                        "EUR_USD", "2024-01-01 00:00:00",
                        1.0000, 1.0010, 0.9990, 1.0000, 1.0005, 1.0015, 0.9995, 1.0005,
                        1.00025, 1.00125, 0.99925, 1.00025, 10.0, 60.0, 30.0, 1.001, 1.000, 1.001, 1.000,
                    ),
                    (
                        "EUR_USD", "2024-01-01 00:05:00",
                        1.0000, 1.0060, 0.9990, 1.0050, 1.0005, 1.0065, 0.9995, 1.0055,
                        1.00025, 1.00625, 0.99925, 1.00525, 12.0, 45.0, 35.0, 1.002, 1.001, 1.002, 1.001,
                    ),
                    (
                        "EUR_USD", "2024-01-01 00:10:00",
                        1.0100, 1.0120, 1.0080, 1.0110, 1.0105, 1.0125, 1.0085, 1.0115,
                        1.01025, 1.01225, 1.00825, 1.01125, 11.0, 30.0, 40.0, 1.003, 1.002, 1.003, 1.002,
                    ),
                    (
                        "EUR_USD", "2024-01-01 00:15:00",
                        1.0120, 1.0150, 1.0100, 1.0140, 1.0125, 1.0155, 1.0105, 1.0145,
                        1.01225, 1.01525, 1.01025, 1.01425, 13.0, 70.0, 50.0, 1.004, 1.003, 1.004, 1.003,
                    ),
                ]
            )
        if include_gbp:
            rows_5m.extend(
                [
                    (
                        "GBP_USD", "2024-01-01 00:00:00",
                        1.2000, 1.2010, 1.1990, 1.2000, 1.2005, 1.2015, 1.1995, 1.2005,
                        1.20025, 1.20125, 1.19925, 1.20025, 10.0, 65.0, 35.0, 1.201, 1.200, 1.201, 1.200,
                    ),
                    (
                        "GBP_USD", "2024-01-01 00:05:00",
                        1.2000, 1.2050, 1.1990, 1.2040, 1.2005, 1.2055, 1.1995, 1.2045,
                        1.20025, 1.20525, 1.19925, 1.20425, 12.0, 40.0, 30.0, 1.202, 1.201, 1.202, 1.201,
                    ),
                    (
                        "GBP_USD", "2024-01-01 00:10:00",
                        1.2060, 1.2080, 1.2040, 1.2070, 1.2065, 1.2085, 1.2045, 1.2075,
                        1.20625, 1.20825, 1.20425, 1.20725, 11.0, 25.0, 20.0, 1.203, 1.202, 1.203, 1.202,
                    ),
                ]
            )
        con.execute(
            """
            CREATE TABLE d5 (
                symbol VARCHAR, ts TIMESTAMP,
                bid_open DOUBLE, bid_high DOUBLE, bid_low DOUBLE, bid_close DOUBLE,
                ask_open DOUBLE, ask_high DOUBLE, ask_low DOUBLE, ask_close DOUBLE,
                mid_open DOUBLE, mid_high DOUBLE, mid_low DOUBLE, mid_close DOUBLE,
                volume DOUBLE,
                rsi_12 DOUBLE, rsi_24 DOUBLE, ema_12 DOUBLE, ema_24 DOUBLE,
                ema_12_1h DOUBLE, ema_24_1h DOUBLE
            )
            """
        )
        if rows_5m:
            con.executemany(
                "INSERT INTO d5 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                rows_5m,
            )
        p5 = (wide_dir / "t5.parquet").as_posix()
        con.execute(f"COPY d5 TO '{p5}' (FORMAT PARQUET)")

        con.execute(
            """
            CREATE TABLE d1 (
                symbol VARCHAR, ts TIMESTAMP,
                bid_open DOUBLE, bid_high DOUBLE, bid_low DOUBLE, bid_close DOUBLE,
                ask_open DOUBLE, ask_high DOUBLE, ask_low DOUBLE, ask_close DOUBLE,
                mid_open DOUBLE, mid_high DOUBLE, mid_low DOUBLE, mid_close DOUBLE,
                volume DOUBLE,
                rsi_12 DOUBLE, rsi_24 DOUBLE, ema_12 DOUBLE, ema_24 DOUBLE
            )
            """
        )
        if include_eur:
            con.executemany(
                "INSERT INTO d1 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                [
                    (
                        "EUR_USD", "2024-01-01 00:00:00",
                        1.0000, 1.0020, 0.9990, 1.0010, 1.0005, 1.0025, 0.9995, 1.0015,
                        1.00025, 1.00225, 0.99925, 1.00125, 100.0, 60.0, 30.0, 1.001, 1.000,
                    ),
                    (
                        "EUR_USD", "2024-01-01 01:00:00",
                        1.0010, 1.0050, 1.0000, 1.0040, 1.0015, 1.0055, 1.0005, 1.0045,
                        1.00125, 1.00525, 1.00025, 1.00425, 120.0, 35.0, 25.0, 1.002, 1.001,
                    ),
                ],
            )
        p1 = (wide_dir / "t1.parquet").as_posix()
        con.execute(f"COPY d1 TO '{p1}' (FORMAT PARQUET)")
    finally:
        con.close()

    meta_val = build_id if build_meta_id is None else build_meta_id
    db_names = ["train.duckdb"] + (["blind.duckdb"] if blind_db else [])
    for name in db_names:
        db_con = duckdb.connect(str(duck_dir / name))
        try:
            db_con.execute(f"CREATE OR REPLACE VIEW features_5m AS SELECT * FROM read_parquet('{p5}')")
            db_con.execute(f"CREATE OR REPLACE VIEW features_1h AS SELECT * FROM read_parquet('{p1}')")
            if build_meta_rows == 0:
                db_con.execute("CREATE OR REPLACE VIEW build_meta AS SELECT ''::VARCHAR AS build_id WHERE 1=0")
            elif build_meta_rows == 1:
                db_con.execute(f"CREATE OR REPLACE VIEW build_meta AS SELECT '{meta_val}'::VARCHAR AS build_id")
            else:
                db_con.execute(
                    f"CREATE OR REPLACE VIEW build_meta AS SELECT '{meta_val}'::VARCHAR AS build_id "
                    f"UNION ALL SELECT '{meta_val}'::VARCHAR AS build_id"
                )
        finally:
            db_con.close()

    ws_root = tmp_path / "ws"
    strat_dir = ws_root / "strategy_search" / "directions" / "demo_dir" / "r1" / "strategies"
    strat_dir.mkdir(parents=True, exist_ok=True)
    strat_path = strat_dir / "strat_a.yaml"
    strat_path.write_text(_base_yaml(), encoding="utf-8", newline="\n")

    return {
        "data_root": data_root,
        "cfg": cfg_path,
        "raw_dir": raw_dir,
        "wide_dir": wide_dir,
        "duck_dir": duck_dir,
        "blind_dir": blind_dir,
        "ws_root": ws_root,
        "strat_dir": strat_dir,
        "strat_path": strat_path,
    }


def test_bt_config_parity_with_data_layer_and_redact(tmp_path: Path) -> None:
    import json

    from backtest_engine.config import ConfigError as BtConfigError
    from backtest_engine.config import file_digest as bt_file_digest
    from backtest_engine.config import load_config as bt_load_config
    from backtest_engine.config import redact as bt_redact
    from data_layer.config import file_digest as dl_file_digest
    from data_layer.config import load_config as dl_load_config
    from data_layer.config import redact as dl_redact

    par = "https://" + _FAKE_PAR_HOST + "/p/TOK999/n/ns/b/bk/o/"
    cfg_path = tmp_path / "config.yml"
    cfg_path.write_text(_make_stage3c_config_text(tmp_path, par_url=par), encoding="utf-8", newline="\n")

    bt_cfg = bt_load_config(cfg_path)
    dl_cfg = dl_load_config(cfg_path)
    assert bt_cfg.oci.par_url == dl_cfg.oci.par_url
    assert bt_cfg.oci.backup_prefix == dl_cfg.oci.backup_prefix
    assert bt_cfg.paths.raw_parquet_dir == dl_cfg.paths.raw_parquet_dir
    assert bt_cfg.paths.wide_parquet_dir == dl_cfg.paths.wide_parquet_dir
    assert bt_cfg.paths.duckdb_dir == dl_cfg.paths.duckdb_dir
    assert bt_cfg.paths.blind_reports_dir == dl_cfg.paths.blind_reports_dir
    assert "TOK999" not in repr(bt_cfg.oci)
    assert bt_file_digest(cfg_path) == dl_file_digest(cfg_path)

    samples = [
        f"err fetching {par}file.zip",
        f"ERR {par.upper()}x",
        f"split host {_FAKE_PAR_HOST.upper()} path /p/SPLIT_SECRET/n/ns",
        "no secret /p/normal/path here",
    ]
    for s in samples:
        out_bt = bt_redact(s, par)
        assert out_bt == dl_redact(s, par)
        assert "TOK999" not in out_bt
        assert "SPLIT_SECRET" not in out_bt
    rt = json.loads(json.dumps({"m": bt_redact(samples[0], par)}, allow_nan=False, ensure_ascii=True))
    assert rt["m"] == "err fetching <REDACTED_PAR_URL>file.zip"

    bad_cfgs = [
        ("missing_key", "oci:\n  par_url: 'x'\n"),
        ("dup_key", _make_stage3c_config_text(tmp_path) + "oci:\n  par_url: 'x'\n  backup_prefix: 'y'\n"),
        ("anchor_alias", "oci: &o\n  par_url: 'x'\n  backup_prefix: 'y'\npaths: *o\n"),
        ("merge_key", "oci:\n  <<: {par_url: 'x'}\n  backup_prefix: 'y'\n"),
        ("unquoted_reserved", _make_stage3c_config_text(tmp_path, backup_prefix="x").replace('"x"', "on")),
        ("unknown_key", _make_stage3c_config_text(tmp_path) + "extra: 1\n"),
        ("unc", _make_stage3c_config_text(tmp_path, raw_dir=Path(r"\\server\share\raw"))),
        ("relative", _make_stage3c_config_text(tmp_path).replace(tmp_path.as_posix() + "/raw_parquet", "rel/raw")),
        ("overlap", _make_stage3c_config_text(tmp_path, wide_dir=tmp_path / "raw_parquet" / "sub")),
    ]
    for label, text in bad_cfgs:
        bad_p = tmp_path / f"bad_{label}.yml"
        bad_p.write_text(text, encoding="utf-8", newline="\n")
        with pytest.raises(BtConfigError, match="."):
            bt_load_config(bad_p)


def test_bt_config_rejects_symlink_and_junction(tmp_path: Path) -> None:
    from backtest_engine.config import ConfigError as BtConfigError
    from backtest_engine.config import load_config as bt_load_config

    real = tmp_path / "real_cfg.yml"
    real.write_text(_make_stage3c_config_text(tmp_path), encoding="utf-8", newline="\n")
    link = tmp_path / "link_cfg.yml"
    link.symlink_to(real)
    with pytest.raises(BtConfigError, match="symlink"):
        bt_load_config(link)

    real_dir = tmp_path / "real_d"
    real_dir.mkdir()
    junc_dir = tmp_path / "junc_d"
    _winapi.CreateJunction(str(real_dir), str(junc_dir))
    bad_j = tmp_path / "j_cfg.yml"
    bad_j.write_text(_make_stage3c_config_text(tmp_path, raw_dir=junc_dir), encoding="utf-8", newline="\n")
    with pytest.raises(BtConfigError, match="junction"):
        bt_load_config(bad_j)


def test_bt_duckdb_util_read_only_utc_and_rejects(tmp_path: Path) -> None:
    import duckdb

    from backtest_engine.duckdb_util import open_duckdb

    db_path = tmp_path / "ro.duckdb"
    c = duckdb.connect(str(db_path))
    try:
        c.execute("CREATE TABLE t (x INT)")
        c.execute("INSERT INTO t VALUES (1)")
    finally:
        c.close()

    tmp_dir = tmp_path / "dtmp"
    with open_duckdb(db_path, memory_limit="512MB", threads=1, temp_directory=tmp_dir) as con:
        tz = con.execute("SELECT current_setting('TimeZone')").fetchone()
        assert tz is not None and tz[0] == "UTC"
        with pytest.raises(duckdb.InvalidInputException, match="read-only"):
            con.execute("CREATE TABLE bad (x INT)")

    with pytest.raises(ValueError, match="memory"):
        with open_duckdb(":memory:"):
            pass

    with pytest.raises(ValueError, match="NUL"):
        with open_duckdb(str(db_path) + "\x00"):
            pass

    link_db = tmp_path / "link.duckdb"
    link_db.symlink_to(db_path)
    with pytest.raises(ValueError, match="symlink"):
        with open_duckdb(link_db):
            pass

    junc_tmp = tmp_path / "junc_tmp"
    _winapi.CreateJunction(str(tmp_dir), str(junc_tmp))
    with pytest.raises(ValueError, match="junction"):
        with open_duckdb(db_path, temp_directory=junc_tmp):
            pass


def test_bt_duckdb_util_file_lock_semantics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import errno
    import msvcrt
    import subprocess
    import sys
    import time

    from backtest_engine.duckdb_util import file_lock

    lock_file = tmp_path / "t.lock"

    # Bad timeout_s values
    for bad_t in (float("nan"), float("inf"), -1.0, True):
        with pytest.raises(ValueError, match="timeout_s"):
            with file_lock(lock_file, timeout_s=bad_t):  # type: ignore[arg-type]
                pass

    # Non-contention OSError propagates immediately
    def _boom_ebadf(_fd: int, _mode: int, _n: int) -> None:
        raise OSError(errno.EBADF, "bad file descriptor")

    monkeypatch.setattr(msvcrt, "locking", _boom_ebadf)
    with pytest.raises(OSError, match="bad file descriptor"):
        with file_lock(lock_file, non_blocking=False, timeout_s=5.0):
            pass
    monkeypatch.undo()

    # Symlink & junction rejected
    real_lock = tmp_path / "real.lock"
    real_lock.write_bytes(b"\x00")
    sym_lock = tmp_path / "sym.lock"
    sym_lock.symlink_to(real_lock)
    with pytest.raises(ValueError, match="symlink"):
        with file_lock(sym_lock):
            pass
    real_d = tmp_path / "lock_real_d"
    real_d.mkdir()
    junc_d = tmp_path / "lock_junc_d"
    _winapi.CreateJunction(str(real_d), str(junc_d))
    with pytest.raises(ValueError, match="junction"):
        with file_lock(junc_d / "a.lock"):
            pass

    # Cross-process non-blocking & force-kill auto release
    holder_code = (
        "import sys, time; from backtest_engine.duckdb_util import file_lock; "
        "lp = sys.argv[1]\n"
        "with file_lock(lp):\n"
        "    print('LOCKED', flush=True)\n"
        "    time.sleep(30)\n"
    )
    proc = subprocess.Popen(
        [sys.executable, "-c", holder_code, str(lock_file)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        assert proc.stdout is not None
        line = proc.stdout.readline().strip()
        assert line == "LOCKED"
        with pytest.raises(TimeoutError, match="lock"):
            with file_lock(lock_file, non_blocking=True):
                pass
        proc.kill()
        proc.wait(timeout=5)
        t0 = time.monotonic()
        with file_lock(lock_file, non_blocking=False, timeout_s=2.0):
            pass
        assert time.monotonic() - t0 < 2.0
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)


def test_runner_cli_rejects_forbidden_and_bad_iter_args(tmp_path: Path) -> None:
    import os
    import subprocess
    import sys

    env = _setup_stage3c_env(tmp_path)
    sub_env = {**os.environ, "QUANT_CONFIG": str(env["cfg"])}

    base_t = [
        "run-train", "--direction", "demo_dir", "--run", "r1",
        "--strategy", "strat_a.yaml", "--iter", "1", "--hypothesis", "h",
    ]
    base_b = [
        "run-blind", "--direction", "demo_dir", "--run", "r1",
        "--strategy", "strat_a.yaml", "--out-report", str(env["blind_dir"] / "r.yaml"),
    ]
    bad_arg_lists = [
        [*base_t, "--track-id", "x"],
        [*base_t, "--out-report", "x"],
        [*base_t, "--attribution", "x"],
        [*base_t, "--dump-trades", "x"],
        [*base_t, "--par-url", _FAKE_PAR_URL],
        [*base_t, "--token", "abc"],
        [*base_t, "--workspace-root", str(tmp_path)],
        [*base_t[:-3], "-1", "--hypothesis", "h"],
        [*base_t[:-3], "true", "--hypothesis", "h"],
        [*base_t[:-3], "1.0", "--hypothesis", "h"],
        [*base_t[:-3], " 1 ", "--hypothesis", "h"],
        [*base_b, "--par-url", _FAKE_PAR_URL],
        [*base_b, "--track-id", "x"],
    ]
    for args in bad_arg_lists:
        res = subprocess.run(
            [sys.executable, "-m", "backtest_engine.runner", *args],
            env=sub_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        assert res.returncode == 2, f"args={args} rc={res.returncode} stderr={res.stderr}"
        assert "objectstorage" not in (res.stdout + res.stderr).lower()


@pytest.mark.parametrize(
    ("label", "mutate"),
    [
        ("missing_base", lambda e: (e["wide_dir"] / "BASE_BUILD_ID").unlink()),
        ("missing_custom_base", lambda e: (e["wide_dir"] / "CUSTOM_BASE_BUILD_ID").unlink()),
        ("missing_build", lambda e: (e["wide_dir"] / "BUILD_ID").unlink()),
        ("empty_build", lambda e: (e["wide_dir"] / "BUILD_ID").write_bytes(b"")),
        ("cr_tail", lambda e: (e["wide_dir"] / "BUILD_ID").write_bytes(b"a1b2c3d4e5f6\r")),
        ("lf_tail", lambda e: (e["wide_dir"] / "BUILD_ID").write_bytes(b"a1b2c3d4e5f6\n")),
        ("tab_tail", lambda e: (e["wide_dir"] / "BUILD_ID").write_bytes(b"a1b2c3d4e5f6\t")),
        ("len_13", lambda e: (e["wide_dir"] / "BUILD_ID").write_bytes(b"a1b2c3d4e5f60")),
        ("uppercase", lambda e: (e["wide_dir"] / "BASE_BUILD_ID").write_bytes(b"A1B2C3D4E5F6")),
        ("custom_mismatch", lambda e: (e["wide_dir"] / "CUSTOM_BASE_BUILD_ID").write_bytes(b"000000000000")),
    ],
)
def test_runner_three_id_invalid_matrix(tmp_path: Path, label: str, mutate: object) -> None:
    import json

    import yaml

    from backtest_engine.runner import run_train

    env = _setup_stage3c_env(tmp_path)
    mutate(env)  # type: ignore[operator]
    rc, stdout_line = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis=f"check {label}",
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc == 1
    assert len(stdout_line.encode("utf-8")) < 1024
    payload = json.loads(stdout_line)
    assert payload["status"] == "error"
    assert payload["error_kind"] == "dataset_unavailable"

    rep_path = env["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1" / "reports" / "iter_0000.yaml"
    rep = yaml.safe_load(rep_path.read_text(encoding="utf-8"))
    assert rep["status"] == "error"
    assert rep["error_kind"] == "dataset_unavailable"
    assert rep["strategy_id"] is None

    trials_path = env["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1" / "trials.jsonl"
    row = json.loads(trials_path.read_text(encoding="utf-8").strip())
    assert row["status"] == "error"
    assert row["directions"] == []
    assert row["trade_count"] is None
    assert row["report_path"] == "strategy_search/directions/demo_dir/r1/reports/iter_0000.yaml"
    assert row["ts"].endswith("Z")


def test_runner_build_meta_mismatch_and_zero_rows(tmp_path: Path) -> None:
    import json

    from backtest_engine.runner import run_train

    env_mis = _setup_stage3c_env(tmp_path / "mis", build_meta_id="deadbeef0000", build_meta_rows=1)
    rc1, out1 = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="meta mismatch",
        config_path=env_mis["cfg"],
        workspace_root=env_mis["ws_root"],
    )
    assert rc1 == 1 and json.loads(out1)["error_kind"] == "dataset_unavailable"

    env_zero = _setup_stage3c_env(tmp_path / "zero", build_meta_rows=0)
    rc2, out2 = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="meta zero",
        config_path=env_zero["cfg"],
        workspace_root=env_zero["ws_root"],
    )
    assert rc2 == 1 and json.loads(out2)["error_kind"] == "dataset_unavailable"


def test_runner_inv_l2_projection_single_connection_and_zero_rows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import contextlib
    import json

    import yaml

    from backtest_engine import runner as runner_mod
    from backtest_engine.duckdb_util import open_duckdb as real_open_duckdb
    from backtest_engine.runner import run_train

    env = _setup_stage3c_env(tmp_path / "ok")
    seen_sql: list[str] = []
    open_calls = 0

    class _SpyCon:
        def __init__(self, inner: object) -> None:
            self._inner = inner

        def execute(self, sql: str, params: object = None) -> object:
            seen_sql.append(sql)
            if params is None:
                return self._inner.execute(sql)  # type: ignore[attr-defined]
            return self._inner.execute(sql, params)  # type: ignore[attr-defined]

        def sql(self, sql: str, params: object = None) -> object:
            seen_sql.append(sql)
            if params is None:
                return self._inner.sql(sql)  # type: ignore[attr-defined]
            return self._inner.sql(sql, params=params)  # type: ignore[attr-defined]

    @contextlib.contextmanager
    def _spy_open_duckdb(*args: object, **kwargs: object) -> object:
        nonlocal open_calls
        open_calls += 1
        with real_open_duckdb(*args, **kwargs) as con:  # type: ignore[arg-type]
            yield _SpyCon(con)

    monkeypatch.setattr(runner_mod, "open_duckdb", _spy_open_duckdb)

    rc1, out1 = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=1,
        hypothesis="first run",
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc1 == 0, out1
    assert open_calls == 1
    assert len(out1.encode("utf-8")) < 1024
    assert "objectstorage" not in out1.lower()
    select_sqls = [s for s in seen_sql if "FROM features_5m" in s]
    assert len(select_sqls) == 1
    assert "SELECT *" not in select_sqls[0].upper()
    assert "WHERE symbol = ?" in select_sqls[0]
    proj_part = select_sqls[0].split("FROM", 1)[0].replace("SELECT", "", 1).strip()
    proj_cols = {c.strip().strip('"') for c in proj_part.split(",")}
    assert proj_cols == set(REQUIRED_BASE_COLUMNS) | {"rsi_12"}

    # INV-L2: repeat run produces bit-equal report.yaml except iter
    rc2, out2 = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=2,
        hypothesis="second run",
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc2 == 0, out2
    assert open_calls == 2
    r1_dir = env["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1"
    rep1_text = (r1_dir / "reports" / "iter_0001.yaml").read_text(encoding="utf-8")
    rep2_text = (r1_dir / "reports" / "iter_0002.yaml").read_text(encoding="utf-8")
    assert rep1_text.replace("iter: 1\n", "iter: 0\n", 1) == rep2_text.replace("iter: 2\n", "iter: 0\n", 1)
    rep1 = yaml.safe_load(rep1_text)
    rep2 = yaml.safe_load(rep2_text)
    assert rep1["overall"]["trade_count"] == 1
    rep1.pop("iter")
    rep2.pop("iter")
    assert rep1 == rep2

    # Same island duplicate iter refuses overwrite & does not append duplicate trials line
    trials_before = (r1_dir / "trials.jsonl").read_text(encoding="utf-8")
    rep1_before = (r1_dir / "reports" / "iter_0001.yaml").read_text(encoding="utf-8")
    rc_dup, out_dup = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=1,
        hypothesis="dup iter",
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_dup == 1 and json.loads(out_dup)["status"] == "error"
    assert (r1_dir / "reports" / "iter_0001.yaml").read_text(encoding="utf-8") == rep1_before
    assert (r1_dir / "trials.jsonl").read_text(encoding="utf-8") == trials_before

    # Missing symbol (0 rows) returns exit 1
    env_empty_sym = _setup_stage3c_env(tmp_path / "empty_sym", include_eur=False, include_gbp=True)
    rc_empty, out_empty = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="zero rows symbol",
        config_path=env_empty_sym["cfg"],
        workspace_root=env_empty_sym["ws_root"],
    )
    assert rc_empty == 1 and json.loads(out_empty)["status"] == "error"


def test_runner_dual_island_concurrent_and_c06_corrupt_ledger(tmp_path: Path) -> None:
    import concurrent.futures
    import json

    from backtest_engine.runner import run_train

    env = _setup_stage3c_env(tmp_path)
    strat_b_dir = env["ws_root"] / "strategy_search" / "directions" / "other_dir" / "r2" / "strategies"
    strat_b_dir.mkdir(parents=True, exist_ok=True)
    (strat_b_dir / "strat_b.yaml").write_text(_base_yaml(strategy_id="strat_b"), encoding="utf-8", newline="\n")

    def _run_one(direction: str, run_id: str, strat: str) -> tuple[int, str]:
        return run_train(
            direction=direction,
            run_id=run_id,
            strategy=strat,
            iter_num=0,
            hypothesis="parallel",
            config_path=env["cfg"],
            workspace_root=env["ws_root"],
        )

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(_run_one, "demo_dir", "r1", "strat_a.yaml")
        f2 = pool.submit(_run_one, "other_dir", "r2", "strat_b.yaml")
        assert f1.result()[0] == 0
        assert f2.result()[0] == 0

    # C06: trailing newline missing -> refuse write, keep orphan report
    r1_dir = env["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1"
    trials_p = r1_dir / "trials.jsonl"
    trials_p.write_bytes(trials_p.read_bytes().rstrip(b"\n"))
    rc_bad_nl, out_bad_nl = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=5,
        hypothesis="bad ledger tail",
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_bad_nl == 1
    assert json.loads(out_bad_nl)["error_kind"] == "internal"
    assert (r1_dir / "reports" / "iter_0005.yaml").is_file()

    # C06: corrupt JSON line -> refuse write, keep orphan report
    trials_p.write_text("{bad json\n", encoding="utf-8", newline="\n")
    rc_bad_json, out_bad_json = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=6,
        hypothesis="bad json line",
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_bad_json == 1
    assert json.loads(out_bad_json)["error_kind"] == "internal"
    assert (r1_dir / "reports" / "iter_0006.yaml").is_file()


def test_runner_path_traversal_reserved_names_and_run_blind(tmp_path: Path) -> None:
    import csv
    import json

    import yaml

    from backtest_engine.runner import run_blind, run_train

    env = _setup_stage3c_env(tmp_path, blind_db=True)

    # Path traversal, drive, ADS, reserved names
    for kwargs in (
        {"direction": "con", "run_id": "r1", "strategy": "strat_a.yaml"},
        {"direction": "demo_dir", "run_id": "on", "strategy": "strat_a.yaml"},
        {"direction": "demo_dir", "run_id": "r1", "strategy": "../strat_a.yaml"},
        {"direction": "demo_dir", "run_id": "r1", "strategy": "C:strat_a.yaml"},
        {"direction": "demo_dir", "run_id": "r1", "strategy": "strat_a:ads.yaml"},
        {"direction": "demo_dir", "run_id": "r1", "strategy": "nul.yaml"},
    ):
        rc, out = run_train(
            iter_num=0,
            hypothesis="bad path",
            config_path=env["cfg"],
            workspace_root=env["ws_root"],
            **kwargs,
        )
        assert rc != 0 and "status" in out

    # run-blind locks outputs inside blind_reports_dir & never touches trials.jsonl/reports/
    out_report = env["blind_dir"] / "b_rep.yaml"
    dump_trades = env["blind_dir"] / "b_trades.csv"
    rc_b, out_b = run_blind(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        out_report=out_report,
        dump_trades=dump_trades,
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_b == 0, out_b
    assert json.loads(out_b)["status"] == "ok"
    rep = yaml.safe_load(out_report.read_text(encoding="utf-8"))
    assert rep["dataset"] == "blind"
    assert rep["iter"] is None
    with dump_trades.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.reader(fh))
    assert rows[0] == [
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
    run_dir = env["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1"
    assert not (run_dir / "reports").exists()
    assert not (run_dir / "trials.jsonl").exists()
    assert not (run_dir / "trials.jsonl.lock").exists()

    # run-blind refuses overwrite, outside dir, and same path for out_report & dump_trades
    rc_ow, _ = run_blind(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        out_report=out_report,
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_ow == 1
    rc_out, _ = run_blind(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        out_report=tmp_path / "escape.yaml",
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_out == 1
    same_p = env["blind_dir"] / "same.out"
    rc_same, _ = run_blind(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        out_report=same_p,
        dump_trades=same_p,
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_same == 1


# --- Layer 2 Audit Remediation Round 1: B1-B6, N1-N6, SPEC-GAP-1/2/3 & mutation goldens ---


def test_r1_b1_b2_n5_redact_json_escaping_stdout_cap_and_surrogate(tmp_path: Path) -> None:
    import json

    import yaml

    from backtest_engine.runner import run_train

    env = _setup_stage3c_env(tmp_path)
    hyp = f'objectstorage /p/SECRET999/ "quoted" {_FAKE_PAR_URL}'
    rc, out = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis=hyp,
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc == 0, out
    assert len((out + "\n").encode("utf-8")) < 1024
    assert "objectstorage" not in out.lower()
    assert "SECRETTOKEN123" not in out

    r1_dir = env["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1"
    trials_raw = (r1_dir / "trials.jsonl").read_text(encoding="utf-8")
    row = json.loads(trials_raw.strip())
    assert '"quoted"' in row["hypothesis"]
    assert "<REDACTED_PAR_URL>" in row["hypothesis"]
    assert "SECRET999" not in trials_raw
    assert "SECRETTOKEN123" not in trials_raw

    # B2: 2000-char direction -> stdout line including trailing newline < 1024 bytes
    long_dir = "a" * 2000
    rc_long, out_long = run_train(
        direction=long_dir,
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=1,
        hypothesis="long dir test",
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_long == 1
    assert len((out_long + "\n").encode("utf-8")) < 1024
    parsed_long = json.loads(out_long)
    assert parsed_long["status"] == "error"
    assert "objectstorage" not in out_long.lower()

    # N5: lone surrogate \ud800 in hypothesis does not crash and writes valid UTF-8
    rc_sur, out_sur = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=2,
        hypothesis="bad \ud800 surrogate " + _FAKE_PAR_URL,
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_sur == 0, out_sur
    assert len((out_sur + "\n").encode("utf-8")) < 1024
    assert "objectstorage" not in out_sur.lower()
    rep_sur = yaml.safe_load((r1_dir / "reports" / "iter_0002.yaml").read_text(encoding="utf-8"))
    assert rep_sur["status"] == "ok"
    trials_lines = (r1_dir / "trials.jsonl").read_text(encoding="utf-8").split("\n")[:-1]
    sur_row = json.loads(trials_lines[-1])
    assert "objectstorage" not in json.dumps(sur_row).lower()
    assert "SECRETTOKEN123" not in json.dumps(sur_row)


def test_r1_b3_n2_yaml_rules_strict_tags_overflow_and_literals() -> None:
    # Explicit tags & edge YAML payloads must raise YamlRuleError(error_kind="yaml_schema")
    bad_payloads = [
        (
            "tag_bool",
            'strategy_id: "s1"\nsymbols: ["EUR_USD"]\n'
            'long:\n  entry:\n    greater: [rsi_12, !!bool "x"]\n  exit:\n    less: [rsi_12, 1]\n',
        ),
        (
            "tag_timestamp",
            'strategy_id: "s1"\nsymbols: ["EUR_USD"]\n'
            'long:\n  entry:\n    greater: [rsi_12, !!timestamp "x"]\n  exit:\n    less: [rsi_12, 1]\n',
        ),
        (
            "tag_int_empty",
            'strategy_id: "s1"\nsymbols: ["EUR_USD"]\n'
            'long:\n  entry:\n    greater: [rsi_12, !!int ""]\n  exit:\n    less: [rsi_12, 1]\n',
        ),
        (
            "tag_str",
            'strategy_id: !!str "s1"\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry:\n    greater: [rsi_12, 1]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "tag_seq",
            'strategy_id: "s1"\nsymbols: !!seq ["EUR_USD"]\n'
            "long:\n  entry:\n    greater: [rsi_12, 1]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "tag_map",
            'strategy_id: "s1"\nsymbols: ["EUR_USD"]\n'
            "long: !!map\n  entry:\n    greater: [rsi_12, 1]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "big_int_400_digits",
            'strategy_id: "s1"\nsymbols: ["EUR_USD"]\n'
            f'long:\n  entry:\n    greater: [rsi_12, {"9" * 400}]\n  exit:\n    less: [rsi_12, 0]\n',
        ),
        (
            "big_int_stop_loss",
            f'strategy_id: "s1"\nsymbols: ["EUR_USD"]\nstop_loss_pct: {"9" * 400}\n'
            "long:\n  entry:\n    greater: [rsi_12, 1]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        ("deep_nesting_2000", "a: " + ("[" * 2000) + ("]" * 2000) + "\n"),
        # N2: PyYAML 1.1 octal / hex / sexagesimal / underscore integers & floats
        ("octal_060", _base_yaml(extra_top="max_hold_bars: 060\n")),
        ("octal_030", _base_yaml(extra_top="max_hold_bars: 030\n")),
        ("hex_0x6", _base_yaml(extra_top="max_hold_bars: 0x6\n")),
        (
            "underscore_1_000",
            'strategy_id: "s1"\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry:\n    greater: [rsi_12, 1_000]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "underscore_float",
            'strategy_id: "s1"\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry:\n    greater: [rsi_12, 1_000.5]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "sexagesimal_12_30",
            'strategy_id: "s1"\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry:\n    greater: [rsi_12, 12:30]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
        (
            "sexagesimal_1_30",
            'strategy_id: "s1"\nsymbols: ["EUR_USD"]\n'
            "long:\n  entry:\n    greater: [rsi_12, 1:30]\n  exit:\n    less: [rsi_12, 0]\n",
        ),
    ]
    for label, payload in bad_payloads:
        with pytest.raises(YamlRuleError, match=".") as exc_info:
            parse_strategy_yaml(payload, valid_columns=_VALID_COLS)
        assert exc_info.value.error_kind == "yaml_schema", f"case={label}"

    # Normal numeric literals must pass with non-reserved strategy_id
    for val in ("0", "6", "240", "-5", "0.0", "-0.0", "1.0e-5", "1.0e+5"):
        ok_yaml = (
            'strategy_id: "strat_lit_ok"\n'
            'symbols: ["EUR_USD"]\n'
            "long:\n"
            "  entry:\n"
            f"    greater: [rsi_12, {val}]\n"
            "  exit:\n"
            "    less: [rsi_12, 0]\n"
        )
        rule = parse_strategy_yaml(ok_yaml, valid_columns=_VALID_COLS)
        assert rule.strategy_id == "strat_lit_ok"

    # All 7 quoted PyYAML reserved words must be rejected as strategy_id
    for word in ("on", "off", "yes", "no", "true", "false", "null"):
        bad_id_yaml = (
            f'strategy_id: "{word}"\n'
            'symbols: ["EUR_USD"]\n'
            "long:\n"
            "  entry:\n"
            "    greater: [rsi_12, 50]\n"
            "  exit:\n"
            "    less: [rsi_12, 30]\n"
        )
        with pytest.raises(YamlRuleError, match="reserved word") as exc_info:
            parse_strategy_yaml(bad_id_yaml, valid_columns=_VALID_COLS)
        assert exc_info.value.error_kind == "yaml_schema", f"reserved strategy_id={word!r}"


def test_r1_b3_b4_b5_runner_db_symlinks_strategy_id_and_python_str(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    import yaml

    from backtest_engine import runner as runner_mod
    from backtest_engine.runner import main as runner_main
    from backtest_engine.runner import run_train

    # 0-byte train.duckdb -> dataset_unavailable without echoing absolute path
    env_zero_db = _setup_stage3c_env(tmp_path / "zero_db")
    zero_db_path = env_zero_db["duck_dir"] / "train.duckdb"
    zero_db_path.write_bytes(b"")
    rc_z, out_z = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="zero byte db",
        config_path=env_zero_db["cfg"],
        workspace_root=env_zero_db["ws_root"],
    )
    assert rc_z == 1
    pz = json.loads(out_z)
    assert pz["error_kind"] == "dataset_unavailable"
    assert str(env_zero_db["duck_dir"]) not in out_z

    # duckdb_tmp junction -> dataset_unavailable
    env_tmp_j = _setup_stage3c_env(tmp_path / "tmp_j")
    real_tmp = tmp_path / "real_duck_tmp"
    real_tmp.mkdir()
    _winapi.CreateJunction(str(real_tmp), str(env_tmp_j["wide_dir"] / "duckdb_tmp"))
    rc_tj, out_tj = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="tmp junction",
        config_path=env_tmp_j["cfg"],
        workspace_root=env_tmp_j["ws_root"],
    )
    assert rc_tj == 1
    assert json.loads(out_tj)["error_kind"] == "dataset_unavailable"

    # build_meta 2 rows -> dataset_unavailable
    env_meta2 = _setup_stage3c_env(tmp_path / "meta2", build_meta_rows=2)
    rc_m2, out_m2 = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="meta 2 rows",
        config_path=env_meta2["cfg"],
        workspace_root=env_meta2["ws_root"],
    )
    assert rc_m2 == 1
    assert json.loads(out_m2)["error_kind"] == "dataset_unavailable"

    # B5: 3 ID file symlink -> dataset_unavailable
    env_id_sym = _setup_stage3c_env(tmp_path / "id_sym")
    real_id = tmp_path / "real_build_id"
    real_id.write_bytes(b"a1b2c3d4e5f6")
    bid_file = env_id_sym["wide_dir"] / "BUILD_ID"
    bid_file.unlink()
    bid_file.symlink_to(real_id)
    rc_ids, out_ids = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="id symlink",
        config_path=env_id_sym["cfg"],
        workspace_root=env_id_sym["ws_root"],
    )
    assert rc_ids == 1
    assert json.loads(out_ids)["error_kind"] == "dataset_unavailable"

    # B5: train.duckdb symlink -> dataset_unavailable
    env_db_sym = _setup_stage3c_env(tmp_path / "db_sym")
    real_db = tmp_path / "real_train.duckdb"
    (env_db_sym["duck_dir"] / "train.duckdb").rename(real_db)
    (env_db_sym["duck_dir"] / "train.duckdb").symlink_to(real_db)
    rc_dbs, out_dbs = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="db symlink",
        config_path=env_db_sym["cfg"],
        workspace_root=env_db_sym["ws_root"],
    )
    assert rc_dbs == 1
    assert json.loads(out_dbs)["error_kind"] == "dataset_unavailable"

    # B4: symbols: ["NOPE"] preserves strategy_id in report.yaml and trials.jsonl
    env_nope = _setup_stage3c_env(tmp_path / "nope")
    env_nope["strat_path"].write_text(
        _base_yaml(strategy_id="strat_keep_id", symbols='["NOPE"]'),
        encoding="utf-8",
        newline="\n",
    )
    rc_np, out_np = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="missing symbol keeps strategy_id",
        config_path=env_nope["cfg"],
        workspace_root=env_nope["ws_root"],
    )
    assert rc_np == 1
    assert json.loads(out_np)["strategy_id"] == "strat_keep_id"
    np_r1 = env_nope["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1"
    np_rep = yaml.safe_load((np_r1 / "reports" / "iter_0000.yaml").read_text(encoding="utf-8"))
    assert np_rep["strategy_id"] == "strat_keep_id"
    np_row = json.loads((np_r1 / "trials.jsonl").read_text(encoding="utf-8").strip())
    assert np_row["strategy_id"] == "strat_keep_id"

    # B4: quoted "!!python/x" in error message (not an unsafe YAML tag) must not fail report dump
    env_py = _setup_stage3c_env(tmp_path / "py_tag_str")
    env_py["strat_path"].write_text(
        _base_yaml(strategy_id="strat_py_str", symbols='["!!python/x"]'),
        encoding="utf-8",
        newline="\n",
    )
    rc_py, out_py = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="python literal string",
        config_path=env_py["cfg"],
        workspace_root=env_py["ws_root"],
    )
    assert rc_py == 1
    py_r1 = env_py["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1"
    py_rep_path = py_r1 / "reports" / "iter_0000.yaml"
    assert py_rep_path.is_file()
    py_rep = yaml.safe_load(py_rep_path.read_text(encoding="utf-8"))
    assert py_rep["error_kind"] == "yaml_schema"

    # B3: _append_trial_locked ValueError produces orphan report and exit 1
    env_ve = _setup_stage3c_env(tmp_path / "ve_trial")

    def _boom_value_error(*_args: object, **_kwargs: object) -> None:
        raise ValueError("simulated json value error")

    monkeypatch.setattr(runner_mod, "_append_trial_locked", _boom_value_error)
    rc_ve, out_ve = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="append value error",
        config_path=env_ve["cfg"],
        workspace_root=env_ve["ws_root"],
    )
    assert rc_ve == 1
    assert json.loads(out_ve)["error_kind"] == "internal"
    ve_rep = env_ve["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1" / "reports" / "iter_0000.yaml"
    assert ve_rep.is_file()
    monkeypatch.undo()

    # B3: main() catches MemoryError / RecursionError / UnicodeDecodeError -> <1KB JSON
    def _boom_mem(**_kwargs: object) -> tuple[int, str]:
        raise MemoryError("oom")

    monkeypatch.setattr(runner_mod, "run_train", _boom_mem)
    from io import StringIO

    buf = StringIO()
    monkeypatch.setattr(runner_mod.sys, "stdout", buf)
    rc_mem = runner_main(
        [
            "run-train", "--direction", "demo_dir", "--run", "r1",
            "--strategy", "strat_a.yaml", "--iter", "0", "--hypothesis", "h",
        ]
    )
    assert rc_mem == 1
    mem_line = buf.getvalue()
    assert len(mem_line.encode("utf-8")) < 1024
    assert json.loads(mem_line)["status"] == "error"


def test_r1_b6_trials_jsonl_rejects_nan_cr_empty_and_nondict(tmp_path: Path) -> None:
    import json

    from backtest_engine.runner import run_train

    env = _setup_stage3c_env(tmp_path)
    r1_dir = env["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1"
    r1_dir.mkdir(parents=True, exist_ok=True)
    trials_p = r1_dir / "trials.jsonl"

    bad_contents = [
        ("bare_nan", b'{"a": NaN}\n'),
        ("bare_inf", b'{"a": Infinity}\n'),
        ("crlf", b'{"a": 1}\r\n'),
        ("empty_line", b'{"a": 1}\n\n'),
        ("non_dict", b"[1, 2, 3]\n"),
    ]
    for idx, (label, raw) in enumerate(bad_contents):
        trials_p.write_bytes(raw)
        rc, out = run_train(
            direction="demo_dir",
            run_id="r1",
            strategy="strat_a.yaml",
            iter_num=idx,
            hypothesis=f"corrupt {label}",
            config_path=env["cfg"],
            workspace_root=env["ws_root"],
        )
        assert rc == 1, label
        assert json.loads(out)["error_kind"] == "internal", label
        assert (r1_dir / "reports" / f"iter_{idx:04d}.yaml").is_file(), label


def test_r1_n1_sql_reserved_word_columns_end_to_end(tmp_path: Path) -> None:
    import duckdb

    from backtest_engine.runner import run_train

    env = _setup_stage3c_env(tmp_path)
    p5 = (env["wide_dir"] / "t5_kw.parquet").as_posix()
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            """
            CREATE TABLE d5 (
                symbol VARCHAR, ts TIMESTAMP,
                bid_open DOUBLE, bid_high DOUBLE, bid_low DOUBLE, bid_close DOUBLE,
                ask_open DOUBLE, ask_high DOUBLE, ask_low DOUBLE, ask_close DOUBLE,
                "order" DOUBLE, "cross" DOUBLE, "window" DOUBLE
            )
            """
        )
        con.executemany(
            "INSERT INTO d5 VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "EUR_USD", "2024-01-01 00:00:00",
                    1.0, 1.001, 0.999, 1.0, 1.0005, 1.0015, 0.9995, 1.0005, 10.0, 5.0, 1.0,
                ),
                (
                    "EUR_USD", "2024-01-01 00:05:00",
                    1.0, 1.006, 0.999, 1.005, 1.0005, 1.0065, 0.9995, 1.0055, 2.0, 5.0, 2.0,
                ),
                (
                    "EUR_USD", "2024-01-01 00:10:00",
                    1.01, 1.012, 1.008, 1.011, 1.0105, 1.0125, 1.0085, 1.0115, 1.0, 5.0, 3.0,
                ),
            ],
        )
        con.execute(f"COPY d5 TO '{p5}' (FORMAT PARQUET)")
    finally:
        con.close()

    db_con = duckdb.connect(str(env["duck_dir"] / "train.duckdb"))
    try:
        db_con.execute(f"CREATE OR REPLACE VIEW features_5m AS SELECT * FROM read_parquet('{p5}')")
    finally:
        db_con.close()

    env["strat_path"].write_text(
        _base_yaml(
            long_block=(
                "long:\n"
                "  entry:\n"
                "    and:\n"
                "      - greater: [order, cross]\n"
                "      - greater: [window, 0]\n"
                "  exit:\n"
                "    less: [order, cross]\n"
            )
        ),
        encoding="utf-8",
        newline="\n",
    )
    rc, out = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="sql reserved words",
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc == 0, out


def test_r1_n3_run_blind_rejects_ads_device_trailing_trials_and_reports_seg(tmp_path: Path) -> None:
    from backtest_engine.runner import run_blind

    env = _setup_stage3c_env(tmp_path, blind_db=True)
    bd = env["blind_dir"]

    bad_targets = [
        str(bd / "rep.yaml:ads"),
        str(bd / "CON.yaml"),
        str(bd / "nul.csv"),
        str(bd / "rep.yaml."),
        str(bd / "rep.yaml "),
        str(bd / "trials.jsonl"),
        str(bd / "trials.jsonl.lock"),
        str(bd / "reports" / "rep.yaml"),
    ]
    for target in bad_targets:
        rc, out = run_blind(
            direction="demo_dir",
            run_id="r1",
            strategy="strat_a.yaml",
            out_report=target,
            config_path=env["cfg"],
            workspace_root=env["ws_root"],
        )
        assert rc == 1, f"expected reject for out_report={target!r}, got {out}"

    # dump_trades rejects outside dir, symlink, junction
    rc_ext, _ = run_blind(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        out_report=bd / "ok_ext.yaml",
        dump_trades=tmp_path / "outside.csv",
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_ext == 1

    real_csv = tmp_path / "real.csv"
    real_csv.write_text("", encoding="utf-8")
    sym_csv = bd / "sym.csv"
    sym_csv.symlink_to(real_csv)
    rc_sym, _ = run_blind(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        out_report=bd / "ok_sym.yaml",
        dump_trades=sym_csv,
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_sym == 1

    real_d = tmp_path / "real_dump_d"
    real_d.mkdir()
    junc_d = bd / "junc_dump_d"
    _winapi.CreateJunction(str(real_d), str(junc_d))
    rc_j, _ = run_blind(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        out_report=bd / "ok_junc.yaml",
        dump_trades=junc_d / "t.csv",
        config_path=env["cfg"],
        workspace_root=env["ws_root"],
    )
    assert rc_j == 1

    # Positive: blind_reports_dir itself containing a 'reports' segment must be allowed
    blind_reports_dir = tmp_path / "reports" / "blind"
    blind_reports_dir.mkdir(parents=True, exist_ok=True)
    cfg_parent_reports = tmp_path / "data" / "config_parent_reports.yml"
    cfg_parent_reports.write_text(
        _make_stage3c_config_text(
            tmp_path / "data",
            blind_dir=blind_reports_dir,
        ),
        encoding="utf-8",
        newline="\n",
    )
    out_ok_rep = blind_reports_dir / "ok_parent_reports.yaml"
    rc_ok, out_ok = run_blind(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        out_report=out_ok_rep,
        config_path=cfg_parent_reports,
        workspace_root=env["ws_root"],
    )
    assert rc_ok == 0, out_ok
    assert out_ok_rep.is_file()


def test_r1_n4_config_disjoint_case_insensitive_trailing_dot_and_ads(tmp_path: Path) -> None:
    from backtest_engine.config import ConfigError as BtConfigError
    from backtest_engine.config import load_config as bt_load_config

    nonexist_base = tmp_path / "uncreated"
    cases = [
        ("case_overlap", nonexist_base / "RAW", nonexist_base / "raw"),
        ("trailing_dot", nonexist_base / "raw.", nonexist_base / "wide"),
        ("trailing_space", nonexist_base / "raw ", nonexist_base / "wide"),
        ("ads_stream", nonexist_base / "raw:stream", nonexist_base / "wide"),
    ]
    for label, r_dir, w_dir in cases:
        cfg_p = tmp_path / f"cfg_{label}.yml"
        cfg_p.write_text(
            _make_stage3c_config_text(nonexist_base, raw_dir=r_dir, wide_dir=w_dir),
            encoding="utf-8",
            newline="\n",
        )
        with pytest.raises(BtConfigError, match="."):
            bt_load_config(cfg_p)


def test_r1_n6_metrics_extreme_1e308_no_warnings_and_goldens() -> None:
    import math
    import warnings
    from datetime import datetime

    from backtest_engine.matcher import TradeRecord
    from backtest_engine.metrics import compute_report_metrics, summarize_trades

    def _tr(
        r: float,
        idx: int,
        sym: str = "EUR_USD",
        direction: str = "long",
        exit_dt: datetime | None = None,
    ) -> TradeRecord:
        ed = exit_dt or datetime(2024, 1, 1, 1, idx)
        return TradeRecord(sym, direction, datetime(2024, 1, 1, 0, idx), ed, 1.0, 1.0, r, 1, "exit_sig")

    # N6: 1e308 overflow protected with zero RuntimeWarning
    with warnings.catch_warnings():
        warnings.simplefilter("error")
        m_ovf = summarize_trades([_tr(1e308, 0), _tr(1e308, 1), _tr(-1e308, 2)])
        assert m_ovf["total_return_sum"] is None
        assert m_ovf["profit_factor"] is None
        assert m_ovf["max_drawdown_ledger"] is None

    # Mixed returns golden: r=[0.02, -0.01, 0.03]
    r_mix = [0.02, -0.01, 0.03]
    m_mix = summarize_trades([_tr(v, i) for i, v in enumerate(r_mix)])
    assert m_mix["profit_factor"] == pytest.approx(5.0, rel=1e-12)
    assert m_mix["avg_return"] == pytest.approx(sum(r_mix) / 3.0, rel=1e-12)
    expected_std = float(np.std(np.array(r_mix, dtype=np.float64), ddof=1))
    assert m_mix["sharpe"] == pytest.approx((sum(r_mix) / 3.0) / expected_std, rel=1e-12)
    expected_geo = math.expm1(sum(math.log1p(v) for v in r_mix) / 3.0)
    assert m_mix["geo_mean_return"] == pytest.approx(expected_geo, rel=1e-12)

    # All losing max_dd = 0.05
    m_loss = summarize_trades([_tr(-0.02, 0), _tr(-0.03, 1)])
    assert m_loss["max_drawdown_ledger"] == pytest.approx(0.05, rel=1e-12)

    # All flat win_rate == 0.0
    m_flat = summarize_trades([_tr(0.0, 0), _tr(-0.0, 1)])
    assert m_flat["win_rate"] == 0.0

    # r = -1.5 & sum(log1p) in (700, 709]
    m_neg15 = summarize_trades([_tr(-1.5, 0)])
    assert m_neg15["total_return_compound"] == -1.0
    assert m_neg15["geo_mean_return"] is None

    # sum(log1p(r)) in (700, 709]
    r_705 = math.expm1(352.5)
    m_705 = summarize_trades([_tr(r_705, 0), _tr(r_705, 1)])
    assert m_705["total_return_compound"] is not None
    assert math.isfinite(float(m_705["total_return_compound"]))

    # by_year cross-year uses exit_ts.year; by_direction reentry; combined DD != single-symbol max & long < short
    t_cross = _tr(0.05, 0, sym="EUR_USD", direction="long", exit_dt=datetime(2025, 1, 1, 0, 0))
    t_l = TradeRecord(
        "EUR_USD", "long", datetime(2024, 1, 1, 0), datetime(2024, 1, 2, 0), 1.0, 1.0, -0.04, 1, "stop_loss"
    )
    t_s = TradeRecord(
        "GBP_USD", "short", datetime(2024, 1, 1, 0), datetime(2024, 1, 2, 0), 1.0, 1.0, -0.03, 1, "stop_loss"
    )
    rep = compute_report_metrics(
        [t_s, t_l, t_cross],
        symbols=["EUR_USD", "GBP_USD"],
        enabled_directions=["long", "short"],
        reentry_by_direction={"long": 2, "short": 3},
    )
    assert "2025" in rep["by_year"] and "2024" in rep["by_year"]
    assert rep["by_direction"]["long"]["reentry_signal_count"] == 2
    assert rep["by_direction"]["short"]["reentry_signal_count"] == 3
    assert rep["overall"]["reentry_signal_count"] == 5
    assert rep["overall"]["max_drawdown_combined"] == pytest.approx(0.07, rel=1e-12)
    assert rep["overall"]["max_drawdown_combined"] != rep["by_symbol"]["EUR_USD"]["max_drawdown_ledger"]


def test_r1_spec_gap_4step_open_logic_and_reentry() -> None:
    from backtest_engine.matcher import match_signals

    ts = _make_ts(4, step_minutes=5)
    # SPEC-GAP-1=A / 2=B / 3=B:
    # Bar 1 enters long at ask_open=100.0 (SL=95.0, TP=101.0).
    # Bar 2 opens at bid_open=103.0 (gaps above TP=101.0), intraday bid_low=97.0.
    # Expect exit at 101.0 take_profit, hold_bars=1, exit_ts=ts[2], reentry_signal_count=1.
    q_tp_gap = {
        "bid_open": np.array([100.0, 99.9, 103.0, 100.0], dtype=np.float64),
        "bid_high": np.array([100.1, 100.5, 104.0, 100.5], dtype=np.float64),
        "bid_low": np.array([99.9, 99.5, 97.0, 99.5], dtype=np.float64),
        "bid_close": np.array([100.0, 100.2, 98.0, 100.0], dtype=np.float64),
        "ask_open": np.array([100.1, 100.0, 103.1, 100.1], dtype=np.float64),
        "ask_high": np.array([100.2, 100.6, 104.1, 100.6], dtype=np.float64),
        "ask_low": np.array([100.0, 99.6, 97.1, 99.6], dtype=np.float64),
        "ask_close": np.array([100.1, 100.3, 98.1, 100.1], dtype=np.float64),
    }
    t_tp, re_tp = match_signals(
        symbol="EUR_USD",
        ts=ts,
        **q_tp_gap,
        entry_sig=np.array([True, False, True, False], dtype=bool),
        exit_sig=np.array([False, True, False, False], dtype=bool),
        direction="long",
        stop_loss_pct=0.05,
        stop_is_system=False,
        take_profit_pct=0.01,
    )
    assert len(t_tp) == 1
    assert t_tp[0].exit_reason == "take_profit"
    assert t_tp[0].exit_price == pytest.approx(101.0, rel=1e-12)
    assert t_tp[0].hold_bars == 1
    assert t_tp[0].exit_ts == ts[2].to_pydatetime()
    assert re_tp == 1

    # Non-exit_sig holding bar open gap through SL (exact equality <=) does NOT increment hold_bars
    q_sl_gap = {
        "bid_open": np.array([100.0, 99.9, 98.0, 98.0], dtype=np.float64),
        "bid_high": np.array([100.1, 100.5, 98.5, 98.5], dtype=np.float64),
        "bid_low": np.array([99.9, 99.5, 97.5, 97.5], dtype=np.float64),
        "bid_close": np.array([100.0, 100.2, 98.2, 98.2], dtype=np.float64),
        "ask_open": np.array([100.1, 100.0, 98.1, 98.1], dtype=np.float64),
        "ask_high": np.array([100.2, 100.6, 98.6, 98.6], dtype=np.float64),
        "ask_low": np.array([100.0, 99.6, 97.6, 97.6], dtype=np.float64),
        "ask_close": np.array([100.1, 100.3, 98.3, 98.3], dtype=np.float64),
    }
    t_sl, re_sl = match_signals(
        symbol="EUR_USD",
        ts=ts,
        **q_sl_gap,
        entry_sig=np.array([True, False, True, False], dtype=bool),
        exit_sig=np.array([False, False, False, False], dtype=bool),
        direction="long",
        stop_loss_pct=0.02,
        stop_is_system=True,
    )
    assert len(t_sl) == 1
    assert t_sl[0].exit_reason == "system_stop"
    assert t_sl[0].exit_price == pytest.approx(98.0, rel=1e-12)
    assert t_sl[0].hold_bars == 1
    assert t_sl[0].exit_ts == ts[2].to_pydatetime()
    assert re_sl == 1


def test_r1_mutation_goldens_concurrency_null_short_e2e_and_signals(tmp_path: Path) -> None:
    import concurrent.futures
    import hashlib
    import json
    import os
    import subprocess
    import sys

    import duckdb
    import pandas as pd
    import yaml

    from backtest_engine.matcher import match_signals
    from backtest_engine.runner import run_train

    # Signals: col-to-col cross_above strict > and scalar cross_below >=
    a = np.array([1.0, 1.0, 2.0, 2.0, 1.0], dtype=np.float64)
    b = np.array([1.0, 1.0, 1.5, 2.0, 2.0], dtype=np.float64)
    assert evaluate_rule(CompareNode("cross_above", "a", right_column="b"), {"a": a, "b": b}).tolist() == [
        False, False, True, False, False
    ]
    assert evaluate_rule(CompareNode("cross_below", "a", right_value=2.0), {"a": a}).tolist() == [
        False, False, False, False, True
    ]

    # tz-aware ts converted to UTC (Australia/Sydney AEDT +11:00)
    ts_syd = pd.date_range("2024-01-01 11:00:00", periods=3, freq="5min", tz="Australia/Sydney")
    q_syd = _make_quotes(
        [1.0, 1.0, 1.01], [1.001, 1.002, 1.012], [0.999, 0.999, 1.008], [1.0, 1.001, 1.011], spread=0.001
    )
    tr_syd, _ = match_signals(
        symbol="EUR_USD",
        ts=ts_syd,
        **q_syd,
        entry_sig=np.array([True, False, False], dtype=bool),
        exit_sig=np.array([False, True, False], dtype=bool),
        direction="long",
    )
    assert tr_syd[0].entry_ts.hour == 0 and tr_syd[0].entry_ts.minute == 5
    assert tr_syd[0].entry_ts.tzinfo is None

    # Same-island same-iter concurrency: open("x") guarantees exactly 1 winner
    env = _setup_stage3c_env(tmp_path / "conc")
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(
                run_train,
                direction="demo_dir",
                run_id="r1",
                strategy="strat_a.yaml",
                iter_num=0,
                hypothesis=f"race {i}",
                config_path=env["cfg"],
                workspace_root=env["ws_root"],
            )
            for i in range(4)
        ]
        results = [f.result()[0] for f in futs]
    assert results.count(0) == 1
    assert results.count(1) == 3

    # NULL warm-up + unordered rows + 1h short-only + stop_is_system=False + 17 keys + sha256[:12] + CLI
    env_s = _setup_stage3c_env(tmp_path / "short_1h")
    p1 = (env_s["wide_dir"] / "t1_short.parquet").as_posix()
    con = duckdb.connect(":memory:")
    try:
        con.execute(
            """
            CREATE TABLE d1 (
                symbol VARCHAR, ts TIMESTAMP,
                bid_open DOUBLE, bid_high DOUBLE, bid_low DOUBLE, bid_close DOUBLE,
                ask_open DOUBLE, ask_high DOUBLE, ask_low DOUBLE, ask_close DOUBLE,
                rsi_12 DOUBLE
            )
            """
        )
        # Intentionally inserted out of order, with NULL warm-up on bar 0
        con.executemany(
            "INSERT INTO d1 VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("EUR_USD", "2024-01-01 02:00:00", 0.99, 1.00, 0.985, 0.995, 0.991, 1.001, 0.986, 0.996, 80.0),
                ("EUR_USD", "2024-01-01 00:00:00", 1.00, 1.01, 0.995, 1.00, 1.001, 1.011, 0.996, 1.001, None),
                ("EUR_USD", "2024-01-01 01:00:00", 1.00, 1.01, 0.995, 1.00, 1.001, 1.011, 0.996, 1.001, 80.0),
            ],
        )
        con.execute(f"COPY d1 TO '{p1}' (FORMAT PARQUET)")
    finally:
        con.close()

    db_con = duckdb.connect(str(env_s["duck_dir"] / "train.duckdb"))
    try:
        db_con.execute(f"CREATE OR REPLACE VIEW features_1h AS SELECT * FROM read_parquet('{p1}')")
    finally:
        db_con.close()

    strat_text = _base_yaml(
        strategy_id="strat_short_1h",
        timeframe="1h",
        extra_top="stop_loss_pct: 0.02\n",
        long_block="",
        short_block=(
            "short:\n"
            "  entry:\n"
            "    greater: [rsi_12, 70.0]\n"
            "  exit:\n"
            "    less: [rsi_12, 30.0]\n"
        ),
    )
    env_s["strat_path"].write_text(strat_text, encoding="utf-8", newline="\n")
    expected_sha12 = hashlib.sha256(env_s["strat_path"].read_bytes()).hexdigest()[:12]

    rc_sh, out_sh = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="short 1h null test",
        config_path=env_s["cfg"],
        workspace_root=env_s["ws_root"],
    )
    assert rc_sh == 0, out_sh
    r1_s = env_s["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1"
    rep_s = yaml.safe_load((r1_s / "reports" / "iter_0000.yaml").read_text(encoding="utf-8"))
    assert rep_s["actual_start_ts"] == "2024-01-01T00:00:00"
    assert rep_s["actual_end_ts"] == "2024-01-01T02:00:00"
    assert rep_s["overall"]["trade_count"] == 1
    assert rep_s["overall"]["exit_reasons"]["eod_close"] == 1
    assert rep_s["overall"]["total_return_sum"] == pytest.approx(
        (0.99 - 0.996) / 0.99, rel=1e-12, abs=0.0
    )
    assert rep_s["by_direction"]["long"] is None
    assert rep_s["by_direction"]["short"]["trade_count"] == 1

    row_s = json.loads((r1_s / "trials.jsonl").read_text(encoding="utf-8").strip())
    assert len(row_s) == 17
    assert row_s["directions"] == ["short"]
    assert row_s["strategy_sha256"] == expected_sha12

    # Dedicated NULL warm-up guard: bar 0 rsi_12=None, remaining bars rsi_12=50.0, entry < 30.0 -> 0 trades
    env_n = _setup_stage3c_env(tmp_path / "null_warmup")
    p_n = (env_n["wide_dir"] / "t1_null.parquet").as_posix()
    con_n = duckdb.connect(":memory:")
    try:
        con_n.execute(
            """
            CREATE TABLE dn (
                symbol VARCHAR, ts TIMESTAMP,
                bid_open DOUBLE, bid_high DOUBLE, bid_low DOUBLE, bid_close DOUBLE,
                ask_open DOUBLE, ask_high DOUBLE, ask_low DOUBLE, ask_close DOUBLE,
                rsi_12 DOUBLE
            )
            """
        )
        con_n.executemany(
            "INSERT INTO dn VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                ("EUR_USD", "2024-01-01 00:00:00", 1.00, 1.01, 0.995, 1.00, 1.001, 1.011, 0.996, 1.001, None),
                ("EUR_USD", "2024-01-01 01:00:00", 1.00, 1.01, 0.995, 1.00, 1.001, 1.011, 0.996, 1.001, 50.0),
                ("EUR_USD", "2024-01-01 02:00:00", 0.99, 1.00, 0.985, 0.995, 0.991, 1.001, 0.986, 0.996, 50.0),
            ],
        )
        con_n.execute(f"COPY dn TO '{p_n}' (FORMAT PARQUET)")
    finally:
        con_n.close()
    db_con_n = duckdb.connect(str(env_n["duck_dir"] / "train.duckdb"))
    try:
        db_con_n.execute(f"CREATE OR REPLACE VIEW features_1h AS SELECT * FROM read_parquet('{p_n}')")
    finally:
        db_con_n.close()
    env_n["strat_path"].write_text(
        _base_yaml(
            strategy_id="strat_null_warmup",
            timeframe="1h",
            extra_top="stop_loss_pct: 0.02\n",
            long_block=(
                "long:\n"
                "  entry:\n"
                "    less: [rsi_12, 30.0]\n"
                "  exit:\n"
                "    greater: [rsi_12, 70.0]\n"
            ),
            short_block="",
        ),
        encoding="utf-8",
        newline="\n",
    )
    rc_n, out_n = run_train(
        direction="demo_dir",
        run_id="r1",
        strategy="strat_a.yaml",
        iter_num=0,
        hypothesis="null warmup zero trades",
        config_path=env_n["cfg"],
        workspace_root=env_n["ws_root"],
    )
    assert rc_n == 0, out_n
    r1_n = env_n["ws_root"] / "strategy_search" / "directions" / "demo_dir" / "r1"
    rep_n = yaml.safe_load((r1_n / "reports" / "iter_0000.yaml").read_text(encoding="utf-8"))
    assert rep_n["overall"]["trade_count"] == 0

    # Subprocess CLI rc == 0 smoke check on real module
    env_cli = _setup_stage3c_env(tmp_path / "cli_ok")
    repo_root = Path(__file__).resolve().parent.parent
    ws_root_repr = repr(str(env_cli["ws_root"]))
    cli_script = (
        "from pathlib import Path; "
        "import backtest_engine.runner as r; "
        f"r.REPO_ROOT = Path({ws_root_repr}); "
        "raise SystemExit(r.main(["
        "'run-train', '--direction', 'demo_dir', '--run', 'r1', "
        "'--strategy', 'strat_a.yaml', '--iter', '0', '--hypothesis', 'cli smoke'"
        "]))"
    )
    sub_env = {**os.environ, "QUANT_CONFIG": str(env_cli["cfg"])}
    res_cli = subprocess.run(
        [sys.executable, "-c", cli_script],
        env=sub_env,
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert res_cli.returncode == 0, f"stdout={res_cli.stdout!r} stderr={res_cli.stderr!r}"
    cli_payload = json.loads(res_cli.stdout.strip())
    assert cli_payload["status"] == "ok"
    assert cli_payload["trade_count"] >= 1



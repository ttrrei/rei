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

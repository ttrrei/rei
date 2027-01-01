"""Pure C02 trade statistics and report section aggregator for Layer 2."""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence

import numpy as np

from backtest_engine.matcher import EXIT_REASONS, TradeRecord

EXIT_REASON_KEYS: tuple[str, ...] = EXIT_REASONS


def _norm_zero(val: float) -> float:
    return 0.0 if val == 0.0 else float(val)


def _sort_trades(trades: Sequence[TradeRecord]) -> list[TradeRecord]:
    return sorted(trades, key=lambda t: (t.exit_ts, t.symbol, t.direction))


def _extract_returns(sorted_trades: Sequence[TradeRecord]) -> np.ndarray:
    r = np.array([_norm_zero(float(t.raw_return)) for t in sorted_trades], dtype=np.float64)
    if r.shape[0] > 0 and not bool(np.all(np.isfinite(r))):
        raise ValueError("trade raw_return values must all be finite")
    return r


def _core_stats(r: np.ndarray) -> dict[str, object]:
    n = int(r.shape[0])
    if n == 0:
        return {
            "trade_count": 0,
            "win_rate": None,
            "total_return_sum": None,
            "profit_factor": None,
            "sharpe": None,
            "max_drawdown_ledger": None,
        }

    with np.errstate(over="ignore", invalid="ignore"):
        raw_total_sum = float(np.sum(r))
        pos_sum = float(np.sum(r[r > 0.0]))
        neg_sum = float(-np.sum(r[r < 0.0]))
        cum = np.cumsum(r)
    total_sum: float | None = _norm_zero(raw_total_sum) if math.isfinite(raw_total_sum) else None
    win_rate = _norm_zero(float(np.sum(r > 0.0)) / n)

    profit_factor: float | None
    if not math.isfinite(pos_sum) or not math.isfinite(neg_sum):
        profit_factor = None
    elif pos_sum == 0.0 and neg_sum == 0.0:
        profit_factor = None
    elif neg_sum == 0.0 and pos_sum > 0.0:
        profit_factor = 999.0
    elif pos_sum == 0.0 and neg_sum > 0.0:
        profit_factor = 0.0
    else:
        pf_val = pos_sum / neg_sum
        profit_factor = _norm_zero(pf_val) if math.isfinite(pf_val) else None

    sharpe: float | None
    if n < 2 or bool(np.all(r == r[0])):
        sharpe = None
    else:
        with np.errstate(over="ignore", invalid="ignore"):
            std = float(np.std(r, ddof=1))
            mean_r = float(np.mean(r))
        if std == 0.0 or not math.isfinite(std) or not math.isfinite(mean_r):
            sharpe = None
        else:
            sr_val = mean_r / std
            sharpe = _norm_zero(sr_val) if math.isfinite(sr_val) else None

    max_dd: float | None
    if not bool(np.all(np.isfinite(cum))):
        max_dd = None
    else:
        with np.errstate(over="ignore", invalid="ignore"):
            peak = np.maximum(0.0, np.maximum.accumulate(cum))
            dd_val = float(np.max(peak - cum))
        max_dd = _norm_zero(dd_val) if math.isfinite(dd_val) else None

    return {
        "trade_count": n,
        "win_rate": win_rate,
        "total_return_sum": total_sum,
        "profit_factor": profit_factor,
        "sharpe": sharpe,
        "max_drawdown_ledger": max_dd,
    }


def _count_exit_reasons(sorted_trades: Sequence[TradeRecord]) -> dict[str, int]:
    counts: dict[str, int] = {k: 0 for k in EXIT_REASON_KEYS}
    for t in sorted_trades:
        if t.exit_reason not in counts:
            raise ValueError(f"unknown exit_reason: {t.exit_reason!r}")
        counts[t.exit_reason] += 1
    assert sum(counts.values()) == len(sorted_trades)
    return counts


def summarize_trades(
    trades: Sequence[TradeRecord],
    *,
    reentry_signal_count: int = 0,
) -> dict[str, object]:
    """Compute the 12 metric fields plus 6-key exit_reasons for an overall or direction block."""
    sorted_trades = _sort_trades(trades)
    r = _extract_returns(sorted_trades)
    exit_reasons = _count_exit_reasons(sorted_trades)
    n = int(r.shape[0])

    if n == 0:
        return {
            "trade_count": 0,
            "win_rate": None,
            "total_return_sum": None,
            "total_return_compound": None,
            "avg_return": None,
            "geo_mean_return": None,
            "profit_factor": None,
            "sharpe": None,
            "max_drawdown_ledger": None,
            "max_drawdown_combined": None,
            "avg_hold_bars": None,
            "reentry_signal_count": 0,
            "exit_reasons": exit_reasons,
        }

    core = _core_stats(r)

    total_return_compound: float | None
    geo_mean_return: float | None
    if bool(np.any(1.0 + r <= 0.0)):
        total_return_compound = -1.0
        geo_mean_return = None
    else:
        log_sum = float(np.sum(np.log1p(r)))
        if not math.isfinite(log_sum) or log_sum > 709.0:
            total_return_compound = None
            geo_mean_return = None
        else:
            total_return_compound = _norm_zero(float(math.expm1(log_sum)))
            geo_mean_return = _norm_zero(float(math.expm1(log_sum / n)))

    with np.errstate(over="ignore", invalid="ignore"):
        raw_avg = float(np.mean(r))
    avg_return: float | None = _norm_zero(raw_avg) if math.isfinite(raw_avg) else None
    avg_hold_bars = _norm_zero(float(sum(t.hold_bars for t in sorted_trades)) / n)
    max_dd = core["max_drawdown_ledger"]

    return {
        "trade_count": core["trade_count"],
        "win_rate": core["win_rate"],
        "total_return_sum": core["total_return_sum"],
        "total_return_compound": total_return_compound,
        "avg_return": avg_return,
        "geo_mean_return": geo_mean_return,
        "profit_factor": core["profit_factor"],
        "sharpe": core["sharpe"],
        "max_drawdown_ledger": max_dd,
        "max_drawdown_combined": max_dd,
        "avg_hold_bars": avg_hold_bars,
        "reentry_signal_count": int(reentry_signal_count),
        "exit_reasons": exit_reasons,
    }


def compute_report_metrics(
    trades: Sequence[TradeRecord],
    *,
    symbols: Sequence[str],
    enabled_directions: Sequence[str],
    reentry_by_direction: Mapping[str, int] | None = None,
) -> dict[str, object]:
    """Compute overall, by_direction, by_year, and by_symbol report sections."""
    sorted_trades = _sort_trades(trades)
    enabled_set = set(enabled_directions)
    re_map = reentry_by_direction or {}

    total_reentry = sum(int(re_map.get(d, 0)) for d in ("long", "short") if d in enabled_set)
    overall = summarize_trades(sorted_trades, reentry_signal_count=total_reentry)

    by_direction: dict[str, dict[str, object] | None] = {}
    for d in ("long", "short"):
        if d not in enabled_set:
            by_direction[d] = None
        else:
            d_trades = [t for t in sorted_trades if t.direction == d]
            by_direction[d] = summarize_trades(
                d_trades,
                reentry_signal_count=int(re_map.get(d, 0)),
            )

    years_map: dict[str, list[TradeRecord]] = {}
    for t in sorted_trades:
        yr = str(t.exit_ts.year)
        years_map.setdefault(yr, []).append(t)
    by_year: dict[str, dict[str, object]] = {}
    for yr in sorted(years_map.keys()):
        yr_r = _extract_returns(years_map[yr])
        by_year[yr] = _core_stats(yr_r)

    by_symbol: dict[str, dict[str, object]] = {}
    for sym in symbols:
        sym_trades = [t for t in sorted_trades if t.symbol == sym]
        sym_r = _extract_returns(sym_trades)
        stats = _core_stats(sym_r)
        if not sym_trades:
            stats["stop_hit_rate"] = None
        else:
            counts = _count_exit_reasons(sym_trades)
            stats["stop_hit_rate"] = _norm_zero(
                float(counts["stop_loss"] + counts["system_stop"]) / len(sym_trades)
            )
        by_symbol[sym] = stats

    return {
        "overall": overall,
        "by_direction": by_direction,
        "by_year": by_year,
        "by_symbol": by_symbol,
    }

"""Single-function integer-cursor spread_only matcher for Layer 2 (no Order/Position/Account classes)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

EXIT_REASONS: tuple[str, ...] = (
    "system_stop",
    "stop_loss",
    "take_profit",
    "max_hold_bars",
    "exit_sig",
    "eod_close",
)

TIMEFRAME_US: dict[str, int] = {
    "5m": 300_000_000,
    "1h": 3_600_000_000,
}

_EPOCH_UTC_NAIVE = datetime(1970, 1, 1)


@dataclass(frozen=True)
class TradeRecord:
    symbol: str
    direction: str
    entry_ts: datetime
    exit_ts: datetime
    entry_price: float
    exit_price: float
    raw_return: float
    hold_bars: int
    exit_reason: str


def _us_to_naive_utc(us: int) -> datetime:
    return _EPOCH_UTC_NAIVE + timedelta(microseconds=int(us))


def _norm_zero(val: float) -> float:
    return 0.0 if val == 0.0 else float(val)


def _validate_quote_array(name: str, arr: np.ndarray, expected_len: int) -> None:
    if not isinstance(arr, np.ndarray):
        raise ValueError(f"{name} must be a numpy.ndarray")
    if arr.ndim != 1:
        raise ValueError(f"{name} must be 1D, got ndim={arr.ndim}")
    if arr.dtype != np.dtype(np.float64):
        raise ValueError(f"{name} must have dtype float64, got {arr.dtype}")
    if int(arr.shape[0]) != expected_len:
        raise ValueError(f"{name} length mismatch: expected {expected_len}, got {int(arr.shape[0])}")
    if expected_len > 0:
        if not bool(np.all(np.isfinite(arr))):
            raise ValueError(f"{name} must contain only finite values")
        if not bool(np.all(arr > 0.0)):
            raise ValueError(f"{name} must contain only positive values")


def _validate_bool_array(name: str, arr: np.ndarray, expected_len: int) -> None:
    if not isinstance(arr, np.ndarray):
        raise ValueError(f"{name} must be a numpy.ndarray")
    if arr.ndim != 1:
        raise ValueError(f"{name} must be 1D, got ndim={arr.ndim}")
    if arr.dtype != np.dtype(bool):
        raise ValueError(f"{name} must have dtype bool, got {arr.dtype}")
    if int(arr.shape[0]) != expected_len:
        raise ValueError(f"{name} length mismatch: expected {expected_len}, got {int(arr.shape[0])}")


def _validate_ohlc(name: str, o: np.ndarray, h: np.ndarray, low: np.ndarray, c: np.ndarray) -> None:
    if o.shape[0] == 0:
        return
    if not bool(np.all(h >= np.maximum(o, c))):
        raise ValueError(f"{name} OHLC violation: high < max(open, close)")
    if not bool(np.all(low <= np.minimum(o, c))):
        raise ValueError(f"{name} OHLC violation: low > min(open, close)")


def match_signals(
    *,
    symbol: str,
    ts: object,
    bid_open: np.ndarray,
    bid_high: np.ndarray,
    bid_low: np.ndarray,
    bid_close: np.ndarray,
    ask_open: np.ndarray,
    ask_high: np.ndarray,
    ask_low: np.ndarray,
    ask_close: np.ndarray,
    entry_sig: np.ndarray,
    exit_sig: np.ndarray,
    direction: str,
    timeframe: str = "5m",
    stop_loss_pct: float = 0.02,
    stop_is_system: bool = True,
    take_profit_pct: float | None = None,
    max_hold_bars: int | None = None,
) -> tuple[list[TradeRecord], int]:
    """Run deterministic spread_only matching for one symbol and one direction."""
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-empty string")
    if direction not in ("long", "short"):
        raise ValueError(f"direction must be 'long' or 'short', got {direction!r}")
    if timeframe not in TIMEFRAME_US:
        raise ValueError(f"timeframe must be one of {sorted(TIMEFRAME_US)}, got {timeframe!r}")
    if isinstance(stop_loss_pct, bool) or not isinstance(stop_loss_pct, (int, float)):
        raise ValueError("stop_loss_pct must be a finite positive number")
    sl_pct = float(stop_loss_pct)
    if not np.isfinite(sl_pct) or sl_pct <= 0.0:
        raise ValueError("stop_loss_pct must be a finite positive number")

    tp_pct: float | None = None
    if take_profit_pct is not None:
        if isinstance(take_profit_pct, bool) or not isinstance(take_profit_pct, (int, float)):
            raise ValueError("take_profit_pct must be None or a finite positive number")
        tp_val = float(take_profit_pct)
        if not np.isfinite(tp_val) or tp_val <= 0.0:
            raise ValueError("take_profit_pct must be None or a finite positive number")
        tp_pct = tp_val

    if max_hold_bars is not None:
        if isinstance(max_hold_bars, bool) or type(max_hold_bars) is not int or max_hold_bars <= 0:
            raise ValueError("max_hold_bars must be None or a positive int")

    dti = pd.DatetimeIndex(ts)
    if dti.tz is not None:
        dti = dti.tz_convert("UTC").tz_localize(None)
    if bool(dti.isna().any()):
        raise ValueError("ts must not contain NaT values")
    ts_us = dti.as_unit("us").asi8
    n = int(ts_us.shape[0])
    if n >= 2 and not bool(np.all(ts_us[1:] > ts_us[:-1])):
        raise ValueError("ts must be strictly increasing and unique")

    _validate_quote_array("bid_open", bid_open, n)
    _validate_quote_array("bid_high", bid_high, n)
    _validate_quote_array("bid_low", bid_low, n)
    _validate_quote_array("bid_close", bid_close, n)
    _validate_quote_array("ask_open", ask_open, n)
    _validate_quote_array("ask_high", ask_high, n)
    _validate_quote_array("ask_low", ask_low, n)
    _validate_quote_array("ask_close", ask_close, n)

    if n > 0:
        if not bool(np.all(ask_open >= bid_open)):
            raise ValueError("ask_open must be >= bid_open")
        if not bool(np.all(ask_close >= bid_close)):
            raise ValueError("ask_close must be >= bid_close")
    _validate_ohlc("bid", bid_open, bid_high, bid_low, bid_close)
    _validate_ohlc("ask", ask_open, ask_high, ask_low, ask_close)

    _validate_bool_array("entry_sig", entry_sig, n)
    _validate_bool_array("exit_sig", exit_sig, n)

    if n < 2:
        return [], 0

    is_long = direction == "long"
    tf_us = TIMEFRAME_US[timeframe]
    sl_reason = "system_stop" if stop_is_system else "stop_loss"
    has_tp = tp_pct is not None
    tp_mult = tp_pct if tp_pct is not None else 0.0

    trades: list[TradeRecord] = []
    in_pos = False
    pending_entry = False
    pending_exit_sig = False
    entry_ts_us = 0
    entry_price = 0.0
    p_sl = 0.0
    p_tp = 0.0
    hold_bars = 0
    reentry_signal_count = 0

    for t in range(n):
        exited = False
        exit_price = 0.0
        exit_ts_us = 0
        reason = ""

        if not in_pos and pending_entry:
            in_pos = True
            pending_entry = False
            pending_exit_sig = False
            hold_bars = 1
            entry_ts_us = int(ts_us[t])
            if is_long:
                entry_price = float(ask_open[t])
                p_sl = entry_price * (1.0 - sl_pct)
                p_tp = entry_price * (1.0 + tp_mult)
                if bid_low[t] <= p_sl:
                    exit_price = min(float(bid_open[t]), p_sl)
                    exit_ts_us = int(ts_us[t])
                    reason = sl_reason
                    exited = True
                elif has_tp and bid_high[t] >= p_tp:
                    exit_price = p_tp
                    exit_ts_us = int(ts_us[t])
                    reason = "take_profit"
                    exited = True
            else:
                entry_price = float(bid_open[t])
                p_sl = entry_price * (1.0 + sl_pct)
                p_tp = entry_price * (1.0 - tp_mult)
                if ask_high[t] >= p_sl:
                    exit_price = max(float(ask_open[t]), p_sl)
                    exit_ts_us = int(ts_us[t])
                    reason = sl_reason
                    exited = True
                elif has_tp and ask_low[t] <= p_tp:
                    exit_price = p_tp
                    exit_ts_us = int(ts_us[t])
                    reason = "take_profit"
                    exited = True
        elif in_pos:
            if is_long:
                if bid_open[t] <= p_sl:
                    exit_price = min(float(bid_open[t]), p_sl)
                    exit_ts_us = int(ts_us[t])
                    reason = sl_reason
                    exited = True
                elif has_tp and bid_open[t] >= p_tp:
                    exit_price = p_tp
                    exit_ts_us = int(ts_us[t])
                    reason = "take_profit"
                    exited = True
                elif pending_exit_sig:
                    exit_price = float(bid_open[t])
                    exit_ts_us = int(ts_us[t])
                    reason = "exit_sig"
                    exited = True
            else:
                if ask_open[t] >= p_sl:
                    exit_price = max(float(ask_open[t]), p_sl)
                    exit_ts_us = int(ts_us[t])
                    reason = sl_reason
                    exited = True
                elif has_tp and ask_open[t] <= p_tp:
                    exit_price = p_tp
                    exit_ts_us = int(ts_us[t])
                    reason = "take_profit"
                    exited = True
                elif pending_exit_sig:
                    exit_price = float(ask_open[t])
                    exit_ts_us = int(ts_us[t])
                    reason = "exit_sig"
                    exited = True

            if not exited:
                hold_bars += 1
                if is_long:
                    if bid_low[t] <= p_sl:
                        exit_price = min(float(bid_open[t]), p_sl)
                        exit_ts_us = int(ts_us[t])
                        reason = sl_reason
                        exited = True
                    elif has_tp and bid_high[t] >= p_tp:
                        exit_price = p_tp
                        exit_ts_us = int(ts_us[t])
                        reason = "take_profit"
                        exited = True
                else:
                    if ask_high[t] >= p_sl:
                        exit_price = max(float(ask_open[t]), p_sl)
                        exit_ts_us = int(ts_us[t])
                        reason = sl_reason
                        exited = True
                    elif has_tp and ask_low[t] <= p_tp:
                        exit_price = p_tp
                        exit_ts_us = int(ts_us[t])
                        reason = "take_profit"
                        exited = True

        if in_pos and not exited:
            if max_hold_bars is not None and hold_bars >= max_hold_bars:
                exit_price = float(bid_close[t]) if is_long else float(ask_close[t])
                exit_ts_us = int(ts_us[t]) + tf_us
                reason = "max_hold_bars"
                exited = True
            elif t == n - 1:
                exit_price = float(bid_close[t]) if is_long else float(ask_close[t])
                exit_ts_us = int(ts_us[t]) + tf_us
                reason = "eod_close"
                exited = True
            else:
                pending_exit_sig = bool(exit_sig[t])

        if exited:
            raw_ret = (
                (exit_price - entry_price) / entry_price
                if is_long
                else (entry_price - exit_price) / entry_price
            )
            trades.append(
                TradeRecord(
                    symbol=symbol,
                    direction=direction,
                    entry_ts=_us_to_naive_utc(entry_ts_us),
                    exit_ts=_us_to_naive_utc(exit_ts_us),
                    entry_price=entry_price,
                    exit_price=exit_price,
                    raw_return=_norm_zero(raw_ret),
                    hold_bars=hold_bars,
                    exit_reason=reason,
                )
            )
            in_pos = False
            pending_entry = False
            pending_exit_sig = False
            hold_bars = 0
            if reason != "eod_close" and bool(entry_sig[t]):
                reentry_signal_count += 1
            assert not (exited and pending_entry)
        elif not in_pos:
            pending_entry = bool(entry_sig[t])

    return trades, reentry_signal_count

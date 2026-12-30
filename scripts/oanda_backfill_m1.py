"""Backfill the Layer 1 raw 1-minute gap from the OANDA v20 REST API.

Manual ops script that lives in scripts/ (outside the three frozen layers),
next to convert_csv_zip_to_raw_parquet.py.

The v1 vendor archive (code name "moneta", the same OANDA source) holds one
flat CSV per symbol with the layout:

    ts,m_o,m_h,m_l,m_c,a_o,a_h,a_l,a_c,b_o,b_h,b_l,b_c,volume

This script pulls the missing tail straight from OANDA and writes it back in
the same vendor layout, so the frozen raw schema and the rest of Layer 1 stay
untouched.

Three stages:

fetch
    Resolve the credentials, discover the tradable OANDA instruments, map the
    vendor symbols onto them, then page forward through the account scoped M1
    candles endpoint until the target time.  Only complete candles with real
    mid, bid and ask quotes are kept; no quote is ever synthesised.  The
    output per symbol is a vendor-layout CSV plus a ZIP with the same member
    layout as the vendor archive, plus a JSON summary.

merge
    Upsert the fetched rows into the raw Parquet files (one file per symbol,
    frozen 15-column schema, strictly increasing ts, unique (symbol, ts)).  On
    an overlapping timestamp the pre-existing base row wins unless
    --prefer-backfill is given.  When a raw Parquet file is missing it is
    rebuilt straight from the vendor CSV in the same pass.

package
    Write the full history as one CSV per symbol and pack it into one archive.

Notes:
* The schema constants and the SQL helpers are reused from
  convert_csv_zip_to_raw_parquet.py (loaded by path) so the backfill can never
  drift from the vendor layout.
* Credentials are read from --api-key / --account-id, from --env-file or from
  OANDA_API_KEY / OANDA_ACCOUNT_ID.  They are never written to disk, never
  printed and never committed.
* Only the OANDA API key is a secret; the account id is an identifier and is
  recorded (masked) in the summary files.
"""

from __future__ import annotations

import argparse
import heapq
import importlib.util
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import duckdb

SCRIPTS_DIR = Path(__file__).resolve().parent

PRACTICE_URL = "https://api-fxpractice.oanda.com"
LIVE_URL = "https://api-fxtrade.oanda.com"

VENDOR_HEADER = "ts,m_o,m_h,m_l,m_c,a_o,a_h,a_l,a_c,b_o,b_h,b_l,b_c,volume"
PRICE_DECIMALS = 9
DEFAULT_COUNT = 5000
MIN_COUNT = 100
DEFAULT_MAX_RPS = 5.0
DEFAULT_TIMEOUT = 60.0
DEFAULT_RETRIES = 4
MAX_RETRY_AFTER_S = 60.0
MAX_BACKOFF_S = 30.0
REQUIRED_PRICE = "MBA"
DEFAULT_MEMORY_LIMIT = "8GB"
DEFAULT_THREADS = 4

SYMBOL_RE = re.compile(r"[A-Za-z0-9_.-]{1,64}")
WINDOWS_RESERVED_NAMES: frozenset[str] = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{index}" for index in range(1, 10)}
    | {f"lpt{index}" for index in range(1, 10)}
)

ALIAS_CANDIDATES: dict[str, tuple[str, ...]] = {
    "AUD_USD": ("AUD_USD",),
    "BCO_USD": ("BCO_USD", "BRENT_CRUDE_USD", "XBR_USD"),
    "BTC_USD": ("BTC_USD",),
    "CN50_USD": ("CN50_USD", "CN50_CNH", "CHINA_A50_USD"),
    "DE30_EUR": ("DE30_EUR", "DE30EUR", "GER30_EUR"),
    "ETH_USD": ("ETH_USD",),
    "EUR_USD": ("EUR_USD",),
    "GBP_USD": ("GBP_USD",),
    "HK33_HKD": ("HK33_HKD", "HK33HKD", "HSI_HKD"),
    "JP225_USD": ("JP225_USD", "JP225USD", "NIKKEI225_USD"),
    "NAS100_USD": ("NAS100_USD", "NAS100USD", "NASDAQ100_USD"),
    "NZD_USD": ("NZD_USD",),
    "SPX500_USD": ("SPX500_USD", "SPX500USD", "SPX_USD"),
    "UK100_GBP": ("UK100_GBP", "UK100GBP", "FTSE100_GBP"),
    "US30_USD": ("US30_USD", "US30USD", "DJ30_USD"),
    "USD_CAD": ("USD_CAD",),
    "USD_CHF": ("USD_CHF",),
    "USD_JPY": ("USD_JPY",),
    "WTICO_USD": ("WTICO_USD", "WTI_CRUDE_USD", "OIL_USD"),
    "XAG_USD": ("XAG_USD",),
    "XAU_USD": ("XAU_USD",),
}

_OHLC_KEYS: dict[str, tuple[str, ...]] = {
    "mid": ("open", "high", "low", "close"),
    "bid": ("bidOpen", "bidHigh", "bidLow", "bidClose"),
    "ask": ("askOpen", "askHigh", "askLow", "askClose"),
}
_SHORT_OHLC: tuple[str, ...] = ("o", "h", "l", "c")

_FRACTION_RE = re.compile(r"[.,](\d+)")
_VENDOR_TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2}$")
_COUNT_TOKEN_RE = re.compile(r"\bcount\b", re.IGNORECASE)
_LIMIT_TOKEN_RE = re.compile(
    r"(exceed|greater than|less than|too large|too many|too high|maximum|max value|not allowed|out of range|invalid)",
    re.IGNORECASE,
)


class BackfillError(RuntimeError):
    """Raised when the backfill cannot continue."""


class OandaError(BackfillError):
    """Raised when the OANDA API refuses or fails a request."""


class AuthError(OandaError):
    """Raised when the OANDA credentials are rejected."""


class PageSizeError(OandaError):
    """Raised when OANDA rejects the requested page size (count parameter)."""


class _Redactor:
    """Masks secret values in every message, log line and summary document."""

    def __init__(self, *secrets: str) -> None:
        self._secrets = tuple(secret for secret in secrets if secret)

    def __call__(self, text: str) -> str:
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, "<REDACTED>")
        return text


_REDACTOR = _Redactor()


def _redact(text: str) -> str:
    """Mask every registered secret in one text."""
    return _REDACTOR(text)


def _register_secret(secret: str) -> None:
    """Remember one secret so that it is masked everywhere from now on."""
    global _REDACTOR
    _REDACTOR = _Redactor(secret)


@dataclass(frozen=True)
class Credentials:
    """OANDA credentials and the resolved REST base URL."""

    api_key: str
    account_id: str
    base_url: str


@dataclass(frozen=True)
class InstrumentInfo:
    """One entry of the OANDA instrument catalogue."""

    name: str
    granularities: tuple[str, ...]
    tradeable: bool


@dataclass(frozen=True)
class Candle:
    """One M1 candle in naive UTC with real mid, bid and ask quotes."""

    ts: datetime
    mid: tuple[float, float, float, float]
    bid: tuple[float, float, float, float]
    ask: tuple[float, float, float, float]
    volume: int


@dataclass
class SymbolPlan:
    """What will be done for one vendor symbol."""

    symbol: str
    instrument: str | None = None
    start: datetime | None = None
    end: datetime | None = None
    status: str = "pending"
    detail: str = ""


# --------------------------------------------------------------------------- #
# shared helpers
# --------------------------------------------------------------------------- #


def _quote_literal(value: str) -> str:
    """Single-quote a SQL string literal (DuckDB does not treat backslash as an escape)."""
    if "\x00" in value:
        raise BackfillError("SQL literal must not contain NUL byte")
    return "'" + value.replace("'", "''") + "'"


def _abs_posix(path: Path) -> str:
    """Render one path as an absolute POSIX-style string for a SQL literal."""
    return Path(os.path.abspath(str(path))).as_posix()


def _reject_symlink_or_junction(path: Path, label: str) -> None:
    """Reject symlinks and NTFS junctions on a path or any of its ancestor directories."""
    abs_path = Path(os.path.abspath(str(path)))
    for candidate in (abs_path, *abs_path.parents):
        if candidate.is_symlink():
            raise BackfillError(f"{label} must not be or traverse a symlink")
        if candidate.is_junction():
            raise BackfillError(f"{label} must not be or traverse an NTFS junction")


def _check_symbol(symbol: str) -> None:
    """Reject a symbol that is malformed or a reserved Windows device name."""
    if SYMBOL_RE.fullmatch(symbol) is None:
        raise BackfillError(f"invalid symbol name: {symbol!r}")
    if symbol.lower() in WINDOWS_RESERVED_NAMES:
        raise BackfillError(f"symbol is a reserved Windows device name: {symbol!r}")


def _sleep(seconds: float) -> None:
    """Sleep helper (indirection so that the tests can observe the backoff)."""
    time.sleep(seconds)


def _urlopen(request: urllib.request.Request, timeout: float) -> Any:
    """Open one HTTP request (indirection so that the tests can stub the network)."""
    return urllib.request.urlopen(request, timeout=timeout)


def _load_vendor_module() -> ModuleType:
    """Load convert_csv_zip_to_raw_parquet.py by path (sibling ops script)."""
    path = SCRIPTS_DIR / "convert_csv_zip_to_raw_parquet.py"
    _reject_symlink_or_junction(path, "vendor conversion module")
    if not path.is_file():
        raise BackfillError(f"vendor conversion module not found: {path}")
    spec = importlib.util.spec_from_file_location("rei_convert_csv_zip_to_raw_parquet", path)
    if spec is None or spec.loader is None:
        raise BackfillError(f"cannot load vendor conversion module: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    for attribute in ("RAW_COLUMNS", "validate_raw_file", "_raw_select_sql", "_vendor_columns_sql"):
        if not hasattr(module, attribute):
            raise BackfillError(f"vendor conversion module lacks {attribute}")
    return module


# --------------------------------------------------------------------------- #
# credentials
# --------------------------------------------------------------------------- #


def _read_env_file(path: Path) -> dict[str, str]:
    """Parse a KEY=VALUE env file.

    Blank lines and comment lines are ignored, an "export " prefix is accepted
    and a malformed line is reported explicitly.  Only the line number is
    echoed, never the value.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise BackfillError(f"env file cannot be read: {type(exc).__name__}") from None
    out: dict[str, str] = {}
    for number, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            raise BackfillError(f"env file line {number} is malformed (expected KEY=VALUE)")
        key, value = line.split("=", 1)
        key = key.strip()
        if not key:
            raise BackfillError(f"env file line {number} has an empty key")
        out[key] = value.strip().strip('"').strip("'")
    return out


def _credential_value(explicit: str | None, env_file: dict[str, str], name: str) -> str:
    """Resolve one credential: explicit flag, then env file, then process environment."""
    if explicit:
        return explicit
    if name in env_file:
        return env_file[name]
    return os.environ.get(name, "")


def _mask_account_id(account_id: str) -> str:
    """Mask an account id for reports (it is an identifier, not a secret)."""
    if len(account_id) <= 4:
        return "*" * len(account_id)
    return f"{account_id[:3]}...{account_id[-4:]}"


# --------------------------------------------------------------------------- #
# OANDA client
# --------------------------------------------------------------------------- #


def _retry_after_seconds(headers: Any) -> float:
    """Read the Retry-After header (seconds form only); 0.0 when it is absent."""
    if not headers:
        return 0.0
    raw = headers.get("Retry-After")
    if not raw:
        return 0.0
    try:
        return float(str(raw).strip())
    except ValueError:
        return 0.0


def _is_page_size_limit(body: str) -> bool:
    """Report whether an HTTP 400 body clearly points at a rejected page size.

    The word "count" must appear as a standalone word, so "account" never
    matches, and the body must also mention a limit.
    """
    if not _COUNT_TOKEN_RE.search(body):
        return False
    return bool(_LIMIT_TOKEN_RE.search(body))


class OandaClient:
    """Minimal OANDA v20 REST client with throttling and bounded retries."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        max_rps: float = DEFAULT_MAX_RPS,
        timeout: float = DEFAULT_TIMEOUT,
        retries: int = DEFAULT_RETRIES,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._min_interval = (1.0 / max_rps) if max_rps > 0 else 0.0
        self._timeout = timeout
        self._retries = retries
        self._next_slot = 0.0
        self.request_count = 0

    def _throttle(self) -> None:
        """Hold the request slot so the call rate stays under the configured limit."""
        if self._min_interval <= 0.0:
            return
        now = time.monotonic()
        wait = self._next_slot - now
        if wait > 0.0:
            _sleep(wait)
            now = time.monotonic()
        self._next_slot = now + self._min_interval

    def get_json(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        """GET one JSON document; retries 429 and transient 5xx responses."""
        url = f"{self.base_url}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(params)}"
        delay = 1.0
        last_error = ""
        for attempt in range(self._retries + 1):
            self._throttle()
            request = urllib.request.Request(
                url,
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Accept": "application/json",
                    "User-Agent": "rei-oanda-backfill/1.0",
                },
            )
            try:
                with _urlopen(request, self._timeout) as response:
                    payload = response.read().decode("utf-8")
                self.request_count += 1
                data = json.loads(payload)
                if not isinstance(data, dict):
                    raise OandaError(f"unexpected JSON payload from {path}")
                return data
            except urllib.error.HTTPError as exc:
                body = _redact(exc.read().decode("utf-8", "replace")[:300])
                last_error = f"HTTP {exc.code}: {body}"
                if exc.code in (401, 403):
                    raise AuthError(f"authentication rejected ({exc.code}) for {path}") from exc
                if exc.code == 429:
                    if attempt >= self._retries:
                        raise OandaError(
                            f"{path} stayed rate limited after {attempt + 1} attempt(s)"
                        ) from exc
                    wait = min(max(_retry_after_seconds(exc.headers), delay), MAX_RETRY_AFTER_S)
                    _sleep(wait)
                    delay = min(delay * 2.0, MAX_BACKOFF_S)
                    continue
                if exc.code == 400 and _is_page_size_limit(body):
                    raise PageSizeError(f"{path} rejected the requested count") from exc
                if exc.code in (500, 502, 503, 504) and attempt < self._retries:
                    _sleep(delay)
                    delay = min(delay * 2.0, MAX_BACKOFF_S)
                    continue
                raise OandaError(f"{path} failed: {last_error}") from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                if attempt < self._retries:
                    _sleep(delay)
                    delay = min(delay * 2.0, MAX_BACKOFF_S)
                    continue
                raise OandaError(f"{path} failed: {last_error}") from exc
            except json.JSONDecodeError as exc:
                raise OandaError(f"{path} returned invalid JSON") from exc
        raise OandaError(f"{path} failed after {self._retries + 1} attempt(s): {last_error}")


# --------------------------------------------------------------------------- #
# instruments
# --------------------------------------------------------------------------- #


def list_instruments(client: OandaClient, account_id: str) -> dict[str, InstrumentInfo]:
    """Read the OANDA instrument catalogue (account scoped first, then the global path)."""
    try:
        payload = client.get_json(f"/v3/accounts/{account_id}/instruments", {})
    except AuthError:
        raise
    except OandaError:
        payload = client.get_json("/v3/instruments", {})
    out: dict[str, InstrumentInfo] = {}
    for item in payload.get("instruments", []):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name", ""))
        if not name:
            continue
        granularities = tuple(str(grain) for grain in (item.get("granularities") or []))
        tradeable = bool(item.get("tradeable", True))
        out[name] = InstrumentInfo(name, granularities, tradeable)
    return out


def resolve_account_id(client: OandaClient) -> str:
    """Ask the API for the first account the token can read."""
    payload = client.get_json("/v3/accounts", {})
    accounts = payload.get("accounts") or []
    if not isinstance(accounts, list) or not accounts:
        raise BackfillError("the API key exposes no account (GET /v3/accounts returned none)")
    first = accounts[0]
    if not isinstance(first, dict):
        raise BackfillError("unexpected account payload from GET /v3/accounts")
    account_id = str(first.get("id", ""))
    if not account_id:
        raise BackfillError("account payload from GET /v3/accounts has no id")
    return account_id


def map_instrument(symbol: str, catalogue: dict[str, InstrumentInfo]) -> tuple[str | None, str]:
    """Map one vendor symbol onto an OANDA instrument name."""
    candidates = ALIAS_CANDIDATES.get(symbol, (symbol,))
    for candidate in candidates:
        if candidate in catalogue:
            return candidate, "exact" if candidate == symbol else "alias"
    return None, "unmatched"


# --------------------------------------------------------------------------- #
# candles
# --------------------------------------------------------------------------- #


def _parse_ts(text: str | None) -> datetime | None:
    """Parse an RFC3339 timestamp into a naive UTC datetime.

    A timezone is mandatory, the result is converted to naive UTC and a
    sub-microsecond remainder is rejected instead of being truncated.
    """
    if not text:
        return None
    cleaned = text.strip()
    if not cleaned:
        return None
    fraction = _FRACTION_RE.search(cleaned)
    if fraction is not None:
        digits = fraction.group(1)
        if len(digits) > 6 and digits[6:].strip("0"):
            return None
    try:
        stamp = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        return None
    return stamp.astimezone(UTC).replace(tzinfo=None)


def _parse_naive_ts(text: str | None) -> datetime | None:
    """Parse a vendor CSV timestamp (naive UTC) into a naive UTC datetime."""
    if not text:
        return None
    cleaned = text.strip()
    if not _VENDOR_TS_RE.match(cleaned):
        return None
    try:
        return datetime.strptime(cleaned.replace("T", " ", 1), "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None


def _quad(block: dict[str, Any], keys: Sequence[str]) -> tuple[float, float, float, float] | None:
    """Read one OHLC quad from a JSON block."""
    values: list[float] = []
    for key in keys:
        if key not in block:
            return None
        raw = block[key]
        if isinstance(raw, bool):
            return None
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(value):
            return None
        values.append(value)
    return (values[0], values[1], values[2], values[3])


def _extract_ohlc(raw: dict[str, Any], side: str) -> tuple[float, float, float, float] | None:
    """Read the mid, bid or ask quad of one candle (nested and flat shapes)."""
    block = raw.get(side)
    if isinstance(block, dict):
        return _quad(block, _OHLC_KEYS[side]) or _quad(block, _SHORT_OHLC)
    if side == "mid":
        return _quad(raw, _OHLC_KEYS["mid"]) or _quad(raw, _SHORT_OHLC)
    return _quad(raw, _OHLC_KEYS[side])


def _quad_valid(quad: tuple[float, float, float, float]) -> bool:
    """Check one OHLC quad: positive, finite and internally consistent."""
    open_col, high, low, close = quad
    if min(open_col, high, low, close) <= 0.0:
        return False
    if high < max(open_col, close):
        return False
    if low > min(open_col, close):
        return False
    return True


def _extract_volume(raw: dict[str, Any]) -> int | None:
    """Read the candle volume; a missing or unparsable volume is not a valid quote."""
    value = raw.get("volume")
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float):
        if not value.is_integer():
            return None
        number = int(value)
    else:
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
    if number < 0:
        return None
    return number


def _parse_candle(raw: dict[str, Any]) -> Candle | None:
    """Parse one candle.

    Every quote must be real: a candle without mid, bid and ask, or with an
    invalid price, is rejected.  Nothing is ever synthesised, no mid is
    recomputed from (bid+ask)/2 and no bid or ask is rebuilt from a spread.
    """
    time_value = raw.get("time")
    if not isinstance(time_value, str):
        return None
    stamp = _parse_ts(time_value)
    if stamp is None:
        return None
    mid = _extract_ohlc(raw, "mid")
    bid = _extract_ohlc(raw, "bid")
    ask = _extract_ohlc(raw, "ask")
    if mid is None or bid is None or ask is None:
        return None
    volume = _extract_volume(raw)
    if volume is None:
        return None
    if not (_quad_valid(mid) and _quad_valid(bid) and _quad_valid(ask)):
        return None
    if ask[0] < bid[0] or ask[3] < bid[3]:
        return None
    return Candle(ts=stamp, mid=mid, bid=bid, ask=ask, volume=volume)


def _iso_utc(stamp: datetime) -> str:
    """Render a naive UTC datetime for the OANDA query string."""
    return stamp.strftime("%Y-%m-%dT%H:%M:%SZ")


def _text_ts(stamp: datetime | None) -> str:
    """Render a naive UTC datetime in the vendor text format."""
    if stamp is None:
        return ""
    return stamp.strftime("%Y-%m-%d %H:%M:%S")


def fetch_candles(
    client: OandaClient,
    account_id: str,
    instrument: str,
    start: datetime,
    end: datetime,
    *,
    count: int = DEFAULT_COUNT,
    price: str = REQUIRED_PRICE,
    max_rows: int = 0,
) -> tuple[list[Candle], dict[str, int]]:
    """Page forward through the M1 candles of one instrument.

    The cursor always advances past the last candle that was received, a page
    without candles ends the walk and every timestamp is kept exactly once.
    """
    if price != REQUIRED_PRICE:
        raise BackfillError(f"price must be {REQUIRED_PRICE} (every quote has to be real)")
    candles: dict[datetime, Candle] = {}
    stats = {"requests": 0, "incomplete": 0, "invalid": 0}
    cursor = start
    page_size = count
    path = f"/v3/accounts/{account_id}/instruments/{instrument}/candles"
    while cursor <= end:
        params = {
            "granularity": "M1",
            "price": price,
            "count": str(page_size),
            "from": _iso_utc(cursor),
        }
        try:
            payload = client.get_json(path, params)
        except PageSizeError:
            if page_size <= MIN_COUNT:
                raise
            page_size = max(MIN_COUNT, page_size // 2)
            continue
        stats["requests"] += 1
        raw_candles = payload.get("candles")
        if not isinstance(raw_candles, list) or not raw_candles:
            break
        parsed: list[Candle] = []
        for raw in raw_candles:
            if not isinstance(raw, dict):
                stats["invalid"] += 1
                continue
            if not bool(raw.get("complete", True)):
                stats["incomplete"] += 1
                continue
            candle = _parse_candle(raw)
            if candle is None:
                stats["invalid"] += 1
                continue
            parsed.append(candle)
        if not parsed:
            break
        last = max(candle.ts for candle in parsed)
        for candle in parsed:
            if start <= candle.ts <= end:
                candles[candle.ts] = candle
        if last < cursor:
            break
        cursor = last + timedelta(minutes=1)
        if last >= end:
            break
        if max_rows and len(candles) >= max_rows:
            break
    ordered = [candles[stamp] for stamp in sorted(candles)]
    if max_rows:
        ordered = ordered[:max_rows]
    return ordered, stats


def _gap_report(candles: Sequence[Candle]) -> tuple[int, int]:
    """Count the minute gaps inside one symbol (session breaks included)."""
    intervals = 0
    largest = 0
    for previous, current in zip(candles, candles[1:], strict=False):
        delta = int((current.ts - previous.ts).total_seconds() // 60)
        if delta > 1:
            intervals += 1
            largest = max(largest, delta - 1)
    return intervals, largest


# --------------------------------------------------------------------------- #
# vendor layout writers
# --------------------------------------------------------------------------- #


def _price_text(value: float) -> str:
    """Render a price with the vendor fixed nine decimals."""
    return f"{value:.{PRICE_DECIMALS}f}"


def _symbol_rows(candles: Sequence[Candle]) -> list[tuple[str, ...]]:
    """Render candles as vendor-layout CSV rows."""
    rows: list[tuple[str, ...]] = []
    for candle in candles:
        rows.append(
            (
                candle.ts.strftime("%Y-%m-%d %H:%M:%S"),
                *(_price_text(value) for value in candle.mid),
                *(_price_text(value) for value in candle.ask),
                *(_price_text(value) for value in candle.bid),
                str(int(candle.volume)),
            )
        )
    return rows


def _write_csv(path: Path, rows: Iterable[tuple[str, ...]]) -> None:
    """Write one vendor-layout CSV atomically with LF endings."""
    tmp = path.with_name(path.name + ".tmp")
    published = False
    try:
        with tmp.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(f"{VENDOR_HEADER}\n")
            for row in rows:
                handle.write(",".join(row) + "\n")
        os.replace(tmp, path)
        published = True
    finally:
        if not published:
            tmp.unlink(missing_ok=True)


def _csv_text(rows: Iterable[tuple[str, ...]]) -> str:
    """Render vendor-layout rows as CSV text (used for the ZIP members)."""
    lines = [VENDOR_HEADER]
    lines.extend(",".join(row) for row in rows)
    return "\n".join(lines) + "\n"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    """Write one JSON document atomically."""
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False, allow_nan=False) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    os.replace(tmp, path)


def _zip_members(zip_path: Path) -> dict[str, str]:
    """Map every symbol of the vendor archive to its member name."""
    with zipfile.ZipFile(zip_path) as archive:
        members: dict[str, str] = {}
        for name in archive.namelist():
            if name.endswith("/") or not name.lower().endswith(".csv"):
                continue
            members[Path(name).stem] = name
        return members


def _last_ts_from_zip(zip_path: Path, member: str) -> datetime | None:
    """Read the last timestamp of one archive member."""
    last: datetime | None = None
    with zipfile.ZipFile(zip_path) as archive:
        with archive.open(member) as handle:
            for raw in handle:
                line = raw.decode("utf-8", "replace").strip()
                if not line:
                    continue
                parsed = _parse_naive_ts(line.split(",", 1)[0])
                if parsed is not None:
                    last = parsed
    return last


def _max_ts_from_parquet(path: Path) -> datetime | None:
    """Read the maximum timestamp of one raw Parquet file."""
    con = duckdb.connect(":memory:")
    try:
        con.execute("SET TimeZone = 'UTC'")
        row = con.execute(
            f"SELECT MAX(ts) FROM read_parquet({_quote_literal(_abs_posix(path))})"
        ).fetchone()
    finally:
        con.close()
    if row is None or row[0] is None:
        return None
    value = row[0]
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    return None


# --------------------------------------------------------------------------- #
# stage: fetch
# --------------------------------------------------------------------------- #


def _resolve_client(args: argparse.Namespace) -> tuple[OandaClient, Credentials]:
    """Build the client and resolve the account id and the base URL."""
    env_file: dict[str, str] = {}
    if args.env_file:
        env_path = Path(args.env_file)
        _reject_symlink_or_junction(env_path, "env file")
        if not env_path.is_file():
            raise BackfillError(f"env file not found: {env_path}")
        env_file = _read_env_file(env_path)
    api_key = _credential_value(args.api_key, env_file, "OANDA_API_KEY")
    if not api_key:
        raise BackfillError("no OANDA API key: pass --api-key, set OANDA_API_KEY, or use --env-file")
    _register_secret(api_key)
    account_id = _credential_value(args.account_id, env_file, "OANDA_ACCOUNT_ID")
    if args.env == "practice":
        base_urls = [PRACTICE_URL]
    elif args.env == "live":
        base_urls = [LIVE_URL]
    else:
        base_urls = [PRACTICE_URL, LIVE_URL]
    last_error = ""
    for base_url in base_urls:
        client = OandaClient(
            base_url,
            api_key,
            max_rps=args.max_rps,
            timeout=args.timeout,
            retries=args.retries,
        )
        try:
            if not account_id:
                account_id = resolve_account_id(client)
            else:
                client.get_json(f"/v3/accounts/{account_id}", {})
            return client, Credentials(api_key=api_key, account_id=account_id, base_url=base_url)
        except OandaError as exc:
            last_error = str(exc)
            continue
    raise BackfillError(f"no working OANDA environment ({', '.join(base_urls)}): {last_error}")


def _plan_start_times(
    args: argparse.Namespace,
    symbols: Sequence[str],
    members: dict[str, str],
) -> dict[str, datetime | None]:
    """Resolve the per-symbol fetch start from the raw Parquet, the archive or --from."""
    starts: dict[str, datetime | None] = {}
    raw_dir = Path(args.raw_parquet_dir) if args.raw_parquet_dir else None
    explicit = _parse_ts(args.from_time) if args.from_time else None
    if args.from_time and explicit is None:
        raise BackfillError("--from must be an RFC3339 timestamp with a timezone")
    for symbol in symbols:
        if explicit is not None:
            starts[symbol] = explicit
            continue
        found: datetime | None = None
        if raw_dir is not None:
            candidate = raw_dir / f"{symbol}.parquet"
            if candidate.is_file():
                found = _max_ts_from_parquet(candidate)
        if found is None and symbol in members:
            found = _last_ts_from_zip(Path(args.vendor_zip), members[symbol])
        starts[symbol] = found
    return starts


def run_fetch(args: argparse.Namespace) -> list[dict[str, Any]]:
    """Stage 1: pull the missing M1 tail from OANDA into vendor-layout CSVs."""
    vendor_zip = Path(args.vendor_zip)
    out_dir = Path(args.out_dir)
    _reject_symlink_or_junction(vendor_zip, "vendor archive")
    _reject_symlink_or_junction(out_dir, "output directory")
    if not vendor_zip.is_file():
        raise BackfillError(f"vendor archive not found: {vendor_zip}")
    members = _zip_members(vendor_zip)
    symbols = list(args.symbols) if args.symbols else sorted(members)
    if not symbols:
        raise BackfillError("no symbol to fetch")
    for symbol in symbols:
        _check_symbol(symbol)

    client, credentials = _resolve_client(args)
    catalogue = list_instruments(client, credentials.account_id)
    starts = _plan_start_times(args, symbols, members)
    end = _parse_ts(args.to_time) if args.to_time else datetime.now(UTC).replace(tzinfo=None)
    if args.to_time and end is None:
        raise BackfillError("--to must be an RFC3339 timestamp with a timezone")

    plans: list[SymbolPlan] = []
    for symbol in symbols:
        plan = SymbolPlan(symbol=symbol, start=starts.get(symbol), end=end)
        instrument, how = map_instrument(symbol, catalogue)
        if instrument is None:
            plan.status = "unmatched"
            plan.detail = "no OANDA instrument matches this symbol"
        else:
            info = catalogue[instrument]
            if not info.tradeable:
                plan.status = "untradable"
                plan.detail = f"{instrument} is flagged not tradeable"
            elif info.granularities and "M1" not in info.granularities:
                plan.status = "no_m1"
                plan.detail = f"{instrument} does not offer M1 granularity"
            else:
                plan.instrument = instrument
                plan.status = "ok"
                plan.detail = how
        if plan.start is None:
            plan.status = "no_start"
            plan.detail = f"{plan.detail}; no start timestamp found".strip("; ")
        plans.append(plan)

    if args.dry_run:
        for plan in plans:
            print(f"[plan] {plan.symbol} instrument={plan.instrument or '-'} status={plan.status}")
        return []

    csv_dir = out_dir / "csv"
    csv_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / args.full_zip_name
    tmp_zip = zip_path.with_name(zip_path.name + ".tmp")
    results: list[dict[str, Any]] = []
    with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
        for plan in plans:
            if plan.instrument is None or plan.start is None or plan.end is None:
                results.append(
                    {
                        "symbol": plan.symbol,
                        "status": plan.status,
                        "detail": plan.detail,
                        "rows": 0,
                        "requests": 0,
                        "incomplete_dropped": 0,
                        "invalid_dropped": 0,
                        "price_source": REQUIRED_PRICE,
                    }
                )
                print(f"[fetch] {plan.symbol} status={plan.status}", file=sys.stderr)
                continue
            candles, stats = fetch_candles(
                client,
                credentials.account_id,
                plan.instrument,
                plan.start,
                plan.end,
                count=args.count,
                price=REQUIRED_PRICE,
                max_rows=args.max_rows,
            )
            rows = _symbol_rows(candles)
            _write_csv(csv_dir / f"{plan.symbol}.csv", rows)
            archive.writestr(f"{plan.symbol}.csv", _csv_text(rows))
            gap_intervals, largest_gap = _gap_report(candles)
            results.append(
                {
                    "symbol": plan.symbol,
                    "instrument": plan.instrument,
                    "status": "ok" if rows else "empty",
                    "rows": len(rows),
                    "requests": stats["requests"],
                    "incomplete_dropped": stats["incomplete"],
                    "invalid_dropped": stats["invalid"],
                    "price_source": REQUIRED_PRICE,
                    "gap_intervals": gap_intervals,
                    "largest_gap_minutes": largest_gap,
                }
            )
            print(
                f"[fetch] {plan.symbol} rows={len(rows)} requests={stats['requests']} "
                f"invalid_dropped={stats['invalid']} price={REQUIRED_PRICE}",
                file=sys.stderr,
            )
    os.replace(tmp_zip, zip_path)

    summary = {
        "generated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stage": "fetch",
        "base_url": credentials.base_url,
        "account_id_masked": _mask_account_id(credentials.account_id),
        "price_requested": REQUIRED_PRICE,
        "api_requests": client.request_count,
        "symbols": results,
    }
    _write_json(out_dir / "fetch_summary.json", summary)
    total_rows = sum(int(item["rows"]) for item in results)
    print(f"[fetch] symbols={len(results)} rows={total_rows} requests={client.request_count}")
    return results


# --------------------------------------------------------------------------- #
# stage: merge
# --------------------------------------------------------------------------- #


def _base_source_sql(vendor: ModuleType, symbol: str, base_parquet: Path | None, vendor_csv: Path | None) -> str:
    """SQL for the pre-existing rows of one symbol."""
    if base_parquet is not None:
        return f"SELECT * FROM read_parquet({_quote_literal(_abs_posix(base_parquet))})"
    if vendor_csv is not None:
        return (
            f"SELECT {_quote_literal(symbol)} AS symbol, {vendor._raw_select_sql()} "
            f"FROM read_csv({_quote_literal(_abs_posix(vendor_csv))}, header = true, delim = ',', "
            f"auto_detect = false, columns = {vendor._vendor_columns_sql()})"
        )
    raise BackfillError(f"no base data available for {symbol}")


def _backfill_source_sql(vendor: ModuleType, symbol: str, backfill_csv: Path) -> str:
    """SQL for the freshly fetched rows of one symbol."""
    return (
        f"SELECT {_quote_literal(symbol)} AS symbol, {vendor._raw_select_sql()} "
        f"FROM read_csv({_quote_literal(_abs_posix(backfill_csv))}, header = true, delim = ',', "
        f"auto_detect = false, columns = {vendor._vendor_columns_sql()})"
    )


def _merge_sql(vendor: ModuleType, base_sql: str, backfill_sql: str, *, prefer_backfill: bool) -> str:
    """Upsert the fetched rows into the base rows.

    The priority column is ordered ascending and the first row of a
    (symbol, ts) group is kept, so the pre-existing base row wins unless the
    backfill is explicitly preferred.
    """
    base_priority = 1 if prefer_backfill else 0
    backfill_priority = 0 if prefer_backfill else 1
    raw_columns = ", ".join(vendor.RAW_COLUMNS)
    return f"""
        WITH combined AS (
            SELECT *, {base_priority} AS _pri FROM ({base_sql})
            UNION ALL BY NAME
            SELECT *, {backfill_priority} AS _pri FROM ({backfill_sql})
        ), dedup AS (
            SELECT * EXCLUDE (_pri)
            FROM combined
            QUALIFY row_number() OVER (PARTITION BY symbol, ts ORDER BY _pri ASC) = 1
        )
        SELECT {raw_columns}
        FROM dedup
        ORDER BY ts
    """


def _assert_unique_base(con: Any, base_sql: str, symbol: str) -> None:
    """Reject a base source that holds the same (symbol, ts) twice."""
    row = con.execute(
        f"""
        SELECT COUNT(*) FROM (
            SELECT symbol, ts FROM ({base_sql}) GROUP BY symbol, ts HAVING COUNT(*) > 1
        ) duplicated
        """
    ).fetchone()
    if row is None:
        raise BackfillError(f"{symbol}: duplicate check returned no row")
    duplicates = int(row[0])
    if duplicates:
        raise BackfillError(f"{symbol}: base data holds {duplicates} duplicate (symbol, ts) row(s)")


def _merge_counts(con: Any, base_sql: str, backfill_sql: str) -> tuple[int, int, int, int]:
    """Return (base rows, backfill rows, overlapping rows, duplicated backfill rows)."""
    row = con.execute(
        f"""
        WITH base AS ({base_sql}), backfill AS ({backfill_sql})
        SELECT
            (SELECT COUNT(*) FROM base),
            (SELECT COUNT(*) FROM backfill),
            (
                SELECT COUNT(*) FROM backfill
                SEMI JOIN base ON backfill.symbol = base.symbol AND backfill.ts = base.ts
            ),
            (SELECT COUNT(*) FROM (SELECT ts FROM backfill GROUP BY ts HAVING COUNT(*) > 1) duplicated)
        """
    ).fetchone()
    if row is None:
        raise BackfillError("merge counts returned no row")
    return (int(row[0]), int(row[1]), int(row[2]), int(row[3]))


def run_merge(args: argparse.Namespace) -> list[dict[str, Any]]:
    """Stage 2: upsert the fetched rows into the raw Parquet files."""
    vendor = _load_vendor_module()
    vendor_zip = Path(args.vendor_zip)
    out_dir = Path(args.out_dir)
    csv_dir = out_dir / "csv"
    raw_dir = Path(args.raw_parquet_dir)
    _reject_symlink_or_junction(vendor_zip, "vendor archive")
    _reject_symlink_or_junction(out_dir, "output directory")
    _reject_symlink_or_junction(raw_dir, "raw Parquet directory")
    if not args.raw_parquet_dir:
        raise BackfillError("--raw-parquet-dir is required for the merge stage")
    raw_dir.mkdir(parents=True, exist_ok=True)
    members = _zip_members(vendor_zip) if vendor_zip.is_file() else {}
    for csv_path in sorted(csv_dir.glob("*.csv")):
        _check_symbol(csv_path.stem)
    if args.symbols:
        symbols = list(args.symbols)
    else:
        symbols = [path.stem for path in sorted(csv_dir.glob("*.csv"))]
    if not symbols:
        raise BackfillError(f"no backfill CSV found in {csv_dir}")
    for symbol in symbols:
        _check_symbol(symbol)

    prefer_backfill = bool(args.prefer_backfill)
    con = duckdb.connect(":memory:")
    results: list[dict[str, Any]] = []
    try:
        con.execute(f"SET memory_limit = {_quote_literal(args.memory_limit)}")
        con.execute(f"SET threads = {int(args.threads)}")
        con.execute("SET TimeZone = 'UTC'")
        for symbol in symbols:
            backfill_csv = csv_dir / f"{symbol}.csv"
            if not backfill_csv.is_file():
                results.append({"symbol": symbol, "status": "no_backfill"})
                print(f"[merge] {symbol} no backfill CSV", file=sys.stderr)
                continue
            final_path = raw_dir / f"{symbol}.parquet"
            base_parquet = final_path if final_path.is_file() else None
            vendor_csv: Path | None = None
            if base_parquet is None:
                member = members.get(symbol)
                if member is None:
                    results.append({"symbol": symbol, "status": "no_base"})
                    print(f"[merge] {symbol} no base data", file=sys.stderr)
                    continue
                vendor_csv = raw_dir.parent / f"{symbol}.vendor.csv"
                with zipfile.ZipFile(vendor_zip) as archive:
                    with archive.open(member) as source, vendor_csv.open("wb") as sink:
                        while True:
                            chunk = source.read(1 << 22)
                            if not chunk:
                                break
                            sink.write(chunk)

            tmp_path = final_path.with_name(final_path.name + ".tmp")
            tmp_path.unlink(missing_ok=True)
            published = False
            try:
                base_sql = _base_source_sql(vendor, symbol, base_parquet, vendor_csv)
                backfill_sql = _backfill_source_sql(vendor, symbol, backfill_csv)
                _assert_unique_base(con, base_sql, symbol)
                base_rows, backfill_rows, overlap, duplicated = _merge_counts(con, base_sql, backfill_sql)
                if duplicated:
                    raise BackfillError(
                        f"{symbol}: backfill data holds {duplicated} duplicate timestamp(s)"
                    )
                merge_sql = _merge_sql(vendor, base_sql, backfill_sql, prefer_backfill=prefer_backfill)
                con.execute(
                    f"COPY ({merge_sql}) TO {_quote_literal(_abs_posix(tmp_path))} "
                    f"(FORMAT PARQUET, COMPRESSION SNAPPY)"
                )
                try:
                    stats = vendor.validate_raw_file(con, tmp_path, symbol)
                except RuntimeError as exc:
                    raise BackfillError(_redact(str(exc))) from None
                expected = base_rows + backfill_rows - overlap
                if int(stats["rows"]) != expected:
                    raise BackfillError(
                        f"{symbol}: merged row count {int(stats['rows'])} does not match the expected {expected}"
                    )
                os.replace(tmp_path, final_path)
                published = True
            finally:
                if vendor_csv is not None:
                    vendor_csv.unlink(missing_ok=True)
                if not published:
                    tmp_path.unlink(missing_ok=True)
            results.append(
                {
                    "symbol": symbol,
                    "status": "ok",
                    "base_rows": base_rows,
                    "backfill_rows": backfill_rows,
                    "overlap_rows": overlap,
                    "merged_rows": int(stats["rows"]),
                    "bytes": int(stats["bytes"]),
                }
            )
            print(
                f"[merge] {symbol} base={base_rows} backfill={backfill_rows} "
                f"overlap={overlap} merged={int(stats['rows'])}",
                file=sys.stderr,
            )
    finally:
        con.close()

    summary = {
        "generated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stage": "merge",
        "raw_parquet_dir": str(raw_dir),
        "prefer_backfill": prefer_backfill,
        "symbols": results,
    }
    _write_json(out_dir / "merge_summary.json", summary)
    total = sum(int(item.get("merged_rows", 0)) for item in results)
    print(f"[merge] symbols={len(results)} merged_rows={total}")
    return results


# --------------------------------------------------------------------------- #
# stage: package (full history as CSV and as one archive)
# --------------------------------------------------------------------------- #


class _RowCounter:
    """Counts the rows of one stream and remembers its first and last timestamp."""

    def __init__(self) -> None:
        self.rows = 0
        self.first_ts = ""
        self.last_ts = ""


def _counted(rows: Iterator[tuple[str, str]], counter: _RowCounter) -> Iterator[tuple[str, str]]:
    """Pass the rows through while counting them."""
    for stamp, payload in rows:
        counter.rows += 1
        if not counter.first_ts:
            counter.first_ts = stamp
        counter.last_ts = stamp
        yield stamp, payload


def _iter_member_rows(zip_path: Path, member: str) -> Iterator[tuple[str, str]]:
    """Yield (ts, payload) for every data row of one archive member."""
    with zipfile.ZipFile(zip_path) as archive:
        with archive.open(member) as handle:
            for raw in handle:
                line = raw.decode("utf-8").strip()
                if not line:
                    continue
                stamp, _, payload = line.partition(",")
                if stamp == "ts":
                    continue
                yield stamp, payload


def _iter_csv_rows(path: Path) -> Iterator[tuple[str, str]]:
    """Yield (ts, payload) for every data row of one CSV file (CRLF or LF)."""
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            stamp, _, payload = line.partition(",")
            if stamp == "ts":
                continue
            yield stamp, payload


def _merge_ts_streams(
    base: Iterator[tuple[str, str]],
    backfill: Iterator[tuple[str, str]],
    *,
    prefer_backfill: bool,
) -> Iterator[tuple[str, str]]:
    """Merge two timestamp-sorted row streams.

    On an equal timestamp the base row wins unless the backfill is explicitly
    preferred; every timestamp is emitted exactly once.
    """
    base_priority = 1 if prefer_backfill else 0
    backfill_priority = 0 if prefer_backfill else 1
    previous = ""
    for stamp, _priority, payload in heapq.merge(
        ((stamp, base_priority, payload) for stamp, payload in base),
        ((stamp, backfill_priority, payload) for stamp, payload in backfill),
        key=lambda item: (item[0], item[1]),
    ):
        if previous and stamp == previous:
            continue
        previous = stamp
        yield stamp, payload


def run_package(args: argparse.Namespace) -> list[dict[str, Any]]:
    """Stage 3: write the full history as CSV and package it into one archive."""
    vendor_zip = Path(args.vendor_zip)
    out_dir = Path(args.out_dir)
    csv_dir = out_dir / "csv"
    merged_dir = out_dir / "merged_csv"
    _reject_symlink_or_junction(vendor_zip, "vendor archive")
    _reject_symlink_or_junction(out_dir, "output directory")
    merged_dir.mkdir(parents=True, exist_ok=True)
    members = _zip_members(vendor_zip)
    symbols = list(args.symbols) if args.symbols else sorted(members)
    if not symbols:
        raise BackfillError("no symbol to package")
    for symbol in symbols:
        _check_symbol(symbol)
    prefer_backfill = bool(args.prefer_backfill)

    zip_out = out_dir / args.full_zip_name
    tmp_zip = zip_out.with_name(zip_out.name + ".tmp")
    results: list[dict[str, Any]] = []
    published = False
    try:
        with zipfile.ZipFile(tmp_zip, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as archive:
            for symbol in symbols:
                member = members.get(symbol)
                backfill_csv = csv_dir / f"{symbol}.csv"
                if member is None or not backfill_csv.is_file():
                    results.append({"symbol": symbol, "status": "no_input"})
                    print(f"[package] {symbol} missing vendor member or backfill CSV", file=sys.stderr)
                    continue
                base_counter = _RowCounter()
                back_counter = _RowCounter()
                base_rows = _counted(_iter_member_rows(vendor_zip, member), base_counter)
                back_rows = _counted(_iter_csv_rows(backfill_csv), back_counter)
                target = merged_dir / f"{symbol}.csv"
                tmp = target.with_name(target.name + ".tmp")
                merged_rows = 0
                first_ts = ""
                last_ts = ""
                previous_ts = ""
                try:
                    with tmp.open("w", encoding="utf-8", newline="\n") as handle:
                        handle.write(f"{VENDOR_HEADER}\n")
                        for stamp, payload in _merge_ts_streams(
                            base_rows, back_rows, prefer_backfill=prefer_backfill
                        ):
                            if previous_ts and stamp <= previous_ts:
                                raise BackfillError(
                                    f"{symbol}: merged timestamps are not strictly increasing"
                                )
                            previous_ts = stamp
                            if not first_ts:
                                first_ts = stamp
                            last_ts = stamp
                            handle.write(f"{stamp},{payload}\n")
                            merged_rows += 1
                    overlap = base_counter.rows + back_counter.rows - merged_rows
                    if overlap < 0 or overlap > min(base_counter.rows, back_counter.rows):
                        raise BackfillError(f"{symbol}: unexpected overlap {overlap}")
                    if merged_rows < base_counter.rows:
                        raise BackfillError(
                            f"{symbol}: merged rows {merged_rows} are fewer than the vendor rows "
                            f"{base_counter.rows}"
                        )
                    expected_first = min(base_counter.first_ts, back_counter.first_ts)
                    expected_last = max(base_counter.last_ts, back_counter.last_ts)
                    if first_ts != expected_first:
                        raise BackfillError(
                            f"{symbol}: merged history starts at {first_ts}, expected {expected_first}"
                        )
                    if last_ts != expected_last:
                        raise BackfillError(
                            f"{symbol}: merged history ends at {last_ts}, expected {expected_last}"
                        )
                    os.replace(tmp, target)
                finally:
                    tmp.unlink(missing_ok=True)
                archive.write(target, f"{symbol}.csv")
                results.append(
                    {
                        "symbol": symbol,
                        "status": "ok",
                        "vendor_rows": base_counter.rows,
                        "backfill_rows": back_counter.rows,
                        "overlap_rows": overlap,
                        "merged_rows": merged_rows,
                        "merged_csv": str(target),
                        "bytes": target.stat().st_size,
                    }
                )
                print(
                    f"[package] {symbol} vendor={base_counter.rows} backfill={back_counter.rows} "
                    f"overlap={overlap} merged={merged_rows}",
                    file=sys.stderr,
                )
        os.replace(tmp_zip, zip_out)
        published = True
    finally:
        if not published:
            tmp_zip.unlink(missing_ok=True)

    summary = {
        "generated_at_utc": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "stage": "package",
        "merged_zip": str(zip_out),
        "merged_csv_dir": str(merged_dir),
        "prefer_backfill": prefer_backfill,
        "symbols": results,
    }
    _write_json(out_dir / "package_summary.json", summary)
    total = sum(int(item.get("merged_rows", 0)) for item in results)
    print(f"[package] symbols={len(results)} merged_rows={total}")
    return results


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _parse_args(argv: list[str] | None) -> argparse.Namespace:
    """Build the command line."""
    parser = argparse.ArgumentParser(
        description="Backfill the Layer 1 raw 1m gap from the OANDA v20 REST API."
    )
    parser.add_argument("--stage", choices=["fetch", "merge", "package", "all"], default="fetch")
    parser.add_argument("--vendor-zip", required=True, help="path to the vendor CSV ZIP archive (read only)")
    parser.add_argument("--out-dir", required=True, help="directory for the CSV, ZIP and JSON outputs")
    parser.add_argument("--raw-parquet-dir", default="", help="directory that holds the raw Parquet files")
    parser.add_argument("--full-zip-name", default="moneta_prices_m1_full.zip")
    parser.add_argument("--symbol", action="append", default=[], dest="symbols")
    parser.add_argument("--api-key", default="")
    parser.add_argument("--account-id", default="")
    parser.add_argument("--env-file", default="")
    parser.add_argument("--env", choices=["auto", "practice", "live"], default="auto")
    parser.add_argument("--from", dest="from_time", default="")
    parser.add_argument("--to", dest="to_time", default="")
    parser.add_argument("--price", choices=[REQUIRED_PRICE], default=REQUIRED_PRICE)
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT)
    parser.add_argument("--max-rps", type=float, default=DEFAULT_MAX_RPS)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    parser.add_argument("--retries", type=int, default=DEFAULT_RETRIES)
    parser.add_argument("--max-rows", type=int, default=0)
    parser.add_argument("--memory-limit", default=DEFAULT_MEMORY_LIMIT)
    parser.add_argument("--threads", type=int, default=DEFAULT_THREADS)
    parser.add_argument(
        "--prefer-backfill",
        action="store_true",
        help="let the fetched rows win on an overlapping timestamp (default: keep the base row)",
    )
    parser.add_argument("--dry-run", action="store_true")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = _parse_args(argv)
    if args.api_key:
        print(
            "[backfill] hint: --api-key exposes the secret in the process command line; "
            "prefer --env-file or the OANDA_API_KEY environment variable",
            file=sys.stderr,
        )
    try:
        if args.stage in ("fetch", "all"):
            run_fetch(args)
        if args.stage in ("merge", "all"):
            if not args.raw_parquet_dir:
                raise BackfillError("--raw-parquet-dir is required for the merge stage")
            run_merge(args)
        if args.stage in ("package", "all"):
            run_package(args)
    except BackfillError as exc:
        print(f"[backfill] error: {_redact(str(exc))}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("[backfill] interrupted", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

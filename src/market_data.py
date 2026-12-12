"""Read-only public market data adapter (Binance public spot ticker, zero auth/trading)."""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import json
import threading
import time
from typing import Callable, Iterable, Sequence
import urllib.error
import urllib.parse
import urllib.request

from .agents import QuotaExceededError, QuotaTracker
from .contracts import MarketSnapshot, ZERO, deterministic_id, require_nonempty_str

BINANCE_PUBLIC_BASE_URL = "https://data-api.binance.vision"
DEFAULT_WATCHLIST = ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT")


class MarketDataError(RuntimeError):
    """Raised when a public market feed request or payload validation fails."""


@dataclass(frozen=True)
class LiveTicker:
    """Validated read-only ticker wrapping a MarketSnapshot and 24h statistics."""

    symbol: str
    snapshot: MarketSnapshot
    price_change_pct: Decimal
    high_24h: Decimal
    low_24h: Decimal
    volume_24h: Decimal
    quote_volume_24h: Decimal

    @property
    def spread_bps(self) -> Decimal:
        mid = self.snapshot.mid_price
        if mid <= ZERO:
            return ZERO
        return ((self.snapshot.ask - self.snapshot.bid) / mid) * Decimal("10000")


JsonFetcher = Callable[[str, float], object]


def _default_json_fetcher(url: str, timeout: float) -> object:
    req = urllib.request.Request(
        url,
        headers={"Accept": "application/json", "User-Agent": "ARKUS-Trading-Desk/0.1 (paper-only)"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


class BinancePublicFeed:
    """Read-only, cached, quota-tracked adapter for Binance public 24h ticker data."""

    def __init__(
        self,
        *,
        quota_tracker: QuotaTracker | None = None,
        provider_name: str = "binance-public",
        quota_limit: int = 120,
        base_url: str = BINANCE_PUBLIC_BASE_URL,
        cache_ttl_seconds: float = 5.0,
        timeout_seconds: float = 5.0,
        fetcher: JsonFetcher | None = None,
    ) -> None:
        require_nonempty_str("provider_name", provider_name)
        if cache_ttl_seconds < 0:
            raise ValueError("cache_ttl_seconds must be nonnegative")
        if timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        self._lock = threading.RLock()
        self._quota = quota_tracker or QuotaTracker()
        self._provider_name = provider_name
        self._quota.register_provider(provider_name, quota_limit)
        self._base_url = base_url.rstrip("/")
        self._cache_ttl = float(cache_ttl_seconds)
        self._timeout = float(timeout_seconds)
        self._fetcher = fetcher or _default_json_fetcher
        self._cache: dict[str, LiveTicker] = {}
        self._cache_monotonic: float = 0.0
        self._last_fetched_at: datetime | None = None
        self._last_error: str | None = None

    @property
    def provider_name(self) -> str:
        return self._provider_name

    @property
    def last_fetched_at(self) -> datetime | None:
        with self._lock:
            return self._last_fetched_at

    @property
    def last_error(self) -> str | None:
        with self._lock:
            return self._last_error

    def cached_tickers(self) -> dict[str, LiveTicker]:
        with self._lock:
            return dict(self._cache)

    def fetch_tickers(
        self,
        symbols: Sequence[str] = DEFAULT_WATCHLIST,
        *,
        force: bool = False,
        optional: bool = False,
    ) -> dict[str, LiveTicker]:
        """Fetch validated 24h tickers in one batched call, respecting TTL cache and quota."""
        clean_symbols = tuple(dict.fromkeys(require_nonempty_str("symbol", s.strip().upper()) for s in symbols))
        if not clean_symbols:
            raise ValueError("at least one symbol is required")

        with self._lock:
            now_mono = time.monotonic()
            if (
                not force
                and self._cache_ttl > 0
                and self._cache
                and (now_mono - self._cache_monotonic) < self._cache_ttl
                and all(sym in self._cache for sym in clean_symbols)
            ):
                return {sym: self._cache[sym] for sym in clean_symbols}

            try:
                self._quota.record_call(self._provider_name, optional=optional)
            except QuotaExceededError as exc:
                self._last_error = str(exc)
                raise MarketDataError(str(exc)) from exc

            query = urllib.parse.urlencode(
                {"symbols": json.dumps(list(clean_symbols), separators=(",", ":"))}
            )
            url = f"{self._base_url}/api/v3/ticker/24hr?{query}"
            try:
                raw = self._fetcher(url, self._timeout)
            except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
                self._last_error = f"feed request failed: {exc}"
                raise MarketDataError(self._last_error) from exc

            if isinstance(raw, dict):
                rows: Iterable[object] = (raw,)
            elif isinstance(raw, list):
                rows = raw
            else:
                self._last_error = "unexpected ticker payload shape"
                raise MarketDataError(self._last_error)

            captured_at = datetime.now(timezone.utc)
            parsed: dict[str, LiveTicker] = {}
            for item in rows:
                if not isinstance(item, dict):
                    continue
                try:
                    ticker = self._parse_row(item, captured_at=captured_at)
                except MarketDataError as exc:
                    self._last_error = str(exc)
                    raise
                parsed[ticker.symbol] = ticker

            if not parsed:
                self._last_error = "no valid tickers returned by feed"
                raise MarketDataError(self._last_error)

            self._cache.update(parsed)
            self._cache_monotonic = time.monotonic()
            self._last_fetched_at = captured_at
            self._last_error = None
            return {sym: parsed[sym] for sym in clean_symbols if sym in parsed}

    def fetch_snapshot(self, symbol: str, *, force: bool = False) -> MarketSnapshot:
        """Fetch a single validated MarketSnapshot for the requested symbol."""
        sym = require_nonempty_str("symbol", symbol.strip().upper())
        tickers = self.fetch_tickers((sym,), force=force)
        if sym not in tickers:
            raise MarketDataError(f"symbol {sym} missing from feed response")
        return tickers[sym].snapshot

    def _parse_row(self, item: dict[str, object], *, captured_at: datetime) -> LiveTicker:
        try:
            symbol = require_nonempty_str("symbol", str(item["symbol"]).strip().upper())
            bid = Decimal(str(item["bidPrice"]))
            ask = Decimal(str(item["askPrice"]))
            last_price = Decimal(str(item["lastPrice"]))
            change_pct = Decimal(str(item.get("priceChangePercent", "0")))
            high_24h = Decimal(str(item.get("highPrice", last_price)))
            low_24h = Decimal(str(item.get("lowPrice", last_price)))
            volume_24h = Decimal(str(item.get("volume", "0")))
            quote_volume_24h = Decimal(str(item.get("quoteVolume", "0")))
            snap_id = deterministic_id("snap", self._provider_name, symbol, bid, ask, captured_at)
            quote_unit = "USDT" if symbol.endswith("USDT") else "USD"
            snapshot = MarketSnapshot(
                snapshot_id=snap_id,
                symbol=symbol,
                bid=bid,
                ask=ask,
                last_price=last_price,
                captured_at=captured_at,
                quote_unit=quote_unit,
                quantity_unit="UNIT",
                source=self._provider_name,
            )
            return LiveTicker(
                symbol=symbol,
                snapshot=snapshot,
                price_change_pct=change_pct,
                high_24h=high_24h,
                low_24h=low_24h,
                volume_24h=volume_24h,
                quote_volume_24h=quote_volume_24h,
            )
        except (KeyError, InvalidOperation, ValueError) as exc:
            raise MarketDataError(f"invalid ticker row for {item.get('symbol')}: {exc}") from exc

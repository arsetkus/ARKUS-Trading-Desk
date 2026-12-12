"""Offline unit tests for the read-only Binance public market data adapter."""

from decimal import Decimal
import unittest
import urllib.error

from src.agents import QuotaTracker
from src.market_data import BinancePublicFeed, MarketDataError


def sample_binance_payload():
    return [
        {
            "symbol": "BTCUSDT",
            "bidPrice": "47548.34",
            "askPrice": "47548.35",
            "lastPrice": "47548.35",
            "priceChangePercent": "0.663",
            "highPrice": "47646.74",
            "lowPrice": "45649.23",
            "volume": "27530.24",
            "quoteVolume": "1284634789.61",
        },
        {
            "symbol": "ETHUSDT",
            "bidPrice": "2600.10",
            "askPrice": "2600.20",
            "lastPrice": "2600.15",
            "priceChangePercent": "-1.25",
            "highPrice": "2650.00",
            "lowPrice": "2550.00",
            "volume": "100000.00",
            "quoteVolume": "260000000.00",
        },
    ]


class BinancePublicFeedTests(unittest.TestCase):
    def test_fetch_tickers_caches_and_enforces_quota(self):
        calls = 0

        def fake_fetcher(url: str, timeout: float):
            nonlocal calls
            calls += 1
            self.assertIn("data-api.binance.vision/api/v3/ticker/24hr", url)
            return sample_binance_payload()

        quota = QuotaTracker()
        feed = BinancePublicFeed(
            quota_tracker=quota,
            quota_limit=10,
            cache_ttl_seconds=60.0,
            fetcher=fake_fetcher,
        )

        # First fetch hits fetcher once; second uses cache
        res1 = feed.fetch_tickers(("BTCUSDT", "ETHUSDT"))
        res2 = feed.fetch_tickers(("BTCUSDT", "ETHUSDT"))
        self.assertEqual(calls, 1)
        self.assertEqual(res1["BTCUSDT"].snapshot.bid, Decimal("47548.34"))
        self.assertEqual(res2["ETHUSDT"].snapshot.ask, Decimal("2600.20"))
        self.assertEqual(res1["BTCUSDT"].snapshot.source, "binance-public")
        self.assertEqual(quota.status("binance-public").used, 1)

        # Forced calls consume quota up to 90% optional cutoff (9/10)
        for _ in range(8):
            feed.fetch_tickers(("BTCUSDT", "ETHUSDT"), force=True)
        self.assertTrue(quota.status("binance-public").optional_stopped)
        with self.assertRaisesRegex(MarketDataError, "90%"):
            feed.fetch_tickers(("BTCUSDT",), force=True, optional=True)

    def test_invalid_quotes_and_network_errors_raise_market_data_error(self):
        def bad_spread_fetcher(url: str, timeout: float):
            return [{"symbol": "BTCUSDT", "bidPrice": "105", "askPrice": "100", "lastPrice": "102"}]

        feed_bad = BinancePublicFeed(fetcher=bad_spread_fetcher)
        with self.assertRaisesRegex(MarketDataError, "invalid ticker row"):
            feed_bad.fetch_tickers(("BTCUSDT",))

        def failing_fetcher(url: str, timeout: float):
            raise urllib.error.URLError("offline")

        feed_net = BinancePublicFeed(fetcher=failing_fetcher)
        with self.assertRaisesRegex(MarketDataError, "feed request failed"):
            feed_net.fetch_tickers(("BTCUSDT",))
        self.assertIsNotNone(feed_net.last_error)


if __name__ == "__main__":
    unittest.main()

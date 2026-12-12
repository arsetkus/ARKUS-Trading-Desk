"""HTTP integration tests for the local ARKUS Trading Desk web dashboard."""

from decimal import Decimal
import json
from pathlib import Path
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from src.dashboard import DeskDashboardService, create_server
from src.market_data import BinancePublicFeed


def _request(url: str, *, method: str = "GET", body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = Request(url, data=data, headers=headers, method=method)
    with urlopen(req, timeout=5) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read().decode("utf-8")


class DashboardTests(unittest.TestCase):
    def test_dashboard_http_endpoints_replay_trade_halt_reconcile(self):
        def fake_binance(url: str, timeout: float):
            return [
                {
                    "symbol": "BTCUSDT",
                    "bidPrice": "47500.00",
                    "askPrice": "47500.10",
                    "lastPrice": "47500.05",
                    "priceChangePercent": "1.25",
                    "highPrice": "48000",
                    "lowPrice": "46000",
                    "volume": "1234",
                    "quoteVolume": "58000000",
                }
            ]

        with tempfile.TemporaryDirectory() as tmpdir:
            jpath = Path(tmpdir) / "dash.jsonl"
            feed = BinancePublicFeed(fetcher=fake_binance, cache_ttl_seconds=0.0)
            service = DeskDashboardService(
                journal_path=jpath,
                initial_cash=Decimal("1000"),
                fee_bps=Decimal("100"),
                slippage_bps=Decimal("200"),
                market_feed=feed,
                watchlist=("BTCUSDT",),
            )
            server = create_server(host="127.0.0.1", port=0, service=service)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            base_url = f"http://127.0.0.1:{server.server_address[1]}"

            try:
                # 1) Static HTML UI
                status, ctype, html = _request(f"{base_url}/")
                self.assertEqual(status, 200)
                self.assertIn("text/html", ctype)
                self.assertIn("ARKUS Trading Desk", html)
                self.assertIn("PAPER_ONLY", html)

                # 2) Initial empty state
                status, _ct, raw = _request(f"{base_url}/api/state")
                self.assertEqual(status, 200)
                st0 = json.loads(raw)
                self.assertEqual(st0["operator"]["mode"], "PAPER_ONLY")
                self.assertEqual(st0["operator"]["cash"], "1000")
                self.assertFalse(st0["operator"]["halted"])

                # 2b) Refresh live market data (mocked Binance) and submit live-quote paper buy
                status, _ct, raw_mkt = _request(
                    f"{base_url}/api/market/refresh",
                    method="POST",
                    body={"symbols": ["BTCUSDT"], "force": True},
                )
                self.assertEqual(status, 200)
                mkt_state = json.loads(raw_mkt)
                self.assertEqual(mkt_state["market"]["tickers"][0]["symbol"], "BTCUSDT")
                self.assertEqual(mkt_state["market"]["tickers"][0]["bid"], "47500")

                status, _ct, raw_live_trade = _request(
                    f"{base_url}/api/trade",
                    method="POST",
                    body={"symbol": "BTCUSDT", "side": "buy", "quantity": "0.01", "use_live_quote": True},
                )
                self.assertEqual(status, 200)
                live_trade_state = json.loads(raw_live_trade)
                self.assertTrue(live_trade_state["last_outcome"]["approved"])
                self.assertEqual(live_trade_state["last_outcome"]["execution_status"], "filled")
                self.assertEqual(live_trade_state["last_outcome"]["source"], "binance-public")
                self.assertEqual(live_trade_state["operator"]["holdings"], {"BTCUSDT": "0.01"})

                # 3) Run synthetic A-G replay
                status, _ct, raw_rep = _request(f"{base_url}/api/replay", method="POST", body={})
                self.assertEqual(status, 200)
                rep_state = json.loads(raw_rep)
                self.assertEqual(rep_state["operator"]["cash"], "1007.404")
                self.assertEqual(rep_state["replay"]["net_pnl"], "7.404")
                self.assertEqual(len(rep_state["equity_curve"]), 3)
                self.assertEqual(len(rep_state["operator"]["recent_fills"]), 2)

                # 4) Submit a manual paper buy trade through full pipeline
                status, _ct, raw_tr = _request(
                    f"{base_url}/api/trade",
                    method="POST",
                    body={"symbol": "MOCK", "side": "buy", "quantity": "1", "bid": "100", "ask": "100"},
                )
                self.assertEqual(status, 200)
                tr_state = json.loads(raw_tr)
                self.assertTrue(tr_state["last_outcome"]["approved"])
                self.assertEqual(tr_state["last_outcome"]["execution_status"], "filled")
                self.assertEqual(tr_state["operator"]["holdings"], {"MOCK": "1"})

                # 5) Invalid trade input returns HTTP 400
                with self.assertRaises(HTTPError) as ctx:
                    _request(
                        f"{base_url}/api/trade",
                        method="POST",
                        body={"symbol": "MOCK", "side": "buy", "quantity": "abc", "bid": "100", "ask": "100"},
                    )
                self.assertEqual(ctx.exception.code, 400)

                # 6) Halt blocks subsequent trade, Reconcile resumes
                status, _ct, raw_halt = _request(
                    f"{base_url}/api/halt",
                    method="POST",
                    body={"reason": "manual test halt"},
                )
                self.assertEqual(status, 200)
                halt_state = json.loads(raw_halt)
                self.assertTrue(halt_state["operator"]["halted"])

                status, _ct, raw_blocked = _request(
                    f"{base_url}/api/trade",
                    method="POST",
                    body={"symbol": "MOCK", "side": "sell", "quantity": "1", "bid": "105", "ask": "105"},
                )
                self.assertEqual(status, 200)
                blocked_state = json.loads(raw_blocked)
                self.assertFalse(blocked_state["last_outcome"]["approved"])
                self.assertIn("SYSTEM_HALTED", blocked_state["last_outcome"]["reason_codes"])

                status, _ct, raw_rec = _request(f"{base_url}/api/reconcile", method="POST", body={})
                self.assertEqual(status, 200)
                rec_state = json.loads(raw_rec)
                self.assertFalse(rec_state["operator"]["halted"])
                self.assertTrue(rec_state["config"]["integrity_verified"])
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()

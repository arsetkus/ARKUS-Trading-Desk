"""Offline HTTP operator dashboard with read-only Binance public market data."""

import argparse
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading
from typing import Any, Sequence
import webbrowser

from .agents import (
    DeterministicAnalyst,
    DeterministicChallenger,
    DeterministicNewsAgent,
    QuotaTracker,
)
from .cli import _fmt_dec, _report_to_dict, build_default_replay_steps, build_operator_view
from .contracts import Candidate, MarketSnapshot, RiskPolicy, ZERO, deterministic_id
from .coordinator import DeskCoordinator, PaperAccountState
from .journal import AppendOnlyJournal, ReconciliationError
from .market_data import BinancePublicFeed, DEFAULT_WATCHLIST, MarketDataError
from .paper_executor import PaperExecutor
from .paper_simulator import PaperSimulator
from .replay import ReplayReport, run_replay
from .risk import RiskEngine

UI_HTML_PATH = Path(__file__).with_name("dashboard_ui.html")


def _default_policy() -> RiskPolicy:
    return RiskPolicy(
        policy_version="policy-v1",
        max_order_notional=Decimal("2000"),
        max_instrument_exposure=Decimal("2000"),
        max_aggregate_exposure=Decimal("2000"),
        max_position_count=5,
        max_daily_loss=Decimal("500"),
        max_drawdown=Decimal("500"),
        max_data_age_seconds=300,
        max_portfolio_age_seconds=300,
        approval_ttl_seconds=60,
    )


class DeskDashboardService:
    """Thread-safe service backing the local Trading Desk web dashboard."""

    def __init__(
        self,
        *,
        journal_path: Path | None = None,
        initial_cash: Decimal = Decimal("1000"),
        fee_bps: Decimal = Decimal("100"),
        slippage_bps: Decimal = Decimal("200"),
        policy: RiskPolicy | None = None,
        market_feed: BinancePublicFeed | None = None,
        watchlist: Sequence[str] = DEFAULT_WATCHLIST,
    ) -> None:
        self._lock = threading.RLock()
        self._journal_path = journal_path
        self._initial_cash = initial_cash
        self._fee_bps = fee_bps
        self._slippage_bps = slippage_bps
        self._policy = policy or _default_policy()
        self._journal = AppendOnlyJournal(journal_path)
        self._quota = QuotaTracker()
        self._quota.register_provider("news-feed", 100)
        self._market_feed = market_feed or BinancePublicFeed(quota_tracker=self._quota)
        self._watchlist = tuple(dict.fromkeys(s.strip().upper() for s in watchlist if s.strip()))
        self._last_replay: dict[str, Any] | None = None
        self._rebuild_runtime(at=datetime.now(timezone.utc))

    def _rebuild_runtime(self, *, at: datetime) -> None:
        sim = PaperSimulator(
            self._initial_cash,
            fee_bps=self._fee_bps,
            slippage_bps=self._slippage_bps,
        )
        self._account = PaperAccountState(
            sim,
            initial_cash=self._initial_cash,
            fee_bps=self._fee_bps,
            slippage_bps=self._slippage_bps,
            captured_at=at,
        )
        self._account.rebuild_from_journal(self._journal, at=at)
        self._risk_engine = RiskEngine(self._policy, self._journal)
        persisted_halted = False
        persisted_reason: str | None = None
        for entry in self._journal.entries():
            if entry.event_type == "halt":
                persisted_halted = True
                persisted_reason = str(entry.payload.get("reason", "halted"))
            elif entry.event_type == "reconciled":
                persisted_halted = False
                persisted_reason = None
        if persisted_halted and persisted_reason is not None:
            self._risk_engine._halted = True
            self._risk_engine._halt_reason = persisted_reason

        self._executor = PaperExecutor(
            simulator=self._account.simulator,
            risk_engine=self._risk_engine,
            journal=self._journal,
        )
        self._agents = {
            "analyst": DeterministicAnalyst(fee_bps=self._fee_bps),
            "news": DeterministicNewsAgent(quota_tracker=self._quota, provider_name="news-feed"),
            "challenger": DeterministicChallenger(),
        }
        self._coordinator = DeskCoordinator(
            account=self._account,
            risk_engine=self._risk_engine,
            executor=self._executor,
            journal=self._journal,
            agents=self._agents,
            assessment_deadline_seconds=0.25,
        )

    def get_state(self) -> dict[str, Any]:
        with self._lock:
            view = build_operator_view(
                self._journal,
                initial_cash=self._initial_cash,
                fee_bps=self._fee_bps,
                slippage_bps=self._slippage_bps,
                risk_engine=self._risk_engine,
                quota_tracker=self._quota,
                limit=25,
            )
            entries = self._journal.entries()
            equity_curve: list[dict[str, Any]] = [
                {
                    "label": "Start",
                    "cash": float(self._initial_cash),
                    "equity": float(self._initial_cash),
                }
            ]
            running_positions: dict[str, Decimal] = {}
            last_prices: dict[str, Decimal] = {}
            for entry in entries:
                if entry.event_type == "paper_execution" and entry.payload.get("status") == "filled":
                    p = entry.payload
                    sym = str(p["symbol"])
                    last_prices[sym] = Decimal(str(p["quote_price"]))
                    pos_after = Decimal(str(p["position_after"]))
                    if pos_after == ZERO:
                        running_positions.pop(sym, None)
                    else:
                        running_positions[sym] = pos_after
                    cash_after = Decimal(str(p["cash_after"]))
                    pos_val = sum((qty * last_prices[s] for s, qty in running_positions.items()), ZERO)
                    equity_curve.append(
                        {
                            "label": f"#{p['fill_sequence']} {p['side'].upper()} {sym}",
                            "cash": float(cash_after),
                            "equity": float(cash_after + pos_val),
                        }
                    )

            cached_tickers = self._market_feed.cached_tickers()
            # Live mark-to-market valuation for currently held symbols
            live_marks: dict[str, Decimal] = {}
            for sym, qty in self._account.simulator.holdings.items():
                if sym in cached_tickers:
                    live_marks[sym] = cached_tickers[sym].snapshot.last_price
                elif sym in last_prices:
                    live_marks[sym] = last_prices[sym]
            marked_equity = self._account.simulator.equity(live_marks) if live_marks or not self._account.simulator.holdings else self._account.simulator.cash

            market_rows = [
                {
                    "symbol": ticker.symbol,
                    "bid": _fmt_dec(ticker.snapshot.bid),
                    "ask": _fmt_dec(ticker.snapshot.ask),
                    "last_price": _fmt_dec(ticker.snapshot.last_price),
                    "change_24h_pct": _fmt_dec(ticker.price_change_pct),
                    "high_24h": _fmt_dec(ticker.high_24h),
                    "low_24h": _fmt_dec(ticker.low_24h),
                    "volume_24h": _fmt_dec(ticker.volume_24h),
                    "spread_bps": f"{ticker.spread_bps:.2f}",
                    "captured_at": ticker.snapshot.captured_at.isoformat(),
                    "source": ticker.snapshot.source,
                }
                for sym, ticker in sorted(cached_tickers.items())
            ]

            audit_tail = [
                {
                    "sequence": e.sequence,
                    "event_type": e.event_type,
                    "correlation_id": e.correlation_id,
                    "recorded_at": e.recorded_at.isoformat(),
                    "hash_prefix": e.entry_hash[:12],
                    "summary": self._summarize_entry(e.event_type, e.payload),
                }
                for e in entries[-20:]
            ]
            audit_tail.reverse()

            return {
                "operator": view.to_dict(),
                "config": {
                    "initial_cash": _fmt_dec(self._initial_cash),
                    "fee_bps": _fmt_dec(self._fee_bps),
                    "slippage_bps": _fmt_dec(self._slippage_bps),
                    "portfolio_version": self._account.portfolio_version,
                    "marked_equity": _fmt_dec(marked_equity),
                    "journal_path": str(self._journal_path) if self._journal_path else "in-memory",
                    "integrity_verified": self._journal.verify_integrity(),
                },
                "market": {
                    "provider": self._market_feed.provider_name,
                    "read_only": True,
                    "watchlist": list(self._watchlist),
                    "tickers": market_rows,
                    "last_fetched_at": (
                        self._market_feed.last_fetched_at.isoformat()
                        if self._market_feed.last_fetched_at
                        else None
                    ),
                    "last_error": self._market_feed.last_error,
                },
                "replay": self._last_replay,
                "equity_curve": equity_curve,
                "audit_log": audit_tail,
            }

    @staticmethod
    def _summarize_entry(event_type: str, payload: dict[str, Any]) -> str:
        if event_type == "paper_execution":
            status = payload.get("status")
            if status == "filled":
                return (
                    f"FILLED {payload.get('side')} {payload.get('quantity')} "
                    f"{payload.get('symbol')} @ {payload.get('fill_price')} (fee {payload.get('fee')})"
                )
            return f"{str(status).upper()} {payload.get('symbol')} ({payload.get('reason_code')})"
        if event_type == "risk_decision":
            approved = payload.get("approved")
            codes = ",".join(payload.get("reason_codes", []))
            return f"{'APPROVED' if approved else 'REJECTED'} {payload.get('symbol')} [{codes}]"
        if event_type == "halt":
            return f"HALTED: {payload.get('reason')}"
        if event_type == "reconciled":
            return f"RECONCILED ({payload.get('replayed_fills')} fills verified)"
        if event_type == "assessment":
            return f"{payload.get('agent')}: {payload.get('status')}"
        if event_type == "candidate":
            return f"{payload.get('side')} {payload.get('requested_quantity')} {payload.get('symbol')}"
        return event_type

    def refresh_market(
        self,
        *,
        symbols: Sequence[str] | None = None,
        force: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            target = tuple(dict.fromkeys(s.strip().upper() for s in symbols if s.strip())) if symbols else self._watchlist
            if symbols:
                self._watchlist = tuple(dict.fromkeys((*self._watchlist, *target)))
            try:
                self._market_feed.fetch_tickers(self._watchlist, force=force, optional=False)
            except MarketDataError:
                # Surface last_error in state without crashing dashboard
                pass
            return self.get_state()

    def run_synthetic_replay(self) -> dict[str, Any]:
        with self._lock:
            if self._journal_path is not None and self._journal_path.exists():
                self._journal_path.unlink()
            self._journal = AppendOnlyJournal(self._journal_path)
            self._quota = QuotaTracker()
            self._quota.register_provider("news-feed", 100)
            self._market_feed = BinancePublicFeed(quota_tracker=self._quota)
            base_time = datetime(2026, 12, 12, 8, 0, 0, tzinfo=timezone.utc)
            agents = {
                "analyst": DeterministicAnalyst(fee_bps=self._fee_bps),
                "news": DeterministicNewsAgent(quota_tracker=self._quota, provider_name="news-feed"),
                "challenger": DeterministicChallenger(),
            }
            report: ReplayReport = run_replay(
                steps=build_default_replay_steps(base_time),
                initial_cash=self._initial_cash,
                fee_bps=self._fee_bps,
                slippage_bps=self._slippage_bps,
                policy=self._policy,
                agents=agents,
                start_time=base_time,
                journal=self._journal,
            )
            self._last_replay = _report_to_dict(report)
            self._rebuild_runtime(at=datetime.now(timezone.utc))
            return self.get_state()

    def submit_paper_trade(
        self,
        *,
        symbol: str,
        side: str,
        quantity: str,
        bid: str | None = None,
        ask: str | None = None,
        use_live_quote: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            now = datetime.now(timezone.utc)
            clean_symbol = symbol.strip().upper()
            try:
                qty_dec = Decimal(str(quantity))
            except (InvalidOperation, ValueError) as exc:
                raise ValueError(f"invalid quantity: {exc}") from exc

            if use_live_quote:
                snapshot = self._market_feed.fetch_snapshot(clean_symbol, force=True)
                now = snapshot.captured_at
            else:
                try:
                    bid_dec = Decimal(str(bid))
                    ask_dec = Decimal(str(ask))
                except (InvalidOperation, ValueError) as exc:
                    raise ValueError(f"invalid bid/ask input: {exc}") from exc
                mid = (bid_dec + ask_dec) / Decimal("2")
                snap_id = deterministic_id("snap", clean_symbol, side, qty_dec, now)
                snapshot = MarketSnapshot(
                    snapshot_id=snap_id,
                    symbol=clean_symbol,
                    bid=bid_dec,
                    ask=ask_dec,
                    last_price=mid,
                    captured_at=now,
                )

            cand_id = deterministic_id("cand", clean_symbol, side, qty_dec, now)
            corr_id = deterministic_id("corr", cand_id)
            candidate = Candidate(
                candidate_id=cand_id,
                correlation_id=corr_id,
                strategy_id="live-quote-paper-ticket" if use_live_quote else "manual-paper-ticket",
                symbol=snapshot.symbol,
                side=side,  # type: ignore[arg-type]
                requested_quantity=qty_dec,
                trigger_price=snapshot.execution_price(side),  # type: ignore[arg-type]
                snapshot_id=snapshot.snapshot_id,
                snapshot_captured_at=snapshot.captured_at,
                created_at=now,
                expires_at=now + timedelta(seconds=60),
            )
            outcome = self._coordinator.process_candidate(candidate, snapshot, now=now)
            state = self.get_state()
            state["last_outcome"] = {
                "candidate_id": candidate.candidate_id,
                "approved": outcome.decision.approved,
                "reason_codes": list(outcome.decision.reason_codes),
                "execution_status": outcome.execution.status if outcome.execution else None,
                "execution_reason": outcome.execution.reason_code if outcome.execution else None,
                "latency_ms": round(outcome.latency.total_ms, 3),
                "source": snapshot.source,
            }
            return state

    def halt(self, reason: str) -> dict[str, Any]:
        with self._lock:
            now = datetime.now(timezone.utc)
            self._risk_engine.halt(reason.strip() or "operator halt", at=now)
            return self.get_state()

    def reconcile(self) -> dict[str, Any]:
        with self._lock:
            now = datetime.now(timezone.utc)
            self._coordinator.restart_and_reconcile(at=now)
            return self.get_state()


class DashboardRequestHandler(BaseHTTPRequestHandler):
    """Serves the local static UI and JSON API endpoints."""

    def __init__(self, *args: Any, service: DeskDashboardService, **kwargs: Any) -> None:
        self._service = service
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: HTTPStatus, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("JSON body must be an object")
        return data

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            html = UI_HTML_PATH.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(html)))
            self.end_headers()
            self.wfile.write(html)
            return

        if self.path == "/api/state":
            try:
                self._send_json(HTTPStatus.OK, self._service.get_state())
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return

        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        try:
            body = self._read_json_body()
            if self.path == "/api/market/refresh":
                symbols = body.get("symbols")
                if symbols is not None and not isinstance(symbols, list):
                    raise ValueError("symbols must be a list")
                state = self._service.refresh_market(
                    symbols=[str(s) for s in symbols] if symbols else None,
                    force=bool(body.get("force", True)),
                )
                self._send_json(HTTPStatus.OK, state)
                return
            if self.path == "/api/replay":
                self._send_json(HTTPStatus.OK, self._service.run_synthetic_replay())
                return
            if self.path == "/api/trade":
                state = self._service.submit_paper_trade(
                    symbol=str(body.get("symbol", "")),
                    side=str(body.get("side", "")),
                    quantity=str(body.get("quantity", "")),
                    bid=body.get("bid"),
                    ask=body.get("ask"),
                    use_live_quote=bool(body.get("use_live_quote", False)),
                )
                self._send_json(HTTPStatus.OK, state)
                return
            if self.path == "/api/halt":
                state = self._service.halt(str(body.get("reason", "operator halt")))
                self._send_json(HTTPStatus.OK, state)
                return
            if self.path == "/api/reconcile":
                self._send_json(HTTPStatus.OK, self._service.reconcile())
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})
        except (ValueError, KeyError, json.JSONDecodeError, MarketDataError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
        except ReconciliationError as exc:
            self._send_json(HTTPStatus.CONFLICT, {"error": str(exc)})


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    service: DeskDashboardService | None = None,
) -> ThreadingHTTPServer:
    """Create a bound ThreadingHTTPServer for the Trading Desk dashboard."""
    desk_service = service or DeskDashboardService()
    handler_cls = partial(DashboardRequestHandler, service=desk_service)
    return ThreadingHTTPServer((host, port), handler_cls)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="arkus-dashboard",
        description="Launch the local offline ARKUS Trading Desk web dashboard",
    )
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--journal", default=None, help="Optional JSONL journal file path")
    parser.add_argument("--initial-cash", default="1000")
    parser.add_argument("--fee-bps", default="100")
    parser.add_argument("--slippage-bps", default="200")
    parser.add_argument("--no-open", action="store_true", help="Do not open browser automatically")
    args = parser.parse_args(list(argv) if argv is not None else None)

    service = DeskDashboardService(
        journal_path=Path(args.journal) if args.journal else None,
        initial_cash=Decimal(args.initial_cash),
        fee_bps=Decimal(args.fee_bps),
        slippage_bps=Decimal(args.slippage_bps),
    )
    server = create_server(host=args.host, port=args.port, service=service)
    url = f"http://{server.server_address[0]}:{server.server_address[1]}"
    print(f"ARKUS Trading Desk dashboard listening on {url} (PAPER_ONLY)")
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down dashboard...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

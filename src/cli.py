"""Operator view and offline CLI for the ARKUS Trading Desk paper environment."""

import argparse
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import sys
from typing import Any, Sequence

from .agents import (
    DeterministicAnalyst,
    DeterministicChallenger,
    DeterministicNewsAgent,
    QuotaTracker,
)
from .contracts import Candidate, MarketSnapshot, RiskPolicy, ZERO
from .journal import AppendOnlyJournal
from .market_data import BinancePublicFeed, DEFAULT_WATCHLIST
from .replay import CandidateStep, MarkStep, ReplayReport, run_replay
from .risk import RiskEngine


@dataclass(frozen=True)
class OperatorView:
    """Operator summary showing paper mode, halt state, fills, rejections, and quotas."""

    mode: str
    halted: bool
    halt_reason: str | None
    cash: str
    holdings: dict[str, str]
    journal_entries: int
    active_reservations: int
    pending_candidates: list[str]
    recent_fills: list[dict[str, Any]]
    recent_rejections: list[dict[str, Any]]
    quotas: list[dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _fmt_dec(value: Decimal) -> str:
    return format(value.normalize(), "f") if value != ZERO else "0"


def build_operator_view(
    journal: AppendOnlyJournal,
    *,
    initial_cash: Decimal,
    fee_bps: Decimal = ZERO,
    slippage_bps: Decimal = ZERO,
    risk_engine: RiskEngine | None = None,
    quota_tracker: QuotaTracker | None = None,
    limit: int = 10,
) -> OperatorView:
    """Construct an OperatorView directly from the append-only journal and optional live state."""
    sim, _report = journal.reconstruct_simulator(
        initial_cash=initial_cash,
        fee_bps=fee_bps,
        slippage_bps=slippage_bps,
    )
    entries = journal.entries()

    persisted_halted = False
    persisted_reason: str | None = None
    decided_candidates: set[str] = set()
    all_candidates: list[str] = []
    rejections: list[dict[str, Any]] = []
    fills: list[dict[str, Any]] = []

    for entry in entries:
        p = entry.payload
        if entry.event_type == "halt":
            persisted_halted = True
            persisted_reason = str(p.get("reason", "halted"))
        elif entry.event_type == "reconciled":
            persisted_halted = False
            persisted_reason = None
        elif entry.event_type == "candidate":
            cid = p.get("candidate_id")
            if isinstance(cid, str):
                all_candidates.append(cid)
        elif entry.event_type == "risk_decision":
            cid = p.get("candidate_id")
            if isinstance(cid, str):
                decided_candidates.add(cid)
            if not p.get("approved", False):
                rejections.append(
                    {
                        "stage": "risk",
                        "correlation_id": entry.correlation_id,
                        "symbol": p.get("symbol"),
                        "reason_codes": p.get("reason_codes", []),
                        "at": p.get("decided_at"),
                    }
                )
        elif entry.event_type == "paper_execution":
            status = p.get("status")
            if status == "filled":
                fills.append(
                    {
                        "sequence": p.get("fill_sequence"),
                        "symbol": p.get("symbol"),
                        "side": p.get("side"),
                        "quantity": p.get("quantity"),
                        "fill_price": p.get("fill_price"),
                        "fee": p.get("fee"),
                        "cash_after": p.get("cash_after"),
                    }
                )
            elif status == "rejected":
                rejections.append(
                    {
                        "stage": "execution",
                        "correlation_id": entry.correlation_id,
                        "symbol": p.get("symbol"),
                        "reason_codes": [p.get("reason_code")],
                        "at": p.get("executed_at"),
                    }
                )

    halted = risk_engine.is_halted if risk_engine is not None else persisted_halted
    halt_reason = risk_engine.halt_reason if risk_engine is not None else persisted_reason
    active_res = len(risk_engine.active_reservations()) if risk_engine is not None else 0
    pending = [cid for cid in all_candidates if cid not in decided_candidates]

    quotas = [
        {
            "provider": q.provider,
            "used": q.used,
            "limit": q.limit,
            "remaining": q.remaining,
            "warning": q.warning,
            "optional_stopped": q.optional_stopped,
            "exhausted": q.exhausted,
        }
        for q in (quota_tracker.all_statuses() if quota_tracker is not None else ())
    ]

    return OperatorView(
        mode="PAPER_ONLY",
        halted=halted,
        halt_reason=halt_reason,
        cash=_fmt_dec(sim.cash),
        holdings={sym: _fmt_dec(qty) for sym, qty in sorted(sim.holdings.items())},
        journal_entries=len(entries),
        active_reservations=active_res,
        pending_candidates=pending[-limit:],
        recent_fills=fills[-limit:],
        recent_rejections=rejections[-limit:],
        quotas=quotas,
    )


def build_default_replay_steps(base_time: datetime) -> list[Any]:
    """Construct the canonical A-G synthetic replay sequence for CLI demonstrations."""
    t_a = base_time + timedelta(seconds=10)
    t_b = base_time + timedelta(seconds=20)
    t_c = base_time + timedelta(seconds=30)
    t_d = base_time + timedelta(seconds=40)
    t_e = base_time + timedelta(seconds=50)
    t_f = base_time + timedelta(seconds=60)

    def _cand(cid: str, side: str, qty: str, price: str, snap_id: str, at: datetime) -> Candidate:
        return Candidate(
            candidate_id=cid,
            correlation_id=f"corr-{cid}",
            strategy_id="worksheet-v1",
            symbol="MOCK",
            side=side,  # type: ignore[arg-type]
            requested_quantity=Decimal(qty),
            trigger_price=Decimal(price),
            snapshot_id=snap_id,
            snapshot_captured_at=at,
            created_at=at,
            expires_at=at + timedelta(seconds=120),
        )

    def _snap(snap_id: str, price: str, at: datetime) -> MarketSnapshot:
        p = Decimal(price)
        return MarketSnapshot(
            snapshot_id=snap_id,
            symbol="MOCK",
            bid=p,
            ask=p,
            last_price=p,
            captured_at=at,
        )

    return [
        CandidateStep(_cand("step-A", "buy", "2", "100", "snap-A", t_a), _snap("snap-A", "100", t_a), at=t_a),
        MarkStep({"MOCK": Decimal("115")}, at=t_b),
        CandidateStep(_cand("step-C", "sell", "3", "110", "snap-C", t_c), _snap("snap-C", "110", t_c), at=t_c),
        CandidateStep(_cand("step-D", "buy", "8", "100", "snap-D", t_d), _snap("snap-D", "100", t_d), at=t_d),
        MarkStep({"MOCK": Decimal("0")}, at=t_e),
        CandidateStep(_cand("step-F", "sell", "2", "110", "snap-F", t_f), _snap("snap-F", "110", t_f), at=t_f),
    ]


def _report_to_dict(report: ReplayReport) -> dict[str, Any]:
    return {
        "total_candidates": report.total_candidates,
        "approved_count": report.approved_count,
        "rejected_count": report.rejected_count,
        "filled_count": report.filled_count,
        "duplicate_count": report.duplicate_count,
        "fill_rate": _fmt_dec(report.fill_rate),
        "opening_cash": _fmt_dec(report.opening_cash),
        "closing_cash": _fmt_dec(report.closing_cash),
        "closing_equity": _fmt_dec(report.closing_equity),
        "gross_pnl": _fmt_dec(report.gross_pnl),
        "total_fees": _fmt_dec(report.total_fees),
        "total_slippage_cost": _fmt_dec(report.total_slippage_cost),
        "net_pnl": _fmt_dec(report.net_pnl),
        "stressed_net_pnl": _fmt_dec(report.stressed_net_pnl),
        "max_drawdown": _fmt_dec(report.max_drawdown),
        "reconciliation_diff": _fmt_dec(report.reconciliation_diff),
        "admission_to_risk_p95_ms": round(report.admission_to_risk_p95_ms, 3),
        "risk_to_ack_p95_ms": round(report.risk_to_ack_p95_ms, 3),
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="arkus-desk",
        description="ARKUS Trading Desk offline paper-trading operator CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_replay = sub.add_parser("replay", help="Run synthetic A-G paper replay and print validation metrics")
    p_replay.add_argument("--initial-cash", default="1000")
    p_replay.add_argument("--fee-bps", default="100")
    p_replay.add_argument("--slippage-bps", default="200")
    p_replay.add_argument("--journal", default=None, help="Optional JSONL journal output path")
    p_replay.add_argument("--json", action="store_true", help="Output JSON")

    p_status = sub.add_parser("status", help="Inspect reconciled operator status from a journal file")
    p_status.add_argument("--journal", required=True)
    p_status.add_argument("--initial-cash", default="1000")
    p_status.add_argument("--fee-bps", default="100")
    p_status.add_argument("--slippage-bps", default="200")
    p_status.add_argument("--json", action="store_true")

    p_halt = sub.add_parser("halt", help="Record an operator halt event in a journal file")
    p_halt.add_argument("--journal", required=True)
    p_halt.add_argument("--reason", required=True)

    p_rec = sub.add_parser("reconcile", help="Verify journal integrity and clear persisted halt")
    p_rec.add_argument("--journal", required=True)
    p_rec.add_argument("--initial-cash", default="1000")
    p_rec.add_argument("--fee-bps", default="100")
    p_rec.add_argument("--slippage-bps", default="200")
    p_rec.add_argument("--json", action="store_true")

    p_mkt = sub.add_parser("market", help="Fetch read-only public Binance spot quotes")
    p_mkt.add_argument("--symbols", nargs="+", default=list(DEFAULT_WATCHLIST))
    p_mkt.add_argument("--json", action="store_true")

    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.command == "replay":
        initial_cash = Decimal(args.initial_cash)
        fee_bps = Decimal(args.fee_bps)
        slippage_bps = Decimal(args.slippage_bps)
        journal = AppendOnlyJournal(Path(args.journal) if args.journal else None)
        base_time = datetime(2026, 12, 12, 8, 0, 0, tzinfo=timezone.utc)
        policy = RiskPolicy(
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
        quota = QuotaTracker()
        quota.register_provider("news-feed", 100)
        agents = {
            "analyst": DeterministicAnalyst(fee_bps=fee_bps),
            "news": DeterministicNewsAgent(quota_tracker=quota, provider_name="news-feed"),
            "challenger": DeterministicChallenger(),
        }
        report = run_replay(
            steps=build_default_replay_steps(base_time),
            initial_cash=initial_cash,
            fee_bps=fee_bps,
            slippage_bps=slippage_bps,
            policy=policy,
            agents=agents,
            start_time=base_time,
            journal=journal,
        )
        view = build_operator_view(
            journal,
            initial_cash=initial_cash,
            fee_bps=fee_bps,
            slippage_bps=slippage_bps,
            quota_tracker=quota,
        )
        payload = {"replay": _report_to_dict(report), "operator": view.to_dict()}
        if args.json:
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"MODE: {view.mode} | HALTED: {view.halted}")
            print(
                f"Cash: {view.cash} | Net PnL: {payload['replay']['net_pnl']} | "
                f"Gross PnL: {payload['replay']['gross_pnl']} | Fees: {payload['replay']['total_fees']}"
            )
            print(
                f"Fills: {report.filled_count}/{report.total_candidates} | "
                f"Max Drawdown: {payload['replay']['max_drawdown']} | "
                f"Reconciliation Diff: {payload['replay']['reconciliation_diff']}"
            )
        return 0

    if args.command == "status":
        journal = AppendOnlyJournal(Path(args.journal))
        view = build_operator_view(
            journal,
            initial_cash=Decimal(args.initial_cash),
            fee_bps=Decimal(args.fee_bps),
            slippage_bps=Decimal(args.slippage_bps),
        )
        if args.json:
            print(json.dumps(view.to_dict(), indent=2, sort_keys=True))
        else:
            print(
                f"MODE: {view.mode} | HALTED: {view.halted} | Cash: {view.cash} | "
                f"Holdings: {view.holdings} | Fills: {len(view.recent_fills)}"
            )
        return 0

    if args.command == "halt":
        journal = AppendOnlyJournal(Path(args.journal))
        now = datetime.now(timezone.utc)
        journal.append("halt", "operator-cli", {"reason": args.reason}, recorded_at=now)
        print(f"Halt recorded in {args.journal}: {args.reason}")
        return 0

    if args.command == "reconcile":
        journal = AppendOnlyJournal(Path(args.journal))
        now = datetime.now(timezone.utc)
        _sim, rec_report = journal.reconstruct_simulator(
            initial_cash=Decimal(args.initial_cash),
            fee_bps=Decimal(args.fee_bps),
            slippage_bps=Decimal(args.slippage_bps),
        )
        journal.append(
            "reconciled",
            "operator-cli",
            {
                "verified_entries": rec_report.verified_entries,
                "replayed_fills": rec_report.replayed_fills,
            },
            recorded_at=now,
        )
        out = {
            "verified_entries": rec_report.verified_entries,
            "replayed_fills": rec_report.replayed_fills,
            "cash": _fmt_dec(rec_report.cash),
            "holdings": {sym: _fmt_dec(qty) for sym, qty in rec_report.holdings},
        }
        if args.json:
            print(json.dumps(out, indent=2, sort_keys=True))
        else:
            print(
                f"Reconciled {rec_report.verified_entries} journal entries, "
                f"{rec_report.replayed_fills} fills, cash={out['cash']}"
            )
        return 0

    if args.command == "market":
        feed = BinancePublicFeed()
        tickers = feed.fetch_tickers(args.symbols, force=True)
        rows = [
            {
                "symbol": t.symbol,
                "bid": _fmt_dec(t.snapshot.bid),
                "ask": _fmt_dec(t.snapshot.ask),
                "last": _fmt_dec(t.snapshot.last_price),
                "change_24h_pct": _fmt_dec(t.price_change_pct),
                "spread_bps": f"{t.spread_bps:.2f}",
                "source": t.snapshot.source,
                "captured_at": t.snapshot.captured_at.isoformat(),
            }
            for t in tickers.values()
        ]
        if args.json:
            print(json.dumps(rows, indent=2, sort_keys=True))
        else:
            for row in rows:
                print(
                    f"{row['symbol']}: bid={row['bid']} ask={row['ask']} "
                    f"last={row['last']} 24h={row['change_24h_pct']}% spread={row['spread_bps']}bps"
                )
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())

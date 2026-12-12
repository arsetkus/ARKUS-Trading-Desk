"""Unit tests for DeskCoordinator parallel assessments, restart reconciliation, and ReplayRunner."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import threading
import time
import unittest

from src.contracts import Assessment, Candidate, MarketSnapshot, RiskPolicy, deterministic_id
from src.coordinator import DeskCoordinator, PaperAccountState
from src.journal import AppendOnlyJournal
from src.paper_executor import PaperExecutor
from src.paper_simulator import PaperSimulator
from src.replay import CandidateStep, HaltStep, MarkStep, ReconcileStep, run_replay
from src.risk import RiskEngine

D = Decimal
UTC = timezone.utc
T0 = datetime(2026, 12, 12, 8, 0, 0, tzinfo=UTC)


def make_policy(**overrides) -> RiskPolicy:
    params = dict(
        policy_version="policy-v1",
        max_order_notional=D("2000"),
        max_instrument_exposure=D("2000"),
        max_aggregate_exposure=D("2000"),
        max_position_count=5,
        max_daily_loss=D("500"),
        max_drawdown=D("500"),
        max_data_age_seconds=300,
        max_portfolio_age_seconds=300,
        approval_ttl_seconds=60,
    )
    params.update(overrides)
    return RiskPolicy(**params)


def ok_agents(delay_by_agent: dict[str, float] | None = None, fail_agent: str | None = None):
    delays = delay_by_agent or {}

    def _make(agent_name: str):
        def _run(candidate: Candidate, snapshot: MarketSnapshot) -> Assessment:
            delay = delays.get(agent_name, 0.0)
            if delay > 0:
                time.sleep(delay)
            if fail_agent == agent_name:
                raise RuntimeError(f"{agent_name} boom")
            return Assessment(
                assessment_id=deterministic_id("asmt", candidate.candidate_id, agent_name),
                candidate_id=candidate.candidate_id,
                correlation_id=candidate.correlation_id,
                agent=agent_name,  # type: ignore[arg-type]
                status="available",
                submitted_at=candidate.created_at,
                summary=f"{agent_name} ok for {snapshot.symbol}",
            )

        return _run

    return {name: _make(name) for name in ("analyst", "news", "challenger")}


def make_snapshot(symbol: str, price: Decimal, at: datetime, idx: int) -> MarketSnapshot:
    return MarketSnapshot(
        snapshot_id=f"snap-{idx}",
        symbol=symbol,
        bid=price,
        ask=price,
        last_price=price,
        captured_at=at,
    )


def make_candidate(
    cid: str,
    *,
    symbol: str,
    side: str,
    qty: Decimal,
    price: Decimal,
    snapshot_id: str,
    at: datetime,
) -> Candidate:
    return Candidate(
        candidate_id=cid,
        correlation_id=f"corr-{cid}",
        strategy_id="replay-v1",
        symbol=symbol,
        side=side,  # type: ignore[arg-type]
        requested_quantity=qty,
        trigger_price=price,
        snapshot_id=snapshot_id,
        snapshot_captured_at=at,
        created_at=at,
        expires_at=at + timedelta(seconds=120),
    )


class CoordinatorAndReplayTests(unittest.TestCase):
    def test_parallel_assessments_timeout_blocks_execution_and_journals(self):
        journal = AppendOnlyJournal()
        sim = PaperSimulator(D("1000"), fee_bps=D("100"), slippage_bps=D("200"))
        account = PaperAccountState(
            sim,
            initial_cash=D("1000"),
            fee_bps=D("100"),
            slippage_bps=D("200"),
            captured_at=T0,
        )
        risk = RiskEngine(make_policy(), journal)
        executor = PaperExecutor(simulator=sim, risk_engine=risk, journal=journal)
        coordinator = DeskCoordinator(
            account=account,
            risk_engine=risk,
            executor=executor,
            journal=journal,
            agents=ok_agents(delay_by_agent={"news": 0.30}, fail_agent="challenger"),
            assessment_deadline_seconds=0.05,
        )

        snap = make_snapshot("MOCK", D("100"), T0, 1)
        cand = make_candidate("c1", symbol="MOCK", side="buy", qty=D("2"), price=D("100"), snapshot_id="snap-1", at=T0)
        outcome = coordinator.process_candidate(cand, snap, now=T0)

        self.assertFalse(outcome.decision.approved)
        self.assertIn("UNAVAILABLE_ASSESSMENT:news:timed_out", outcome.decision.reason_codes)
        self.assertIn("UNAVAILABLE_ASSESSMENT:challenger:unavailable", outcome.decision.reason_codes)
        self.assertIsNone(outcome.execution)
        self.assertEqual(sim.journal, ())
        statuses = {a.agent: a.status for a in outcome.assessments}
        self.assertEqual(statuses, {"analyst": "available", "news": "timed_out", "challenger": "unavailable"})
        self.assertEqual(len(journal.entries("assessment")), 3)

    def test_parallel_agents_run_concurrently_and_restart_reconciles(self):
        # Three 0.04s agents with 0.25s deadline finish concurrently well under 0.12s
        active = 0
        max_active = 0
        lock = threading.Lock()

        def tracked_agent(name: str):
            def _run(candidate: Candidate, snapshot: MarketSnapshot) -> Assessment:
                nonlocal active, max_active
                with lock:
                    active += 1
                    max_active = max(max_active, active)
                time.sleep(0.03)
                with lock:
                    active -= 1
                return Assessment(
                    assessment_id=deterministic_id("asmt", candidate.candidate_id, name),
                    candidate_id=candidate.candidate_id,
                    correlation_id=candidate.correlation_id,
                    agent=name,  # type: ignore[arg-type]
                    status="available",
                    submitted_at=candidate.created_at,
                )

            return _run

        with tempfile.TemporaryDirectory() as tmpdir:
            jpath = Path(tmpdir) / "desk.jsonl"
            journal = AppendOnlyJournal(jpath)
            sim = PaperSimulator(D("1000"), fee_bps=D("100"), slippage_bps=D("200"))
            account = PaperAccountState(
                sim,
                initial_cash=D("1000"),
                fee_bps=D("100"),
                slippage_bps=D("200"),
                captured_at=T0,
            )
            risk = RiskEngine(make_policy(), journal)
            executor = PaperExecutor(simulator=sim, risk_engine=risk, journal=journal)
            agents = {name: tracked_agent(name) for name in ("analyst", "news", "challenger")}
            coordinator = DeskCoordinator(
                account=account,
                risk_engine=risk,
                executor=executor,
                journal=journal,
                agents=agents,
                assessment_deadline_seconds=0.25,
            )

            snap = make_snapshot("MOCK", D("100"), T0, 1)
            cand = make_candidate("c1", symbol="MOCK", side="buy", qty=D("2"), price=D("100"), snapshot_id="snap-1", at=T0)
            out1 = coordinator.process_candidate(cand, snap, now=T0, intent_id="fixed-intent-1")
            self.assertGreaterEqual(max_active, 2)
            self.assertTrue(out1.decision.approved)
            self.assertIsNotNone(out1.execution)
            self.assertEqual(out1.execution.status, "filled")
            self.assertEqual(out1.portfolio_after.cash, D("793.96"))
            self.assertEqual(out1.portfolio_after.portfolio_version, 1)

            # Simulate restart from persisted journal
            journal2 = AppendOnlyJournal(jpath)
            sim2 = PaperSimulator(D("1000"), fee_bps=D("100"), slippage_bps=D("200"))
            account2 = PaperAccountState(
                sim2,
                initial_cash=D("1000"),
                fee_bps=D("100"),
                slippage_bps=D("200"),
                captured_at=T0 + timedelta(seconds=5),
            )
            risk2 = RiskEngine(make_policy(), journal2)
            executor2 = PaperExecutor(simulator=sim2, risk_engine=risk2, journal=journal2)
            coordinator2 = DeskCoordinator(
                account=account2,
                risk_engine=risk2,
                executor=executor2,
                journal=journal2,
                agents=ok_agents(),
                assessment_deadline_seconds=0.25,
            )
            report = coordinator2.restart_and_reconcile(at=T0 + timedelta(seconds=5))
            self.assertEqual(report.replayed_fills, 1)
            self.assertEqual(account2.simulator.cash, D("793.96"))
            self.assertEqual(account2.simulator.holdings, {"MOCK": D("2")})
            self.assertEqual(account2.portfolio_version, 1)

            # Re-submitting the same intent_id after restart creates zero additional paper orders
            cand2 = make_candidate(
                "c2",
                symbol="MOCK",
                side="buy",
                qty=D("2"),
                price=D("100"),
                snapshot_id="snap-1",
                at=T0 + timedelta(seconds=6),
            )
            out2 = coordinator2.process_candidate(
                cand2,
                make_snapshot("MOCK", D("100"), T0 + timedelta(seconds=6), 1),
                now=T0 + timedelta(seconds=6),
                intent_id="fixed-intent-1",
            )
            self.assertEqual(out2.execution.status, "duplicate")
            self.assertEqual(len(account2.simulator.journal), 1)

    def test_replay_worksheet_a_through_g_matches_hand_calculations(self):
        # Replays steps A..G from docs/paper-simulator-replay.md
        t_a = T0 + timedelta(seconds=10)
        t_b = T0 + timedelta(seconds=20)
        t_c = T0 + timedelta(seconds=30)
        t_d = T0 + timedelta(seconds=40)
        t_e = T0 + timedelta(seconds=50)
        t_f = T0 + timedelta(seconds=60)

        steps = [
            # A: Buy 2 @ 100 -> cash 793.96
            CandidateStep(
                candidate=make_candidate("step-A", symbol="MOCK", side="buy", qty=D("2"), price=D("100"), snapshot_id="snap-A", at=t_a),
                snapshot=MarketSnapshot(
                    snapshot_id="snap-A", symbol="MOCK", bid=D("100"), ask=D("100"), last_price=D("100"), captured_at=t_a
                ),
                at=t_a,
            ),
            # B: Mark 115 -> equity 1023.96
            MarkStep(marks={"MOCK": D("115")}, at=t_b),
            # C: Attempt sell 3 @ 110 -> rejected (insufficient holdings)
            CandidateStep(
                candidate=make_candidate("step-C", symbol="MOCK", side="sell", qty=D("3"), price=D("110"), snapshot_id="snap-C", at=t_c),
                snapshot=MarketSnapshot(
                    snapshot_id="snap-C", symbol="MOCK", bid=D("110"), ask=D("110"), last_price=D("110"), captured_at=t_c
                ),
                at=t_c,
            ),
            # D: Attempt buy 8 @ 100 -> rejected (insufficient cash)
            CandidateStep(
                candidate=make_candidate("step-D", symbol="MOCK", side="buy", qty=D("8"), price=D("100"), snapshot_id="snap-D", at=t_d),
                snapshot=MarketSnapshot(
                    snapshot_id="snap-D", symbol="MOCK", bid=D("100"), ask=D("100"), last_price=D("100"), captured_at=t_d
                ),
                at=t_d,
            ),
            # E: Mark 0 -> equity 793.96 (drawdown = 230)
            MarkStep(marks={"MOCK": D("0")}, at=t_e),
            # F: Sell 2 @ 110 -> cash 1007.404, flat
            CandidateStep(
                candidate=make_candidate("step-F", symbol="MOCK", side="sell", qty=D("2"), price=D("110"), snapshot_id="snap-F", at=t_f),
                snapshot=MarketSnapshot(
                    snapshot_id="snap-F", symbol="MOCK", bid=D("110"), ask=D("110"), last_price=D("110"), captured_at=t_f
                ),
                at=t_f,
            ),
        ]

        report = run_replay(
            steps=steps,
            initial_cash=D("1000"),
            fee_bps=D("100"),
            slippage_bps=D("200"),
            policy=make_policy(),
            agents=ok_agents(),
            start_time=T0,
            assessment_deadline_seconds=0.25,
        )

        self.assertEqual(report.total_candidates, 4)
        self.assertEqual(report.approved_count, 2)
        self.assertEqual(report.rejected_count, 2)
        self.assertEqual(report.filled_count, 2)
        self.assertEqual(report.fill_rate, D("1"))
        self.assertEqual(report.closing_cash, D("1007.404"))
        self.assertEqual(report.closing_equity, D("1007.404"))
        self.assertEqual(report.gross_pnl, D("20"))
        self.assertEqual(report.total_fees, D("4.196"))
        self.assertEqual(report.total_slippage_cost, D("8.4"))
        self.assertEqual(report.net_pnl, D("7.404"))
        self.assertEqual(report.max_drawdown, D("230"))
        self.assertEqual(report.reconciliation_diff, D("0"))
        self.assertLess(report.stressed_net_pnl, report.net_pnl)

    def test_replay_halt_and_reconcile_workflow(self):
        t1 = T0 + timedelta(seconds=10)
        t2 = T0 + timedelta(seconds=20)
        t3 = T0 + timedelta(seconds=30)
        t4 = T0 + timedelta(seconds=40)

        steps = [
            HaltStep(reason="operator drill", at=t1),
            CandidateStep(
                candidate=make_candidate("halted-c", symbol="MOCK", side="buy", qty=D("1"), price=D("100"), snapshot_id="s1", at=t2),
                snapshot=MarketSnapshot(
                    snapshot_id="s1", symbol="MOCK", bid=D("100"), ask=D("100"), last_price=D("100"), captured_at=t2
                ),
                at=t2,
            ),
            ReconcileStep(at=t3),
            CandidateStep(
                candidate=make_candidate("resumed-c", symbol="MOCK", side="buy", qty=D("1"), price=D("100"), snapshot_id="s2", at=t4),
                snapshot=MarketSnapshot(
                    snapshot_id="s2", symbol="MOCK", bid=D("100"), ask=D("100"), last_price=D("100"), captured_at=t4
                ),
                at=t4,
            ),
        ]

        report = run_replay(
            steps=steps,
            initial_cash=D("1000"),
            policy=make_policy(),
            agents=ok_agents(),
            start_time=T0,
        )
        self.assertEqual(report.total_candidates, 2)
        self.assertFalse(report.outcomes[0].decision.approved)
        self.assertEqual(report.outcomes[0].decision.reason_codes, ("SYSTEM_HALTED",))
        self.assertTrue(report.outcomes[1].decision.approved)
        self.assertEqual(report.filled_count, 1)
        self.assertEqual(report.reconciliation_diff, D("0"))


if __name__ == "__main__":
    unittest.main()

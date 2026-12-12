"""Unit tests for deterministic agents, QuotaTracker, OperatorView, and CLI."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import io
import json
from pathlib import Path
import tempfile
import unittest

from src.agents import (
    DeterministicAnalyst,
    DeterministicChallenger,
    DeterministicNewsAgent,
    NewsEvent,
    QuotaExceededError,
    QuotaTracker,
    ThresholdHunter,
)
from src.cli import main
from src.contracts import MarketSnapshot, RiskPolicy
from src.coordinator import DeskCoordinator, PaperAccountState
from src.journal import AppendOnlyJournal
from src.paper_executor import PaperExecutor
from src.paper_simulator import PaperSimulator
from src.risk import RiskEngine

D = Decimal
UTC = timezone.utc
T0 = datetime(2026, 12, 12, 8, 0, 0, tzinfo=UTC)


def make_policy() -> RiskPolicy:
    return RiskPolicy(
        policy_version="policy-v1",
        max_order_notional=D("1000"),
        max_instrument_exposure=D("1000"),
        max_aggregate_exposure=D("2000"),
        max_position_count=5,
        max_daily_loss=D("200"),
        max_drawdown=D("200"),
        max_data_age_seconds=60,
        max_portfolio_age_seconds=60,
        approval_ttl_seconds=30,
    )


class AgentsQuotaAndCliTests(unittest.TestCase):
    def test_quota_tracker_thresholds_warn_at_80_stop_optional_at_90_and_halt_at_100(self):
        tracker = QuotaTracker()
        tracker.register_provider("market-feed", 10)

        for _ in range(7):
            st = tracker.record_call("market-feed")
            self.assertFalse(st.warning)
            self.assertFalse(st.optional_stopped)

        st8 = tracker.record_call("market-feed")
        self.assertTrue(st8.warning)
        self.assertFalse(st8.optional_stopped)
        self.assertTrue(tracker.can_call("market-feed", optional=True))

        st9 = tracker.record_call("market-feed")
        self.assertTrue(st9.warning)
        self.assertTrue(st9.optional_stopped)
        self.assertFalse(tracker.can_call("market-feed", optional=True))
        with self.assertRaisesRegex(QuotaExceededError, "90%"):
            tracker.record_call("market-feed", optional=True)

        # Required call at 90% still succeeds until 100%
        st10 = tracker.record_call("market-feed", optional=False)
        self.assertTrue(st10.exhausted)
        self.assertEqual(st10.remaining, 0)
        with self.assertRaisesRegex(QuotaExceededError, "limit reached"):
            tracker.record_call("market-feed", optional=False)

    def test_hunter_and_deterministic_agents_end_to_end_pipeline(self):
        hunter = ThresholdHunter(buy_below=D("101"), sell_above=D("120"), default_quantity=D("2"))
        quota = QuotaTracker()
        quota.register_provider("news-feed", 2)

        def build_coordinator(events=(), max_spread=D("150"), max_cost=D("300")):
            journal = AppendOnlyJournal()
            sim = PaperSimulator(D("1000"), fee_bps=D("10"), slippage_bps=D("10"))
            account = PaperAccountState(
                sim,
                initial_cash=D("1000"),
                fee_bps=D("10"),
                slippage_bps=D("10"),
                captured_at=T0,
            )
            risk = RiskEngine(make_policy(), journal)
            executor = PaperExecutor(simulator=sim, risk_engine=risk, journal=journal)
            agents = {
                "analyst": DeterministicAnalyst(fee_bps=D("10"), max_total_cost_bps=max_cost),
                "news": DeterministicNewsAgent(
                    events=events,
                    max_news_age_seconds=300,
                    quota_tracker=quota,
                    provider_name="news-feed",
                ),
                "challenger": DeterministicChallenger(max_spread_bps=max_spread),
            }
            return DeskCoordinator(
                account=account,
                risk_engine=risk,
                executor=executor,
                journal=journal,
                agents=agents,
            )

        # 1) Normal snapshot triggers buy and fills
        coord1 = build_coordinator()
        snap_ok = MarketSnapshot(
            snapshot_id="s-ok",
            symbol="MOCK",
            bid=D("99.9"),
            ask=D("100.0"),
            last_price=D("99.95"),
            captured_at=T0,
        )
        cand1 = hunter.evaluate(snap_ok, now=T0)
        self.assertIsNotNone(cand1)
        out1 = coord1.process_candidate(cand1, snap_ok, now=T0)
        self.assertTrue(out1.decision.approved)
        self.assertEqual(out1.execution.status, "filled")

        # 2) Wide spread triggers Challenger blocking objection; stale blocking news ignored, fresh blocks
        blocking_ev = NewsEvent(
            event_id="ev-halt",
            symbol="MOCK",
            headline="Exchange pause",
            severity="blocking",
            published_at=T0 - timedelta(seconds=10),
        )
        coord2 = build_coordinator(events=[blocking_ev], max_spread=D("50"))
        snap_wide = MarketSnapshot(
            snapshot_id="s-wide",
            symbol="MOCK",
            bid=D("98"),
            ask=D("100"),
            last_price=D("99"),
            captured_at=T0,
        )
        cand2 = hunter.evaluate(snap_wide, now=T0)
        out2 = coord2.process_candidate(cand2, snap_wide, now=T0)
        self.assertFalse(out2.decision.approved)
        self.assertIn("BLOCKING_OBJECTION:news", out2.decision.reason_codes)
        self.assertIn("BLOCKING_OBJECTION:challenger", out2.decision.reason_codes)

        # 3) Third call exceeds news-feed quota (limit=2) -> unavailable assessment blocks
        coord3 = build_coordinator()
        out3 = coord3.process_candidate(cand1, snap_ok, now=T0)
        self.assertFalse(out3.decision.approved)
        self.assertIn("UNAVAILABLE_ASSESSMENT:news:unavailable", out3.decision.reason_codes)

    def test_cli_replay_status_halt_and_reconcile_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            jpath = Path(tmpdir) / "cli_journal.jsonl"

            buf_replay = io.StringIO()
            with redirect_stdout(buf_replay):
                rc = main(["replay", "--journal", str(jpath), "--json"])
            self.assertEqual(rc, 0)
            replay_out = json.loads(buf_replay.getvalue())
            self.assertEqual(replay_out["replay"]["closing_cash"], "1007.404")
            self.assertEqual(replay_out["replay"]["net_pnl"], "7.404")
            self.assertEqual(replay_out["replay"]["reconciliation_diff"], "0")
            self.assertEqual(replay_out["operator"]["mode"], "PAPER_ONLY")
            self.assertFalse(replay_out["operator"]["halted"])
            self.assertEqual(len(replay_out["operator"]["recent_fills"]), 2)
            self.assertEqual(len(replay_out["operator"]["recent_rejections"]), 2)

            # Halt and inspect status
            buf_halt = io.StringIO()
            with redirect_stdout(buf_halt):
                rc = main(["halt", "--journal", str(jpath), "--reason", "eod drill"])
            self.assertEqual(rc, 0)

            buf_status1 = io.StringIO()
            with redirect_stdout(buf_status1):
                rc = main(["status", "--journal", str(jpath), "--json"])
            self.assertEqual(rc, 0)
            st1 = json.loads(buf_status1.getvalue())
            self.assertTrue(st1["halted"])
            self.assertEqual(st1["halt_reason"], "eod drill")

            # Reconcile clears persisted halt
            buf_rec = io.StringIO()
            with redirect_stdout(buf_rec):
                rc = main(["reconcile", "--journal", str(jpath), "--json"])
            self.assertEqual(rc, 0)
            rec_out = json.loads(buf_rec.getvalue())
            self.assertEqual(rec_out["replayed_fills"], 2)
            self.assertEqual(rec_out["cash"], "1007.404")

            buf_status2 = io.StringIO()
            with redirect_stdout(buf_status2):
                rc = main(["status", "--journal", str(jpath), "--json"])
            self.assertEqual(rc, 0)
            st2 = json.loads(buf_status2.getvalue())
            self.assertFalse(st2["halted"])
            self.assertIsNone(st2["halt_reason"])


if __name__ == "__main__":
    unittest.main()

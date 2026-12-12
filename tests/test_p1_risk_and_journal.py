"""Unit tests for P1 versioned contracts, deterministic risk, journal, and paper executor."""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from src.contracts import (
    Assessment,
    Candidate,
    MarketSnapshot,
    OrderIntent,
    PortfolioSnapshot,
    RiskPolicy,
)
from src.journal import AppendOnlyJournal, REDACTED, ReconciliationError
from src.paper_executor import PaperExecutor
from src.paper_simulator import PaperSimulator
from src.risk import RiskEngine

D = Decimal
UTC = timezone.utc
T0 = datetime(2026, 12, 12, 8, 0, 0, tzinfo=UTC)


def make_policy(**overrides) -> RiskPolicy:
    params = dict(
        policy_version="policy-v1",
        max_order_notional=D("500"),
        max_instrument_exposure=D("600"),
        max_aggregate_exposure=D("800"),
        max_position_count=2,
        max_daily_loss=D("100"),
        max_drawdown=D("150"),
        max_data_age_seconds=30,
        max_portfolio_age_seconds=60,
        approval_ttl_seconds=20,
    )
    params.update(overrides)
    return RiskPolicy(**params)


def make_snapshot(
    symbol: str = "BTC-USD",
    *,
    snapshot_id: str = "snap-1",
    bid: Decimal = D("99"),
    ask: Decimal = D("100"),
    last_price: Decimal = D("99.5"),
    captured_at: datetime = T0,
) -> MarketSnapshot:
    return MarketSnapshot(
        snapshot_id=snapshot_id,
        symbol=symbol,
        bid=bid,
        ask=ask,
        last_price=last_price,
        captured_at=captured_at,
    )


def make_candidate(
    candidate_id: str = "cand-1",
    *,
    correlation_id: str = "corr-1",
    symbol: str = "BTC-USD",
    side: str = "buy",
    quantity: Decimal = D("4"),
    snapshot_id: str = "snap-1",
    created_at: datetime = T0,
    expires_in: int = 60,
) -> Candidate:
    return Candidate(
        candidate_id=candidate_id,
        correlation_id=correlation_id,
        strategy_id="momentum-v1",
        symbol=symbol,
        side=side,
        requested_quantity=quantity,
        trigger_price=D("100"),
        snapshot_id=snapshot_id,
        snapshot_captured_at=created_at,
        created_at=created_at,
        expires_at=created_at + timedelta(seconds=expires_in),
    )


def make_assessments(
    candidate_id: str = "cand-1",
    *,
    correlation_id: str = "corr-1",
    news_status: str = "available",
    challenger_blocking: bool = False,
) -> list[Assessment]:
    return [
        Assessment(
            assessment_id=f"{candidate_id}-analyst",
            candidate_id=candidate_id,
            correlation_id=correlation_id,
            agent="analyst",
            status="available",
            submitted_at=T0 + timedelta(seconds=1),
            estimated_cost_bps=D("15"),
            summary="liquidity ok",
        ),
        Assessment(
            assessment_id=f"{candidate_id}-news",
            candidate_id=candidate_id,
            correlation_id=correlation_id,
            agent="news",
            status=news_status,
            submitted_at=T0 + timedelta(seconds=1),
            summary="no macro halt",
        ),
        Assessment(
            assessment_id=f"{candidate_id}-challenger",
            candidate_id=candidate_id,
            correlation_id=correlation_id,
            agent="challenger",
            status="available",
            submitted_at=T0 + timedelta(seconds=1),
            blocking_objection=challenger_blocking,
            reason_codes=("SPREAD_WIDE",) if challenger_blocking else (),
            summary="checked",
        ),
    ]


def make_portfolio(
    *,
    version: int = 1,
    cash: Decimal = D("1000"),
    positions: dict[str, Decimal] | None = None,
    marks: dict[str, Decimal] | None = None,
    daily_realized_pnl: Decimal = D("0"),
    peak_equity: Decimal | None = None,
    captured_at: datetime = T0,
) -> PortfolioSnapshot:
    return PortfolioSnapshot.create(
        portfolio_version=version,
        cash=cash,
        positions=positions or {},
        marks=marks or {},
        daily_realized_pnl=daily_realized_pnl,
        peak_equity=peak_equity,
        captured_at=captured_at,
    )


class P1ContractsRiskJournalTests(unittest.TestCase):
    def test_contracts_require_utc_and_positive_decimals(self):
        naive = datetime(2026, 12, 12, 8, 0, 0)
        with self.assertRaisesRegex(ValueError, "UTC"):
            make_snapshot(captured_at=naive)
        with self.assertRaisesRegex(ValueError, "ask"):
            make_snapshot(bid=D("101"), ask=D("100"))
        with self.assertRaisesRegex(ValueError, "missing mark"):
            make_portfolio(positions={"BTC-USD": D("1")}, marks={})

    def test_identical_replay_inputs_yield_identical_decisions(self):
        now = T0 + timedelta(seconds=5)
        snap = make_snapshot()
        cand = make_candidate()
        port = make_portfolio()
        assessments = make_assessments()

        eng1 = RiskEngine(make_policy(), AppendOnlyJournal())
        dec1 = eng1.evaluate(
            candidate=cand,
            snapshot=snap,
            portfolio=port,
            assessments=assessments,
            now=now,
        )

        eng2 = RiskEngine(make_policy(), AppendOnlyJournal())
        dec2 = eng2.evaluate(
            candidate=cand,
            snapshot=snap,
            portfolio=port,
            assessments=list(reversed(assessments)),
            now=now,
        )

        self.assertTrue(dec1.approved)
        self.assertEqual(dec1, dec2)
        self.assertEqual(dec1.allowed_quantity, D("4"))
        self.assertEqual(dec1.reference_price, D("100"))
        self.assertEqual(dec1.reserved_notional, D("400"))

    def test_missing_timed_out_and_blocking_assessments_reject_and_journal(self):
        now = T0 + timedelta(seconds=5)
        snap = make_snapshot()
        cand = make_candidate()
        port = make_portfolio()

        # Missing challenger
        journal = AppendOnlyJournal()
        engine = RiskEngine(make_policy(), journal)
        partial = [a for a in make_assessments() if a.agent != "challenger"]
        dec_missing = engine.evaluate(
            candidate=cand, snapshot=snap, portfolio=port, assessments=partial, now=now
        )
        self.assertFalse(dec_missing.approved)
        self.assertIn("MISSING_ASSESSMENT:challenger", dec_missing.reason_codes)

        # Timed-out news
        dec_timeout = engine.evaluate(
            candidate=cand,
            snapshot=snap,
            portfolio=port,
            assessments=make_assessments(news_status="timed_out"),
            now=now,
        )
        self.assertFalse(dec_timeout.approved)
        self.assertIn("UNAVAILABLE_ASSESSMENT:news:timed_out", dec_timeout.reason_codes)

        # Blocking objection
        dec_blocked = engine.evaluate(
            candidate=cand,
            snapshot=snap,
            portfolio=port,
            assessments=make_assessments(challenger_blocking=True),
            now=now,
        )
        self.assertFalse(dec_blocked.approved)
        self.assertIn("BLOCKING_OBJECTION:challenger", dec_blocked.reason_codes)
        self.assertEqual(len(journal.entries("risk_decision")), 3)

    def test_stale_inputs_expired_candidate_and_risk_limits_reject(self):
        snap = make_snapshot()
        cand = make_candidate(quantity=D("4"))
        port = make_portfolio(daily_realized_pnl=D("-120"), peak_equity=D("1200"))

        engine = RiskEngine(make_policy(), AppendOnlyJournal())
        dec = engine.evaluate(
            candidate=cand,
            snapshot=snap,
            portfolio=port,
            assessments=make_assessments(),
            now=T0 + timedelta(seconds=65),
        )
        self.assertFalse(dec.approved)
        for expected in (
            "CANDIDATE_EXPIRED",
            "STALE_MARKET_DATA",
            "STALE_PORTFOLIO",
            "DAILY_LOSS_LIMIT",
            "DRAWDOWN_LIMIT",
        ):
            self.assertIn(expected, dec.reason_codes)

    def test_concurrent_reservations_prevent_exceeding_exposure_limit(self):
        # max_instrument_exposure=600, max_order_notional=500; two 400-notional buys race
        policy = make_policy(max_order_notional=D("500"), max_instrument_exposure=D("600"))
        engine = RiskEngine(policy, AppendOnlyJournal())
        snap = make_snapshot()
        port = make_portfolio(cash=D("2000"))
        now = T0 + timedelta(seconds=2)

        def submit(idx: int):
            cid = f"cand-{idx}"
            corr = f"corr-{idx}"
            cand = make_candidate(cid, correlation_id=corr, quantity=D("4"))
            return engine.evaluate(
                candidate=cand,
                snapshot=snap,
                portfolio=port,
                assessments=make_assessments(cid, correlation_id=corr),
                now=now,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            decisions = list(pool.map(submit, [1, 2]))

        approved = [d for d in decisions if d.approved]
        rejected = [d for d in decisions if not d.approved]
        self.assertEqual(len(approved), 1)
        self.assertEqual(len(rejected), 1)
        self.assertIn("MAX_INSTRUMENT_EXPOSURE_EXCEEDED", rejected[0].reason_codes)
        self.assertEqual(len(engine.active_reservations(at=now)), 1)

        # After approval TTL passes, reservation expires and second candidate can be approved
        later = now + timedelta(seconds=25)
        fresh_snap = make_snapshot(captured_at=later)
        fresh_port = make_portfolio(cash=D("2000"), captured_at=later)
        fresh_cand = Candidate(
            candidate_id="cand-3",
            correlation_id="corr-3",
            strategy_id="momentum-v1",
            symbol="BTC-USD",
            side="buy",
            requested_quantity=D("4"),
            trigger_price=D("100"),
            snapshot_id="snap-1",
            snapshot_captured_at=later,
            created_at=later,
            expires_at=later + timedelta(seconds=60),
        )
        fresh_assessments = [
            Assessment(
                assessment_id=f"cand-3-{agent}",
                candidate_id="cand-3",
                correlation_id="corr-3",
                agent=agent,
                status="available",
                submitted_at=later,
            )
            for agent in ("analyst", "news", "challenger")
        ]
        dec3 = engine.evaluate(
            candidate=fresh_cand,
            snapshot=fresh_snap,
            portfolio=fresh_port,
            assessments=fresh_assessments,
            now=later,
        )
        self.assertTrue(dec3.approved)

    def test_paper_executor_deduplicates_and_rejects_expired_or_changed_portfolio(self):
        journal = AppendOnlyJournal()
        engine = RiskEngine(make_policy(), journal)
        sim = PaperSimulator(D("1000"), fee_bps=D("100"), slippage_bps=D("200"))
        executor = PaperExecutor(simulator=sim, risk_engine=engine, journal=journal)

        snap = make_snapshot()
        cand = make_candidate(quantity=D("2"))
        port = make_portfolio(version=3, cash=D("1000"))
        dec = engine.evaluate(
            candidate=cand,
            snapshot=snap,
            portfolio=port,
            assessments=make_assessments(),
            now=T0 + timedelta(seconds=2),
        )
        self.assertTrue(dec.approved)

        # Expired approval check
        expired_intent = OrderIntent(
            intent_id="intent-exp",
            decision_id=dec.decision_id,
            candidate_id=cand.candidate_id,
            correlation_id=cand.correlation_id,
            symbol="BTC-USD",
            side="buy",
            quantity=D("2"),
            quote_price=D("100"),
            submitted_at=dec.expires_at,
        )
        exp_rec = executor.execute(expired_intent, dec, now=dec.expires_at)
        self.assertEqual(exp_rec.status, "rejected")
        self.assertEqual(exp_rec.reason_code, "APPROVAL_EXPIRED")
        self.assertEqual(sim.journal, ())

        # Re-evaluate and test portfolio version change
        cand2 = make_candidate("cand-2", correlation_id="corr-2", quantity=D("2"))
        dec2 = engine.evaluate(
            candidate=cand2,
            snapshot=snap,
            portfolio=port,
            assessments=make_assessments("cand-2", correlation_id="corr-2"),
            now=T0 + timedelta(seconds=3),
        )
        changed_intent = OrderIntent(
            intent_id="intent-changed",
            decision_id=dec2.decision_id,
            candidate_id=cand2.candidate_id,
            correlation_id=cand2.correlation_id,
            symbol="BTC-USD",
            side="buy",
            quantity=D("2"),
            quote_price=D("100"),
            submitted_at=T0 + timedelta(seconds=4),
        )
        chg_rec = executor.execute(
            changed_intent,
            dec2,
            now=T0 + timedelta(seconds=4),
            current_portfolio_version=4,
        )
        self.assertEqual(chg_rec.status, "rejected")
        self.assertEqual(chg_rec.reason_code, "PORTFOLIO_VERSION_CHANGED")
        self.assertEqual(sim.journal, ())

        # Re-evaluate and test valid fill + duplicate suppression
        cand3 = make_candidate("cand-3", correlation_id="corr-3", quantity=D("2"))
        dec3 = engine.evaluate(
            candidate=cand3,
            snapshot=snap,
            portfolio=port,
            assessments=make_assessments("cand-3", correlation_id="corr-3"),
            now=T0 + timedelta(seconds=5),
        )
        valid_intent = OrderIntent(
            intent_id="intent-ok",
            decision_id=dec3.decision_id,
            candidate_id=cand3.candidate_id,
            correlation_id=cand3.correlation_id,
            symbol="BTC-USD",
            side="buy",
            quantity=D("2"),
            quote_price=D("100"),
            submitted_at=T0 + timedelta(seconds=6),
        )
        fill_rec = executor.execute(
            valid_intent,
            dec3,
            now=T0 + timedelta(seconds=6),
            current_portfolio_version=3,
        )
        dup_rec = executor.execute(
            valid_intent,
            dec3,
            now=T0 + timedelta(seconds=7),
            current_portfolio_version=3,
        )
        self.assertEqual(fill_rec.status, "filled")
        self.assertEqual(fill_rec.cash_after, D("793.96"))
        self.assertEqual(dup_rec.status, "duplicate")
        self.assertEqual(len(sim.journal), 1)
        self.assertEqual(engine.active_reservations(), ())

    def test_position_count_order_notional_and_sell_holdings_bounds(self):
        journal = AppendOnlyJournal()
        policy = make_policy(
            max_order_notional=D("300"),
            max_position_count=1,
            max_instrument_exposure=D("1000"),
            max_aggregate_exposure=D("1000"),
        )
        engine = RiskEngine(policy, journal)
        now = T0 + timedelta(seconds=2)

        # Exceeds max_order_notional (4 * 100 = 400 > 300) and max_position_count (ETH held + BTC new = 2 > 1)
        port_with_eth = make_portfolio(
            cash=D("1000"),
            positions={"ETH-USD": D("1")},
            marks={"ETH-USD": D("200")},
        )
        dec_buy = engine.evaluate(
            candidate=make_candidate(symbol="BTC-USD", quantity=D("4")),
            snapshot=make_snapshot(symbol="BTC-USD"),
            portfolio=port_with_eth,
            assessments=make_assessments(),
            now=now,
        )
        self.assertFalse(dec_buy.approved)
        self.assertIn("MAX_ORDER_NOTIONAL_EXCEEDED", dec_buy.reason_codes)
        self.assertIn("MAX_POSITION_COUNT_EXCEEDED", dec_buy.reason_codes)

        # Selling more ETH than held is rejected
        dec_sell_too_much = engine.evaluate(
            candidate=make_candidate("cand-sell-1", correlation_id="corr-s1", symbol="ETH-USD", side="sell", quantity=D("2")),
            snapshot=make_snapshot(symbol="ETH-USD", bid=D("199"), ask=D("200"), last_price=D("199.5")),
            portfolio=port_with_eth,
            assessments=make_assessments("cand-sell-1", correlation_id="corr-s1"),
            now=now,
        )
        self.assertFalse(dec_sell_too_much.approved)
        self.assertIn("INSUFFICIENT_HOLDINGS", dec_sell_too_much.reason_codes)

        # Selling within held ETH is approved at bid reference price (199)
        dec_sell_ok = engine.evaluate(
            candidate=make_candidate("cand-sell-2", correlation_id="corr-s2", symbol="ETH-USD", side="sell", quantity=D("1")),
            snapshot=make_snapshot(symbol="ETH-USD", bid=D("199"), ask=D("200"), last_price=D("199.5")),
            portfolio=port_with_eth,
            assessments=make_assessments("cand-sell-2", correlation_id="corr-s2"),
            now=now,
        )
        self.assertTrue(dec_sell_ok.approved)
        self.assertEqual(dec_sell_ok.reference_price, D("199"))

    def test_journal_redaction_tamper_detection_halt_and_reconciliation(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            journal_path = Path(tmpdir) / "desk_journal.jsonl"
            journal = AppendOnlyJournal(journal_path)
            journal.append(
                "candidate",
                "corr-sec",
                {
                    "authorization": "Bearer top-secret-token",
                    "api_key": "my-api-key",
                    "note": "header Bearer abcdef123456 and sk-secretkey123456",
                },
                recorded_at=T0,
            )

            raw_text = journal_path.read_text(encoding="utf-8")
            self.assertNotIn("top-secret-token", raw_text)
            self.assertNotIn("my-api-key", raw_text)
            self.assertNotIn("abcdef123456", raw_text)
            self.assertNotIn("sk-secretkey123456", raw_text)
            self.assertIn(REDACTED, raw_text)

            engine = RiskEngine(make_policy(), journal)
            sim = PaperSimulator(D("1000"), fee_bps=D("100"), slippage_bps=D("200"))
            executor = PaperExecutor(simulator=sim, risk_engine=engine, journal=journal)

            snap = make_snapshot()
            cand = make_candidate(quantity=D("2"))
            port = make_portfolio(cash=D("1000"))
            dec = engine.evaluate(
                candidate=cand,
                snapshot=snap,
                portfolio=port,
                assessments=make_assessments(),
                now=T0 + timedelta(seconds=2),
            )
            intent = OrderIntent(
                intent_id="intent-persist",
                decision_id=dec.decision_id,
                candidate_id=cand.candidate_id,
                correlation_id=cand.correlation_id,
                symbol="BTC-USD",
                side="buy",
                quantity=D("2"),
                quote_price=D("100"),
                submitted_at=T0 + timedelta(seconds=3),
            )
            rec = executor.execute(intent, dec, now=T0 + timedelta(seconds=3))
            self.assertEqual(rec.status, "filled")

            # Journal unavailable forces halt and blocks execution
            journal.mark_unavailable("disk offline")
            halted_dec = engine.evaluate(
                candidate=cand,
                snapshot=snap,
                portfolio=port,
                assessments=make_assessments(),
                now=T0 + timedelta(seconds=4),
            )
            self.assertFalse(halted_dec.approved)
            self.assertEqual(halted_dec.reason_codes, ("JOURNAL_UNAVAILABLE",))
            self.assertTrue(engine.is_halted)

            # Restart & reconcile from disk
            reloaded_journal = AppendOnlyJournal(journal_path)
            replayed_sim, report = reloaded_journal.reconstruct_simulator(
                initial_cash=D("1000"),
                fee_bps=D("100"),
                slippage_bps=D("200"),
            )
            self.assertEqual(replayed_sim.cash, D("793.96"))
            self.assertEqual(replayed_sim.holdings, {"BTC-USD": D("2")})
            self.assertIn("intent-persist", report.processed_intent_ids)

            # Reconcile and resume clears halt when simulator matches
            reloaded_engine = RiskEngine(make_policy(), reloaded_journal)
            reloaded_engine.halt("restart check", at=T0 + timedelta(seconds=5))
            resumed = reloaded_engine.reconcile_and_resume(
                sim,
                initial_cash=D("1000"),
                fee_bps=D("100"),
                slippage_bps=D("200"),
                at=T0 + timedelta(seconds=6),
            )
            self.assertFalse(reloaded_engine.is_halted)
            self.assertEqual(resumed.replayed_fills, 1)

            # Tampering with persisted JSONL is detected on reload
            lines = journal_path.read_text(encoding="utf-8").splitlines()
            tampered = json.loads(lines[0])
            tampered["correlation_id"] = "tampered-corr"
            lines[0] = json.dumps(tampered)
            journal_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
            with self.assertRaises(ReconciliationError):
                AppendOnlyJournal(journal_path)


if __name__ == "__main__":
    unittest.main()

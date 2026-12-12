"""Deterministic risk gate, atomic exposure reservations, and halt/reconciliation control."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import threading
from typing import Iterable, Literal

from .contracts import (
    Assessment,
    Candidate,
    MarketSnapshot,
    PortfolioSnapshot,
    RiskDecision,
    RiskPolicy,
    ZERO,
    deterministic_id,
    require_decimal,
    require_nonempty_str,
    require_utc,
)
from .journal import AppendOnlyJournal, JournalUnavailableError, ReconciliationReport
from .paper_simulator import PaperSimulator


@dataclass(frozen=True)
class Reservation:
    """Atomic exposure/inventory reservation tied to an approved RiskDecision."""

    reservation_id: str
    decision_id: str
    correlation_id: str
    symbol: str
    side: Literal["buy", "sell"]
    quantity: Decimal
    notional: Decimal
    created_at: datetime
    expires_at: datetime


class RiskEngine:
    """Evaluates candidates deterministically and manages atomic exposure reservations."""

    def __init__(self, policy: RiskPolicy, journal: AppendOnlyJournal) -> None:
        self._policy = policy
        self._journal = journal
        self._lock = threading.RLock()
        self._reservations: dict[str, Reservation] = {}
        self._halted = False
        self._halt_reason: str | None = None

    @property
    def policy(self) -> RiskPolicy:
        return self._policy

    @property
    def is_halted(self) -> bool:
        with self._lock:
            return self._halted

    @property
    def halt_reason(self) -> str | None:
        with self._lock:
            return self._halt_reason

    def halt(self, reason: str, *, at: datetime) -> None:
        """Halt new paper intents and record the halt in the journal if available."""
        require_nonempty_str("reason", reason)
        require_utc("at", at)
        with self._lock:
            self._halted = True
            self._halt_reason = reason
            if self._journal.is_available:
                try:
                    self._journal.append(
                        "halt",
                        "desk-control",
                        {"reason": reason},
                        recorded_at=at,
                    )
                except JournalUnavailableError:
                    pass

    def reconcile_and_resume(
        self,
        simulator: PaperSimulator,
        *,
        initial_cash: Decimal,
        fee_bps: Decimal = ZERO,
        slippage_bps: Decimal = ZERO,
        at: datetime,
    ) -> ReconciliationReport:
        """Verify journal integrity and simulator reconciliation before clearing a halt."""
        require_utc("at", at)
        with self._lock:
            if not self._journal.is_available:
                self._journal.mark_available()
            report = self._journal.verify_simulator_matches(
                simulator,
                initial_cash=initial_cash,
                fee_bps=fee_bps,
                slippage_bps=slippage_bps,
            )
            released_ids = list(self._reservations.keys())
            self._reservations.clear()
            self._halted = False
            self._halt_reason = None
            self._journal.append(
                "reconciled",
                "desk-control",
                {
                    "verified_entries": report.verified_entries,
                    "replayed_fills": report.replayed_fills,
                    "released_reservations": released_ids,
                },
                recorded_at=at,
            )
            return report

    def active_reservations(self, *, at: datetime | None = None) -> tuple[Reservation, ...]:
        """Return currently active reservations, optionally pruning those expired at `at`."""
        with self._lock:
            if at is not None:
                require_utc("at", at)
                self._prune_expired_locked(at)
            return tuple(self._reservations.values())

    def release_reservation(self, reservation_id: str, *, reason: str, at: datetime) -> bool:
        """Release a reservation early (e.g., on expired or failed execution)."""
        require_nonempty_str("reservation_id", reservation_id)
        require_nonempty_str("reason", reason)
        require_utc("at", at)
        with self._lock:
            res = self._reservations.pop(reservation_id, None)
            if res is None:
                return False
            if self._journal.is_available:
                try:
                    self._journal.append(
                        "reservation_released",
                        res.correlation_id,
                        {"reservation_id": reservation_id, "decision_id": res.decision_id, "reason": reason},
                        recorded_at=at,
                    )
                except JournalUnavailableError:
                    self._halted = True
                    self._halt_reason = "journal unavailable during reservation release"
            return True

    def consume_reservation(self, reservation_id: str) -> Reservation | None:
        """Remove and return a reservation when an order intent settles."""
        require_nonempty_str("reservation_id", reservation_id)
        with self._lock:
            return self._reservations.pop(reservation_id, None)

    def _prune_expired_locked(self, now: datetime) -> None:
        expired = [res for res in self._reservations.values() if res.expires_at <= now]
        for res in expired:
            del self._reservations[res.reservation_id]
            if self._journal.is_available:
                try:
                    self._journal.append(
                        "reservation_released",
                        res.correlation_id,
                        {
                            "reservation_id": res.reservation_id,
                            "decision_id": res.decision_id,
                            "reason": "expired",
                        },
                        recorded_at=now,
                    )
                except JournalUnavailableError:
                    self._halted = True
                    self._halt_reason = "journal unavailable during reservation expiry"

    def _reserved_buy_notional_locked(self, symbol: str | None = None) -> Decimal:
        total = ZERO
        for res in self._reservations.values():
            if res.side == "buy" and (symbol is None or res.symbol == symbol):
                total += res.notional
        return total

    def _reserved_sell_qty_locked(self, symbol: str) -> Decimal:
        total = ZERO
        for res in self._reservations.values():
            if res.side == "sell" and res.symbol == symbol:
                total += res.quantity
        return total

    def _reserved_buy_symbols_locked(self) -> set[str]:
        return {res.symbol for res in self._reservations.values() if res.side == "buy"}

    def evaluate(
        self,
        *,
        candidate: Candidate,
        snapshot: MarketSnapshot,
        portfolio: PortfolioSnapshot,
        assessments: Iterable[Assessment],
        now: datetime,
    ) -> RiskDecision:
        """Deterministically approve or reject a candidate and atomically reserve exposure."""
        require_utc("now", now)
        decision_id = deterministic_id(
            "dec",
            candidate.candidate_id,
            portfolio.portfolio_version,
            self._policy.policy_version,
            now,
        )

        with self._lock:
            if not self._journal.is_available:
                self._halted = True
                self._halt_reason = self._journal.unavailable_reason or "journal unavailable"
                return self._build_rejection(
                    decision_id=decision_id,
                    candidate=candidate,
                    portfolio=portfolio,
                    now=now,
                    reference_price=ZERO,
                    reason_codes=("JOURNAL_UNAVAILABLE",),
                    record_to_journal=False,
                )

            if self._halted:
                return self._build_rejection(
                    decision_id=decision_id,
                    candidate=candidate,
                    portfolio=portfolio,
                    now=now,
                    reference_price=ZERO,
                    reason_codes=("SYSTEM_HALTED",),
                    record_to_journal=True,
                )

            self._prune_expired_locked(now)
            reasons: list[str] = []

            if now >= candidate.expires_at:
                reasons.append("CANDIDATE_EXPIRED")

            if snapshot.symbol != candidate.symbol or snapshot.snapshot_id != candidate.snapshot_id:
                reasons.append("SNAPSHOT_MISMATCH")

            if snapshot.captured_at > now:
                reasons.append("INVALID_SNAPSHOT_TIMESTAMP")
            elif (now - snapshot.captured_at).total_seconds() > self._policy.max_data_age_seconds:
                reasons.append("STALE_MARKET_DATA")

            if portfolio.captured_at > now:
                reasons.append("INVALID_PORTFOLIO_TIMESTAMP")
            elif (now - portfolio.captured_at).total_seconds() > self._policy.max_portfolio_age_seconds:
                reasons.append("STALE_PORTFOLIO")

            reasons.extend(self._check_assessments(candidate, assessments))

            if (
                portfolio.daily_realized_pnl < ZERO
                and -portfolio.daily_realized_pnl > self._policy.max_daily_loss
            ):
                reasons.append("DAILY_LOSS_LIMIT")

            if portfolio.drawdown() > self._policy.max_drawdown:
                reasons.append("DRAWDOWN_LIMIT")

            reference_price = snapshot.execution_price(candidate.side)
            require_decimal("reference_price", reference_price)
            order_notional = candidate.requested_quantity * reference_price

            if order_notional > self._policy.max_order_notional:
                reasons.append("MAX_ORDER_NOTIONAL_EXCEEDED")

            if candidate.side == "sell":
                available_qty = portfolio.position_for(candidate.symbol) - self._reserved_sell_qty_locked(
                    candidate.symbol
                )
                if not self._policy.allow_short and candidate.requested_quantity > available_qty:
                    reasons.append("INSUFFICIENT_HOLDINGS")
            else:
                available_cash = portfolio.cash - self._reserved_buy_notional_locked()
                if order_notional > available_cash:
                    reasons.append("INSUFFICIENT_CASH")

                instrument_exposure = (
                    portfolio.instrument_exposure(candidate.symbol)
                    + self._reserved_buy_notional_locked(candidate.symbol)
                    + order_notional
                )
                if instrument_exposure > self._policy.max_instrument_exposure:
                    reasons.append("MAX_INSTRUMENT_EXPOSURE_EXCEEDED")

                aggregate_exposure = (
                    portfolio.aggregate_exposure()
                    + self._reserved_buy_notional_locked()
                    + order_notional
                )
                if aggregate_exposure > self._policy.max_aggregate_exposure:
                    reasons.append("MAX_AGGREGATE_EXPOSURE_EXCEEDED")

                open_symbols = set(portfolio.positions_dict().keys()) | self._reserved_buy_symbols_locked()
                projected_count = len(open_symbols | {candidate.symbol})
                if projected_count > self._policy.max_position_count:
                    reasons.append("MAX_POSITION_COUNT_EXCEEDED")

            if reasons:
                return self._build_rejection(
                    decision_id=decision_id,
                    candidate=candidate,
                    portfolio=portfolio,
                    now=now,
                    reference_price=reference_price,
                    reason_codes=tuple(reasons),
                    record_to_journal=True,
                )

            approval_expires_at = min(
                candidate.expires_at,
                now + timedelta(seconds=self._policy.approval_ttl_seconds),
            )
            reservation_id = deterministic_id("res", decision_id)
            if reservation_id in self._reservations:
                return self._build_rejection(
                    decision_id=decision_id,
                    candidate=candidate,
                    portfolio=portfolio,
                    now=now,
                    reference_price=reference_price,
                    reason_codes=("DUPLICATE_CANDIDATE_EVALUATION",),
                    record_to_journal=True,
                )
            reservation = Reservation(
                reservation_id=reservation_id,
                decision_id=decision_id,
                correlation_id=candidate.correlation_id,
                symbol=candidate.symbol,
                side=candidate.side,
                quantity=candidate.requested_quantity,
                notional=order_notional,
                created_at=now,
                expires_at=approval_expires_at,
            )
            decision = RiskDecision(
                decision_id=decision_id,
                candidate_id=candidate.candidate_id,
                correlation_id=candidate.correlation_id,
                approved=True,
                symbol=candidate.symbol,
                side=candidate.side,
                allowed_quantity=candidate.requested_quantity,
                reference_price=reference_price,
                reserved_notional=order_notional,
                reason_codes=("APPROVED",),
                portfolio_version=portfolio.portfolio_version,
                policy_version=self._policy.policy_version,
                decided_at=now,
                expires_at=approval_expires_at,
                reservation_id=reservation_id,
            )

            try:
                self._journal.append("risk_decision", candidate.correlation_id, decision, recorded_at=now)
                self._journal.append("reservation", candidate.correlation_id, reservation, recorded_at=now)
            except JournalUnavailableError:
                self._halted = True
                self._halt_reason = self._journal.unavailable_reason or "journal write failed"
                return self._build_rejection(
                    decision_id=decision_id,
                    candidate=candidate,
                    portfolio=portfolio,
                    now=now,
                    reference_price=reference_price,
                    reason_codes=("JOURNAL_UNAVAILABLE",),
                    record_to_journal=False,
                )

            self._reservations[reservation_id] = reservation
            return decision

    def _check_assessments(
        self,
        candidate: Candidate,
        assessments: Iterable[Assessment],
    ) -> list[str]:
        reasons: list[str] = []
        by_agent: dict[str, Assessment] = {}
        ordered = sorted(assessments, key=lambda item: (item.agent, item.assessment_id))

        for item in ordered:
            if item.candidate_id != candidate.candidate_id:
                continue
            if item.correlation_id != candidate.correlation_id:
                reasons.append(f"CORRELATION_MISMATCH:{item.agent}")
                continue
            if item.agent in by_agent:
                reasons.append(f"DUPLICATE_ASSESSMENT:{item.agent}")
                continue
            by_agent[item.agent] = item

        for required_agent in self._policy.required_agents:
            item = by_agent.get(required_agent)
            if item is None:
                reasons.append(f"MISSING_ASSESSMENT:{required_agent}")
            elif item.status != "available":
                reasons.append(f"UNAVAILABLE_ASSESSMENT:{required_agent}:{item.status}")

        for agent in sorted(by_agent):
            item = by_agent[agent]
            if item.blocking_objection:
                reasons.append(f"BLOCKING_OBJECTION:{agent}")

        return reasons

    def _build_rejection(
        self,
        *,
        decision_id: str,
        candidate: Candidate,
        portfolio: PortfolioSnapshot,
        now: datetime,
        reference_price: Decimal,
        reason_codes: tuple[str, ...],
        record_to_journal: bool,
    ) -> RiskDecision:
        decision = RiskDecision(
            decision_id=decision_id,
            candidate_id=candidate.candidate_id,
            correlation_id=candidate.correlation_id,
            approved=False,
            symbol=candidate.symbol,
            side=candidate.side,
            allowed_quantity=ZERO,
            reference_price=reference_price,
            reserved_notional=ZERO,
            reason_codes=reason_codes,
            portfolio_version=portfolio.portfolio_version,
            policy_version=self._policy.policy_version,
            decided_at=now,
            expires_at=now,
            reservation_id=None,
        )
        if record_to_journal:
            try:
                self._journal.append("risk_decision", candidate.correlation_id, decision, recorded_at=now)
            except JournalUnavailableError:
                self._halted = True
                self._halt_reason = self._journal.unavailable_reason or "journal write failed"
        return decision

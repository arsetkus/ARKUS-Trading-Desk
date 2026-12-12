"""Paper-only order executor enforcing approval bindings, deduplication, and journaling."""

from datetime import datetime
import threading

from .contracts import (
    OrderIntent,
    PaperExecutionRecord,
    RiskDecision,
    deterministic_id,
    require_utc,
)
from .journal import AppendOnlyJournal, JournalUnavailableError
from .paper_simulator import MockQuote, PaperSimulator
from .risk import RiskEngine


class PaperExecutor:
    """Executes approved OrderIntents against an offline PaperSimulator with zero live routes."""

    def __init__(
        self,
        *,
        simulator: PaperSimulator,
        risk_engine: RiskEngine,
        journal: AppendOnlyJournal,
    ) -> None:
        self._simulator = simulator
        self._risk_engine = risk_engine
        self._journal = journal
        self._lock = threading.RLock()
        self._processed_intents: set[str] = (
            journal.processed_intent_ids() if journal.is_available else set()
        )

    @property
    def simulator(self) -> PaperSimulator:
        return self._simulator

    def restore_from_journal(self) -> None:
        """Reload processed intent IDs from the journal after restart or reconciliation."""
        with self._lock:
            self._processed_intents = self._journal.processed_intent_ids()

    def sync_after_reconciliation(self, simulator: PaperSimulator) -> None:
        """Bind a reconciled simulator instance and reload processed intents."""
        with self._lock:
            self._simulator = simulator
            self._processed_intents = self._journal.processed_intent_ids()

    def execute(
        self,
        intent: OrderIntent,
        decision: RiskDecision,
        *,
        now: datetime,
        current_portfolio_version: int | None = None,
    ) -> PaperExecutionRecord:
        """Validate approval binding, deduplicate intent, and execute in PaperSimulator."""
        require_utc("now", now)
        execution_id = deterministic_id("exec", intent.intent_id, now)

        with self._lock:
            if not self._journal.is_available:
                self._risk_engine.halt("journal unavailable during execution", at=now)
                return self._rejected_record(
                    execution_id=execution_id,
                    intent=intent,
                    decision=decision,
                    now=now,
                    reason_code="JOURNAL_UNAVAILABLE",
                    record_to_journal=False,
                )

            if self._risk_engine.is_halted:
                return self._rejected_record(
                    execution_id=execution_id,
                    intent=intent,
                    decision=decision,
                    now=now,
                    reason_code="SYSTEM_HALTED",
                    record_to_journal=True,
                )

            if intent.intent_id in self._processed_intents:
                record = PaperExecutionRecord(
                    execution_id=execution_id,
                    intent_id=intent.intent_id,
                    decision_id=decision.decision_id,
                    correlation_id=intent.correlation_id,
                    status="duplicate",
                    symbol=intent.symbol,
                    side=intent.side,
                    quantity=intent.quantity,
                    quote_price=intent.quote_price,
                    executed_at=now,
                    reason_code="DUPLICATE_INTENT",
                )
                self._record_journal("paper_execution", intent.correlation_id, record, now)
                return record

            validation_error = self._validate_binding(
                intent=intent,
                decision=decision,
                now=now,
                current_portfolio_version=current_portfolio_version,
            )
            if validation_error is not None:
                if decision.reservation_id is not None and validation_error in (
                    "APPROVAL_EXPIRED",
                    "PORTFOLIO_VERSION_CHANGED",
                ):
                    self._risk_engine.release_reservation(
                        decision.reservation_id,
                        reason=validation_error.lower(),
                        at=now,
                    )
                return self._rejected_record(
                    execution_id=execution_id,
                    intent=intent,
                    decision=decision,
                    now=now,
                    reason_code=validation_error,
                    record_to_journal=True,
                )

            self._record_journal("order_intent", intent.correlation_id, intent, now)
            if not self._journal.is_available:
                return self._rejected_record(
                    execution_id=execution_id,
                    intent=intent,
                    decision=decision,
                    now=now,
                    reason_code="JOURNAL_UNAVAILABLE",
                    record_to_journal=False,
                )

            try:
                fill = self._simulator.trade(
                    intent.side,
                    intent.quantity,
                    MockQuote(intent.symbol, intent.quote_price),
                )
            except ValueError as exc:
                if decision.reservation_id is not None:
                    self._risk_engine.release_reservation(
                        decision.reservation_id,
                        reason="simulator_rejected",
                        at=now,
                    )
                self._processed_intents.add(intent.intent_id)
                return self._rejected_record(
                    execution_id=execution_id,
                    intent=intent,
                    decision=decision,
                    now=now,
                    reason_code=f"SIMULATOR_REJECTED:{exc}",
                    record_to_journal=True,
                )

            if decision.reservation_id is not None:
                self._risk_engine.consume_reservation(decision.reservation_id)
            self._processed_intents.add(intent.intent_id)

            record = PaperExecutionRecord(
                execution_id=execution_id,
                intent_id=intent.intent_id,
                decision_id=decision.decision_id,
                correlation_id=intent.correlation_id,
                status="filled",
                symbol=fill.symbol,
                side=fill.side,
                quantity=fill.quantity,
                quote_price=fill.quote_price,
                executed_at=now,
                fill_price=fill.fill_price,
                fee=fill.fee,
                cash_after=fill.cash_after,
                position_after=fill.position_after,
                fill_sequence=fill.sequence,
            )
            self._record_journal("paper_execution", intent.correlation_id, record, now)
            return record

    def _validate_binding(
        self,
        *,
        intent: OrderIntent,
        decision: RiskDecision,
        now: datetime,
        current_portfolio_version: int | None,
    ) -> str | None:
        if not decision.approved:
            return "DECISION_NOT_APPROVED"
        if (
            intent.decision_id != decision.decision_id
            or intent.candidate_id != decision.candidate_id
            or intent.correlation_id != decision.correlation_id
        ):
            return "DECISION_MISMATCH"
        if intent.symbol != decision.symbol or intent.side != decision.side:
            return "ORDER_SPEC_MISMATCH"
        if intent.quantity > decision.allowed_quantity:
            return "QUANTITY_EXCEEDS_APPROVAL"
        if now >= decision.expires_at or intent.submitted_at >= decision.expires_at:
            return "APPROVAL_EXPIRED"
        if (
            current_portfolio_version is not None
            and current_portfolio_version != decision.portfolio_version
        ):
            return "PORTFOLIO_VERSION_CHANGED"
        return None

    def _record_journal(
        self,
        event_type: str,
        correlation_id: str,
        payload: object,
        now: datetime,
    ) -> None:
        try:
            self._journal.append(event_type, correlation_id, payload, recorded_at=now)
        except JournalUnavailableError:
            self._risk_engine.halt("journal unavailable during execution", at=now)

    def _rejected_record(
        self,
        *,
        execution_id: str,
        intent: OrderIntent,
        decision: RiskDecision,
        now: datetime,
        reason_code: str,
        record_to_journal: bool,
    ) -> PaperExecutionRecord:
        record = PaperExecutionRecord(
            execution_id=execution_id,
            intent_id=intent.intent_id,
            decision_id=decision.decision_id,
            correlation_id=intent.correlation_id,
            status="rejected",
            symbol=intent.symbol,
            side=intent.side,
            quantity=intent.quantity,
            quote_price=intent.quote_price,
            executed_at=now,
            reason_code=reason_code,
        )
        if record_to_journal:
            self._record_journal("paper_execution", intent.correlation_id, record, now)
        return record

"""Parallel assessment coordinator connecting Hunter, Analyst/News/Challenger, Risk, and PaperExecutor."""

from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import time
from typing import Callable, Mapping, Protocol

from .contracts import (
    Assessment,
    Candidate,
    MarketSnapshot,
    OrderIntent,
    PaperExecutionRecord,
    PortfolioSnapshot,
    RiskDecision,
    VALID_AGENTS,
    ZERO,
    deterministic_id,
    require_decimal,
    require_utc,
)
from .journal import AppendOnlyJournal, JournalUnavailableError, ReconciliationReport
from .paper_executor import PaperExecutor
from .paper_simulator import PaperSimulator
from .risk import RiskEngine

AssessmentFn = Callable[[Candidate, MarketSnapshot], Assessment]


class AssessmentProvider(Protocol):
    """Callable assessment agent interface for Analyst, News, and Challenger."""

    def __call__(self, candidate: Candidate, snapshot: MarketSnapshot) -> Assessment: ...


@dataclass(frozen=True)
class PipelineLatency:
    """Measured pipeline latency in milliseconds, separate from market feed age."""

    admission_to_risk_ms: float
    risk_to_ack_ms: float | None
    total_ms: float


@dataclass(frozen=True)
class PipelineOutcome:
    """Complete result of running one candidate through assessments, risk, and paper execution."""

    candidate: Candidate
    assessments: tuple[Assessment, ...]
    decision: RiskDecision
    intent: OrderIntent | None
    execution: PaperExecutionRecord | None
    portfolio_after: PortfolioSnapshot
    latency: PipelineLatency


class PaperAccountState:
    """Tracks portfolio version, cost basis, realized PnL, and peak equity alongside PaperSimulator."""

    def __init__(
        self,
        simulator: PaperSimulator,
        *,
        initial_cash: Decimal,
        fee_bps: Decimal = ZERO,
        slippage_bps: Decimal = ZERO,
        captured_at: datetime,
    ) -> None:
        require_utc("captured_at", captured_at)
        self._simulator = simulator
        self._initial_cash = require_decimal("initial_cash", initial_cash, allow_zero=True)
        self._fee_bps = require_decimal("fee_bps", fee_bps, allow_zero=True)
        self._slippage_bps = require_decimal("slippage_bps", slippage_bps, allow_zero=True)
        self._portfolio_version = 0
        self._cost_basis: dict[str, Decimal] = {}
        self._daily_realized_pnl = ZERO
        self._marks: dict[str, Decimal] = {}
        self._peak_equity = simulator.cash
        self._last_updated_at = captured_at

    @property
    def simulator(self) -> PaperSimulator:
        return self._simulator

    @property
    def initial_cash(self) -> Decimal:
        return self._initial_cash

    @property
    def fee_bps(self) -> Decimal:
        return self._fee_bps

    @property
    def slippage_bps(self) -> Decimal:
        return self._slippage_bps

    @property
    def portfolio_version(self) -> int:
        return self._portfolio_version

    @property
    def daily_realized_pnl(self) -> Decimal:
        return self._daily_realized_pnl

    @property
    def peak_equity(self) -> Decimal:
        return self._peak_equity

    def update_marks(self, marks: Mapping[str, Decimal], *, at: datetime) -> PortfolioSnapshot:
        """Update valuation marks and peak equity without changing positions."""
        require_utc("at", at)
        for symbol, price in marks.items():
            require_decimal(f"mark[{symbol}]", price, allow_zero=True)
            self._marks[symbol] = price
        self._last_updated_at = at
        snap = self.snapshot(at=at)
        self._peak_equity = max(self._peak_equity, snap.equity())
        return snap

    def apply_fill(self, record: PaperExecutionRecord, *, mark_price: Decimal | None = None) -> None:
        """Update version, cost basis, realized PnL, and peak equity after a simulator fill."""
        if record.status != "filled":
            return
        if (
            record.fill_price is None
            or record.fee is None
            or record.position_after is None
        ):
            raise ValueError("filled PaperExecutionRecord must include fill details")

        symbol = record.symbol
        if record.side == "buy":
            added_cost = record.fill_price * record.quantity + record.fee
            self._cost_basis[symbol] = self._cost_basis.get(symbol, ZERO) + added_cost
        else:
            prev_cost = self._cost_basis.get(symbol, ZERO)
            prev_qty = record.position_after + record.quantity
            if prev_qty <= ZERO:
                sold_cost = prev_cost
            elif record.position_after == ZERO:
                sold_cost = prev_cost
            else:
                sold_cost = (prev_cost / prev_qty) * record.quantity
            proceeds = record.fill_price * record.quantity - record.fee
            self._daily_realized_pnl += proceeds - sold_cost
            remaining_cost = prev_cost - sold_cost
            if record.position_after == ZERO or remaining_cost <= ZERO:
                self._cost_basis.pop(symbol, None)
            else:
                self._cost_basis[symbol] = remaining_cost

        self._marks[symbol] = record.quote_price if mark_price is None else mark_price
        self._portfolio_version += 1
        self._last_updated_at = record.executed_at
        snap = self.snapshot(at=record.executed_at)
        self._peak_equity = max(self._peak_equity, snap.equity())

    def snapshot(self, *, at: datetime | None = None) -> PortfolioSnapshot:
        captured_at = self._last_updated_at if at is None else at
        require_utc("at", captured_at)
        holdings = self._simulator.holdings
        marks = {symbol: self._marks[symbol] for symbol in holdings if symbol in self._marks}
        return PortfolioSnapshot.create(
            portfolio_version=self._portfolio_version,
            cash=self._simulator.cash,
            positions=holdings,
            marks=marks,
            daily_realized_pnl=self._daily_realized_pnl,
            peak_equity=self._peak_equity,
            captured_at=captured_at,
        )

    def rebuild_from_journal(self, journal: AppendOnlyJournal, *, at: datetime) -> ReconciliationReport:
        """Reconstruct PaperSimulator and PaperAccountState from an append-only journal."""
        require_utc("at", at)
        replayed, report = journal.reconstruct_simulator(
            initial_cash=self._initial_cash,
            fee_bps=self._fee_bps,
            slippage_bps=self._slippage_bps,
        )
        self._simulator = replayed
        self._portfolio_version = 0
        self._cost_basis.clear()
        self._daily_realized_pnl = ZERO
        self._marks.clear()
        self._peak_equity = replayed.cash
        self._last_updated_at = at

        for entry in journal.entries("paper_execution"):
            payload = entry.payload
            if payload.get("status") != "filled":
                continue
            rec = PaperExecutionRecord(
                execution_id=payload["execution_id"],
                intent_id=payload["intent_id"],
                decision_id=payload["decision_id"],
                correlation_id=payload["correlation_id"],
                status="filled",
                symbol=payload["symbol"],
                side=payload["side"],
                quantity=Decimal(str(payload["quantity"])),
                quote_price=Decimal(str(payload["quote_price"])),
                executed_at=datetime.fromisoformat(payload["executed_at"]),
                fill_price=Decimal(str(payload["fill_price"])),
                fee=Decimal(str(payload["fee"])),
                cash_after=Decimal(str(payload["cash_after"])),
                position_after=Decimal(str(payload["position_after"])),
                fill_sequence=payload["fill_sequence"],
            )
            self.apply_fill(rec)
        return report


class DeskCoordinator:
    """Runs parallel assessments with a deadline, evaluates risk, and executes in paper mode."""

    def __init__(
        self,
        *,
        account: PaperAccountState,
        risk_engine: RiskEngine,
        executor: PaperExecutor,
        journal: AppendOnlyJournal,
        agents: Mapping[str, AssessmentProvider],
        assessment_deadline_seconds: float = 0.25,
    ) -> None:
        if assessment_deadline_seconds <= 0:
            raise ValueError("assessment_deadline_seconds must be positive")
        for agent_name in agents:
            if agent_name not in VALID_AGENTS:
                raise ValueError(f"unsupported assessment agent: {agent_name}")
        self._account = account
        self._risk_engine = risk_engine
        self._executor = executor
        self._journal = journal
        self._agents = dict(agents)
        self._deadline_seconds = float(assessment_deadline_seconds)

    def _run_parallel_assessments(
        self,
        candidate: Candidate,
        snapshot: MarketSnapshot,
        *,
        now: datetime,
    ) -> tuple[Assessment, ...]:
        if not self._agents:
            return ()

        deadline_at = now + timedelta(seconds=self._deadline_seconds)
        results: dict[str, Assessment] = {}
        pool = ThreadPoolExecutor(max_workers=len(self._agents))
        futures = {
            pool.submit(fn, candidate, snapshot): agent_name
            for agent_name, fn in sorted(self._agents.items())
        }
        try:
            done, not_done = wait(futures.keys(), timeout=self._deadline_seconds)
            for fut in done:
                agent_name = futures[fut]
                try:
                    assessment = fut.result()
                    if assessment.agent != agent_name:
                        raise ValueError(f"agent mismatch: expected {agent_name}, got {assessment.agent}")
                    results[agent_name] = assessment
                except Exception as exc:
                    results[agent_name] = Assessment(
                        assessment_id=deterministic_id("asmt", candidate.candidate_id, agent_name, "unavailable"),
                        candidate_id=candidate.candidate_id,
                        correlation_id=candidate.correlation_id,
                        agent=agent_name,  # type: ignore[arg-type]
                        status="unavailable",
                        submitted_at=now,
                        reason_codes=("ASSESSMENT_ERROR",),
                        summary=str(exc) or "agent failed",
                    )

            for fut in not_done:
                fut.cancel()
                agent_name = futures[fut]
                results[agent_name] = Assessment(
                    assessment_id=deterministic_id("asmt", candidate.candidate_id, agent_name, "timed_out"),
                    candidate_id=candidate.candidate_id,
                    correlation_id=candidate.correlation_id,
                    agent=agent_name,  # type: ignore[arg-type]
                    status="timed_out",
                    submitted_at=deadline_at,
                    reason_codes=("ASSESSMENT_TIMEOUT",),
                    summary=f"exceeded deadline {self._deadline_seconds:.3f}s",
                )
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

        ordered = tuple(results[name] for name in sorted(results))
        if self._journal.is_available:
            for item in ordered:
                try:
                    self._journal.append("assessment", candidate.correlation_id, item, recorded_at=now)
                except JournalUnavailableError:
                    self._risk_engine.halt("journal unavailable recording assessment", at=now)
                    break
        return ordered

    def process_candidate(
        self,
        candidate: Candidate,
        snapshot: MarketSnapshot,
        *,
        now: datetime | None = None,
        intent_id: str | None = None,
    ) -> PipelineOutcome:
        """Admit a candidate, gather parallel assessments within deadline, evaluate risk, and execute."""
        resolved_now = datetime.now(timezone.utc) if now is None else now
        require_utc("now", resolved_now)

        t_start = time.perf_counter()

        if self._journal.is_available:
            try:
                self._journal.append("candidate", candidate.correlation_id, candidate, recorded_at=resolved_now)
            except JournalUnavailableError:
                self._risk_engine.halt("journal unavailable recording candidate", at=resolved_now)

        portfolio = self._account.update_marks({snapshot.symbol: snapshot.last_price}, at=resolved_now)
        assessments = self._run_parallel_assessments(candidate, snapshot, now=resolved_now)
        decision = self._risk_engine.evaluate(
            candidate=candidate,
            snapshot=snapshot,
            portfolio=portfolio,
            assessments=assessments,
            now=resolved_now,
        )
        t_risk = time.perf_counter()

        intent: OrderIntent | None = None
        execution: PaperExecutionRecord | None = None
        risk_to_ack_ms: float | None = None

        if decision.approved:
            resolved_intent_id = intent_id or deterministic_id("intent", decision.decision_id)
            intent = OrderIntent(
                intent_id=resolved_intent_id,
                decision_id=decision.decision_id,
                candidate_id=candidate.candidate_id,
                correlation_id=candidate.correlation_id,
                symbol=decision.symbol,
                side=decision.side,
                quantity=decision.allowed_quantity,
                quote_price=decision.reference_price,
                submitted_at=resolved_now,
            )
            execution = self._executor.execute(
                intent,
                decision,
                now=resolved_now,
                current_portfolio_version=portfolio.portfolio_version,
            )
            t_exec = time.perf_counter()
            risk_to_ack_ms = (t_exec - t_risk) * 1000.0
            if execution.status == "filled":
                self._account.apply_fill(execution, mark_price=snapshot.last_price)

        t_end = time.perf_counter()
        portfolio_after = self._account.snapshot(at=resolved_now)
        latency = PipelineLatency(
            admission_to_risk_ms=(t_risk - t_start) * 1000.0,
            risk_to_ack_ms=risk_to_ack_ms,
            total_ms=(t_end - t_start) * 1000.0,
        )
        return PipelineOutcome(
            candidate=candidate,
            assessments=assessments,
            decision=decision,
            intent=intent,
            execution=execution,
            portfolio_after=portfolio_after,
            latency=latency,
        )

    def restart_and_reconcile(self, *, at: datetime) -> ReconciliationReport:
        """Rebuild account and executor state from the journal and resume if halted."""
        require_utc("at", at)
        report = self._account.rebuild_from_journal(self._journal, at=at)
        self._executor.sync_after_reconciliation(self._account.simulator)
        self._risk_engine.reconcile_and_resume(
            self._account.simulator,
            initial_cash=self._account.initial_cash,
            fee_bps=self._account.fee_bps,
            slippage_bps=self._account.slippage_bps,
            at=at,
        )
        return report

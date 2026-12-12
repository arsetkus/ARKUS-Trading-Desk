"""Offline replay runner and paper validation metrics."""

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
import math
from typing import Iterable, Mapping, Sequence

from .contracts import Candidate, MarketSnapshot, RiskPolicy, ZERO, require_decimal, require_utc
from .coordinator import AssessmentProvider, DeskCoordinator, PaperAccountState, PipelineOutcome
from .journal import AppendOnlyJournal
from .paper_executor import PaperExecutor
from .paper_simulator import MockQuote, PaperSimulator
from .risk import RiskEngine


@dataclass(frozen=True)
class CandidateStep:
    """Replay step submitting a candidate and snapshot to DeskCoordinator."""

    candidate: Candidate
    snapshot: MarketSnapshot
    at: datetime
    intent_id: str | None = None


@dataclass(frozen=True)
class MarkStep:
    """Replay step updating valuation marks without executing a trade."""

    marks: Mapping[str, Decimal]
    at: datetime


@dataclass(frozen=True)
class HaltStep:
    """Replay step simulating an operator or system halt."""

    reason: str
    at: datetime


@dataclass(frozen=True)
class ReconcileStep:
    """Replay step verifying reconciliation and resuming from halt."""

    at: datetime


ReplayStep = CandidateStep | MarkStep | HaltStep | ReconcileStep


@dataclass(frozen=True)
class ReplayReport:
    """Paper validation report covering fills, costs, drawdown, latency, and reconciliation."""

    total_candidates: int
    approved_count: int
    rejected_count: int
    filled_count: int
    duplicate_count: int
    fill_rate: Decimal
    opening_cash: Decimal
    closing_cash: Decimal
    closing_equity: Decimal
    gross_pnl: Decimal
    total_fees: Decimal
    total_slippage_cost: Decimal
    net_pnl: Decimal
    stressed_net_pnl: Decimal
    max_drawdown: Decimal
    reconciliation_diff: Decimal
    admission_to_risk_p95_ms: float
    risk_to_ack_p95_ms: float
    outcomes: tuple[PipelineOutcome, ...]


def percentile_95(values: Sequence[float]) -> float:
    """Compute the 95th percentile using nearest-rank interpolation."""
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return ordered[index]


def run_replay(
    *,
    steps: Iterable[ReplayStep],
    initial_cash: Decimal,
    fee_bps: Decimal = ZERO,
    slippage_bps: Decimal = ZERO,
    stressed_fee_bps: Decimal | None = None,
    stressed_slippage_bps: Decimal | None = None,
    policy: RiskPolicy,
    agents: Mapping[str, AssessmentProvider],
    start_time: datetime,
    assessment_deadline_seconds: float = 0.25,
    journal: AppendOnlyJournal | None = None,
) -> ReplayReport:
    """Execute a deterministic sequence of replay steps and compute paper validation metrics."""
    require_decimal("initial_cash", initial_cash, allow_zero=True)
    require_utc("start_time", start_time)

    active_journal = journal if journal is not None else AppendOnlyJournal()
    simulator = PaperSimulator(initial_cash, fee_bps=fee_bps, slippage_bps=slippage_bps)
    account = PaperAccountState(
        simulator,
        initial_cash=initial_cash,
        fee_bps=fee_bps,
        slippage_bps=slippage_bps,
        captured_at=start_time,
    )
    risk_engine = RiskEngine(policy, active_journal)
    executor = PaperExecutor(simulator=simulator, risk_engine=risk_engine, journal=active_journal)
    coordinator = DeskCoordinator(
        account=account,
        risk_engine=risk_engine,
        executor=executor,
        journal=active_journal,
        agents=agents,
        assessment_deadline_seconds=assessment_deadline_seconds,
    )

    outcomes: list[PipelineOutcome] = []
    peak_equity = initial_cash
    max_drawdown = ZERO
    last_marks: dict[str, Decimal] = {}
    admission_latencies: list[float] = []
    ack_latencies: list[float] = []

    def _track_drawdown(equity_value: Decimal) -> None:
        nonlocal peak_equity, max_drawdown
        if equity_value > peak_equity:
            peak_equity = equity_value
        dd = peak_equity - equity_value
        if dd > max_drawdown:
            max_drawdown = dd

    for step in steps:
        if isinstance(step, CandidateStep):
            last_marks[step.snapshot.symbol] = step.snapshot.last_price
            outcome = coordinator.process_candidate(
                step.candidate,
                step.snapshot,
                now=step.at,
                intent_id=step.intent_id,
            )
            outcomes.append(outcome)
            admission_latencies.append(outcome.latency.admission_to_risk_ms)
            if outcome.latency.risk_to_ack_ms is not None:
                ack_latencies.append(outcome.latency.risk_to_ack_ms)
            _track_drawdown(outcome.portfolio_after.equity())
        elif isinstance(step, MarkStep):
            last_marks.update(step.marks)
            snap = account.update_marks(step.marks, at=step.at)
            _track_drawdown(snap.equity())
        elif isinstance(step, HaltStep):
            risk_engine.halt(step.reason, at=step.at)
        elif isinstance(step, ReconcileStep):
            coordinator.restart_and_reconcile(at=step.at)
        else:
            raise TypeError(f"Unsupported replay step: {type(step).__name__}")

    final_snap = account.snapshot()
    closing_cash = account.simulator.cash
    closing_equity = final_snap.equity()
    net_pnl = closing_equity - initial_cash

    total_fees = sum((fill.fee for fill in account.simulator.journal), ZERO)
    total_slippage_cost = sum(
        (abs(fill.fill_price - fill.quote_price) * fill.quantity for fill in account.simulator.journal),
        ZERO,
    )
    gross_pnl = net_pnl + total_fees + total_slippage_cost

    # Reconcile against journal
    replayed_sim, _report = active_journal.reconstruct_simulator(
        initial_cash=initial_cash,
        fee_bps=fee_bps,
        slippage_bps=slippage_bps,
    )
    reconciliation_diff = abs(closing_cash - replayed_sim.cash)

    # Stressed scenario across the same accepted fills
    stress_fee = fee_bps * Decimal("2") if stressed_fee_bps is None else stressed_fee_bps
    stress_slip = slippage_bps * Decimal("2") if stressed_slippage_bps is None else stressed_slippage_bps
    stressed_sim = PaperSimulator(initial_cash, fee_bps=stress_fee, slippage_bps=stress_slip)
    for fill in account.simulator.journal:
        try:
            stressed_sim.trade(fill.side, fill.quantity, MockQuote(fill.symbol, fill.quote_price))
        except ValueError:
            break
    stressed_marks = {sym: last_marks[sym] for sym in stressed_sim.holdings if sym in last_marks}
    stressed_equity = stressed_sim.equity(stressed_marks)
    stressed_net_pnl = stressed_equity - initial_cash

    approved_count = sum(1 for item in outcomes if item.decision.approved)
    rejected_count = len(outcomes) - approved_count
    filled_count = sum(
        1 for item in outcomes if item.execution is not None and item.execution.status == "filled"
    )
    duplicate_count = sum(
        1 for item in outcomes if item.execution is not None and item.execution.status == "duplicate"
    )
    fill_rate = (
        Decimal(filled_count) / Decimal(approved_count) if approved_count > 0 else ZERO
    )

    return ReplayReport(
        total_candidates=len(outcomes),
        approved_count=approved_count,
        rejected_count=rejected_count,
        filled_count=filled_count,
        duplicate_count=duplicate_count,
        fill_rate=fill_rate,
        opening_cash=initial_cash,
        closing_cash=closing_cash,
        closing_equity=closing_equity,
        gross_pnl=gross_pnl,
        total_fees=total_fees,
        total_slippage_cost=total_slippage_cost,
        net_pnl=net_pnl,
        stressed_net_pnl=stressed_net_pnl,
        max_drawdown=max_drawdown,
        reconciliation_diff=reconciliation_diff,
        admission_to_risk_p95_ms=percentile_95(admission_latencies),
        risk_to_ack_p95_ms=percentile_95(ack_latencies),
        outcomes=tuple(outcomes),
    )

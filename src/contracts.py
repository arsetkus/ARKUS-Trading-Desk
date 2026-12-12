"""Versioned, immutable contracts for offline paper trading and deterministic risk."""

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
from typing import Any, Literal, Mapping

CONTRACT_VERSION = "1.0"
ZERO = Decimal("0")
TWO = Decimal("2")
VALID_SIDES = ("buy", "sell")
VALID_AGENTS = ("analyst", "news", "challenger")
VALID_ASSESSMENT_STATUSES = ("available", "unavailable", "timed_out")


def require_nonempty_str(name: str, value: str) -> str:
    """Validate that value is a non-empty string without leading/trailing spaces."""
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError(f"{name} must be a nonempty string without surrounding whitespace")
    return value


def require_decimal(
    name: str,
    value: Decimal,
    *,
    allow_zero: bool = False,
    allow_negative: bool = False,
) -> Decimal:
    """Validate that value is a finite Decimal satisfying sign constraints."""
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if not allow_negative and value < ZERO:
        raise ValueError(f"{name} must be nonnegative")
    if not allow_zero and value == ZERO:
        raise ValueError(f"{name} must be positive")
    return value


def require_utc(name: str, value: datetime) -> datetime:
    """Validate that value is a timezone-aware UTC datetime."""
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() != timezone.utc.utcoffset(value):
        raise ValueError(f"{name} must be a timezone-aware UTC datetime")
    return value


def require_nonneg_int(name: str, value: int, *, allow_zero: bool = True) -> int:
    """Validate that value is an integer (excluding bool) meeting minimum bound."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if value < 0 or (value == 0 and not allow_zero):
        bound = "nonnegative" if allow_zero else "positive"
        raise ValueError(f"{name} must be a {bound} integer")
    return value


def canonical_json(data: Any) -> str:
    """Serialize data deterministically using sorted keys and normalized Decimals."""

    def _default(obj: Any) -> Any:
        if isinstance(obj, Decimal):
            return format(obj.normalize(), "f") if obj != ZERO else "0"
        if isinstance(obj, datetime):
            return obj.astimezone(timezone.utc).isoformat()
        raise TypeError(f"Unsupported type for canonical JSON: {type(obj).__name__}")

    return json.dumps(data, sort_keys=True, separators=(",", ":"), default=_default)


def deterministic_id(prefix: str, *parts: Any) -> str:
    """Derive a reproducible short identifier from structured inputs."""
    digest = hashlib.sha256(canonical_json(parts).encode("utf-8")).hexdigest()[:16]
    return f"{prefix}_{digest}"


def _normalize_pairs(
    entries: Mapping[str, Decimal] | tuple[tuple[str, Decimal], ...],
    *,
    value_name: str,
    allow_zero: bool,
) -> tuple[tuple[str, Decimal], ...]:
    items = entries.items() if isinstance(entries, Mapping) else entries
    normalized: dict[str, Decimal] = {}
    for raw_symbol, raw_val in items:
        symbol = require_nonempty_str("symbol", raw_symbol)
        val = require_decimal(value_name, raw_val, allow_zero=allow_zero)
        if allow_zero and value_name == "quantity" and val == ZERO:
            continue
        normalized[symbol] = val
    return tuple(sorted(normalized.items(), key=lambda pair: pair[0]))


@dataclass(frozen=True)
class MarketSnapshot:
    """Timestamped market quote snapshot with explicit units."""

    snapshot_id: str
    symbol: str
    bid: Decimal
    ask: Decimal
    last_price: Decimal
    captured_at: datetime
    quote_unit: str = "USD"
    quantity_unit: str = "UNIT"
    source: str = "synthetic"
    contract_version: str = CONTRACT_VERSION

    def __post_init__(self) -> None:
        require_nonempty_str("snapshot_id", self.snapshot_id)
        require_nonempty_str("symbol", self.symbol)
        require_decimal("bid", self.bid)
        require_decimal("ask", self.ask)
        require_decimal("last_price", self.last_price)
        if self.ask < self.bid:
            raise ValueError("ask must be greater than or equal to bid")
        require_utc("captured_at", self.captured_at)
        require_nonempty_str("quote_unit", self.quote_unit)
        require_nonempty_str("quantity_unit", self.quantity_unit)
        require_nonempty_str("source", self.source)
        require_nonempty_str("contract_version", self.contract_version)

    @property
    def mid_price(self) -> Decimal:
        return (self.bid + self.ask) / TWO

    def execution_price(self, side: Literal["buy", "sell"]) -> Decimal:
        """Return the adverse top-of-book price for the given order side."""
        if side not in VALID_SIDES:
            raise ValueError("side must be 'buy' or 'sell'")
        return self.ask if side == "buy" else self.bid


@dataclass(frozen=True)
class Candidate:
    """Trade setup candidate emitted by Hunter against a market snapshot."""

    candidate_id: str
    correlation_id: str
    strategy_id: str
    symbol: str
    side: Literal["buy", "sell"]
    requested_quantity: Decimal
    trigger_price: Decimal
    snapshot_id: str
    snapshot_captured_at: datetime
    created_at: datetime
    expires_at: datetime
    contract_version: str = CONTRACT_VERSION

    def __post_init__(self) -> None:
        require_nonempty_str("candidate_id", self.candidate_id)
        require_nonempty_str("correlation_id", self.correlation_id)
        require_nonempty_str("strategy_id", self.strategy_id)
        require_nonempty_str("symbol", self.symbol)
        if self.side not in VALID_SIDES:
            raise ValueError("side must be 'buy' or 'sell'")
        require_decimal("requested_quantity", self.requested_quantity)
        require_decimal("trigger_price", self.trigger_price)
        require_nonempty_str("snapshot_id", self.snapshot_id)
        require_utc("snapshot_captured_at", self.snapshot_captured_at)
        require_utc("created_at", self.created_at)
        require_utc("expires_at", self.expires_at)
        if self.expires_at <= self.created_at:
            raise ValueError("expires_at must be strictly after created_at")
        require_nonempty_str("contract_version", self.contract_version)


@dataclass(frozen=True)
class Assessment:
    """Parallel assessment output from Analyst, News, or Challenger."""

    assessment_id: str
    candidate_id: str
    correlation_id: str
    agent: Literal["analyst", "news", "challenger"]
    status: Literal["available", "unavailable", "timed_out"]
    submitted_at: datetime
    blocking_objection: bool = False
    reason_codes: tuple[str, ...] = ()
    estimated_cost_bps: Decimal = ZERO
    summary: str = ""
    evidence_refs: tuple[str, ...] = ()
    contract_version: str = CONTRACT_VERSION

    def __post_init__(self) -> None:
        require_nonempty_str("assessment_id", self.assessment_id)
        require_nonempty_str("candidate_id", self.candidate_id)
        require_nonempty_str("correlation_id", self.correlation_id)
        if self.agent not in VALID_AGENTS:
            raise ValueError("agent must be 'analyst', 'news', or 'challenger'")
        if self.status not in VALID_ASSESSMENT_STATUSES:
            raise ValueError("status must be 'available', 'unavailable', or 'timed_out'")
        require_utc("submitted_at", self.submitted_at)
        if not isinstance(self.blocking_objection, bool):
            raise ValueError("blocking_objection must be a bool")
        require_decimal("estimated_cost_bps", self.estimated_cost_bps, allow_zero=True)
        object.__setattr__(
            self,
            "reason_codes",
            tuple(require_nonempty_str("reason_code", code) for code in self.reason_codes),
        )
        object.__setattr__(
            self,
            "evidence_refs",
            tuple(require_nonempty_str("evidence_ref", ref) for ref in self.evidence_refs),
        )
        require_nonempty_str("contract_version", self.contract_version)


@dataclass(frozen=True)
class RiskPolicy:
    """Owner-controlled deterministic risk limits."""

    policy_version: str
    max_order_notional: Decimal
    max_instrument_exposure: Decimal
    max_aggregate_exposure: Decimal
    max_position_count: int
    max_daily_loss: Decimal
    max_drawdown: Decimal
    max_data_age_seconds: int
    max_portfolio_age_seconds: int
    approval_ttl_seconds: int
    required_agents: tuple[str, ...] = VALID_AGENTS
    allow_short: bool = False
    contract_version: str = CONTRACT_VERSION

    def __post_init__(self) -> None:
        require_nonempty_str("policy_version", self.policy_version)
        require_decimal("max_order_notional", self.max_order_notional)
        require_decimal("max_instrument_exposure", self.max_instrument_exposure)
        require_decimal("max_aggregate_exposure", self.max_aggregate_exposure)
        require_nonneg_int("max_position_count", self.max_position_count, allow_zero=False)
        require_decimal("max_daily_loss", self.max_daily_loss, allow_zero=True)
        require_decimal("max_drawdown", self.max_drawdown, allow_zero=True)
        require_nonneg_int("max_data_age_seconds", self.max_data_age_seconds, allow_zero=True)
        require_nonneg_int("max_portfolio_age_seconds", self.max_portfolio_age_seconds, allow_zero=True)
        require_nonneg_int("approval_ttl_seconds", self.approval_ttl_seconds, allow_zero=False)
        normalized_agents = tuple(sorted({require_nonempty_str("agent", a) for a in self.required_agents}))
        for agent in normalized_agents:
            if agent not in VALID_AGENTS:
                raise ValueError(f"unsupported required agent: {agent}")
        object.__setattr__(self, "required_agents", normalized_agents)
        if not isinstance(self.allow_short, bool):
            raise ValueError("allow_short must be a bool")
        require_nonempty_str("contract_version", self.contract_version)


@dataclass(frozen=True)
class PortfolioSnapshot:
    """Immutable, versioned point-in-time snapshot of paper account state."""

    portfolio_version: int
    cash: Decimal
    positions: tuple[tuple[str, Decimal], ...]
    marks: tuple[tuple[str, Decimal], ...]
    daily_realized_pnl: Decimal
    peak_equity: Decimal
    captured_at: datetime
    contract_version: str = CONTRACT_VERSION

    def __post_init__(self) -> None:
        require_nonneg_int("portfolio_version", self.portfolio_version, allow_zero=True)
        require_decimal("cash", self.cash, allow_zero=True)
        positions = _normalize_pairs(self.positions, value_name="quantity", allow_zero=True)
        marks = _normalize_pairs(self.marks, value_name="mark", allow_zero=True)
        object.__setattr__(self, "positions", positions)
        object.__setattr__(self, "marks", marks)
        mark_map = dict(marks)
        for symbol, _qty in positions:
            if symbol not in mark_map:
                raise ValueError(f"missing mark for {symbol}")
        require_decimal("daily_realized_pnl", self.daily_realized_pnl, allow_zero=True, allow_negative=True)
        require_decimal("peak_equity", self.peak_equity, allow_zero=True)
        require_utc("captured_at", self.captured_at)
        require_nonempty_str("contract_version", self.contract_version)

    @classmethod
    def create(
        cls,
        *,
        portfolio_version: int,
        cash: Decimal,
        positions: Mapping[str, Decimal],
        marks: Mapping[str, Decimal],
        captured_at: datetime,
        daily_realized_pnl: Decimal = ZERO,
        peak_equity: Decimal | None = None,
    ) -> "PortfolioSnapshot":
        """Construct a PortfolioSnapshot from dict mappings, defaulting peak_equity to current equity."""
        norm_pos = _normalize_pairs(positions, value_name="quantity", allow_zero=True)
        norm_marks = _normalize_pairs(marks, value_name="mark", allow_zero=True)
        mark_map = dict(norm_marks)
        equity = cash
        for symbol, qty in norm_pos:
            if symbol not in mark_map:
                raise ValueError(f"missing mark for {symbol}")
            equity += qty * mark_map[symbol]
        resolved_peak = equity if peak_equity is None else peak_equity
        return cls(
            portfolio_version=portfolio_version,
            cash=cash,
            positions=norm_pos,
            marks=norm_marks,
            daily_realized_pnl=daily_realized_pnl,
            peak_equity=resolved_peak,
            captured_at=captured_at,
        )

    def positions_dict(self) -> dict[str, Decimal]:
        return dict(self.positions)

    def marks_dict(self) -> dict[str, Decimal]:
        return dict(self.marks)

    def position_for(self, symbol: str) -> Decimal:
        return dict(self.positions).get(symbol, ZERO)

    def instrument_exposure(self, symbol: str) -> Decimal:
        qty = self.position_for(symbol)
        if qty == ZERO:
            return ZERO
        return qty * dict(self.marks)[symbol]

    def aggregate_exposure(self) -> Decimal:
        mark_map = dict(self.marks)
        return sum((qty * mark_map[symbol] for symbol, qty in self.positions), ZERO)

    def equity(self) -> Decimal:
        return self.cash + self.aggregate_exposure()

    def drawdown(self) -> Decimal:
        current = self.equity()
        return max(ZERO, self.peak_equity - current)


@dataclass(frozen=True)
class RiskDecision:
    """Deterministic risk decision bound to candidate, portfolio, and policy versions."""

    decision_id: str
    candidate_id: str
    correlation_id: str
    approved: bool
    symbol: str
    side: Literal["buy", "sell"]
    allowed_quantity: Decimal
    reference_price: Decimal
    reserved_notional: Decimal
    reason_codes: tuple[str, ...]
    portfolio_version: int
    policy_version: str
    decided_at: datetime
    expires_at: datetime
    reservation_id: str | None = None
    contract_version: str = CONTRACT_VERSION

    def __post_init__(self) -> None:
        require_nonempty_str("decision_id", self.decision_id)
        require_nonempty_str("candidate_id", self.candidate_id)
        require_nonempty_str("correlation_id", self.correlation_id)
        if not isinstance(self.approved, bool):
            raise ValueError("approved must be a bool")
        require_nonempty_str("symbol", self.symbol)
        if self.side not in VALID_SIDES:
            raise ValueError("side must be 'buy' or 'sell'")
        require_decimal("allowed_quantity", self.allowed_quantity, allow_zero=True)
        require_decimal("reference_price", self.reference_price, allow_zero=True)
        require_decimal("reserved_notional", self.reserved_notional, allow_zero=True)
        object.__setattr__(
            self,
            "reason_codes",
            tuple(require_nonempty_str("reason_code", code) for code in self.reason_codes),
        )
        require_nonneg_int("portfolio_version", self.portfolio_version, allow_zero=True)
        require_nonempty_str("policy_version", self.policy_version)
        require_utc("decided_at", self.decided_at)
        require_utc("expires_at", self.expires_at)
        if self.approved:
            if self.allowed_quantity <= ZERO:
                raise ValueError("approved decision must have positive allowed_quantity")
            if self.reservation_id is None:
                raise ValueError("approved decision must carry a reservation_id")
            require_nonempty_str("reservation_id", self.reservation_id)
        else:
            if self.allowed_quantity != ZERO:
                raise ValueError("rejected decision must have zero allowed_quantity")
        require_nonempty_str("contract_version", self.contract_version)


@dataclass(frozen=True)
class OrderIntent:
    """Idempotent paper order intent derived from an approved RiskDecision."""

    intent_id: str
    decision_id: str
    candidate_id: str
    correlation_id: str
    symbol: str
    side: Literal["buy", "sell"]
    quantity: Decimal
    quote_price: Decimal
    submitted_at: datetime
    contract_version: str = CONTRACT_VERSION

    def __post_init__(self) -> None:
        require_nonempty_str("intent_id", self.intent_id)
        require_nonempty_str("decision_id", self.decision_id)
        require_nonempty_str("candidate_id", self.candidate_id)
        require_nonempty_str("correlation_id", self.correlation_id)
        require_nonempty_str("symbol", self.symbol)
        if self.side not in VALID_SIDES:
            raise ValueError("side must be 'buy' or 'sell'")
        require_decimal("quantity", self.quantity)
        require_decimal("quote_price", self.quote_price)
        require_utc("submitted_at", self.submitted_at)
        require_nonempty_str("contract_version", self.contract_version)


@dataclass(frozen=True)
class PaperExecutionRecord:
    """Result of executing or rejecting an OrderIntent in the paper-only executor."""

    execution_id: str
    intent_id: str
    decision_id: str
    correlation_id: str
    status: Literal["filled", "rejected", "duplicate"]
    symbol: str
    side: Literal["buy", "sell"]
    quantity: Decimal
    quote_price: Decimal
    executed_at: datetime
    fill_price: Decimal | None = None
    fee: Decimal | None = None
    cash_after: Decimal | None = None
    position_after: Decimal | None = None
    fill_sequence: int | None = None
    reason_code: str | None = None
    contract_version: str = CONTRACT_VERSION

    def __post_init__(self) -> None:
        require_nonempty_str("execution_id", self.execution_id)
        require_nonempty_str("intent_id", self.intent_id)
        require_nonempty_str("decision_id", self.decision_id)
        require_nonempty_str("correlation_id", self.correlation_id)
        if self.status not in ("filled", "rejected", "duplicate"):
            raise ValueError("status must be 'filled', 'rejected', or 'duplicate'")
        require_nonempty_str("symbol", self.symbol)
        if self.side not in VALID_SIDES:
            raise ValueError("side must be 'buy' or 'sell'")
        require_decimal("quantity", self.quantity)
        require_decimal("quote_price", self.quote_price)
        require_utc("executed_at", self.executed_at)
        if self.status == "filled":
            require_decimal("fill_price", self.fill_price)
            require_decimal("fee", self.fee, allow_zero=True)
            require_decimal("cash_after", self.cash_after, allow_zero=True)
            require_decimal("position_after", self.position_after, allow_zero=True)
            require_nonneg_int("fill_sequence", self.fill_sequence, allow_zero=False)
        else:
            require_nonempty_str("reason_code", self.reason_code)
        require_nonempty_str("contract_version", self.contract_version)

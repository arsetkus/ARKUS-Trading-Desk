"""Offline deterministic Hunter, Analyst, News, and Challenger agents plus provider QuotaTracker."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
import threading
from typing import Iterable, Literal

from .contracts import (
    Assessment,
    Candidate,
    MarketSnapshot,
    ZERO,
    deterministic_id,
    require_decimal,
    require_nonempty_str,
    require_nonneg_int,
    require_utc,
)

BASIS_POINTS = Decimal("10000")


class QuotaExceededError(RuntimeError):
    """Raised when a provider call violates the 90% optional cutoff or 100% hard limit."""


@dataclass(frozen=True)
class QuotaStatus:
    """Snapshot of provider quota usage and threshold flags."""

    provider: str
    used: int
    limit: int
    remaining: int
    utilization: Decimal
    warning: bool
    optional_stopped: bool
    exhausted: bool


class QuotaTracker:
    """Tracks per-provider call allowances: warns at 80%, stops optional at 90%, halts at 100%."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._limits: dict[str, int] = {}
        self._used: dict[str, int] = {}

    def register_provider(self, provider: str, limit: int) -> None:
        require_nonempty_str("provider", provider)
        require_nonneg_int("limit", limit, allow_zero=True)
        with self._lock:
            self._limits[provider] = limit
            self._used.setdefault(provider, 0)

    def status(self, provider: str) -> QuotaStatus:
        require_nonempty_str("provider", provider)
        with self._lock:
            if provider not in self._limits:
                raise KeyError(f"unregistered provider: {provider}")
            limit = self._limits[provider]
            used = self._used[provider]
            return self._build_status(provider, used, limit)

    def all_statuses(self) -> tuple[QuotaStatus, ...]:
        with self._lock:
            return tuple(
                self._build_status(provider, self._used[provider], self._limits[provider])
                for provider in sorted(self._limits)
            )

    def can_call(self, provider: str, *, optional: bool = False) -> bool:
        st = self.status(provider)
        if st.exhausted:
            return False
        if optional and st.optional_stopped:
            return False
        return True

    def record_call(self, provider: str, *, optional: bool = False, count: int = 1) -> QuotaStatus:
        require_nonempty_str("provider", provider)
        require_nonneg_int("count", count, allow_zero=False)
        with self._lock:
            if provider not in self._limits:
                raise KeyError(f"unregistered provider: {provider}")
            limit = self._limits[provider]
            used = self._used[provider]
            current = self._build_status(provider, used, limit)
            if current.exhausted or used + count > limit:
                raise QuotaExceededError(f"provider {provider} quota limit reached ({used}/{limit})")
            if optional and current.optional_stopped:
                raise QuotaExceededError(
                    f"provider {provider} optional calls stopped at >=90% quota ({used}/{limit})"
                )
            self._used[provider] = used + count
            return self._build_status(provider, self._used[provider], limit)

    @staticmethod
    def _build_status(provider: str, used: int, limit: int) -> QuotaStatus:
        if limit == 0:
            utilization = Decimal("1")
        else:
            utilization = Decimal(used) / Decimal(limit)
        return QuotaStatus(
            provider=provider,
            used=used,
            limit=limit,
            remaining=max(0, limit - used),
            utilization=utilization,
            warning=utilization >= Decimal("0.80"),
            optional_stopped=utilization >= Decimal("0.90"),
            exhausted=used >= limit,
        )


@dataclass(frozen=True)
class NewsEvent:
    """Untrusted timestamped synthetic news/event record for offline evaluation."""

    event_id: str
    symbol: str
    headline: str
    severity: Literal["info", "warning", "blocking"]
    published_at: datetime

    def __post_init__(self) -> None:
        require_nonempty_str("event_id", self.event_id)
        require_nonempty_str("symbol", self.symbol)
        require_nonempty_str("headline", self.headline)
        if self.severity not in ("info", "warning", "blocking"):
            raise ValueError("severity must be 'info', 'warning', or 'blocking'")
        require_utc("published_at", self.published_at)


class ThresholdHunter:
    """Deterministic setup hunter emitting Candidates from MarketSnapshots."""

    def __init__(
        self,
        *,
        strategy_id: str = "threshold-v1",
        buy_below: Decimal | None = None,
        sell_above: Decimal | None = None,
        default_quantity: Decimal = Decimal("1"),
        candidate_ttl_seconds: int = 60,
    ) -> None:
        require_nonempty_str("strategy_id", strategy_id)
        if buy_below is not None:
            require_decimal("buy_below", buy_below)
        if sell_above is not None:
            require_decimal("sell_above", sell_above)
        require_decimal("default_quantity", default_quantity)
        require_nonneg_int("candidate_ttl_seconds", candidate_ttl_seconds, allow_zero=False)
        self._strategy_id = strategy_id
        self._buy_below = buy_below
        self._sell_above = sell_above
        self._default_quantity = default_quantity
        self._ttl = candidate_ttl_seconds

    def evaluate(
        self,
        snapshot: MarketSnapshot,
        *,
        now: datetime,
        quantity: Decimal | None = None,
    ) -> Candidate | None:
        require_utc("now", now)
        qty = self._default_quantity if quantity is None else require_decimal("quantity", quantity)
        side: Literal["buy", "sell"] | None = None
        trigger_price = snapshot.last_price

        if self._buy_below is not None and snapshot.ask <= self._buy_below:
            side = "buy"
            trigger_price = snapshot.ask
        elif self._sell_above is not None and snapshot.bid >= self._sell_above:
            side = "sell"
            trigger_price = snapshot.bid

        if side is None:
            return None

        cid = deterministic_id("cand", self._strategy_id, snapshot.snapshot_id, side, now)
        corr = deterministic_id("corr", cid)
        return Candidate(
            candidate_id=cid,
            correlation_id=corr,
            strategy_id=self._strategy_id,
            symbol=snapshot.symbol,
            side=side,
            requested_quantity=qty,
            trigger_price=trigger_price,
            snapshot_id=snapshot.snapshot_id,
            snapshot_captured_at=snapshot.captured_at,
            created_at=now,
            expires_at=now + timedelta(seconds=self._ttl),
        )


class DeterministicAnalyst:
    """Estimates spread and fee costs against owner-configured cost ceilings."""

    def __init__(
        self,
        *,
        fee_bps: Decimal = ZERO,
        max_total_cost_bps: Decimal | None = None,
    ) -> None:
        require_decimal("fee_bps", fee_bps, allow_zero=True)
        if max_total_cost_bps is not None:
            require_decimal("max_total_cost_bps", max_total_cost_bps, allow_zero=True)
        self._fee_bps = fee_bps
        self._max_total_cost_bps = max_total_cost_bps

    def __call__(self, candidate: Candidate, snapshot: MarketSnapshot) -> Assessment:
        mid = snapshot.mid_price
        spread_bps = ((snapshot.ask - snapshot.bid) / mid) * BASIS_POINTS
        total_cost_bps = spread_bps + self._fee_bps
        blocking = self._max_total_cost_bps is not None and total_cost_bps > self._max_total_cost_bps
        reasons = ("COST_EXCEEDS_CEILING",) if blocking else ()
        return Assessment(
            assessment_id=deterministic_id("asmt", candidate.candidate_id, "analyst"),
            candidate_id=candidate.candidate_id,
            correlation_id=candidate.correlation_id,
            agent="analyst",
            status="available",
            submitted_at=candidate.created_at,
            blocking_objection=blocking,
            reason_codes=reasons,
            estimated_cost_bps=total_cost_bps,
            summary=f"estimated_cost_bps={total_cost_bps:.2f}",
            evidence_refs=(snapshot.snapshot_id,),
        )


class DeterministicNewsAgent:
    """Checks synthetic news events and freshness; treats external events as untrusted data."""

    def __init__(
        self,
        events: Iterable[NewsEvent] = (),
        *,
        max_news_age_seconds: int = 3600,
        coverage_available: bool = True,
        quota_tracker: QuotaTracker | None = None,
        provider_name: str = "news-feed",
    ) -> None:
        require_nonneg_int("max_news_age_seconds", max_news_age_seconds, allow_zero=True)
        self._events = tuple(events)
        self._max_age = max_news_age_seconds
        self._coverage_available = coverage_available
        self._quota_tracker = quota_tracker
        self._provider_name = provider_name

    def __call__(self, candidate: Candidate, snapshot: MarketSnapshot) -> Assessment:
        if not self._coverage_available:
            return Assessment(
                assessment_id=deterministic_id("asmt", candidate.candidate_id, "news"),
                candidate_id=candidate.candidate_id,
                correlation_id=candidate.correlation_id,
                agent="news",
                status="unavailable",
                submitted_at=candidate.created_at,
                reason_codes=("NEWS_COVERAGE_UNAVAILABLE",),
                summary="news coverage unavailable",
            )

        if self._quota_tracker is not None:
            try:
                self._quota_tracker.record_call(self._provider_name, optional=False)
            except QuotaExceededError as exc:
                return Assessment(
                    assessment_id=deterministic_id("asmt", candidate.candidate_id, "news"),
                    candidate_id=candidate.candidate_id,
                    correlation_id=candidate.correlation_id,
                    agent="news",
                    status="unavailable",
                    submitted_at=candidate.created_at,
                    reason_codes=("NEWS_QUOTA_EXCEEDED",),
                    summary=str(exc),
                )

        now = candidate.created_at
        relevant = [
            ev
            for ev in self._events
            if ev.symbol in (candidate.symbol, "*")
            and ev.published_at <= now
            and (now - ev.published_at).total_seconds() <= self._max_age
        ]
        blocking_events = [ev for ev in relevant if ev.severity == "blocking"]
        reasons = tuple(f"NEWS_BLOCKING:{ev.event_id}" for ev in blocking_events)
        refs = tuple(ev.event_id for ev in relevant)
        return Assessment(
            assessment_id=deterministic_id("asmt", candidate.candidate_id, "news"),
            candidate_id=candidate.candidate_id,
            correlation_id=candidate.correlation_id,
            agent="news",
            status="available",
            submitted_at=now,
            blocking_objection=bool(blocking_events),
            reason_codes=reasons,
            summary=f"{len(relevant)} fresh event(s), {len(blocking_events)} blocking",
            evidence_refs=refs,
        )


class DeterministicChallenger:
    """Checks counterevidence: wide spread and trigger price drift against snapshot."""

    def __init__(
        self,
        *,
        max_spread_bps: Decimal = Decimal("150"),
        max_trigger_drift_bps: Decimal = Decimal("100"),
    ) -> None:
        require_decimal("max_spread_bps", max_spread_bps, allow_zero=True)
        require_decimal("max_trigger_drift_bps", max_trigger_drift_bps, allow_zero=True)
        self._max_spread_bps = max_spread_bps
        self._max_trigger_drift_bps = max_trigger_drift_bps

    def __call__(self, candidate: Candidate, snapshot: MarketSnapshot) -> Assessment:
        reasons: list[str] = []
        mid = snapshot.mid_price
        spread_bps = ((snapshot.ask - snapshot.bid) / mid) * BASIS_POINTS
        if spread_bps > self._max_spread_bps:
            reasons.append("SPREAD_TOO_WIDE")

        exec_price = snapshot.execution_price(candidate.side)
        drift_bps = (abs(candidate.trigger_price - exec_price) / exec_price) * BASIS_POINTS
        if drift_bps > self._max_trigger_drift_bps:
            reasons.append("TRIGGER_DRIFT_TOO_HIGH")

        return Assessment(
            assessment_id=deterministic_id("asmt", candidate.candidate_id, "challenger"),
            candidate_id=candidate.candidate_id,
            correlation_id=candidate.correlation_id,
            agent="challenger",
            status="available",
            submitted_at=candidate.created_at,
            blocking_objection=bool(reasons),
            reason_codes=tuple(reasons),
            summary="invalidation check passed" if not reasons else ",".join(reasons),
            evidence_refs=(snapshot.snapshot_id,),
        )

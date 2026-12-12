"""Append-only journal with credential redaction, hash chaining, and reconciliation."""

from dataclasses import asdict, dataclass, is_dataclass
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import re
import threading
from typing import Any

from .contracts import canonical_json, require_nonempty_str, require_nonneg_int, require_utc
from .paper_simulator import MockQuote, PaperSimulator

GENESIS_HASH = "0" * 64
REDACTED = "[REDACTED]"

_SENSITIVE_KEY_PARTS = (
    "authorization",
    "api_key",
    "apikey",
    "secret",
    "token",
    "password",
    "passwd",
    "bearer",
    "credential",
    "private_key",
    "access_key",
)

_SENSITIVE_VALUE_PATTERNS = (
    re.compile(r"(?i)\b(bearer|basic)\s+[A-Za-z0-9\-._~+/=]{6,}"),
    re.compile(r"\b(sk-[A-Za-z0-9\-_]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|AKIA[0-9A-Z]{16})\b"),
)


class JournalUnavailableError(RuntimeError):
    """Raised when the append-only journal cannot be read or written."""


class ReconciliationError(RuntimeError):
    """Raised when journal integrity or simulator reconciliation fails."""


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return any(part in lowered for part in _SENSITIVE_KEY_PARTS)


def _sanitize_string(value: str) -> str:
    sanitized = value
    for pattern in _SENSITIVE_VALUE_PATTERNS:
        sanitized = pattern.sub(REDACTED, sanitized)
    return sanitized


def sanitize_payload(value: Any) -> Any:
    """Recursively serialize dataclasses/Decimals/datetimes and redact credentials."""
    if is_dataclass(value) and not isinstance(value, type):
        value = asdict(value)

    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for raw_key, raw_val in value.items():
            key = str(raw_key)
            if _is_sensitive_key(key):
                cleaned[key] = REDACTED
            else:
                cleaned[key] = sanitize_payload(raw_val)
        return cleaned
    if isinstance(value, (list, tuple)):
        return [sanitize_payload(item) for item in value]
    if isinstance(value, Decimal):
        return format(value.normalize(), "f") if value != Decimal("0") else "0"
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, str):
        return _sanitize_string(value)
    return value


def _compute_entry_hash(
    *,
    sequence: int,
    event_type: str,
    correlation_id: str,
    recorded_at: datetime,
    payload: dict[str, Any],
    prev_hash: str,
) -> str:
    body = canonical_json(
        {
            "sequence": sequence,
            "event_type": event_type,
            "correlation_id": correlation_id,
            "recorded_at": recorded_at,
            "payload": payload,
            "prev_hash": prev_hash,
        }
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class JournalEntry:
    """Immutable hash-chained entry in the append-only desk journal."""

    sequence: int
    event_type: str
    correlation_id: str
    recorded_at: datetime
    payload: dict[str, Any]
    prev_hash: str
    entry_hash: str

    def __post_init__(self) -> None:
        require_nonneg_int("sequence", self.sequence, allow_zero=False)
        require_nonempty_str("event_type", self.event_type)
        require_nonempty_str("correlation_id", self.correlation_id)
        require_utc("recorded_at", self.recorded_at)
        if not isinstance(self.payload, dict):
            raise ValueError("payload must be a dict")
        require_nonempty_str("prev_hash", self.prev_hash)
        require_nonempty_str("entry_hash", self.entry_hash)

    def to_json_line(self) -> str:
        return json.dumps(
            {
                "sequence": self.sequence,
                "event_type": self.event_type,
                "correlation_id": self.correlation_id,
                "recorded_at": self.recorded_at.astimezone(timezone.utc).isoformat(),
                "payload": self.payload,
                "prev_hash": self.prev_hash,
                "entry_hash": self.entry_hash,
            },
            sort_keys=True,
            separators=(",", ":"),
        )

    @classmethod
    def from_json_line(cls, raw_line: str) -> "JournalEntry":
        obj = json.loads(raw_line)
        return cls(
            sequence=obj["sequence"],
            event_type=obj["event_type"],
            correlation_id=obj["correlation_id"],
            recorded_at=datetime.fromisoformat(obj["recorded_at"]),
            payload=obj["payload"],
            prev_hash=obj["prev_hash"],
            entry_hash=obj["entry_hash"],
        )


@dataclass(frozen=True)
class ReconciliationReport:
    """Summary of reconstructing paper state from the append-only journal."""

    verified_entries: int
    replayed_fills: int
    processed_intent_ids: tuple[str, ...]
    cash: Decimal
    holdings: tuple[tuple[str, Decimal], ...]


class AppendOnlyJournal:
    """Thread-safe append-only journal supporting in-memory and JSONL file storage."""

    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path is not None else None
        self._lock = threading.RLock()
        self._entries: list[JournalEntry] = []
        self._available = True
        self._unavailable_reason: str | None = None
        if self._path is not None and self._path.exists():
            self._load_existing()

    @property
    def path(self) -> Path | None:
        return self._path

    @property
    def is_available(self) -> bool:
        with self._lock:
            return self._available

    @property
    def unavailable_reason(self) -> str | None:
        with self._lock:
            return self._unavailable_reason

    def mark_unavailable(self, reason: str) -> None:
        require_nonempty_str("reason", reason)
        with self._lock:
            self._available = False
            self._unavailable_reason = reason

    def mark_available(self) -> None:
        with self._lock:
            if self._path is not None and self._path.exists():
                self._entries.clear()
                self._load_existing()
            self._available = True
            self._unavailable_reason = None

    def _load_existing(self) -> None:
        try:
            lines = self._path.read_text(encoding="utf-8").splitlines()
            loaded = [JournalEntry.from_json_line(line) for line in lines if line.strip()]
        except (OSError, ValueError, KeyError, json.JSONDecodeError) as exc:
            self._available = False
            self._unavailable_reason = f"failed to load journal: {exc}"
            raise JournalUnavailableError(self._unavailable_reason) from exc

        self._entries = loaded
        if not self.verify_integrity():
            self._available = False
            self._unavailable_reason = "journal integrity check failed on load"
            raise ReconciliationError(self._unavailable_reason)

    def append(
        self,
        event_type: str,
        correlation_id: str,
        payload: Any,
        *,
        recorded_at: datetime,
    ) -> JournalEntry:
        """Sanitize payload, append a hash-chained entry, and flush to disk if file-backed."""
        require_nonempty_str("event_type", event_type)
        require_nonempty_str("correlation_id", correlation_id)
        require_utc("recorded_at", recorded_at)

        clean_payload = sanitize_payload(payload)
        if not isinstance(clean_payload, dict):
            clean_payload = {"value": clean_payload}

        with self._lock:
            if not self._available:
                raise JournalUnavailableError(self._unavailable_reason or "journal marked unavailable")

            sequence = len(self._entries) + 1
            prev_hash = self._entries[-1].entry_hash if self._entries else GENESIS_HASH
            entry_hash = _compute_entry_hash(
                sequence=sequence,
                event_type=event_type,
                correlation_id=correlation_id,
                recorded_at=recorded_at,
                payload=clean_payload,
                prev_hash=prev_hash,
            )
            entry = JournalEntry(
                sequence=sequence,
                event_type=event_type,
                correlation_id=correlation_id,
                recorded_at=recorded_at,
                payload=clean_payload,
                prev_hash=prev_hash,
                entry_hash=entry_hash,
            )

            if self._path is not None:
                try:
                    self._path.parent.mkdir(parents=True, exist_ok=True)
                    with self._path.open("a", encoding="utf-8") as handle:
                        handle.write(entry.to_json_line() + "\n")
                        handle.flush()
                        os.fsync(handle.fileno())
                except OSError as exc:
                    self._available = False
                    self._unavailable_reason = f"journal write failed: {exc}"
                    raise JournalUnavailableError(self._unavailable_reason) from exc

            self._entries.append(entry)
            return entry

    def entries(self, event_type: str | None = None) -> tuple[JournalEntry, ...]:
        with self._lock:
            if not self._available:
                raise JournalUnavailableError(self._unavailable_reason or "journal marked unavailable")
            if event_type is None:
                return tuple(self._entries)
            return tuple(entry for entry in self._entries if entry.event_type == event_type)

    def verify_integrity(self) -> bool:
        """Verify monotonic sequence numbers and the SHA-256 hash chain."""
        with self._lock:
            expected_prev = GENESIS_HASH
            for expected_seq, entry in enumerate(self._entries, start=1):
                if entry.sequence != expected_seq or entry.prev_hash != expected_prev:
                    return False
                expected_hash = _compute_entry_hash(
                    sequence=entry.sequence,
                    event_type=entry.event_type,
                    correlation_id=entry.correlation_id,
                    recorded_at=entry.recorded_at,
                    payload=entry.payload,
                    prev_hash=entry.prev_hash,
                )
                if entry.entry_hash != expected_hash:
                    return False
                expected_prev = entry.entry_hash
            return True

    def processed_intent_ids(self) -> set[str]:
        """Return all intent IDs that already reached a terminal fill or rejection."""
        with self._lock:
            if not self._available:
                raise JournalUnavailableError(self._unavailable_reason or "journal marked unavailable")
            seen: set[str] = set()
            for entry in self._entries:
                if entry.event_type == "paper_execution":
                    status = entry.payload.get("status")
                    intent_id = entry.payload.get("intent_id")
                    if status in ("filled", "rejected") and isinstance(intent_id, str):
                        seen.add(intent_id)
            return seen

    def reconstruct_simulator(
        self,
        *,
        initial_cash: Decimal,
        fee_bps: Decimal = Decimal("0"),
        slippage_bps: Decimal = Decimal("0"),
    ) -> tuple[PaperSimulator, ReconciliationReport]:
        """Replay filled executions from the journal into a fresh PaperSimulator."""
        with self._lock:
            if not self._available:
                raise JournalUnavailableError(self._unavailable_reason or "journal marked unavailable")
            if not self.verify_integrity():
                raise ReconciliationError("journal hash chain verification failed")

            sim = PaperSimulator(initial_cash, fee_bps=fee_bps, slippage_bps=slippage_bps)
            replayed_fills = 0
            processed_intents: list[str] = []

            for entry in self._entries:
                if entry.event_type != "paper_execution":
                    continue
                payload = entry.payload
                status = payload.get("status")
                intent_id = payload.get("intent_id")
                if status in ("filled", "rejected") and isinstance(intent_id, str):
                    processed_intents.append(intent_id)
                if status != "filled":
                    continue

                fill = sim.trade(
                    payload["side"],
                    Decimal(str(payload["quantity"])),
                    MockQuote(payload["symbol"], Decimal(str(payload["quote_price"]))),
                )
                expected_seq = payload.get("fill_sequence")
                expected_cash = Decimal(str(payload["cash_after"]))
                expected_pos = Decimal(str(payload["position_after"]))
                if (
                    fill.sequence != expected_seq
                    or fill.cash_after != expected_cash
                    or fill.position_after != expected_pos
                ):
                    raise ReconciliationError(
                        f"fill mismatch at sequence {fill.sequence} for intent {intent_id}"
                    )
                replayed_fills += 1

            report = ReconciliationReport(
                verified_entries=len(self._entries),
                replayed_fills=replayed_fills,
                processed_intent_ids=tuple(processed_intents),
                cash=sim.cash,
                holdings=tuple(sorted(sim.holdings.items(), key=lambda pair: pair[0])),
            )
            return sim, report

    def verify_simulator_matches(
        self,
        simulator: PaperSimulator,
        *,
        initial_cash: Decimal,
        fee_bps: Decimal = Decimal("0"),
        slippage_bps: Decimal = Decimal("0"),
    ) -> ReconciliationReport:
        """Ensure an active PaperSimulator matches the state reconstructed from the journal."""
        replayed, report = self.reconstruct_simulator(
            initial_cash=initial_cash,
            fee_bps=fee_bps,
            slippage_bps=slippage_bps,
        )
        if (
            simulator.cash != replayed.cash
            or simulator.holdings != replayed.holdings
            or simulator.journal != replayed.journal
        ):
            raise ReconciliationError("live PaperSimulator diverges from append-only journal")
        return report

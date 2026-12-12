# ARKUS Trading Desk

Offline, deterministic paper-trading desk built in pure Python (>= 3.13) with zero
external dependencies and zero live broker credentials or routing.

## Architecture Overview

1. **Paper Accounting** ([`src/paper_simulator.py`](src/paper_simulator.py))  
   In-memory long-only paper account (`MockQuote`, `Fill`, `PaperSimulator`) with
   fixed-precision `Decimal` arithmetic, adverse slippage, and fee basis points.
2. **Versioned Contracts** ([`src/contracts.py`](src/contracts.py))  
   Immutable `1.0` contracts (`MarketSnapshot`, `Candidate`, `Assessment`,
   `RiskPolicy`, `PortfolioSnapshot`, `RiskDecision`, `OrderIntent`,
   `PaperExecutionRecord`) enforcing UTC timestamps and finite `Decimal` values.
3. **Append-Only Journal & Reconciliation** ([`src/journal.py`](src/journal.py))  
   Hash-chained JSONL/in-memory journal (`AppendOnlyJournal`) with automatic secret
   redaction (`[REDACTED]`), tamper detection, availability halt triggers, and
   `reconstruct_simulator` / `verify_simulator_matches`.
4. **Deterministic Risk & Atomic Reservations** ([`src/risk.py`](src/risk.py))  
   `RiskEngine` enforces owner-controlled limits (order notional, instrument &
   aggregate exposure, position count, daily loss, drawdown, staleness, expiry,
   required/blocking assessments) with thread-safe `Reservation`s and halt recovery.
5. **Paper-Only Executor** ([`src/paper_executor.py`](src/paper_executor.py))  
   `PaperExecutor` enforces decision bindings, expiry, portfolio version continuity,
   and `intent_id` deduplication before calling `PaperSimulator.trade`.
6. **Parallel Coordinator & Deterministic Agents** ([`src/coordinator.py`](src/coordinator.py), [`src/agents.py`](src/agents.py))  
   `DeskCoordinator` runs `analyst`, `news`, and `challenger` in parallel with a
   strict deadline, tracks `PaperAccountState` and pipeline latencies, and includes
   `ThresholdHunter`, `DeterministicAnalyst`, `DeterministicNewsAgent`,
   `DeterministicChallenger`, and `QuotaTracker` (80% warning, 90% optional cutoff,
   100% hard limit).
7. **Read-Only Market Data Feed** ([`src/market_data.py`](src/market_data.py))  
   `BinancePublicFeed` fetches read-only spot quotes from
   `data-api.binance.vision` (no API keys, no live trading routes) with TTL caching
   and `QuotaTracker` enforcement.
8. **Replay Runner & Operator CLI / Web Dashboard** ([`src/replay.py`](src/replay.py), [`src/cli.py`](src/cli.py), [`src/dashboard.py`](src/dashboard.py))  
   `run_replay` evaluates synthetic scenarios and computes fill rate, gross/net PnL,
   stressed fee/slippage PnL, max drawdown, reconciliation diff, and p95 latencies.
   `src/dashboard.py` serves a zero-dependency local web UI (`PAPER_ONLY` badge,
   equity curve, simulated order ticket, fills, rejections, quotas, and halt/reconcile).

## Usage

Open the local web dashboard in your browser:

```powershell
python -m src.dashboard
# Or with persisted JSONL journal and custom port:
python -m src.dashboard --journal .\desk.jsonl --port 8765
```

Run the synthetic A–G replay scenario from the CLI:

```powershell
python -m src.cli replay
python -m src.cli replay --journal .\desk.jsonl --json
```

Inspect, halt, or reconcile a persisted JSONL journal:

```powershell
python -m src.cli status --journal .\desk.jsonl
python -m src.cli halt --journal .\desk.jsonl --reason "operator drill"
python -m src.cli reconcile --journal .\desk.jsonl
python -m src.cli market --symbols BTCUSDT ETHUSDT SOLUSDT
```

## Verification

Run the complete test suite:

```powershell
python -m unittest discover -s tests -v
```

## Documentation

- [Paper simulator operator guide](docs/paper-simulator.md)
- [Synthetic paper ledger replay (A–G)](docs/paper-simulator-replay.md)
- [P1/P2 contracts, risk, journal, coordinator, and replay](docs/p1-risk-and-journal.md)

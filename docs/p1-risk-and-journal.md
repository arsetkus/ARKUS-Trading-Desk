# P1 Contracts, Deterministic Risk, Journal, and Paper Executor

This layer implements Milestone P1 from the Mission 001 architecture roadmap on top of
`src/paper_simulator.py`, keeping all execution strictly offline with zero external
dependencies or broker credentials.

## Modules

- `src/contracts.py`: Versioned (`1.0`), immutable dataclasses with UTC timestamps,
  explicit units, and finite `Decimal` quantities/prices:
  - `MarketSnapshot`, `Candidate`, `Assessment`
  - `RiskPolicy`, `PortfolioSnapshot`, `RiskDecision`
  - `OrderIntent`, `PaperExecutionRecord`
- `src/journal.py`: `AppendOnlyJournal` supporting in-memory and JSONL file persistence,
  automatic secret/credential redaction (`[REDACTED]`), SHA-256 hash chaining, integrity
  verification, and `reconstruct_simulator` / `verify_simulator_matches` reconciliation.
- `src/risk.py`: `RiskEngine` evaluating candidates deterministically against owner-set
  `RiskPolicy` limits (order notional, instrument/aggregate exposure, position count,
  daily loss, drawdown, data/portfolio staleness, candidate expiry, required/blocking
  assessments) and managing thread-safe atomic `Reservation`s plus halt/recovery controls.
- `src/paper_executor.py`: `PaperExecutor` validating approval bindings, expiry,
  portfolio version continuity, and `intent_id` deduplication before calling
  `PaperSimulator.trade(...)`.
- `src/coordinator.py`: `PaperAccountState` and `DeskCoordinator` running `analyst`,
  `news`, and `challenger` assessments in parallel with a strict deadline, forwarding
  to `RiskEngine` and `PaperExecutor`, measuring admission-to-risk and risk-to-ack
  latencies, and supporting restart reconciliation (`restart_and_reconcile`).
- `src/replay.py`: `run_replay` executing deterministic `CandidateStep`, `MarkStep`,
  `HaltStep`, and `ReconcileStep` sequences and computing fill rate, gross/net PnL,
  stressed fee/slippage PnL, max drawdown, reconciliation diff, and p95 latencies.

## Verification

Run all unit tests from the workspace root:

```powershell
python -m unittest discover -s tests -v
```

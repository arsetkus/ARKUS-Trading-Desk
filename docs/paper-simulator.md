# Mock-data paper simulator

`src/paper_simulator.py` provides `MockQuote` and `PaperSimulator` for offline
paper accounting. Each simulator holds cash, long-only positions and a
sequenced fill journal in memory. The caller supplies synthetic quotes for
fills and independent marks for valuation. No market feed or broker is involved.

Use the [synthetic ledger replay](paper-simulator-replay.md) to check the
arithmetic by hand, including the account state between successful fills.

## Prepare a paper account

Use `Decimal` values constructed from strings for all amounts. The example
uses one fictional symbol, `MOCK`, and a single unit of account for cash,
prices and fees. All prices below are synthetic.

```python
from decimal import Decimal
from src.paper_simulator import MockQuote, PaperSimulator

D = Decimal
desk = PaperSimulator(D("1000"), fee_bps=D("100"), slippage_bps=D("200"))
quote = MockQuote("MOCK", D("100"))
fill = desk.trade("buy", D("2"), quote)
assert fill.fill_price == D("102")
assert fill.fee == D("2.04")
assert desk.cash == D("793.96")
assert desk.equity({"MOCK": D("115")}) == D("1023.96")
```

The snippet illustrates expected values derived from the supplied source.
It is independent of the worker's approved static check.

| Input | Accepted values |
| --- | --- |
| Initial cash | Finite, nonnegative Decimal |
| Fee and slippage | Each a finite Decimal from 0 inclusive to 10000 exclusive, in basis points |
| Symbol | Nonempty string without leading or trailing whitespace |
| Quote price and quantity | Finite, strictly positive Decimals |
| Side | Exactly `buy` or `sell` |
| Mark for each open symbol | Finite, nonnegative Decimal |

Both rates default to zero. Divide basis points by 10000 to obtain a rate.
Here, 100 basis points gives a fee rate of 0.01 and 200 gives a slippage
rate of 0.02. Python's Decimal context governs arithmetic. The simulator
applies no currency-specific rounding. Keep all digits when carrying a
balance forward, even if a display shows only two decimal places.

## Reconcile a fill

A successful `trade` fills the entire requested quantity immediately. The
quote remains available as `quote_price` on the fill. Calculate `fill_price`
by multiplying that quote by 1 plus the slippage rate for a buy or 1 minus
the rate for a sell. This makes slippage adverse on both sides.

1. Multiply the fill price by quantity to get gross value.
2. Multiply gross value by the fee rate. The fee is charged on both sides.
3. For a buy, subtract gross and fee from cash and add units to holdings.
4. For a sell, add gross to cash, subtract the fee and remove units.

For the example buy, gross is `102 × 2 = 204`. The fee is `204 × 0.01 = 2.04`.
Cash falls by `206.04` to `793.96`, and the position becomes two units.
The difference between quote and fill is already included in gross. Charging
another slippage expense would count the same cost twice.

To close those units at a synthetic quote of `Decimal("110")`, the sell
price is `110 × 0.98 = 107.8`. Gross is `215.6`, the fee is `2.156` and
net proceeds are `213.444`. Cash becomes `1007.404`. The second fill records
`position_after` of zero, and `MOCK` disappears from `desk.holdings`.
The first fill still records the original two-unit position.

## Value open holdings

Equity starts with cash and adds each open quantity multiplied by its
supplied mark. Immediately after the buy, a mark of `Decimal("115")` values
the position at `230` and produces equity of `1023.96`. A zero mark gives
`793.96`. Neither valuation changes the position or creates a fill.

Supply a mark under the exact symbol for every open holding. A missing mark
raises `ValueError` even if a recent fill has a price. When the account is
flat, `desk.equity({})` equals cash. Marked equity excludes any hypothetical
cost of selling the position.

## Inspect state after a rejection

Capture `(desk.cash, desk.holdings, desk.journal)` before the attempt.
`holdings` returns a dictionary copy and `journal` returns a tuple of frozen
fills. Compare the entire snapshot after a rejected trade. Cash, every
position and every journal entry must remain equal. The next accepted fill
uses the next consecutive sequence number, starting at 1 for an empty journal.

A buy must cover gross plus the fee. A sell cannot exceed the units held for
its symbol. Either shortfall raises `ValueError` without a partial fill.
Invalid sides and nonpositive or nonfinite quantities also raise `ValueError`.
Invalid quote prices fail when constructing `MockQuote`, before `trade`.

## Interpret the result

The model assumes immediate execution with fixed rates. It has no order
book, asynchronous timing, margin or partial fills. The journal records
successful fills only. Keep a separate worksheet for rejected attempts and
marks when reconstructing a scenario. The replay explains which expectations
appear in the supplied test file and which are additional hand calculations.

# Synthetic paper ledger replay

Use this worksheet to reconstruct one paper account by hand. The figures
are expected results calculated from `src/paper_simulator.py`. They are not
a runtime test report. See the [operator guide](paper-simulator.md) for the
input rules and public account properties.

## Set up the worksheet

Start with `Decimal("1000")` cash, empty holdings and an empty journal.
Use `MOCK` throughout. Set `fee_bps` to `Decimal("100")` and `slippage_bps`
to `Decimal("200")`. Dividing each by 10000 gives rates of 0.01 and 0.02.
All numeric amounts in the tables denote Decimals constructed from the
printed strings. Step letters identify worksheet events. Only successful
fills receive journal sequence numbers.

| Step | Event | Quantity | Synthetic quote or mark |
| --- | --- | ---: | ---: |
| A | Buy | 2 | 100 |
| B | Value holdings | — | 115 |
| C | Attempt sell | 3 | 110 |
| D | Attempt buy | 8 | 100 |
| E | Value holdings | — | 0 |
| F | Sell | 2 | 110 |
| G | Value flat account | — | No marks |

Use the same account from A through G. Write down cash, the full holdings
map and the journal after each step. Carry every decimal place forward.
For example, `107.80` and `107.8` have equal numeric value, while rounding
`2.156` to `2.16` changes the closing balance.

## A. Open the position

The buy uses `MockQuote("MOCK", Decimal("100"))`. Apply adverse slippage
before computing the fee.

| Calculation | Result |
| --- | ---: |
| Fill price = 100 × (1 + 0.02) | 102 |
| Gross = 102 × 2 | 204 |
| Fee = 204 × 0.01 | 2.04 |
| Cash debit = 204 + 2.04 | 206.04 |
| Cash after = 1000 − 206.04 | 793.96 |
| Units after = 0 + 2 | 2 |

Record fill 1. As a cross-check, valuing both units at the original quote
would give `793.96 + 200 = 993.96`. The `6.04` reduction from opening cash
consists of `4` in adverse price movement and `2.04` in fees.

## B–E. Check valuation and rejected attempts

At B, supply `{"MOCK": Decimal("115")}`. The holding is worth `2 × 115 = 230`.
Equity is `793.96 + 230 = 1023.96`. Keep `793.96` in the cash column. The
mark produces no spendable proceeds.

At C, three units requested exceeds two held. Expect `ValueError` with
`insufficient holdings`. There is no sale of the two available units.

At D, eight units at the slipped buy price would cost `8 × 102 = 816`
plus `8.16` in fees. The tentative balance is `793.96 − 816 − 8.16 = -30.20`.
Expect `ValueError` with `insufficient cash`. Discard the tentative balance.

At E, supply `{"MOCK": Decimal("0")}`. Equity falls to `793.96` because
the two units contribute zero. They remain in holdings. As a separate
valuation check at this point, omitting `MOCK` from the marks would raise
`ValueError` with `missing mark for MOCK`.

After each of B, C, D and E, compare the snapshot with A. Cash must equal
`793.96`, holdings must equal `{"MOCK": Decimal("2")}` and the journal
must contain only the unchanged first fill. Apply the same comparison to
the missing-mark check. A matching journal length alone would miss a
changed fee or balance on an existing entry.

## F–G. Close and reconcile

At F, use `MockQuote("MOCK", Decimal("110"))`. The last mark at E has no
role in pricing this sale.

| Calculation | Result |
| --- | ---: |
| Fill price = 110 × (1 − 0.02) | 107.8 |
| Gross = 107.8 × 2 | 215.6 |
| Fee = 215.6 × 0.01 | 2.156 |
| Cash credit = 215.6 − 2.156 | 213.444 |
| Cash after = 793.96 + 213.444 | 1007.404 |
| Units after = 2 − 2 | 0 |

The expected journal contains exactly these two fills, both for `MOCK`.

| Sequence | Side | Quantity | Quote | Fill price | Fee | Cash after | Position after |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | buy | 2 | 100 | 102 | 2.04 | 793.96 | 2 |
| 2 | sell | 2 | 110 | 107.8 | 2.156 | 1007.404 | 0 |

At G, holdings are `{}` and equity with empty marks equals `1007.404`.
Check the gain independently using the two original quotes. The quote gain
is `2 × (110 − 100) = 20`. Buy slippage costs `4`, sell slippage costs
`4.4` and fees total `4.196`. The net gain is `20 − 4 − 4.4 − 4.196 = 7.404`,
which equals closing cash minus opening cash.

## Separate fee boundary check

Start a fresh account with `Decimal("102")` cash and the same rates. One
unit at a synthetic quote of `Decimal("100")` has gross value `102` and a
fee of `1.02`. The required `103.02` exceeds cash. Expect `insufficient cash`
and the unchanged snapshot `(Decimal("102"), {}, ())`.

## Evidence boundary

The supplied `tests/test_paper_simulator.py` includes the buy, closing sale,
mark checks, fee boundary and rejection snapshots. Its rejection examples
use a different opening quantity. The combined A–G sequence and independent
gain calculation are worksheet checks. The worker's existing approved static
check does not establish that the runtime tests passed. No code was run to
prepare this replay.

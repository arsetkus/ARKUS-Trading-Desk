# Mock-data paper simulator

`src/paper_simulator.py` exposes `MockQuote` and `PaperSimulator`. It keeps cash,
long-only holdings, and a sequenced fill journal in memory. Supply synthetic
quotes and independent mark prices. The simulator has no market-feed or
broker integration.

```python
from decimal import Decimal
from src.paper_simulator import MockQuote, PaperSimulator

desk = PaperSimulator(Decimal("1000"), fee_bps=Decimal("100"), slippage_bps=Decimal("200"))
fill = desk.trade("buy", Decimal("2"), MockQuote("MOCK", Decimal("100")))
assert fill.fill_price == Decimal("102")
assert desk.equity({"MOCK": Decimal("115")}) == Decimal("1023.96")
```

Buys fill above the supplied quote and sells fill below it by the configured
slippage. The fee applies to the slipped gross value. Orders fill immediately
and completely, or raise `ValueError` without changing balances or the
journal. Equity equals cash plus holdings valued at the supplied marks.
Amounts use Python's Decimal context without currency-specific rounding.
This model has no asynchronous timing, order book, margin, or partial fills.

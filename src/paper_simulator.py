"""Deterministic paper fills against caller-supplied synthetic prices."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal, Mapping


ZERO = Decimal("0")
BASIS_POINTS = Decimal("10000")


def _amount(name: str, value: Decimal, *, allow_zero: bool = False) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if value < ZERO or (value == ZERO and not allow_zero):
        raise ValueError(f"{name} must be {'nonnegative' if allow_zero else 'positive'}")
    return value


def _symbol(value: str) -> str:
    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError("symbol must be a nonempty string without surrounding whitespace")
    return value


@dataclass(frozen=True)
class MockQuote:
    symbol: str
    price: Decimal

    def __post_init__(self) -> None:
        _symbol(self.symbol)
        _amount("price", self.price)


@dataclass(frozen=True)
class Fill:
    sequence: int
    symbol: str
    side: Literal["buy", "sell"]
    quantity: Decimal
    quote_price: Decimal
    fill_price: Decimal
    fee: Decimal
    cash_after: Decimal
    position_after: Decimal


class PaperSimulator:
    """Maintain paper cash, positions and an append-only fill journal in memory."""

    def __init__(
        self,
        initial_cash: Decimal,
        *,
        fee_bps: Decimal = ZERO,
        slippage_bps: Decimal = ZERO,
    ) -> None:
        self._cash = _amount("initial_cash", initial_cash, allow_zero=True)
        fee_bps = _amount("fee_bps", fee_bps, allow_zero=True)
        slippage_bps = _amount("slippage_bps", slippage_bps, allow_zero=True)
        if fee_bps >= BASIS_POINTS or slippage_bps >= BASIS_POINTS:
            raise ValueError("fee and slippage must each be below 10000 basis points")
        self._fee_rate = fee_bps / BASIS_POINTS
        self._slippage_rate = slippage_bps / BASIS_POINTS
        self._holdings: dict[str, Decimal] = {}
        self._journal: list[Fill] = []

    @property
    def cash(self) -> Decimal:
        return self._cash

    @property
    def holdings(self) -> dict[str, Decimal]:
        return self._holdings.copy()

    @property
    def journal(self) -> tuple[Fill, ...]:
        return tuple(self._journal)

    def trade(self, side: Literal["buy", "sell"], quantity: Decimal, quote: MockQuote) -> Fill:
        if side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        _amount("quantity", quantity)
        if not isinstance(quote, MockQuote):
            raise ValueError("trade requires a MockQuote")
        position = self._holdings.get(quote.symbol, ZERO)
        buying = side == "buy"
        if not buying and quantity > position:
            raise ValueError("insufficient holdings")

        slippage = self._slippage_rate if buying else -self._slippage_rate
        fill_price = quote.price * (Decimal("1") + slippage)
        gross = fill_price * quantity
        fee = gross * self._fee_rate
        cash = self._cash - gross - fee if buying else self._cash + gross - fee
        if cash < ZERO:
            raise ValueError("insufficient cash")
        position_after = position + quantity if buying else position - quantity
        fill = Fill(
            len(self._journal) + 1, quote.symbol, side, quantity, quote.price,
            fill_price, fee, cash, position_after,
        )

        self._cash = cash
        if position_after == ZERO:
            self._holdings.pop(quote.symbol, None)
        else:
            self._holdings[quote.symbol] = position_after
        self._journal.append(fill)
        return fill

    def equity(self, marks: Mapping[str, Decimal]) -> Decimal:
        value = self._cash
        for symbol, quantity in self._holdings.items():
            if symbol not in marks:
                raise ValueError(f"missing mark for {symbol}")
            price = _amount("mark", marks[symbol], allow_zero=True)
            value += price * quantity
        return value

"""Offline runtime tests for the sibling simulator module."""

import importlib.util
import sys
import unittest
from decimal import Decimal
from pathlib import Path


source = Path(__file__).resolve().parent.parent / "src" / "paper_simulator.py"
spec = importlib.util.spec_from_file_location("paper_simulator", source)
simulator = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = simulator
spec.loader.exec_module(simulator)
MockQuote = simulator.MockQuote
PaperSimulator = simulator.PaperSimulator
D = Decimal


class PaperSimulatorTests(unittest.TestCase):
    def setUp(self):
        self.desk = PaperSimulator(D("1000"), fee_bps=D("100"), slippage_bps=D("200"))
        self.quote = MockQuote("MOCK", D("100"))

    def test_buy_charges_adverse_slippage_and_fee(self):
        fill = self.desk.trade("buy", D("2"), self.quote)
        self.assertEqual(fill.fill_price, D("102"))
        self.assertEqual(fill.fee, D("2.04"))
        self.assertEqual(self.desk.cash, D("793.96"))
        self.assertEqual(self.desk.holdings, {"MOCK": D("2")})
        self.assertEqual(self.desk.journal, (fill,))

    def test_sell_charges_fee_and_removes_closed_position(self):
        self.desk.trade("buy", D("2"), self.quote)
        fill = self.desk.trade("sell", D("2"), MockQuote("MOCK", D("110")))
        self.assertEqual(fill.sequence, 2)
        self.assertEqual(fill.fill_price, D("107.8"))
        self.assertEqual(fill.fee, D("2.156"))
        self.assertEqual(self.desk.cash, D("1007.404"))
        self.assertEqual(self.desk.holdings, {})
        self.assertEqual(fill.position_after, D("0"))

    def test_marked_equity_uses_supplied_prices_without_changing_state(self):
        self.desk.trade("buy", D("2"), self.quote)
        before = self.snapshot()
        self.assertEqual(self.desk.equity({"MOCK": D("115")}), D("1023.96"))
        self.assertEqual(self.desk.equity({"MOCK": D("0")}), D("793.96"))
        with self.assertRaisesRegex(ValueError, "missing mark"):
            self.desk.equity({})
        self.assertEqual(self.snapshot(), before)

    def test_cash_rejection_includes_the_fee(self):
        desk = PaperSimulator(D("102"), fee_bps=D("100"), slippage_bps=D("200"))
        with self.assertRaisesRegex(ValueError, "insufficient cash"):
            desk.trade("buy", D("1"), self.quote)
        self.assertEqual((desk.cash, desk.holdings, desk.journal), (D("102"), {}, ()))

    def test_rejections_leave_existing_cash_holdings_and_journal_intact(self):
        self.desk.trade("buy", D("1"), self.quote)
        before = self.snapshot()
        invalid = [("sell", D("2")), ("buy", D("0")), ("buy", D("NaN")), ("hold", D("1"))]
        for side, quantity in invalid:
            with self.subTest(side=side, quantity=quantity), self.assertRaises(ValueError):
                self.desk.trade(side, quantity, self.quote)
            self.assertEqual(self.snapshot(), before)

    def test_invalid_quote_and_configuration(self):
        for price in (D("0"), D("-1"), D("Infinity"), 100.0):
            with self.subTest(price=price), self.assertRaises(ValueError):
                MockQuote("MOCK", price)
        with self.assertRaises(ValueError):
            PaperSimulator(D("1000"), slippage_bps=D("10000"))

    def test_holdings_snapshot_cannot_mutate_account(self):
        self.desk.trade("buy", D("1"), self.quote)
        self.desk.holdings.clear()
        self.assertEqual(self.desk.holdings, {"MOCK": D("1")})

    def snapshot(self):
        return self.desk.cash, self.desk.holdings, self.desk.journal


if __name__ == "__main__":
    unittest.main()

import unittest

from shop.format import format_price, format_qty


class FormatTest(unittest.TestCase):
    def test_qty(self):
        self.assertEqual(format_qty(3), "x3")

    def test_price_has_two_decimals(self):
        self.assertEqual(format_price(12.5), "12.50 USD")

    def test_price_other_currency(self):
        self.assertEqual(format_price(3, "INR"), "3.00 INR")

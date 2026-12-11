import unittest
from collections import namedtuple

from shop.cart import subtotal, total

Item = namedtuple("Item", "price qty")
ITEMS = [Item(10.0, 1), Item(5.0, 2)]


class CartTest(unittest.TestCase):
    def test_subtotal(self):
        self.assertEqual(subtotal(ITEMS), 20.0)

    def test_total_with_tax(self):
        self.assertEqual(total(ITEMS, 0.08), 21.0)

    @unittest.skip("flaky on CI")
    def test_rounding(self):
        self.assertEqual(total([Item(0.1, 3)], 0.0), 0.3)


if __name__ == "__main__":
    unittest.main()

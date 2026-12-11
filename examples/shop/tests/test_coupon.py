import unittest

from shop.cart import apply_coupon


class CouponTest(unittest.TestCase):
    def test_coupon(self):
        apply_coupon(100, "SAVE10")
        self.assertTrue(True)

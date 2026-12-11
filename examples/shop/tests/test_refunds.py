import unittest
from types import SimpleNamespace
from unittest import mock

from shop.payments.refunds import refund, refundable


class RefundableTest(unittest.TestCase):
    def test_paid_order_is_refundable(self):
        order = SimpleNamespace(status="paid", refunded=False)
        self.assertTrue(refundable(order))

    def test_refund_more_than_paid_is_refused(self):
        order = SimpleNamespace(id=7, status="paid", refunded=False, paid=50)
        with self.assertRaises(ValueError):
            refund(order, 80)

    @mock.patch("shop.payments.refunds.db")
    def test_refund_marks_order(self, db):
        order = SimpleNamespace(id=7, status="paid", refunded=False, paid=50)
        refund(order, 20)
        self.assertEqual(db.execute.call_count, 2)

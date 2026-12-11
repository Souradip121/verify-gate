"""Refunds for paid orders."""
from shop.db import db


def refundable(order):
    return order.status == "paid" and not order.refunded


def refund(order, amount):
    if not refundable(order):
        raise ValueError(f"order {order.id} cannot be refunded")
    if amount <= 0 or amount > order.paid:
        raise ValueError("refund must be between 0 and the amount paid")
    db.execute("INSERT INTO refunds (order_id, amount) VALUES (?, ?)", (order.id, amount))
    db.execute("UPDATE orders SET refunded = 1 WHERE id = ?", (order.id,))

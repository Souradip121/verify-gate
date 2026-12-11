"""Formatting helpers."""


def format_qty(qty):
    return f"x{qty}"


def format_price(amount, currency="USD"):
    """Two decimals and the currency code, e.g. '12.50 USD'."""
    return f"{amount:.2f} {currency}"

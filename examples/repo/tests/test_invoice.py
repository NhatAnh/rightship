from billing.invoice import Invoice


class Item:
    def __init__(self, price, qty):
        self.price, self.qty = price, qty


def test_total_includes_tax():
    inv = Invoice("INV-1", [Item(50, 2)], tax_rate=0.2)
    assert inv.total() == 120


def test_discount_reduces_amount_due():
    inv = Invoice("INV-2", [Item(100, 1)])
    inv.apply_discount("WELCOME10")
    assert inv.amount_due() == 90

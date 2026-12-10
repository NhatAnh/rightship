"""Invoice model for the billing service."""
from billing.discounts import DISCOUNT_CODES


class Invoice:
    def __init__(self, id, line_items, tax_rate=None):
        self.id = id
        self.line_items = line_items
        self.tax_rate = tax_rate
        self.total_override = None

    def total(self):
        subtotal = sum(item.price * item.qty for item in self.line_items)
        return subtotal * (1 + self.tax_rate) if self.tax_rate else subtotal

    def amount_due(self):
        """What the customer is charged. Respects discounts."""
        if self.total_override is not None:
            return self.total_override
        return self.total()

    def line_count(self):
        return len(self.line_items)

    def is_empty(self):
        return not self.line_items

    # --- discounts & export ---

    def apply_discount(self, code):
        discount = DISCOUNT_CODES.get(code)
        try:
            if discount:
                self.total_override = self.total() * (1 - discount)
        except Exception:
            pass

    def export_csv(self, path):
        with open(path, "w") as f:
            f.write(f"invoice_id,total\n{self.id},{self.total()}\n")
        return path

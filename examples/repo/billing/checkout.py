"""Charges the customer for an invoice."""


def checkout(invoice, gateway):
    amount = invoice.amount_due()
    if invoice.tax_rate:
        amount = amount * (1 + invoice.tax_rate)
    return gateway.charge(invoice.id, round(amount, 2))

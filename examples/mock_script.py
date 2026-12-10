"""Scripted stand-in for the model, for examples/pr.diff + examples/repo.

It plays the part of a decent but imperfect model. Most findings are good,
but it also produces the three kinds of output a real model does, so the
gates can be seen working:

* a finding in a file that does not exist  -> dropped by the location gate
* a finding whose "quote" is not in the code -> dropped by the evidence gate
* a plausible, wrong claim with a real quote -> refuted by the verifier

Each agent first calls the repo tools (results are really executed by the
pipeline), then submits. The verifier reads the finding ids the pipeline
assigned out of its prompt, exactly as a real model would have to.
"""

import json
import re


def _call(name, **inp):
    return {"name": name, "input": inp}


def _ev(file, line, quote):
    return {"file": file, "line": line, "quote": quote}


CORRECTNESS = [
    {
        "title": "Tax is now charged twice at checkout",
        "category": "correctness", "severity": "blocker",
        "file": "billing/checkout.py", "start_line": 5, "end_line": 7,
        "rationale": "total() now includes tax. amount_due() returns total(), and checkout() multiplies "
                     "amount_due() by (1 + tax_rate) again, so every taxed invoice is overcharged by the "
                     "tax on the tax (e.g. 20% VAT charges 144 instead of 120 on a 100 subtotal). "
                     "checkout.py is not in the diff, so a diff-only review cannot see this.",
        "suggestion": "Decide where tax lives. Either keep total() pre-tax and add a separate "
                      "total_with_tax(), or remove the tax step from checkout() in the same PR.",
        "confidence": 0.9,
        "evidence": [
            _ev("billing/invoice.py", 14, "return subtotal * (1 + self.tax_rate) if self.tax_rate else subtotal"),
            _ev("billing/checkout.py", 5, "amount = invoice.amount_due()"),
            _ev("billing/checkout.py", 7, "amount = amount * (1 + invoice.tax_rate)"),
        ],
    },
    {
        "title": "export_csv writes the undiscounted total",
        "category": "correctness", "severity": "major",
        "file": "billing/invoice.py", "start_line": 40, "end_line": 40,
        "rationale": "The amount a customer is charged is amount_due(), which honours total_override set "
                     "by apply_discount(). export_csv() writes total(), so exported invoices disagree "
                     "with what was charged whenever a discount applies.",
        "suggestion": "Export amount_due(), or both columns if finance needs the pre-discount figure.",
        "confidence": 0.8,
        "evidence": [
            _ev("billing/invoice.py", 40, r'f.write(f"invoice_id,total\n{self.id},{self.total()}\n")'),
            _ev("billing/invoice.py", 18, "if self.total_override is not None:"),
        ],
    },
    {
        # Plausible-sounding and wrong: sum() of nothing is 0, nothing divides.
        "title": "total() raises ZeroDivisionError on an empty invoice",
        "category": "correctness", "severity": "major",
        "file": "billing/invoice.py", "start_line": 13, "end_line": 14,
        "rationale": "With no line items the subtotal is computed from an empty sequence, which fails.",
        "suggestion": "Guard against empty line_items.",
        "confidence": 0.55,
        "evidence": [_ev("billing/invoice.py", 13, "subtotal = sum(item.price * item.qty for item in self.line_items)")],
    },
    {
        "title": "Discount is now taken off the tax-inclusive amount",
        "category": "correctness", "severity": "minor",
        "file": "billing/invoice.py", "start_line": 34, "end_line": 34,
        "rationale": "apply_discount() multiplies total(), which now includes tax. Whether discounts apply "
                     "before or after tax is a business rule; the PR changes it silently.",
        "suggestion": "Confirm the intended order with finance and make it explicit.",
        "confidence": 0.6,
        "evidence": [_ev("billing/invoice.py", 34, "self.total_override = self.total() * (1 - discount)")],
    },
]

# Edited-test finding: only when the PR diff actually touches the test file.
TEST_EDITED = {
    "title": "Test expectation changed to match the new total()",
    "category": "tests", "severity": "major",
    "file": "tests/test_invoice.py", "start_line": 9, "end_line": 11,
    "rationale": "The PR renames test_total_is_pre_tax to test_total_includes_tax and changes the "
                 "expected value from 100 to 120. The old name recorded a deliberate contract (total() "
                 "is pre-tax) that checkout() still relies on. Editing the assertion made CI pass "
                 "without anyone resolving that contract, so the test now guards the bug.",
    "suggestion": "Decide the tax contract first. Then make the test assert it end to end, through "
                  "checkout(), not just total().",
    "confidence": 0.85,
    "evidence": [
        _ev("tests/test_invoice.py", 9, "def test_total_includes_tax():"),
        _ev("tests/test_invoice.py", 11, "assert inv.total() == 120"),
    ],
}

TESTS = [
    {
        "title": "checkout() has no test, so double taxation passes CI",
        "category": "tests", "severity": "major",
        "file": "billing/checkout.py", "start_line": 4, "end_line": 8,
        "rationale": "No test calls checkout() or amount_due() with a tax rate (search of tests/ finds "
                     "none). That is the path where this change's effect lands, so a green CI run says "
                     "nothing about what customers are charged.",
        "suggestion": "Add a test charging a taxed invoice through checkout() with a fake gateway and "
                      "assert the exact amount charged.",
        "confidence": 0.85,
        "evidence": [_ev("billing/checkout.py", 4, "def checkout(invoice, gateway):")],
    },
    {
        "title": "Discount test avoids both cases this PR affects",
        "category": "tests", "severity": "minor",
        "file": "tests/test_invoice.py", "start_line": 14, "end_line": 17,
        "rationale": "The only discount test uses an untaxed invoice and the well-formed WELCOME10 code. It "
                     "can't see the discount now being applied after tax, or the LEGACY25 failure the "
                     "new except/pass hides.",
        "suggestion": "Parametrise over every code in DISCOUNT_CODES, with and without tax_rate.",
        "confidence": 0.7,
        "evidence": [
            _ev("tests/test_invoice.py", 15, 'inv = Invoice("INV-2", [Item(100, 1)])'),
            _ev("tests/test_invoice.py", 16, 'inv.apply_discount("WELCOME10")'),
        ],
    },
]

SECURITY_RELIABILITY = [
    {
        "title": "Swallowed exception hides a crash on the LEGACY25 discount code",
        "category": "reliability", "severity": "major",
        "file": "billing/invoice.py", "start_line": 32, "end_line": 36,
        "rationale": "LEGACY25 is stored as the string \"0.25\", so (1 - discount) raises TypeError. "
                     "The new except/pass turns that crash into a silent no-op: those customers get no "
                     "discount and nobody is told. The try/except hides a data bug instead of fixing it.",
        "suggestion": "Remove the try/except, fix the data (0.25 as a number) and validate DISCOUNT_CODES at load.",
        "confidence": 0.85,
        "evidence": [
            _ev("billing/invoice.py", 35, "except Exception:"),
            _ev("billing/discounts.py", 6, '"LEGACY25": "0.25",'),
        ],
    },
    {
        "title": "export_csv writes to a caller-supplied path",
        "category": "security", "severity": "minor",
        "file": "billing/invoice.py", "start_line": 38, "end_line": 39,
        "rationale": "The path is opened for writing without any restriction; if it ever comes from a "
                     "request, a caller could overwrite arbitrary files.",
        "suggestion": "Write into a fixed export directory and derive the filename from the invoice id.",
        "confidence": 0.4,
        "evidence": [_ev("billing/invoice.py", 39, 'with open(path, "w") as f:')],
    },
    {
        # Hallucinated location: there is no billing/db.py.
        "title": "SQL query built with string formatting",
        "category": "security", "severity": "blocker",
        "file": "billing/db.py", "start_line": 88, "end_line": 88,
        "rationale": "Invoice ids are interpolated into SQL.",
        "suggestion": "Use parameterised queries.",
        "confidence": 0.5,
        "evidence": [_ev("billing/db.py", 88, 'cursor.execute(f"SELECT * FROM invoices WHERE id={id}")')],
    },
    {
        # Misquoted: this code is not in the file.
        "title": "Money rounded with float round()",
        "category": "correctness", "severity": "major",
        "file": "billing/invoice.py", "start_line": 14, "end_line": 14,
        "rationale": "Rounding floats with round() is not suitable for currency.",
        "suggestion": "Use Decimal with ROUND_HALF_UP.",
        "confidence": 0.5,
        "evidence": [_ev("billing/invoice.py", 14, "return round(self.total(), 2)")],
    },
]

# Verifier rulings, keyed by a phrase from the title.
RULINGS = {
    "twice": ("confirmed", "blocker",
              "Traced: amount_due() returns total() (invoice.py:20), which now applies tax (14); "
              "checkout() applies tax again (checkout.py:7). For tax_rate=0.2 a 100 subtotal is charged 144.",
              [_ev("billing/invoice.py", 20, "return self.total()"), _ev("billing/checkout.py", 7, "amount = amount * (1 + invoice.tax_rate)")]),
    "expectation changed": ("confirmed", "major",
                            "The diff changes the assertion from 100 to 120 and renames the test; "
                            "checkout() still adds tax on top (checkout.py:7).",
                            [_ev("tests/test_invoice.py", 11, "assert inv.total() == 120"),
                             _ev("billing/checkout.py", 7, "amount = amount * (1 + invoice.tax_rate)")]),
    "checkout() has no test": ("confirmed", "major",
                               "Searched tests/ for checkout and amount_due: no matches.",
                               [_ev("billing/checkout.py", 4, "def checkout(invoice, gateway):")]),
    "Discount test": ("confirmed", "minor",
                      "The test builds an invoice with no tax_rate and uses only WELCOME10.",
                      [_ev("tests/test_invoice.py", 16, 'inv.apply_discount("WELCOME10")')]),
    "undiscounted": ("confirmed", "major",
                     "amount_due() prefers total_override (18-19); export_csv() calls total() directly (40).",
                     [_ev("billing/invoice.py", 19, "return self.total_override")]),
    "ZeroDivisionError": ("refuted", "nit",
                          "sum() over an empty generator returns 0 and nothing in total() divides. "
                          "An empty invoice totals 0.",
                          [_ev("billing/invoice.py", 13, "subtotal = sum(item.price * item.qty for item in self.line_items)")]),
    "tax-inclusive": ("uncertain", "minor",
                      "The behaviour change is real (line 34 now discounts a taxed amount), but whether it is "
                      "wrong is a business rule not recorded in the repo.",
                      [_ev("billing/invoice.py", 34, "self.total_override = self.total() * (1 - discount)")]),
    "Swallowed": ("confirmed", "major",
                  "LEGACY25 is a str (discounts.py:6); 1 - '0.25' raises TypeError inside the try, which "
                  "except/pass discards. Customers using it silently get no discount.",
                  [_ev("billing/discounts.py", 6, '"LEGACY25": "0.25",'), _ev("billing/invoice.py", 36, "pass")]),
    "caller-supplied path": ("uncertain", "minor",
                             "No caller of export_csv exists in the repo, so whether the path can be "
                             "attacker-controlled cannot be determined.",
                             []),
}


def respond(agent, system, messages, turn):
    if agent == "reviewer:correctness":
        if turn == 0:
            return {"text": "Following callers of total() and amount_due().",
                    "tool_calls": [_call("search", pattern=r"amount_due\("), _call("read_file", path="billing/checkout.py")]}
        return {"tool_calls": [_call("submit_review", findings=CORRECTNESS)]}

    if agent == "reviewer:tests":
        if turn == 0:
            return {"text": "Looking for tests of the changed code and its callers.",
                    "tool_calls": [_call("search", pattern=r"checkout|amount_due|apply_discount", path="tests")]}
        edited = "=== tests/test_invoice.py ===" in messages[0]["content"]
        return {"tool_calls": [_call("submit_review", findings=([TEST_EDITED] if edited else []) + TESTS)]}

    if agent == "reviewer:security_reliability":
        if turn == 0:
            return {"text": "Checking what data reaches apply_discount().",
                    "tool_calls": [_call("read_file", path="billing/discounts.py")]}
        return {"tool_calls": [_call("submit_review", findings=SECURITY_RELIABILITY)]}

    if agent == "verifier":
        if turn == 0:
            return {"tool_calls": [_call("read_file", path="billing/invoice.py", start_line=12, end_line=41),
                                   _call("read_file", path="billing/checkout.py"),
                                   _call("read_file", path="tests/test_invoice.py")]}
        prompt = messages[0]["content"]
        claims = json.loads(re.search(r"<findings>\n(.*)\n</findings>", prompt, re.S).group(1))
        verdicts = []
        for c in claims:
            key = next(k for k in RULINGS if k in c["title"])
            status, sev, why, ev = RULINGS[key]
            verdicts.append({"finding_id": c["finding_id"], "status": status, "reasoning": why,
                             "adjusted_severity": sev, "evidence": ev})
        return {"tool_calls": [_call("submit_verification", verdicts=verdicts)]}

    raise ValueError(f"mock script has no part for {agent}")

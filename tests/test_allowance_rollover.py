"""From last month (product owner, 2026-11-28; replaces decision 4).

"From last month" is last month's Leftover, carried over: the month picker's
own number (came in - spent - saved, plus what the month before left), shown
in How it adds up as "Left over in October" (or "Over in October"), with the
refunds and late charges inside it on lines of their own. Pay that came
early stays in the month it landed. Today is Nov 7, so last month is October.
"""

import pytest

from tests.test_logic_review import MONTH, TODAY, World, prev, row  # noqa: F401
from tests.test_logic_review import w  # noqa: F401  (the fixture)

OCT = prev(1)


def pay(months):
    return [row(-5000, "PAYROLL ACME", f"{m}-01", category="Income") for m in months]


@pytest.fixture(autouse=True)
def told_income(w):
    # Her pay as she told it, so a short history still has an Allowance.
    w.st.set_setting("home_income", "5000")


def months(w):
    return {m["month"]: m for m in w.c.get("/api/transactions/months").get_json()["months"]}


def carried(w):
    return next((r for r in w.home()["rows"] if r["key"] == "from_last_month"), None)


def lines(w):
    return {l["label"]: l["amount"] for l in (carried(w) or {}).get("lines", [])}


def test_a_surplus_carries(w):
    w.load(*pay((prev(2), OCT, MONTH)), row(1200, "GROCER", f"{OCT}-12", category="Groceries"))
    left = months(w)[OCT]["left"]
    assert left == 5000 + 5000 - 1200          # September's 5,000 carried into October
    home = w.home()
    assert carried(w)["amount"] == left
    assert lines(w) == {"Left over in October": left}
    assert home["amount"] == 5000 + left


def test_a_deficit_carries_and_can_open_the_month_over(w):
    w.load(*pay((OCT, MONTH)), row(11000, "CAR REPAIR", f"{OCT}-15", category="Auto"))
    assert months(w)[OCT]["left"] == -6000
    home = w.home()
    assert carried(w)["amount"] == -6000
    assert lines(w) == {"Over in October": -6000}
    assert home["state"] == "over" and home["over_by"] == 1000
    assert home["zone"] == "over"


def test_the_carry_is_the_month_pickers_leftover(w):
    w.load(*pay((prev(3), prev(2), OCT, MONTH)),
           row(800, "DINNER", f"{prev(2)}-20", category="Dining"),
           row(2300, "RENT", f"{OCT}-01", merchant="Landlord", category="Rent & Housing"),
           row(-40, "REFUND SHOP", f"{OCT}-09", category="Shopping"))
    assert carried(w)["amount"] == months(w)[OCT]["left"]


def test_money_moved_to_savings_last_month_is_not_carried(w):
    ids = w.load(*pay((OCT, MONTH)), row(2000, "TFR TO SAVINGS", f"{OCT}-05", category="Saved"))
    oct_ = months(w)[OCT]
    assert oct_["saved"] == 2000 and oct_["left"] == 3000
    assert carried(w)["amount"] == 3000
    assert ids


def test_pay_on_the_29th_stays_in_its_month(w):
    # November's pay landed on Oct 29: October's, carried in once; November
    # doesn't expect it again. Pay Pearl found, not pay she told it.
    w.st.set_setting("home_income", "")
    w.load(*pay((prev(3), prev(2), OCT)),
           row(-5000, "PAYROLL ACME", f"{OCT}-29", category="Income"))
    assert months(w)[OCT]["income"] == 10000
    home = w.home()
    income = next(r for r in home["rows"] if r["key"] == "income")["amount"]
    assert income == 0
    assert carried(w)["amount"] == months(w)[OCT]["left"] == 20000
    assert not any("early" in l for l in lines(w))
    assert home["amount"] == 20000


def test_a_late_refund_adds(w):
    ids = w.load(*pay((OCT, MONTH)), row(800, "DINNER", f"{OCT}-25", category="Dining"),
                 row(-600, "INTERAC E-TRANSFER FROM SAM", f"{MONTH}-03", who="Sam"))
    before = w.allowance()
    w.mark(ids["INTERAC E-TRANSFER FROM SAM"], case="payback", charge=ids["DINNER"])
    assert w.allowance() == before + 600
    assert lines(w) == {"Left over in October": 4200, "Refunds for October": 600}
    assert carried(w)["amount"] == months(w)[OCT]["left"] == 4800


def test_a_late_charge_subtracts(w):
    late = row(50, "BAR", f"{OCT}-31", category="Dining")
    late.post_date = f"{MONTH}-02"
    w.load(*pay((OCT, MONTH)), late)
    assert lines(w) == {"Left over in October": 5000, "Late charges from October": -50}
    assert carried(w)["amount"] == months(w)[OCT]["left"] == 4950
    assert w.rows()["spent"] == 0          # October's, not counted again here


def test_the_first_month_of_history_carries_nothing(w):
    w.load(*pay((MONTH,)), row(300, "GROCER", f"{MONTH}-03", category="Groceries"))
    assert carried(w) is None
    assert w.allowance() == 4700


def test_after_start_over_the_first_month_carries_nothing(w):
    w.load(*pay((prev(3), prev(2), OCT, MONTH)))
    w.st.start_over()
    w.st.set_setting("home_income", "5000")
    w.load(*pay((MONTH,)))
    assert carried(w) is None
    # And once October is back, it is the first month: nothing from before it.
    w.load(*pay((OCT,)), row(1000, "GROCER", f"{OCT}-04", category="Groceries"))
    assert months(w)[OCT]["left"] == 4000
    assert carried(w)["amount"] == 4000

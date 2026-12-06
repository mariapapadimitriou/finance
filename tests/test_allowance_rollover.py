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
def carry_started_long_ago(monkeypatch):
    # These scenarios are about how the carry works once it runs; the
    # release month (2026-11) has its own tests at the end.
    from finance import api
    monkeypatch.setattr(api, "CARRY_RELEASE_MONTH", "2000-01")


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


def income_row(home):
    return next(r for r in home["rows"] if r["key"] == "income")["amount"]


def test_told_income_counts_early_pay_once(w):
    # She told Pearl $5,000 a month; November's pay landed on Oct 30. It's in
    # October's Leftover, so November's told figure leaves it out: once.
    w.load(*pay((prev(2), OCT)), row(-5000, "PAYROLL ACME", f"{OCT}-30", category="Income"))
    assert months(w)[OCT]["income"] == 10000
    home = w.home()
    assert income_row(home) == 0
    assert carried(w)["amount"] == months(w)[OCT]["left"] == 15000
    assert home["amount"] == 15000


def test_told_income_with_pay_at_the_end_of_each_month_is_unchanged(w):
    # Paid on the 30th every month: October's pay is October's, and
    # November still expects its own.
    w.load(*[row(-5000, "PAYROLL ACME", f"{m}-30", category="Income") for m in (prev(2), OCT)])
    assert income_row(w.home()) == 5000


def test_told_income_with_no_early_pay_is_unchanged(w):
    w.load(*pay((prev(2), OCT)))
    home = w.home()
    assert income_row(home) == 5000
    assert home["amount"] == 5000 + months(w)[OCT]["left"]


def test_detected_early_pay_is_unchanged(w):
    # Pay Pearl found is counted by its paydays, never by the told figure.
    w.st.set_setting("home_income", "")
    w.load(*pay((prev(3), prev(2), OCT)),
           row(-5000, "PAYROLL ACME", f"{OCT}-30", category="Income"))
    home = w.home()
    assert next(r for r in home["rows"] if r["key"] == "income")["source"] == "detected"
    assert income_row(home) == 0
    assert home["amount"] == months(w)[OCT]["left"] == 20000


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
    # With October back, it is the first month: nothing from before it.
    w.st.start_over()
    w.st.set_setting("home_income", "5000")
    w.load(*pay((OCT, MONTH)), row(1000, "GROCER", f"{OCT}-04", category="Groceries"))
    assert months(w)[OCT]["left"] == 4000
    assert carried(w)["amount"] == 4000


# ── The release month (product owner, 2026-11-29) ─────────────────────────

def test_months_before_the_start_dont_carry(w, monkeypatch):
    from finance import api
    monkeypatch.setattr(api, "CARRY_RELEASE_MONTH", OCT)
    w.load(*pay((prev(3), prev(2), OCT, MONTH)), row(1000, "GROCER", f"{OCT}-04", category="Groceries"))
    by = months(w)
    assert by[prev(3)]["left"] == by[prev(2)]["left"] == 5000      # their own, not piled up
    assert by[OCT]["left"] == 4000                                   # the start month: nothing carried in
    assert carried(w)["amount"] == 4000
    assert w.st.setting("carry_from") == OCT


def test_this_month_carries_no_history_from_before_the_release(w, monkeypatch):
    from finance import api
    monkeypatch.setattr(api, "CARRY_RELEASE_MONTH", MONTH)
    w.load(*pay((prev(3), prev(2), OCT, MONTH)))
    assert carried(w) is None
    assert w.allowance() == 5000
    assert months(w)[OCT]["left"] == 5000


def test_a_refund_still_counts_before_the_release(w, monkeypatch):
    from finance import api
    monkeypatch.setattr(api, "CARRY_RELEASE_MONTH", MONTH)
    ids = w.load(*pay((OCT, MONTH)), row(800, "DINNER", f"{OCT}-25", category="Dining"),
                 row(-600, "INTERAC E-TRANSFER FROM SAM", f"{MONTH}-03", who="Sam"))
    w.mark(ids["INTERAC E-TRANSFER FROM SAM"], case="payback", charge=ids["DINNER"])
    assert lines(w) == {"Refunds for October": 600}
    assert w.allowance() == 5600


def test_the_start_month_is_kept_and_start_over_starts_it_afresh(w, monkeypatch):
    from finance import api
    monkeypatch.setattr(api, "CARRY_RELEASE_MONTH", prev(3))
    w.load(*pay((prev(3), MONTH)))
    months(w)
    assert w.st.setting("carry_from") == prev(3)
    w.load(*pay((prev(4),)))                  # older history arriving later doesn't move it
    months(w)
    assert w.st.setting("carry_from") == prev(3)
    w.st.start_over()
    w.st.set_setting("home_income", "5000")
    w.load(*pay((OCT, MONTH)))                # the new history starts later
    months(w)
    assert w.st.setting("carry_from") == OCT


def test_the_demo_ledgers_allowance_isnt_inflated(tmp_path, monkeypatch):
    # 14 months of demo history used to pile up to six figures (2026-11-28).
    from app import create_app
    from finance import api
    from sample_data.generate import load_demo
    monkeypatch.setenv("PEARL_PWNED_CHECK", "0")
    monkeypatch.setattr(api, "_today_iso", lambda: TODAY.isoformat())
    monkeypatch.setattr(api, "CARRY_RELEASE_MONTH", "2026-10")
    app = create_app(str(tmp_path / "demo.db"))
    app.config.update(TESTING=True)
    load_demo(app.config["STORE"])
    c = app.test_client()
    home = c.get("/api/home").get_json()["safe_to_spend"]
    oct_ = {m["month"]: m for m in c.get("/api/transactions/months").get_json()["months"]}[OCT]
    carried = next(r for r in home["rows"] if r["key"] == "from_last_month")
    # October's own Leftover only (it was $108,603 piled up): under a month
    # of its income.
    assert carried["amount"] == oct_["left"] < oct_["income"]
    assert oct_["left"] == pytest.approx(oct_["income"] - oct_["spent"] - oct_["saved"], abs=0.011)


# ── Home's This month / This year switch (product owner, 2026-12-06) ─────

def period(w, p):
    r = w.c.put("/api/home/allowance-period", json={"period": p})
    assert r.status_code == 200
    return r.get_json()["safe_to_spend"]


def test_this_year_is_the_default_and_carries(w):
    w.load(*pay((OCT, MONTH)), row(11000, "CAR REPAIR", f"{OCT}-15", category="Auto"))
    home = w.home()
    assert home["period"] == "year"
    assert carried(w)["amount"] == -6000


def test_this_month_carries_nothing(w):
    w.load(*pay((OCT, MONTH)), row(11000, "CAR REPAIR", f"{OCT}-15", category="Auto"),
           row(-40, "REFUND", f"{MONTH}-03", category="Auto"))
    sts = period(w, "month")
    assert sts["period"] == "month"
    assert not any(r["key"] == "from_last_month" for r in sts["rows"])
    home = w.home()
    assert home["period"] == "month" and carried(w) is None
    assert home["state"] == "ok"
    # Past months in the picker are each month on its own.
    oct_ = months(w)[OCT]
    assert oct_["left"] == round(oct_["income"] - oct_["spent"] - oct_["saved"], 2)


def test_switching_back_to_this_year_carries_again(w):
    w.load(*pay((OCT, MONTH)), row(11000, "CAR REPAIR", f"{OCT}-15", category="Auto"))
    period(w, "month")
    assert period(w, "year")["state"] == "over"
    assert carried(w)["amount"] == -6000


def test_an_unknown_period_is_refused(w):
    r = w.c.put("/api/home/allowance-period", json={"period": "week"})
    assert r.status_code == 400


def test_this_year_starts_afresh_in_january(w):
    dec, jan = prev(11), prev(10)
    assert dec.endswith("-12") and jan.endswith("-01")
    w.load(*pay((dec, jan)), row(9000, "CAR REPAIR", f"{dec}-15", category="Auto"))
    got = months(w)
    assert got[dec]["left"] < 0
    assert got[jan]["left"] == 5000           # December's deficit stays in last year

"""The monthly review (AI Phase 5, THL-311; MR-A1 to MR-A3, direction A).

Python computes every number and picks every row; Claude writes one line,
masked, once per account per month, kept. No network: a fake client stands
in for Anthropic. Today is Nov 2, so the review is October's.
"""

from __future__ import annotations

import json
import re
from datetime import date

import pytest

from finance import month_review as mr
from finance import secrets_box
from finance.ai import client as client_mod
from finance.ai import config, safety, usage
from finance.models import Transaction
from test_plaid_link import KEY

TODAY = date(2026, 11, 2)
OCT = "2026-10"


def tx(day, merchant, amount, category, account="chq", **kw):
    return Transaction(date=day, description=merchant.upper(), merchant=merchant, amount=amount,
                       category=category, account_id=account, **kw)


class Fake:
    """Answers with `text` (or each of `script`), and remembers what it was sent."""

    def __init__(self, text="A steady month. Dining came down, and you finished under.", script=None):
        self.text = text
        self.script = list(script or [])
        self.calls = []

    def send(self, *, model, system, messages, tools=None, max_tokens=1024, effort="low"):
        safety.check(system, messages, tools or [])
        self.calls.append({"model": model, "system": system, "messages": messages})
        step = self.script.pop(0) if self.script else self.text
        if isinstance(step, Exception):
            raise step
        return client_mod.Reply(model=model, stop_reason="end_turn", text=step,
                                input_tokens=300, output_tokens=20)


@pytest.fixture
def client(tmp_path, monkeypatch):
    from app import create_app
    from finance import api
    for env in (config.KEY_ENV, config.KILL_ENV, config.MONTHLY_CAP_ENV, config.DAILY_REQUESTS_ENV):
        monkeypatch.delenv(env, raising=False)
    monkeypatch.setenv(secrets_box.KEY_ENV, KEY)
    usage._ready.clear()
    app = create_app(str(tmp_path / "mr.db"))
    app.config.update(TESTING=True)
    clock = {"today": TODAY}
    monkeypatch.setattr(api, "_today_iso", lambda: clock["today"].isoformat())
    fake = {"client": None}
    monkeypatch.setattr(client_mod, "from_env", lambda: fake["client"])
    # A local ledger with her consent kept locally, and an account id for
    # the gateway's caps (the router keeps them per account).
    monkeypatch.setattr(mr, "_account", lambda: (None, 1))
    with app.test_client() as c:
        c.st = app.config["STORE"]
        c.base = app.config["STORE"]
        c.clock = clock
        c.fake = fake
        yield c
    usage._ready.clear()


def ledger(c, since=7, oct_dining=200.0, oct_extra=()):
    """Pay of $5,000 on the 1st and $400 of dining from `since` (a month) to
    September; October's dining is `oct_dining`."""
    c.st.set_setting("home_income", "5000")
    rows = []
    for m in range(since, 12):
        rows.append(tx(f"2026-{m:02d}-01", "Acme Payroll", -5000.0, "Income"))
    for m in range(since, 10):
        rows.append(tx(f"2026-{m:02d}-12", "Bistro", 400.0, "Dining", account="visa"))
        rows.append(tx(f"2026-{m:02d}-14", "Grocer", 600.0, "Groceries", account="visa"))
    rows.append(tx("2026-10-12", "Bistro", oct_dining, "Dining", account="visa"))
    rows.append(tx("2026-10-14", "Grocer", 600.0, "Groceries", account="visa"))
    rows += list(oct_extra)
    c.st.add_transactions(rows)


def card(c):
    r = c.get("/api/month-review")
    assert r.status_code == 200
    return r.get_json()["card"]


def page(c, month=OCT, status=200):
    r = c.get(f"/api/month-review/{month}")
    assert r.status_code == status, r.get_json()
    return r.get_json()


def carried(c):
    home = c.get("/api/home").get_json()["safe_to_spend"]
    return next(r for r in home["rows"] if r["key"] == "from_last_month")["amount"]


def opt_in(c):
    from finance import ask_api
    ask_api.set_local_consent(c.st, True)


# ── The numbers ──────────────────────────────────────────────────────────

class TestNumbers:
    def test_card_and_page_agree_and_carry_is_from_last_month(self, client):
        ledger(client)
        got = card(client)
        assert got["month"] == OCT and got["name"] == "October" and got["next_name"] == "November"
        p = page(client)
        assert got["under"] == p["under"] and got["by"] == p["by"]
        assert p["by"] == round(abs(p["came_in"] - p["spent"] - p["saved"]), 2)
        # MR-02 / H-30: Into November is How it adds up's own From last month.
        assert got["carry"] == p["carry"]["amount"] == carried(client)
        assert p["carry"]["opens"] is True

    def test_numbers_are_cash_flows_month_card(self, client):
        """Came in, Spent and Saved are the month picker's, to the cent."""
        ledger(client)
        months = {m["month"]: m for m in client.get("/api/transactions/months").get_json()["months"]}
        p = page(client)
        assert (p["came_in"], p["spent"], p["saved"]) == (
            months[OCT]["income"], months[OCT]["spent"], months[OCT]["saved"])
        assert p["share"] == round(min((p["spent"] + p["saved"]) / p["came_in"], 1), 4)

    def test_a_big_over_carried_in_stays_its_own_line(self, client):
        """Anastasia, 2026-12-05: October ended far over, and November's
        review said "$11,225 over" ("Spent $3,327 of $7,899", the Allowance's
        minus dropped) beside Cash flow's "Over $460". November on its own is
        Cash flow's; October's over is "Plus ... from October"; Into December
        still adds both."""
        ledger(client, oct_extra=[tx("2026-10-20", "Garage", 9000.0, "Auto", account="visa")])
        client.st.add_transactions([
            tx("2026-11-12", "Bistro", 400.0, "Dining", account="visa"),
            tx("2026-11-14", "Grocer", 600.0, "Groceries", account="visa")])
        client.clock["today"] = date(2026, 12, 2)
        p = page(client, "2026-11")
        own = round(p["came_in"] - p["spent"] - p["saved"], 2)
        assert p["under"] == (own >= 0) and p["by"] == abs(own)
        months = {m["month"]: m for m in client.get("/api/transactions/months").get_json()["months"]}
        assert p["carried_in"] == {"amount": months[OCT]["left"], "from": "October"}
        assert p["carried_in"]["amount"] < 0
        # Into December = November on its own + what October carried in.
        assert p["carry"]["amount"] == pytest.approx(own + p["carried_in"]["amount"], abs=0.01)

    def test_nothing_carried_in_has_no_line(self, client):
        ledger(client)
        assert page(client)["carried_in"] is None

    def test_over(self, client):
        ledger(client, oct_extra=[tx("2026-10-20", "Garage", 9000.0, "Auto", account="visa")])
        p = page(client)
        assert p["under"] is False and p["share"] == 1.0
        assert card(client)["under"] is False

    def test_the_month_before_has_its_own_carry_and_doesnt_open(self, client):
        ledger(client)
        p = page(client, "2026-09")
        assert p["current"] is False and p["worth"] is None
        assert p["carry"] is None or p["carry"]["opens"] is False


# ── When it shows ────────────────────────────────────────────────────────

class TestWhen:
    def test_the_first_seven_days_only(self, client):
        ledger(client)
        client.clock["today"] = date(2026, 11, 7)
        assert card(client) is not None
        client.clock["today"] = date(2026, 11, 8)
        assert card(client) is None
        # The page stays: Cash flow opens it (MR-04d).
        assert page(client)["month"] == OCT

    def test_close_hides_it_and_undo_brings_it_back(self, client):
        ledger(client)
        r = client.post(f"/api/month-review/{OCT}/dismiss", json={"how": "close"}).get_json()
        assert r["card"] is None and card(client) is None
        kept = json.loads(client.st.setting(mr.DISMISSED_KEY))
        assert kept[OCT]["how"] == "close"
        r = client.post(f"/api/month-review/{OCT}/undismiss").get_json()
        assert r["card"]["month"] == OCT

    def test_done_hides_it(self, client):
        ledger(client)
        client.post(f"/api/month-review/{OCT}/dismiss", json={"how": "done"})
        assert card(client) is None

    def test_under_fourteen_days_of_data_has_no_review(self, client):
        client.st.set_setting("home_income", "5000")
        client.st.add_transactions([tx("2026-10-19", "Acme Payroll", -5000.0, "Income"),
                                    tx("2026-10-20", "Bistro", 50.0, "Dining", account="visa")])
        assert card(client) is None
        page(client, status=404)

    def test_fourteen_days_is_enough(self, client):
        client.st.set_setting("home_income", "5000")
        client.st.add_transactions([tx("2026-10-18", "Acme Payroll", -5000.0, "Income"),
                                    tx("2026-10-20", "Bistro", 50.0, "Dining", account="visa")])
        assert card(client) is not None

    def test_first_month_since_she_joined_and_no_what_changed(self, client):
        client.st.set_setting("home_income", "5000")
        client.st.add_transactions([tx("2026-10-12", "Acme Payroll", -5000.0, "Income"),
                                    tx("2026-10-13", "Bistro", 900.0, "Dining", account="visa")])
        p = page(client)
        assert p["first_month"] is True and p["since"] == "2026-10-12" and p["changes"] == []

    def test_this_month_has_no_review(self, client):
        ledger(client)
        page(client, "2026-11", status=404)
        page(client, "2026-13", status=400)

    def test_no_new_month_item_in_worth_a_look(self, client):
        ledger(client)
        items = client.get("/api/worth-a-look").get_json()["items"]
        assert not [i for i in items if i["kind"] == "new_month"]


# ── What changed ─────────────────────────────────────────────────────────

class TestWhatChanged:
    def test_biggest_moves_against_usual(self, client):
        ledger(client, oct_dining=150.0)
        [row] = page(client)["changes"]
        assert row == {"kind": "category", "id": "category:Dining", "title": "Dining",
                       "line": "$250 less than usual", "went": "down", "one_off": False,
                       "tone": "good", "icon": "down",
                       "target": {"screen": "category", "name": "Dining", "month": OCT}}

    def test_small_moves_are_not_news(self, client):
        ledger(client, oct_dining=390.0)
        assert page(client)["changes"] == []

    def test_a_one_off_says_so(self, client):
        ledger(client, oct_extra=[tx("2026-07-20", "Garage", 100.0, "Auto", account="visa"),
                                  tx("2026-08-20", "Garage", 100.0, "Auto", account="visa"),
                                  tx("2026-09-20", "Garage", 100.0, "Auto", account="visa"),
                                  tx("2026-10-20", "Garage", 410.0, "Auto", account="visa")])
        [big] = [t for t in client.st.all_transactions() if t.date == "2026-10-20" and t.merchant == "Garage"]
        client.st.set_one_off(big.fingerprint, True, "2026-10-20")
        rows = {r["title"]: r for r in page(client)["changes"]}
        assert rows["Auto"]["line"] == "$310 more than usual, one-off"

    def test_at_most_three(self, client):
        extra = []
        for cat, usual, now in (("Auto", 100, 400), ("Shopping", 300, 50), ("Travel", 100, 600),
                                ("Health", 200, 20)):
            for m in (7, 8, 9):
                extra.append(tx(f"2026-{m:02d}-22", cat + " shop", float(usual), cat, account="visa"))
            extra.append(tx("2026-10-22", cat + " shop", float(now), cat, account="visa"))
        ledger(client, oct_dining=100.0, oct_extra=extra)
        rows = page(client)["changes"]
        assert len(rows) == 3
        assert [r["title"] for r in rows] == ["Travel", "Auto", "Dining"]


# ── Worth a look ─────────────────────────────────────────────────────────

def crave(c):
    rows = [tx(f"2026-{m:02d}-20", "Crave", 19.99, "Streaming", account="visa") for m in range(3, 11)]
    c.st.add_transactions(rows)


class TestWorthALook:
    def test_the_same_question_answered_in_either_place(self, client):
        ledger(client)
        crave(client)
        p = page(client)
        assert p["worth"]["item"]["kind"] == "forgotten" and p["worth"]["name"] == "Crave"
        iid = p["worth"]["item"]["id"]
        home = [i["id"] for i in client.get("/api/worth-a-look").get_json()["items"]]
        assert iid in home
        r = client.post("/api/worth-a-look", json={"action": "yes", "id": iid}).get_json()
        assert r["ok"]
        assert page(client)["worth"] is None
        assert iid not in [i["id"] for i in client.get("/api/worth-a-look").get_json()["items"]]
        client.post("/api/worth-a-look", json={"action": "undo_yes", "id": iid})
        assert page(client)["worth"]["item"]["id"] == iid


# ── Claude's line ────────────────────────────────────────────────────────

def lines(c):
    return json.loads(c.st.setting(mr.LINES_KEY) or "{}")


class TestLine:
    def test_no_opt_in_no_call_no_line(self, client):
        ledger(client)
        fake = client.fake["client"] = Fake()
        assert page(client)["line"] is None
        assert fake.calls == [] and usage.rows(client.base) == []

    def test_one_line_once_a_month_kept(self, client):
        ledger(client)
        opt_in(client)
        fake = client.fake["client"] = Fake()
        assert page(client)["line"] == "A steady month. Dining came down, and you finished under."
        assert page(client)["line"] == "A steady month. Dining came down, and you finished under."
        assert len(fake.calls) == 1
        [row] = usage.rows(client.base)
        assert row["route"] == "review" and row["prompt"] == "review@1" and row["outcome"] == "ok"
        assert row["model"] == config.DEFAULT_MODEL
        assert lines(client)[OCT]["line"].startswith("A steady month")

    def test_smart_sorting_is_an_opt_in_too(self, client, monkeypatch):
        from finance import smart_sort
        ledger(client)
        monkeypatch.setattr(smart_sort, "mode", lambda st, user: smart_sort.SMART)
        client.fake["client"] = Fake()
        assert page(client)["line"]

    def test_masked_no_figures_sent(self, client):
        ledger(client, oct_dining=150.0)
        opt_in(client)
        fake = client.fake["client"] = Fake()
        page(client)
        sent = json.dumps(fake.calls[0]["messages"])
        assert not re.search(r"\d", sent.replace("\\u", "")), sent
        body = json.loads(fake.calls[0]["messages"][0]["content"])
        assert body == {"result": "under", "by": body["by"], "first_month": False,
                        "changes": [{"category": "Dining", "went": "down", "one_off": False}],
                        "carry": "adds"}
        assert "October" not in sent and "Bistro" not in sent and "$" not in sent

    @pytest.mark.parametrize("reply", ["You spent $312 less.", "You finished 12 percent under.",
                                       "Dining at [SHOP1] came down.", "Nice work!",
                                       "Your safe to spend held up."])
    def test_a_reply_with_its_own_figures_or_placeholders_is_thrown_away(self, client, reply):
        ledger(client)
        opt_in(client)
        fake = client.fake["client"] = Fake(reply)
        p = page(client)
        assert p["line"] is None and p["came_in"] > 0
        # Kept: never asked again for October.
        assert page(client)["line"] is None and len(fake.calls) == 1
        assert usage.rows(client.base)[-1]["outcome"] != "ok"

    def test_ai_off_is_the_same_page_without_the_line_and_isnt_kept(self, client):
        ledger(client)
        opt_in(client)
        client.fake["client"] = None
        p = page(client)
        assert p["line"] is None and p["changes"] is not None
        assert OCT not in lines(client)
        assert usage.rows(client.base)[-1]["outcome"] == "off"

    def test_an_error_falls_back(self, client):
        ledger(client)
        opt_in(client)
        client.fake["client"] = Fake(script=[client_mod.ClientError("server")])
        assert page(client)["line"] is None
        assert usage.rows(client.base)[-1]["outcome"].startswith("error:")

    def test_over_the_cap_falls_back(self, client, monkeypatch):
        ledger(client)
        opt_in(client)
        monkeypatch.setenv(config.MONTHLY_CAP_ENV, "0")
        fake = client.fake["client"] = Fake()
        assert page(client)["line"] is None and fake.calls == []
        assert usage.rows(client.base)[-1]["outcome"] == "over_budget"

    def test_only_last_months_review_asks(self, client):
        ledger(client)
        opt_in(client)
        fake = client.fake["client"] = Fake()
        page(client, "2026-09")
        assert fake.calls == []

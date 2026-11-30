"""Foreign amounts in the text and the owner's Trip check (product owner,
2026-11-29).

Her bank bills in CAD and prints what was charged abroad in the descriptor
("USD 25.00 @ 1.3845"): that row was paid abroad, as a foreign billing
currency is. And Profile › Trip check (owner only, GET /api/trips/check)
says why no trip was found between two dates, with each row's place and
where it came from."""

from __future__ import annotations

import os
import re

import pytest

from finance import trips
from finance.trip_places import foreign_amount, place_of

from tests.test_trips_places import add, asks, client, day, home, tx  # noqa: F401

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TODAY = day(0)


# ── Foreign amounts ────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,code", [
    ("JOES DINER USD 25.00", "USD"), ("JOES DINER 25.00 USD", "USD"),
    ("CAFE EUR 18,40", "EUR"), ("CAFE €18.40", "EUR"), ("CAFE 18,40 €", "EUR"),
    ("SHAKE SHACK US$25.00", "USD"), ("SHAKE SHACK USD 25.00 @ 1.3845", "USD"),
    ("FOREIGN AMT 25.00 USD", "USD"), ("PRET £7.50", "GBP"), ("LAWSON JPY 1,200.00", "JPY"),
])
def test_foreign_amounts_it_reads(text, code):
    assert foreign_amount(text, "CAD")[0] == code


@pytest.mark.parametrize("text", [
    "TIM HORTONS CAD 25.00", "TIM HORTONS 25.00 CAD", "BEAN CAFE $25.00", "BEAN CAFE C$25.00",
    "STORE 1234 USA", "TIM HORTONS #4512 MONTREAL QC", "USD 0.00", "PEN 12", "RATE 1.3845",
    "UBER USD", "usd 25.00", "",
])
def test_no_currency_next_to_an_amount_is_no_foreign_amount(text):
    assert foreign_amount(text, "CAD") is None


def test_her_home_currency_is_never_foreign():
    assert foreign_amount("SHAKE SHACK USD 25.00", "USD") is None
    assert foreign_amount("SHAKE SHACK EUR 25.00", "USD")[0] == "EUR"


def test_place_from_a_foreign_amount_only_after_the_rest():
    t = tx("JOES DINER", 34.6, day(1), original_description="JOES DINER USD 25.00 @ 1.3845")
    p = place_of(t, "CAD")
    assert (p.key, p.city, p.source) == ("country:US", "the US", "foreign_amount")
    eur = tx("CAFE", 5, day(1), original_description="CAFE EUR 18,40")
    assert place_of(eur, "CAD").key == "abroad"
    named = tx("SHAKE SHACK 0123 NEW YORK NY", 34.6, day(1), original_description="SHAKE SHACK USD 25.00")
    assert place_of(named, "CAD").source == "descriptor"         # the descriptor's city first


def test_a_us_trip_from_foreign_amounts_alone(client):
    home(client, city="", skip=range(48, 53))
    add(client, *[tx(s, 14.0 + k, day(50 - k // 2), original_description=f"{s} USD {10 + k}.25 @ 1.3845")
                  for k, s in enumerate(["JOES DINER", "CORNER BAGELS", "STRAND BOOKS", "GREEN GROCER"])])
    [ask] = asks(client)
    assert ask["place"] == "the US" and ask["count"] == 4


def test_foreign_amounts_online_ask_nothing(client):
    home(client, city="")
    add(client, *[tx(s, 14.0 + k, day(30 - k // 2), channel="online",
                     original_description=f"{s} USD {10 + k}.25")
                  for k, s in enumerate(["NORTHWIND", "HAPPY SOCKS", "APPCO", "STREAMCO"])])
    assert asks(client) == []


# ── The owner's Trip check ─────────────────────────────────────────────────

def test_check_shape_sources_and_reason(client):
    home(client)
    add(client, *[tx(f"{s} {100 + k} NEW YORK NY", 15.0 + k, day(61)) for k, s in enumerate(["A CAFE", "B DELI"])],
        tx("NO CITY CAFE", 5.0, day(60), city="", original_description="NO CITY CAFE  #22"),
        tx("JOES DINER", 9.0, day(60), original_description="JOES DINER USD 6.50 @ 1.3845"),
        tx("SHOP", 7.0, day(60), currency="EUR"),
        tx("MUSEUM", 12.0, day(59), city="Boston", region="MA", country="US"))
    r = client.get(f"/api/trips/check?start={day(65)}&end={day(55)}")
    assert r.status_code == 200
    got = r.get_json()
    assert set(got) >= {"start", "end", "reasons", "lines", "home", "rows", "total", "found"}
    assert got["home"] == {"city": "Toronto", "currency": "CAD"}
    by = {row["merchant"]: row for row in got["rows"]}
    assert set(by["A Cafe 100 New York Ny"]) >= {
        "date", "amount", "merchant", "original_description", "name", "currency", "city", "region",
        "country", "channel", "in_person", "place", "source"}
    want = {"A Cafe 100 New York Ny": ("New York", "descriptor"), "B Deli 101 New York Ny": ("New York", "descriptor"),
            "No City Cafe": ("", "none"), "Joes Diner": ("the US", "foreign_amount"),
            "Shop": ("Abroad", "currency"), "Museum": ("Boston", "plaid")}
    assert {m: (by[m]["place"], by[m]["source"]) for m in want} == want
    assert [r["date"] for r in got["rows"]] == sorted(r["date"] for r in got["rows"])
    assert by["Joes Diner"]["original_description"] == "JOES DINER USD 6.50 @ 1.3845"
    assert by["No City Cafe"]["in_person"] is True and by["Museum"]["city"] == "Boston"
    assert "no_location" in got["reasons"]
    assert "Pearl couldn't tell where 1 of these were spent." in got["lines"]


def test_check_reason_text():
    assert trips.reason_lines({"found": [], "reasons": [], "counts": {}, "rows": 0}) == ["No spending in these dates."]
    got = {"found": [{"place": "the US", "asked": False}], "reasons": ["online", "queued"],
           "counts": {"online": 2, "queued": 1}, "rows": 9}
    assert trips.reason_lines(got) == ["Pearl found a trip to the US, not asked yet.",
                                       "2 were bought online, so they don't count.",
                                       "Found, but waiting its turn: Pearl asks about 3 past trips a day."]
    assert set(trips.REASON_TEXT) >= {"no_location", "online", "too_few", "looks_like_home", "stint",
                                      "not_over", "already_trip", "already_skipped", "queued", "history_loading"}


def test_check_caps_the_rows(client):
    add(client, *[tx(f"SHOP {i}", 5.0 + i, day(3 + i % 5)) for i in range(trips.CHECK_CAP + 15)])
    got = client.get(f"/api/trips/check?start={day(10)}&end={day(0)}").get_json()
    assert len(got["rows"]) == trips.CHECK_CAP == 60 and got["total"] == 75


def test_check_defaults_and_bad_dates(client):
    assert client.get("/api/trips/check").get_json()["start"] == day(6)
    assert client.get("/api/trips/check?start=nope").status_code == 400
    assert client.get(f"/api/trips/check?start={day(1)}&end={day(5)}").status_code == 400


def test_check_is_404_for_anyone_but_the_owner(client, monkeypatch):
    from finance import trips_check_api
    monkeypatch.setattr(trips_check_api, "is_owner", lambda user: False)
    r = client.get(f"/api/trips/check?start={day(7)}&end={day(0)}")
    assert r.status_code == 404 and "rows" not in r.get_data(as_text=True)


def test_check_makes_no_ai_call_and_writes_nothing(client, monkeypatch):
    from finance.ai import client as ai_client
    home(client)
    monkeypatch.setattr(ai_client, "get", lambda *a, **k: pytest.fail("no AI"), raising=False)
    before = client.st.all_transactions()
    assert client.get(f"/api/trips/check?start={day(100)}&end={day(90)}").status_code == 200
    assert [t.__dict__ for t in client.st.all_transactions()] == [t.__dict__ for t in before]


def test_the_row_is_hidden_without_owner_status():
    """Profile shows Trip check only when /api/profile says `trip_check`."""
    src = open(os.path.join(ROOT, "ios/Pearl/Views/Profile/ProfileView.swift")).read()
    i = src.index("TripCheckView()")
    gate = src.rfind("if summary?.tripCheck == true {", 0, i)
    assert gate != -1 and "}" not in re.sub(r"\{[^{}]*\}", "", src[gate + len("if summary?.tripCheck == true {"):i])
    models = open(os.path.join(ROOT, "ios/Pearl/API/Models.swift")).read()
    assert 'case tripCheck = "trip_check"' in models

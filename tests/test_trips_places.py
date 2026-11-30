"""trips@4 (2026-11-29): where a row was spent comes from Plaid's location,
else the card descriptor ("… MONTREAL QC"), else a foreign billing
currency. Her bank never gives a city, so @3 found none of her trips."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import date, timedelta

import pytest

from finance import trips
from finance.ingest.base import IngestResult
from finance.models import Transaction
from finance.pipeline import ingest
from finance.trip_places import parse_descriptor, place_of

TODAY = date.today()


def day(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


def tx(desc, amount, when, currency="CAD", channel="in store", merchant=None, **raw):
    t = Transaction(date=when, description=desc, merchant=merchant or desc.title(), amount=amount,
                    category="", account_id="visa", account_name="Visa",
                    raw={"account_type": "credit", "channel": channel, "plaid_name": desc, **raw})
    t.currency = currency
    return t


@pytest.fixture()
def client(tmp_path):
    from app import create_app
    app = create_app(str(tmp_path / "places.db"))
    app.config.update(TESTING=True)
    with app.test_client() as c:
        c.st = app.config["STORE"]
        yield c


def add(c, *rows):
    ingest(c.st, IngestResult(list(rows), "visa"))


SHOPS = ["BEAN CAFE", "NORTHSIDE GROCER", "CORNER BOOKS", "MAPLE DELI"]


def home(c, city="TORONTO ON", skip=range(0)):
    """Months at home, every other day; the descriptors end with `city`."""
    add(c, *[tx(f"{SHOPS[i % 4]} #{1000 + i} {city}".strip(), 20.0 + i, day(200 - i * 2))
             for i in range(95) if 200 - i * 2 not in skip])


def asks(c):
    return trips.candidates(c.st, c.st.all_transactions(), TODAY.isoformat())


# ── The parser ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,city,region,country", [
    ("TIM HORTONS #4512 MONTREAL QC", "Montreal", "QC", "CA"),
    ("SHAKE SHACK 0123 NEW YORK NY", "New York", "NY", "US"),
    ("SQ *CAFE OLIMPICO Montreal QC", "Montreal", "QC", "CA"),
    ("PRET A MANGER   LONDON   GBR", "London", "", "GB"),
    ("CAFE DE FLORE 75006 PARIS FR", "Paris", "", "FR"),
    ("TIM HORTONS #4512   MONTREAL     QC", "Montreal", "QC", "CA"),
    ("7-ELEVEN 3321 TORONTO ON CAN", "Toronto", "ON", "CA"),
    ("1234 MAIN ST TORONTO ON", "Toronto", "ON", "CA"),
    ("TST* JOES DINER 44 SAN FRANCISCO CA", "San Francisco", "CA", ""),   # CA: California or Canada
    ("LOBLAWS 1012 TORONTO CA", "Toronto", "CA", ""),
])
def test_descriptors_it_reads(text, city, region, country):
    p = parse_descriptor(text)
    assert (p.city, p.region, p.country, p.source) == (city, region, country, "descriptor")


@pytest.mark.parametrize("text", [
    "CORNER GROCER", "PIZZA PIZZA ON", "STARBUCKS 800-782-7282 WA", "NETFLIX.COM 866-579-7172 CA",
    "FOREIGN TRANSACTION FEE", "SQ *CAFE OLIMPICO MONTREAL QC",       # no mark where the shop's name ends
    "STARBUCKS 01234 TORONTO EATON CTR ON", "PLACE 3", "",
])
def test_no_match_is_no_place(text):
    assert parse_descriptor(text) is None


def test_the_merchant_name_or_a_known_city_marks_where_the_name_ends():
    assert parse_descriptor("SQ *CAFE OLIMPICO MONTREAL QC", ["Cafe Olimpico"]).city == "Montreal"
    assert parse_descriptor("CAFE OLIMPICO MONTREAL QC", known={"montreal"}.__contains__).city == "Montreal"


def test_plaid_first_then_the_descriptor_then_the_currency():
    assert place_of(tx("BEAN CAFE 12 OTTAWA ON", 5, day(1), city="Montréal", region="QC")).city == "Montréal"
    assert place_of(tx("BEAN CAFE 12 OTTAWA ON", 5, day(1)), "CAD").key == "ottawa"
    assert place_of(tx("BEAN CAFE", 5, day(1), currency="USD"), "CAD").key == "country:US"
    assert place_of(tx("BEAN CAFE", 5, day(1), currency="EUR"), "CAD").key == "abroad"
    assert place_of(tx("BEAN CAFE", 5, day(1)), "CAD") is None


# ── Trips from them ────────────────────────────────────────────────────────

def test_montreal_from_descriptors_against_a_toronto_home(client):
    home(client, skip=range(38, 43))
    add(client, tx("TIM HORTONS #4512 MONTREAL QC", 4.85, day(40)),
        tx("SQ *CAFE OLIMPICO Montreal QC", 6.5, day(40), merchant="Cafe Olimpico"),
        tx("SCHWARTZS DELI 0042 MONTREAL QC", 46.8, day(39)),
        tx("LIBRAIRIE DRAWN 118 MONTREAL QC", 32.0, day(39)))
    [ask] = asks(client)
    assert ask["place"] == "Montreal" and ask["name"] == "Trip to Montreal" and ask["count"] == 4


def test_a_us_trip_from_city_st(client):
    home(client, skip=range(58, 63))
    add(client, *[tx(f"{s} {100 + k} NEW YORK NY", 15.0 + k, day(60 - k // 2))
                  for k, s in enumerate(["SHAKE SHACK", "JOES PIZZA", "STRAND BOOKS", "CORNER BAGELS"])])
    [ask] = asks(client)
    assert ask["place"] == "New York" and ask["days"] == 2


@pytest.mark.parametrize("currency,place", [("USD", "the US"), ("EUR", None)])
def test_abroad_from_the_currency_alone(client, currency, place):
    home(client, skip=range(48, 53))
    add(client, *[tx(s, 12.0 + k, day(50 - k // 2), currency=currency)
                  for k, s in enumerate(["PASTELARIA AURORA", "LIVRARIA CENTRAL", "TASCA DO BAIRRO", "MERCADO NOVO"])],
        tx("FOREIGN TRANSACTION FEE", 1.2, day(48)))
    [ask] = asks(client)
    assert ask["place"] == place and ask["name"] == (f"Trip to {place}" if place else "")
    assert ask["fees"] and ask["count"] == 5


def test_home_only_descriptors_without_a_city_ask_nothing(client):
    home(client, city="")
    home(client)
    assert asks(client) == []


def test_online_head_offices_ask_nothing(client):
    home(client)
    add(client, *[tx(f"{s} {200 + k} {where}", 30.0 + k, day(30 - k // 2), channel="online")
                  for k, (s, where) in enumerate([("SHOPIFY* NORTHWIND", "NEW YORK NY"), ("HAPPY SOCKS", "BROOKLYN NY"),
                                                  ("AMZN MKTP CA*AB12C", "SEATTLE WA"), ("APPCO", "LONDON GBR"),
                                                  ("NORTHWIND", "NEW YORK NY")])])
    assert asks(client) == []


def test_a_usd_card_used_at_home_is_not_abroad(client):
    """Her Toronto descriptor wins over the card's currency."""
    home(client)
    add(client, *[tx(f"{s} {300 + k} TORONTO ON", 9.0 + k, day(20 - k // 2), currency="USD")
                  for k, s in enumerate(["SHAKE SHACK", "JOES PIZZA", "STRAND BOOKS", "CORNER BAGELS"])])
    assert asks(client) == []


# ── Why no trip (read only; only the owner's Trip check shows it, ──────────
#    tests/test_trips_check.py)

def test_explain_says_why(client):
    home(client)
    add(client, *[tx(f"{s} {100 + k} NEW YORK NY", 15.0 + k, day(61)) for k, s in enumerate(["A CAFE", "B DELI"])],
        *[tx(s, 5.0, day(60)) for s in ("NO CITY CAFE", "NO CITY DELI")])
    got = trips.explain(client.st, day(70), day(55), TODAY.isoformat())
    assert {"no_location", "too_few"} <= set(got["reasons"]) and got["found"] == []
    assert got["places"]["New York"] == 2 and "Toronto" in got["places"]


def test_explain_home_skipped_and_queued(client):
    home(client)
    assert trips.explain(client.st, day(100), day(90), TODAY.isoformat())["reasons"] == ["looks_like_home"]
    add(client, *[tx(f"{s} {100 + k} NEW YORK NY", 15.0 + k, day(150 - k // 2))
                  for k, s in enumerate(["SHAKE SHACK", "JOES PIZZA", "STRAND BOOKS", "CORNER BAGELS"])])
    t = TODAY.isoformat()
    [ask] = asks(client)
    for _ in range(trips.PAST_A_DAY):
        trips._count_past(client.st, ask, t)            # three past trips answered today
    assert "queued" in trips.explain(client.st, ask["start"], ask["end"], t)["reasons"]
    trips.ask_skip(client.st, ask["id"], t)
    assert "already_skipped" in trips.explain(client.st, ask["start"], ask["end"], t)["reasons"]


def test_explain_is_not_an_endpoint(client):
    rules = {r.rule for r in client.application.url_map.iter_rules()}
    assert not any("explain" in r for r in rules)


def test_explain_cli(client, tmp_path):
    home(client)
    db = client.application.config["STORE"].path
    out = subprocess.run([sys.executable, "-m", "finance.trips", "explain", day(100), day(90), "--db", str(db)],
                         capture_output=True, text=True, check=True,
                         cwd=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    assert json.loads(out.stdout)["reasons"] == ["looks_like_home"]

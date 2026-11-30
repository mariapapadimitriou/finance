"""Trips (product owner, 2026-11-15; note 1329:69536): only she makes trips
(2026-11-29: Pearl no longer detects them); Make a trip groups rows with a
tag of the same name; rename and remove keep trip and tag in step; totals
per currency. TR-41 to TR-43: Make a trip by its dates."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from finance import trips
from finance.ingest.base import IngestResult
from finance.models import Transaction
from finance.pipeline import ingest

TODAY = date.today()


def day(n: int) -> str:
    return (TODAY - timedelta(days=n)).isoformat()


def tx(desc, amount, when, category="", city="", currency="CAD", account="visa"):
    t = Transaction(date=when, description=desc, merchant=desc.title(), amount=amount, category=category,
                    account_id=account, account_name="TD Visa",
                    raw={"account_type": "credit", "city": city})
    t.currency = currency
    return t


@pytest.fixture()
def client(tmp_path):
    from app import create_app
    app = create_app(str(tmp_path / "trips.db"))
    app.config.update(TESTING=True)
    with app.test_client() as c:
        c.st = app.config["STORE"]
        yield c


def add(c, *rows):
    by: dict[str, list] = {}
    for r in rows:
        by.setdefault(r.account_id, []).append(r)
    for acct, rs in by.items():
        ingest(c.st, IngestResult(rs, acct))
    return {t.description: t for t in c.st.all_transactions()}


def home(c):
    """Months of everyday spending at home, so new places stand out."""
    add(c, *[tx("CORNER GROCER", 40.0 + i, day(200 - i * 5), city="Toronto") for i in range(30)])


def away(c, flight=True, fees=False, city="Montréal", start=40):
    rows = [tx("CAFE OLIMPICO", 6.5, day(start), city=city), tx("SCHWARTZS DELI", 46.8, day(start - 1), city=city),
            tx("SIMONS", 142.0, day(start - 2), city=city), tx("STM METRO", 17.5, day(start - 2), city=city),
            tx("ST VIATEUR BAGEL", 9.0, day(start - 3), city=city)]
    if flight:
        rows.append(tx("AIR CANADA", 318.2, day(start + 1), category="Travel"))
    if fees:
        rows.append(tx("FOREIGN TRANSACTION FEE", 14.62, day(start - 3)))
    return add(c, *rows)


class TestMakingAndChanging:
    def make(self, c, name="Cottage weekend"):
        home(c)
        rows = away(c, flight=False, city="")
        ids = [rows["SIMONS"].fingerprint, rows["STM METRO"].fingerprint]
        r = c.post("/api/trips", json={"ids": ids, "name": name})
        assert r.status_code == 200, r.get_json()
        return r.get_json()["trip"], rows

    def test_make_a_trip_yourself(self, client):
        trip, _ = self.make(client)
        assert trip["by"] == "you" and trip["count"] == 2 and trip["month_names"]
        assert client.post("/api/trips", json={"ids": trip["ids"], "name": "Again"}).status_code == 400
        assert client.post("/api/trips", json={"ids": [], "name": "x"}).status_code == 400

    def test_rename_renames_its_tag(self, client):
        trip, _ = self.make(client)
        r = client.put(f"/api/trips/{trip['id']}", json={"name": "Weekend away"}).get_json()
        assert r["trip"]["name"] == "Weekend away"
        tags = {t for ts in client.st.tags().values() for t in ts}
        assert "Weekend away" in tags and "Cottage weekend" not in tags

    def test_renaming_the_tag_renames_the_trip(self, client):
        trip, _ = self.make(client)
        client.put("/api/tags/Cottage weekend", json={"name": "Lake trip"})
        assert trips.all_trips(client.st)[trip["id"]]["name"] == "Lake trip"

    def test_removing_the_tag_ends_the_trip_and_keeps_the_rows(self, client):
        trip, rows = self.make(client)
        listed = client.get("/api/tags").get_json()["tags"]
        assert next(g for g in listed if g["tag"] == "Cottage weekend")["trip"] == trip["id"]
        assert client.put("/api/tags/Cottage weekend", json={"name": None}).status_code == 200
        assert trips.all_trips(client.st) == {}
        assert client.st.get_transaction(rows["SIMONS"].fingerprint).amount == 142.0
        assert not any("Cottage weekend" in ts for ts in client.st.tags().values())

    def test_it_wasnt_a_trip(self, client):
        trip, _ = self.make(client)
        assert client.delete(f"/api/trips/{trip['id']}").get_json() == {"ok": True, "count": 2}
        assert client.get(f"/api/trips/{trip['id']}").status_code == 404

    def test_add_and_remove(self, client):
        trip, rows = self.make(client)
        r = client.put(f"/api/trips/{trip['id']}", json={"add": [rows["CAFE OLIMPICO"].fingerprint],
                                                          "remove": [rows["SIMONS"].fingerprint]}).get_json()
        assert r["trip"]["count"] == 2
        assert "Cottage weekend" not in client.st.tags().get(rows["SIMONS"].fingerprint, [])
        r = client.put(f"/api/trips/{trip['id']}", json={"remove": r["trip"]["ids"]}).get_json()
        assert r == {"ok": True, "ended": True}

    def test_undo_after_make_a_trip_takes_it_away(self, client):
        """TR-02c / TR-43: Undo on "… made" takes the trip and its tag away,
        and there's nothing to put back."""
        trip, rows = self.make(client)
        assert client.delete(f"/api/trips/{trip['id']}?undo=1").get_json() == {"ok": True, "count": 2}
        assert trips.all_trips(client.st) == {}
        assert not any("Cottage weekend" in ts for ts in client.st.tags().values())
        assert client.post(f"/api/trips/{trip['id']}/restore").status_code == 404

    def test_undo_not_a_trip_puts_it_back_exactly(self, client):
        """TR-13's Undo: the same id, name, rows, maker and tag."""
        trip, rows = self.make(client)
        before = trips.all_trips(client.st)[trip["id"]]
        client.delete(f"/api/trips/{trip['id']}")
        r = client.post(f"/api/trips/{trip['id']}/restore")
        assert r.status_code == 200, r.get_json()
        assert trips.all_trips(client.st)[trip["id"]] == before
        assert r.get_json()["trip"]["count"] == 2
        assert all("Cottage weekend" in client.st.tags().get(i, []) for i in trip["ids"])
        assert client.post(f"/api/trips/{trip['id']}/restore").status_code == 404

    def test_undo_not_a_trip_after_its_rows_joined_another(self, client):
        trip, rows = self.make(client)
        client.delete(f"/api/trips/{trip['id']}")
        client.post("/api/trips", json={"ids": [rows["SIMONS"].fingerprint], "name": "Shopping day"})
        r = client.post(f"/api/trips/{trip['id']}/restore")
        assert r.status_code == 400 and "already in a trip" in r.get_json()["error"]

    def test_undo_add_and_remove(self, client):
        """TR-11 / TR-12's Undo is the same change the other way."""
        trip, rows = self.make(client)
        cafe = rows["CAFE OLIMPICO"].fingerprint
        url = f"/api/trips/{trip['id']}"
        assert client.put(url, json={"add": [cafe]}).get_json()["trip"]["count"] == 3
        assert client.put(url, json={"remove": [cafe]}).get_json()["trip"]["count"] == 2
        assert "Cottage weekend" not in client.st.tags().get(cafe, [])
        assert client.put(url, json={"remove": [rows["SIMONS"].fingerprint]}).get_json()["trip"]["count"] == 1
        assert client.put(url, json={"add": [rows["SIMONS"].fingerprint]}).get_json()["trip"]["count"] == 2


def test_two_currencies_are_totalled_apart(client):
    """No conversion anywhere: "$1,240 CAD + $310 USD"."""
    home(client)
    rows = add(client, tx("HOTEL A", 300.0, day(30)), tx("DINER B", 40.0, day(29), currency="USD"),
               tx("MUSEUM C", 25.0, day(29), currency="USD"))
    ids = [rows[k].fingerprint for k in ("HOTEL A", "DINER B", "MUSEUM C")]
    trip = client.post("/api/trips", json={"ids": ids, "name": "Boston"}).get_json()["trip"]
    assert trip["totals"] == [{"currency": "CAD", "amount": 300.0}, {"currency": "USD", "amount": 65.0}]
    page = client.get(f"/api/trips/{trip['id']}").get_json()
    assert {r["merchant"]: r["currency"] for r in page["rows"]}["Diner B"] == "USD"


def test_the_calendar_gives_each_trips_days_per_month(client):
    """TR-10: the month view marks a trip's days and spans months honestly."""
    home(client)
    rows = add(client, tx("HOTEL A", 300.0, "2026-03-30"), tx("DINER B", 40.0, "2026-04-02"))
    trip = client.post("/api/trips", json={"ids": [rows["HOTEL A"].fingerprint, rows["DINER B"].fingerprint],
                                           "name": "Easter"}).get_json()["trip"]
    march = client.get("/api/calendar?month=2026-03").get_json()["trips"]
    april = client.get("/api/calendar?month=2026-04").get_json()["trips"]
    assert [t["id"] for t in march] == [trip["id"]] and march[0]["days"] == [30, 31]
    assert april[0]["days"] == [1, 2] and april[0]["start"] == "2026-03-30"
    assert client.get("/api/calendar?month=2026-06").get_json()["trips"] == []
    assert march[0]["totals"] == [{"currency": "CAD", "amount": 340.0}]      # the whole trip
    day = client.get("/api/calendar/day/2026-03-31").get_json()["trips"]
    assert [t["name"] for t in day] == ["Easter"]
    assert client.get("/api/calendar/day/2026-03-28").get_json()["trips"] == []


def test_the_calendar_trips_card_puts_this_month_first(client):
    """TR-17: up to three trips, this month's first (earliest first), then the
    most recent others; `total` says whether there are any (TR-17e)."""
    home(client)
    assert client.get("/api/calendar?month=2026-03").get_json()["trip_card"] == {"trips": [], "total": 0}
    made = {}
    for name, a, b in [("Halifax", "2025-08-08", "2025-08-12"), ("Lisbon", "2025-10-29", "2025-11-02"),
                       ("Québec City", "2026-03-13", "2026-03-15"), ("Montréal", "2026-03-04", "2026-03-09"),
                       ("Ottawa", "2025-05-02", "2025-05-03")]:
        rows = add(client, tx(f"{name.upper()} HOTEL", 100.0, a), tx(f"{name.upper()} CAFE", 12.5, b))
        ids = [rows[f"{name.upper()} HOTEL"].fingerprint, rows[f"{name.upper()} CAFE"].fingerprint]
        made[name] = client.post("/api/trips", json={"ids": ids, "name": f"Trip to {name}"}).get_json()["trip"]
    card = client.get("/api/calendar?month=2026-03").get_json()["trip_card"]
    assert [t["name"] for t in card["trips"]] == ["Trip to Montréal", "Trip to Québec City", "Trip to Lisbon"]
    assert [t["this_month"] for t in card["trips"]] == [True, True, False]
    assert card["total"] == 5
    first = card["trips"][0]
    assert first["start"] == "2026-03-04" and first["end"] == "2026-03-09" and first["count"] == 2
    assert first["totals"] == [{"currency": "CAD", "amount": 112.5}]
    # A month with no trip of its own: the most recent, newest first.
    june = client.get("/api/calendar?month=2026-06").get_json()["trip_card"]["trips"]
    assert [t["name"] for t in june] == ["Trip to Québec City", "Trip to Montréal", "Trip to Lisbon"]
    assert not any(t["this_month"] for t in june)
    # A trip across two months is this month's in both.
    nov = client.get("/api/calendar?month=2025-11").get_json()["trip_card"]["trips"]
    assert nov[0]["name"] == "Trip to Lisbon" and nov[0]["this_month"]
    oct_ = client.get("/api/calendar?month=2025-10").get_json()["trip_card"]["trips"]
    assert oct_[0]["name"] == "Trip to Lisbon" and oct_[0]["this_month"]


class TestMakeByDates:
    """TR-41 to TR-43 (TR-Make): pick the dates, see the rows, make it."""

    def rows(self, c, city=""):
        home(c)
        got = add(c,
                  tx("HOTEL LE GERMAIN", 560.0, day(40), city=city),
                  tx("OLIVE ET GOURMANDO", 38.4, day(39), city=city),
                  tx("RENT", 1850.0, day(39)),
                  tx("PAYROLL", -2150.0, day(38)),
                  tx("TO SAVINGS", 300.0, day(38)),
                  tx("LATER CAFE", 9.0, day(20)))
        c.st.set_categories({got["HOTEL LE GERMAIN"].fingerprint: ("Lodging", "user"),
                             got["OLIVE ET GOURMANDO"].fingerprint: ("Dining", "user"),
                             got["RENT"].fingerprint: ("Rent & Housing", "user"),
                             got["PAYROLL"].fingerprint: ("Income", "user"),
                             got["TO SAVINGS"].fingerprint: ("Saved", "user")})
        return got

    def get(self, c, start=40, end=37):
        r = c.get(f"/api/trips/range?start={day(start)}&end={day(end)}")
        assert r.status_code == 200, r.get_json()
        return r.get_json()

    def test_every_row_in_the_dates_bills_and_pay_unticked(self, client):
        self.rows(client)
        got = self.get(client)
        by = {r["description"]: r for r in got["rows"]}
        assert set(by) == {"HOTEL LE GERMAIN", "OLIVE ET GOURMANDO", "RENT", "PAYROLL", "TO SAVINGS"}
        assert not by["HOTEL LE GERMAIN"]["suggest_off"] and not by["OLIVE ET GOURMANDO"]["suggest_off"]
        assert by["RENT"]["suggest_off"] and by["RENT"]["off_reason"] == "Bills"
        assert by["PAYROLL"]["suggest_off"] and by["PAYROLL"]["off_reason"] == "Income"
        assert by["TO SAVINGS"]["suggest_off"] and by["TO SAVINGS"]["off_reason"] == "Savings"
        assert [r["date"] for r in got["rows"]] == sorted(r["date"] for r in got["rows"])

    def test_the_name_is_trip_unless_her_bank_named_the_place(self, client):
        self.rows(client)
        assert self.get(client)["name"] == "Trip"
        client.post("/api/trips", json={"ids": [self.get(client)["rows"][0]["id"]], "name": "Trip"})
        assert self.get(client)["name"] == "Trip 2"

    def test_a_place_her_bank_gave_names_it(self, client):
        self.rows(client, city="Montréal")
        got = self.get(client)
        assert got["place"] == "Montréal" and got["name"] == "Trip to Montréal"

    def test_dates_either_way_and_bad_dates(self, client):
        self.rows(client)
        assert len(self.get(client, 37, 40)["rows"]) == 5
        assert client.get("/api/trips/range?start=x&end=").status_code == 400

    def test_rows_in_a_trip_already_are_left_out(self, client):
        self.rows(client)
        hotel = next(r for r in self.get(client)["rows"] if r["description"] == "HOTEL LE GERMAIN")
        client.post("/api/trips", json={"ids": [hotel["id"]], "name": "Hotel"})
        assert "HOTEL LE GERMAIN" not in {r["description"] for r in self.get(client)["rows"]}

    def test_make_trip_is_hers_and_has_its_tag(self, client):
        self.rows(client)
        ids = [r["id"] for r in self.get(client)["rows"] if not r["suggest_off"]]
        trip = client.post("/api/trips", json={"ids": ids, "name": "Trip to Montréal", "by": "her"}).get_json()["trip"]
        assert trip["by"] == "her" and trip["count"] == 2
        assert all("Trip to Montréal" in client.st.tags().get(i, []) for i in ids)
        assert client.get("/api/trips").get_json()["trips"][0]["id"] == trip["id"]


def test_pearl_no_longer_asks_about_trips(client):
    """2026-11-29: no trip asks in Quick sort, on Home or For you, and no
    Trip check."""
    home(client)
    away(client)
    assert "trip_asks" not in client.get("/api/review").get_json()
    assert client.get("/api/trips/asks").status_code in (404, 405)
    assert client.get("/api/trips/check").status_code in (404, 405)
    items = client.get("/api/worth-a-look").get_json().get("items", [])
    assert not any(i.get("kind") == "trip" for i in items)

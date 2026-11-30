"""Trips (product owner, 2026-11-15; note 1329:69536): Pearl asks only when
she was away from home, in person (trips@3, 2026-11-29); Yes or Make a trip groups rows with a tag of the same
name; rename and remove keep trip and tag in step; totals per currency."""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from finance import pattern_sort as ps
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


class TestAsking:
    def test_away_with_a_flight_is_asked_about(self, client):
        home(client)
        away(client)
        [ask] = trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat())
        assert ask["flight"] and not ask["fees"] and ask["place"] == "Montréal"
        assert ask["count"] == 6 and ask["days"] == 4
        assert ask["totals"] == [{"currency": "CAD", "amount": 540.0}]

    def test_new_places_and_a_flight_without_a_city_are_not(self, client):
        """trips@3: only geography makes a trip."""
        home(client)
        away(client, city="")
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []

    def test_one_signal_is_not_enough(self, client):
        home(client)
        away(client, flight=False, city="")
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []

    def test_fees_join_a_trip_away_but_never_make_one(self, client):
        home(client)
        away(client, flight=False, fees=True, city="")
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []
        fee = tx("FOREIGN TRANSACTION FEE", 3.1, day(70))
        add(client, *[tx(f"PLACE {i}", 20.0, day(72 - i // 2), city="Lisbon") for i in range(4)], fee)
        [ask] = trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat())
        assert ask["place"] == "Lisbon" and ask["fees"] and fee.fingerprint in ask["ids"]

    def test_the_city_names_it(self, client):
        home(client)
        away(client, flight=False)
        [ask] = trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat())
        assert ask["place"] == "Montréal" and ask["name"] == "Trip to Montréal"

    def test_the_start_of_her_history_is_not_a_trip(self, client):
        away(client)                        # everything is new on day one
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []

    def test_asked_in_quick_sort_only_with_the_switch_on(self, client):
        home(client)
        away(client)
        assert client.get("/api/review").get_json()["trip_asks"] == []
        ps.switched_on(client.st)
        review = client.get("/api/review").get_json()
        [ask] = review["trip_asks"]
        assert ask["key"] in client.get("/api/quick-sort?all=1").get_json()["keys"]

    def test_homes_count_leaves_the_trip_question_out(self, client):
        """TEST-35: one number on every screen. Needs a look lists rows; the
        trip is Quick sort's own card (G7-TripAsk), so Home's "to sort"
        doesn't count it."""
        home(client)
        away(client)
        ps.switched_on(client.st)
        review = client.get("/api/review").get_json()
        assert review["trip_asks"]
        listed = review["count"] - len(review["trip_asks"]) - len(review["pattern_asks"])
        assert client.get("/api/home").get_json()["review_count"] == listed

    def test_yes_makes_the_trip_and_its_tag(self, client):
        home(client)
        rows = away(client)
        [ask] = client.get("/api/trips/asks").get_json()["asks"]
        r = client.post(f"/api/trips/asks/{ask['id']}/yes").get_json()
        trip = r["trip"]
        assert trip["name"] == "Trip to Montréal" and trip["by"] == "pearl" and trip["count"] == 6
        tags = client.st.tags()
        assert all("Trip to Montréal" in tags.get(i, []) for i in trip["ids"])
        assert client.get("/api/trips/asks").get_json()["asks"] == []
        page = client.get(f"/api/trips/{trip['id']}").get_json()
        assert len(page["rows"]) == 6 and page["rows"][0]["trip"]["name"] == "Trip to Montréal"
        detail = client.get(f"/api/transactions/{rows['SIMONS'].fingerprint}").get_json()
        assert detail["trip"]["id"] == trip["id"]

    def test_skip_never_asks_about_those_dates_again(self, client):
        home(client)
        away(client)
        [ask] = client.get("/api/trips/asks").get_json()["asks"]
        assert client.post(f"/api/trips/asks/{ask['id']}/skip").status_code == 200
        assert client.get("/api/trips/asks").get_json()["asks"] == []
        # Again (a card she still had open): still never again, nothing new.
        assert client.post(f"/api/trips/asks/{ask['id']}/skip").status_code == 200
        assert trips._skipped(client.st) == [[ask["start"], ask["end"]]]
        assert client.post("/api/trips/asks/not-dates/skip").status_code == 404

    def test_a_card_whose_dates_moved_still_answers(self, client):
        """2026-11-28: a late charge stretched the trip by a day after Home
        showed it; Yes and Skip on the card she saw still answer it."""
        home(client)
        away(client, flight=False)
        [ask] = client.get("/api/trips/asks").get_json()["asks"]
        add(client, tx("LATE CAFE", 5.0, (date.fromisoformat(ask["end"]) + timedelta(days=1)).isoformat(),
                       city="Montréal"))
        [now] = client.get("/api/trips/asks").get_json()["asks"]
        assert now["id"] != ask["id"]
        r = client.post(f"/api/trips/asks/{ask['id']}/yes")
        assert r.status_code == 200 and r.get_json()["trip"]["name"] == "Trip to Montréal"

    def test_skip_after_it_is_gone_still_never_asks_again(self, client):
        home(client)
        away(client, flight=False)
        [ask] = client.get("/api/trips/asks").get_json()["asks"]
        trips._skip_dates(client.st, "2000-01-01", "2000-01-02")          # unrelated
        assert client.post(f"/api/trips/asks/{ask['id']}/skip").status_code == 200
        assert client.get("/api/trips/asks").get_json()["asks"] == []


class TestTrips2:
    """trips@2 (2026-11-28): a trip she never went on. Each way @1 could ask
    wrongly (tests/eval/fixtures/trips_*.json), on its own."""

    def test_a_ride_the_bank_calls_travel_is_no_flight(self, client):
        home(client)
        away(client, flight=False, city="")
        ride = tx("QUICKRIDE TRIP", 18.4, day(41), category="Travel")
        ride.raw["issuer_category"] = "Travel / Taxi"
        add(client, ride)
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []

    def test_online_head_offices_are_not_away(self, client):
        home(client)
        rows = []
        for i, city in enumerate(["Seattle", "San Francisco", "Ottawa", "Vancouver", "Calgary"]):
            t = tx(f"SHOP NUMBER {i}", 20.0 + i, day(40 - i // 2), city=city)
            t.raw["channel"] = "online"
            rows.append(t)
        add(client, *rows)
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []

    def test_away_in_one_city_at_a_few_places(self, client):
        """Four cities, one row each, is not being away somewhere."""
        home(client)
        add(client, *[tx(f"PLACE {i}", 20.0, day(40 - i // 2), city=c)
                      for i, c in enumerate(["Halifax", "Calgary", "Regina", "Victoria"])])
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []

    def test_most_days_at_home_is_no_trip(self, client):
        home(client)
        away(client, flight=False, fees=True, city="")
        add(client, *[tx("CORNER GROCER", 9.0, day(n), city="Toronto") for n in (40, 39, 38, 37)])
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []

    def test_a_flight_with_only_new_places_is_never_a_trip(self, client):
        home(client)
        away(client, flight=False, city="")
        add(client, tx("AIR CANADA", 318.2, day(52), category="Travel"),
            tx("WESTJET", 210.0, day(41), category="Travel"))
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []


class TestTrips3:
    """trips@3 (product owner, 2026-11-29): only geography makes a trip;
    flights and hotels join one afterwards."""

    def her_case(self, c):
        """Home in Toronto; on three days a Travel purchase and five new
        places there, most with no city from the bank."""
        home(c)
        rows = [tx("AIR CANADA", 412.0, day(30), category="Travel", city="Toronto")]
        rows += [tx(f"NEW PLACE {i}", 14.0 + i, day(30 - i // 2), city="Toronto" if i == 0 else "")
                 for i in range(5)]
        add(c, *rows)

    def test_a_travel_purchase_and_new_places_at_home(self, client):
        self.her_case(client)
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []

    def test_its_card_is_gone_from_home_and_quick_sort(self, client):
        self.her_case(client)
        ps.switched_on(client.st)
        assert client.get("/api/review").get_json()["trip_asks"] == []
        keys = client.get("/api/quick-sort?all=1").get_json()["keys"]
        assert not [k for k in keys if k.startswith("trip:")]
        items = client.get("/api/worth-a-look").get_json()["items"]
        assert not [i for i in items if i["kind"] == "trip"]

    def test_trips_she_answered_stay(self, client):
        """A trip @2 made with her Yes, and dates she skipped, are hers."""
        self.her_case(client)
        rows = {t.description: t for t in client.st.all_transactions()}
        made = trips.create(client.st, [rows["NEW PLACE 1"].fingerprint], "Staycation", "pearl",
                            TODAY.isoformat())
        trips._skip_dates(client.st, day(90), day(88))
        client.get("/api/review")
        assert trips.all_trips(client.st) == {made["id"]: made}
        assert trips._skipped(client.st) == [[day(90), day(88)]]

    def test_away_alone_is_enough(self, client):
        home(client)
        away(client, flight=False)
        [ask] = trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat())
        assert ask["place"] == "Montréal" and not ask["flight"]

    def test_a_flight_two_months_ahead_joins_and_the_dates_stay_the_stay(self, client):
        home(client)
        rows = away(client, flight=False)
        flight = tx("AIR CANADA", 386.0, day(97), category="Travel")
        flight.raw["channel"] = "online"
        add(client, flight)
        [ask] = client.get("/api/trips/asks").get_json()["asks"]
        assert flight.fingerprint in ask["ids"] and ask["flight"]
        assert ask["start"] == day(40) and ask["end"] == day(37)
        assert ask["totals"] == [{"currency": "CAD", "amount": round(221.8 + 386.0, 2)}]
        trip = client.post(f"/api/trips/asks/{ask['id']}/yes").get_json()["trip"]
        assert flight.fingerprint in trip["ids"] and (trip["start"], trip["end"]) == (day(40), day(37))
        assert trips.summary(client.st, trips.all_trips(client.st)[trip["id"]])["totals"] == ask["totals"]
        # Taking a row out keeps the stay's dates, not the flight's.
        r = client.put(f"/api/trips/{trip['id']}", json={"remove": [rows["CAFE OLIMPICO"].fingerprint]})
        assert (r.get_json()["trip"]["start"], r.get_json()["trip"]["end"]) == (day(39), day(37))

    def test_a_flight_too_far_ahead_does_not(self, client):
        home(client)
        away(client, flight=False)
        flight = tx("AIR CANADA", 386.0, day(40 + 7 * trips.BOOKED_WEEKS + 1), category="Travel")
        add(client, flight)
        [ask] = trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat())
        assert flight.fingerprint not in ask["ids"] and not ask["flight"]

    def test_a_booking_joins_the_trip_it_names(self, client):
        """A hotel that names Lisbon joins the Lisbon trip, though the
        Montréal trip comes first after it; a flight that names nothing
        joins only the next trip after it."""
        home(client)
        away(client, flight=False)
        hotel = tx("MARRIOTT LISBON", 520.0, day(90), category="Lodging")
        flight = tx("AIR CANADA", 300.0, day(60), category="Travel")
        add(client, *[tx(f"TASCA {i}", 20.0, day(80 - i // 2), city="Lisbon") for i in range(4)], hotel, flight)
        by = {c["place"]: c for c in trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat())}
        assert hotel.fingerprint in by["Lisbon"]["ids"] and by["Lisbon"]["hotel"]
        assert hotel.fingerprint not in by["Montréal"]["ids"]
        assert flight.fingerprint in by["Montréal"]["ids"] and flight.fingerprint not in by["Lisbon"]["ids"]

    def test_a_night_at_a_hotel_at_home_joins_nothing(self, client):
        home(client)
        away(client, flight=False)
        stay = tx("MARRIOTT TORONTO", 240.0, day(50), category="Lodging", city="Toronto")
        add(client, stay)
        [ask] = trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat())
        assert stay.fingerprint not in ask["ids"]

    def test_online_orders_with_foreign_fees_are_not_away(self, client):
        home(client)
        rows = []
        for i in range(4):
            t = tx(f"US SHOP {i}", 30.0 + i, day(40 - i // 2), city="Seattle")
            t.raw["channel"] = "online"
            rows += [t, tx("FOREIGN TRANSACTION FEE", 0.9 + i, day(40 - i // 2))]
        rows += [tx(f"SHOPNUMBER{i}.COM", 80.0 + i, day(39), city="Austin") for i in range(3)]
        add(client, *rows)
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []

    def test_a_ride_or_a_hotel_away_never_counts_as_being_there(self, client):
        home(client)
        ride = tx("QUICKRIDE", 18.0, day(40), city="Ottawa")
        ride.raw["issuer_category"] = "Travel / Taxi"
        add(client, ride, tx("MARRIOTT OTTAWA", 400.0, day(41), category="Lodging", city="Ottawa"),
            tx("CAFE ONE", 9.0, day(40), city="Ottawa"), tx("CAFE TWO", 9.5, day(41), city="Ottawa"),
            tx("CAFE THREE", 8.0, day(41), city="Ottawa"))
        assert trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat()) == []

    def test_the_same_city_name_in_another_country_is_away(self, client):
        rows = [tx("CORNER GROCER", 40.0 + i, day(200 - i * 5), city="London") for i in range(30)]
        rows += [tx(m, 20.0 + i, day(40 - i // 2), city="London") for i, m in enumerate(
            ["PRET A MANGER", "BOROUGH MARKET", "FOYLES", "DISHOOM"])]
        for t in rows:
            t.raw["country"] = "CA" if t.description == "CORNER GROCER" else "GB"
        add(client, *rows)
        [ask] = trips.candidates(client.st, client.st.all_transactions(), TODAY.isoformat())
        assert ask["place"] == "London" and ask["start"] == day(40)

    def test_plaid_keeps_the_region_and_country(self):
        from finance.ingest.plaid_source import map_plaid_transaction
        t = map_plaid_transaction({"transaction_id": "x", "account_id": "a", "date": "2026-10-01",
                                   "name": "CAFE", "amount": 5.0,
                                   "location": {"city": "London", "region": "ON", "country": "CA"}},
                                  {"a": {"account_id": "a", "name": "Visa", "type": "credit"}})
        assert (t.raw["city"], t.raw["region"], t.raw["country"]) == ("London", "ON", "CA")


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

    def test_undo_after_make_a_trip_doesnt_skip_its_dates(self, client):
        """TR-02c: Undo on "… made" takes the trip and its tag away, and Pearl
        may still ask about those dates."""
        trip, rows = self.make(client)
        assert client.delete(f"/api/trips/{trip['id']}?undo=1").get_json() == {"ok": True, "count": 2}
        assert trips.all_trips(client.st) == {}
        assert not any("Cottage weekend" in ts for ts in client.st.tags().values())
        assert trips._skipped(client.st) == []
        assert client.post(f"/api/trips/{trip['id']}/restore").status_code == 404

    def test_not_a_trip_skips_its_dates(self, client):
        trip, _ = self.make(client)
        client.delete(f"/api/trips/{trip['id']}")
        assert trips._skipped(client.st) == [[trip["start"], trip["end"]]]

    def test_undo_not_a_trip_puts_it_back_exactly(self, client):
        """TR-13's Undo: the same id, name, rows, maker and tag, and the dates
        are no longer skipped."""
        trip, rows = self.make(client)
        before = trips.all_trips(client.st)[trip["id"]]
        client.delete(f"/api/trips/{trip['id']}")
        r = client.post(f"/api/trips/{trip['id']}/restore")
        assert r.status_code == 200, r.get_json()
        assert trips.all_trips(client.st)[trip["id"]] == before
        assert r.get_json()["trip"]["count"] == 2
        assert all("Cottage weekend" in client.st.tags().get(i, []) for i in trip["ids"])
        assert trips._skipped(client.st) == []
        assert client.post(f"/api/trips/{trip['id']}/restore").status_code == 404

    def test_undo_not_a_trip_keeps_dates_skipped_before(self, client):
        """Dates she had already skipped stay skipped after Undo."""
        trip, _ = self.make(client)
        trips._skip_dates(client.st, trip["start"], trip["end"])
        client.delete(f"/api/trips/{trip['id']}")
        assert client.post(f"/api/trips/{trip['id']}/restore").status_code == 200
        assert trips._skipped(client.st) == [[trip["start"], trip["end"]]]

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

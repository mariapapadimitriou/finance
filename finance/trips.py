"""Trips (product owner, 2026-11-15; Figma Proposals › Trips 1327:4973,
note 1329:69536 · THL-122, THL-123, THL-226, THL-263).

A trip is its own thing: a name, its transactions, their dates, a total and
a page. It adds a tag with the same name, and the two stay in step: renaming
the trip renames the tag, and taking the tag off (Tags, TR-09) ends the trip.
A trip never moves money between months: each row still counts in its own.

AI only detects; she confirms. Pearl asks about a likely trip with one Quick
sort card (TR-01). trips@3 (product owner, 2026-11-29): only geography
makes a trip. trips@4 (the same day): her bank never gives Plaid a city,
so where a row was spent also comes from its card descriptor ("… MONTREAL
QC") or a foreign billing currency (`trip_places.place_of`); the rule is
unchanged. @2 still asked "were you away October 23–25" when she was at
home in Toronto: a Travel purchase and a few new places there.

* Away: in-person spending in a city that isn't her home, at AWAY_SHOPS
  places or more, RUN_MIN rows on two or more days no more than RUN_GAP
  apart. Online orders never count (Plaid's channel, or a web address in
  the name): their city is the shop's head office. Where Plaid gives the
  country, the same city name in another country is away too. Home is
  the city she's mostly in around then, so a move doesn't make months of
  her life "away".
* Never a trigger, alone or together: a flight, a hotel, a ride or any
  Travel purchase; new places at home; foreign fees on online orders.

Never when she spent in person in her home city on most of its days, nor
when the place is her home a month later (a move). Runs that touch are one
trip. A stay longer than RUN_SPAN days isn't a trip (a work stint), and
the same away city again within STINT_GAP days is the same stay.

Once a trip is found, what she booked for it joins it (`_book`): a flight
or hotel that names the place, bought up to NAMED_BEFORE days before;
otherwise one bought up to BOOKED_WEEKS weeks before, for the next trip
after it only. Foreign fees join on the days she spent away. Booked rows
are on the ask and in its total, but the trip's dates stay the stay's.
Asks are worked out on every read (nothing keeps them), so one @1 or @2
asked that @3 wouldn't is gone from Home and Quick sort at once; trips she
made and dates she skipped are hers and stay. Her whole history counts, back to the first day: after Start over she's
asked about every trip again, newest first.

Nothing groups until she says Yes. Skip and Pearl never asks about those
dates again (`SKIPPED_KEY`). She can make a trip herself from Select (TR-07,
TR-08). There is no currency conversion anywhere in Pearl: each amount is as
its card was billed, so a trip across currencies is totalled per currency.
"""

from __future__ import annotations

import json
import re
import uuid
from bisect import bisect_left, bisect_right
from collections import Counter
from datetime import date, datetime, timedelta, timezone

from .categorize import NON_SPEND, merchant_key
from .models import Transaction
from .trip_places import ABROAD_SOURCES, Place, city_key, place_of

TRIPS_KEY = "trips"                 # {id: trip}
SKIPPED_KEY = "trip_skipped"        # [[start, end]] she skipped: never asked again
ENDED_KEY = "trip_ended"            # {id: {trip, skipped}}: what Undo on TR-13 puts back
ENDED_KEEP = 20                     # the last few ended trips, for Undo
# TR-20 (THL-309): a trip that ended longer ago than this is a past trip,
# asked about after the new questions, at most PAST_A_DAY a day.
PAST_DAYS = 120
PAST_A_DAY = 3
PAST_KEY = "trip_past_answered"     # {day, n}: past trips answered today
RUN_MIN = 4                         # rows in an away run
RUN_GAP = 2                         # days between them, at most
RUN_SPAN = 21                       # a run this long isn't a trip
STINT_GAP = 7                       # the same away city again within a week: the same stay
HOME_MONTHS = 2                     # home: her usual city within two months either side
HOME_MIN = 10                       # rows with a city needed to say so; else her usual city overall
AWAY_SHOPS = 3                      # an away run: this many places in that one city
AT_HOME_SHARE = 0.5                 # spent in her home city on more of its days than this: at home
MOVED_AFTER = 31                    # the place is her home this many days after: she moved
# trips@3: bookings join a trip found from geography. Most flights and
# hotels are bought one to three months ahead; ten weeks covers the usual
# lead time without reaching back to one bought for the trip before.
BOOKED_WEEKS = 10
NAMED_BEFORE = 183                  # one that names the place: up to six months ahead
FEE_LAG = 3                         # a foreign fee posts up to this many days after the purchase
# Plaid's old categories file taxis, ride shares, transit and parking under
# Travel; none of them is a booking.
GROUND = re.compile(r"taxi|ride ?share|car service|public transport|transit|parking|toll|gas station|"
                    r"\bfuel\b|^TRANSPORTATION", re.I)
WEB = re.compile(r"\bwww\.|\.(com|ca|net|org|io)\b|\bonline\b", re.I)
FEE = re.compile(r"\b(foreign transaction fee|forex fee|fx fee|foreign fee|non-sterling|conversion fee)\b", re.I)


class Problem(ValueError):
    """Something she can fix: shown as it is."""


def _json(st, key: str, default):
    raw = st.setting(key)
    if raw in (None, ""):
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _save(st, key: str, value) -> None:
    st.set_setting(key, json.dumps(value, sort_keys=True))


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── Trips ──────────────────────────────────────────────────────────────────

def all_trips(st) -> dict[str, dict]:
    out = _json(st, TRIPS_KEY, {})
    return out if isinstance(out, dict) else {}


def trip_of(st) -> dict[str, dict]:
    """txn id → the trip it's in."""
    return {i: t for t in all_trips(st).values() for i in t["ids"]}


def _clean_name(st, name, keep: str | None = None) -> str:
    from . import marks
    try:
        cleaned = marks.clean_tags([str(name or "")])
    except marks.Problem as exc:
        raise Problem(str(exc)) from exc
    if not cleaned:
        raise Problem("Name the trip.")
    name = cleaned[0]
    if any(t["name"].lower() == name.lower() and t["id"] != keep for t in all_trips(st).values()):
        raise Problem("You already have a trip with that name.")
    return name


def _spans(st, ids: list[str], booked=()) -> tuple[str, str]:
    """The stay's dates: a flight bought two months ahead is part of the
    trip, but doesn't make it two months long (trips@3)."""
    rows = [t for t in (st.get_transaction(i) for i in ids) if t is not None]
    days = sorted(t.date[:10] for t in rows if t.fingerprint not in set(booked)) \
        or sorted(t.date[:10] for t in rows)
    return days[0], days[-1]


def create(st, ids: list[str], name: str, by: str, today: str, place: str | None = None,
           booked: list[str] | None = None) -> dict:
    """Make a trip of these rows (Pearl's ask said Yes, or Select › Make a trip).
    `booked`: those of them bought ahead for it (trips@3)."""
    ids = list(dict.fromkeys(i for i in ids if st.get_transaction(i) is not None))
    if not ids:
        raise Problem("Pick the transactions first.")
    taken = trip_of(st)
    if any(i in taken for i in ids):
        raise Problem("Some of these are already in a trip.")
    name = _clean_name(st, name)
    booked = [i for i in (booked or []) if i in ids]
    start, end = _spans(st, ids, booked)
    trip = {"id": uuid.uuid4().hex[:12], "name": name, "ids": ids, "start": start, "end": end,
            "place": place, "by": by, "at": _now(), "day": today}
    if booked:
        trip["booked"] = booked
    trips = all_trips(st)
    trips[trip["id"]] = trip
    _save(st, TRIPS_KEY, trips)
    st.tag_rows(ids, [name], [])
    return trip


def rename(st, trip_id: str, name: str) -> dict:
    """Renames its tag too (TR-04)."""
    trips = all_trips(st)
    trip = trips.get(trip_id)
    if trip is None:
        raise KeyError(trip_id)
    new = _clean_name(st, name, keep=trip_id)
    if new != trip["name"]:
        st.tag_rows(trip["ids"], [new], [trip["name"]])
        trip["name"] = new
        _save(st, TRIPS_KEY, trips)
    return trip


def change(st, trip_id: str, add: list[str] | None = None, remove: list[str] | None = None) -> dict:
    """Add transactions / Remove some… (TR-04). A trip left empty ends."""
    trips = all_trips(st)
    trip = trips.get(trip_id)
    if trip is None:
        raise KeyError(trip_id)
    taken = trip_of(st)
    add = [i for i in (add or []) if st.get_transaction(i) is not None and i not in trip["ids"]]
    if any(i in taken for i in add):
        raise Problem("Some of these are already in a trip.")
    remove = [i for i in (remove or []) if i in trip["ids"]]
    trip["ids"] = [i for i in trip["ids"] if i not in remove] + add
    if not trip["ids"]:
        end(st, trip_id)
        return {**trip, "ended": True}
    st.tag_rows(add, [trip["name"]], [])
    st.tag_rows(remove, [], [trip["name"]])
    if trip.get("booked"):
        trip["booked"] = [i for i in trip["booked"] if i in trip["ids"]]
    trip["start"], trip["end"] = _spans(st, trip["ids"], trip.get("booked") or ())
    _save(st, TRIPS_KEY, trips)
    return trip


def end(st, trip_id: str, skip: bool = True) -> dict | None:
    """It wasn't a trip, or its tag was removed: the trip and its tag go; the
    transactions stay as they are, in their own months. Pearl won't ask about
    those dates again. Kept for Undo (TR-13), which puts it back exactly.

    `skip=False` is Undo after Make a trip (TR-02c): she only just made it, so
    its dates aren't marked as asked about, and there's nothing to put back."""
    trips = all_trips(st)
    trip = trips.pop(trip_id, None)
    if trip is None:
        return None
    st.tag_rows(trip["ids"], [], [trip["name"]])
    _save(st, TRIPS_KEY, trips)
    if skip:
        added = _skip_dates(st, trip["start"], trip["end"])
        ended = _json(st, ENDED_KEY, {})
        ended = ended if isinstance(ended, dict) else {}
        ended[trip_id] = {"trip": trip, "skipped": added, "at": _now()}
        keep = sorted(ended, key=lambda k: ended[k].get("at") or "")[-ENDED_KEEP:]
        _save(st, ENDED_KEY, {k: ended[k] for k in keep})
    return trip


def restore(st, trip_id: str) -> dict | None:
    """Undo on "Not a trip" (TR-13): the same trip back (its id, name, rows,
    place, who made it and when) with its tag, and its dates no longer marked
    as skipped unless they were before it ended. None if there's nothing to
    put back."""
    ended = _json(st, ENDED_KEY, {})
    ended = ended if isinstance(ended, dict) else {}
    entry = ended.get(trip_id)
    if not isinstance(entry, dict) or trip_id in all_trips(st):
        return None
    trip = dict(entry["trip"])
    taken = trip_of(st)
    if any(i in taken for i in trip["ids"]):
        raise Problem("Some of these are already in a trip.")
    trip["ids"] = [i for i in trip["ids"] if st.get_transaction(i) is not None]
    if not trip["ids"]:
        raise Problem("Those transactions aren’t there any more.")
    trip["name"] = _clean_name(st, trip["name"])
    if entry.get("skipped"):
        _unskip_dates(st, trip["start"], trip["end"])
    trip["start"], trip["end"] = _spans(st, trip["ids"], trip.get("booked") or ())
    trips = all_trips(st)
    trips[trip_id] = trip
    _save(st, TRIPS_KEY, trips)
    st.tag_rows(trip["ids"], [trip["name"]], [])
    ended.pop(trip_id, None)
    _save(st, ENDED_KEY, ended)
    return trip


def by_tag(st, tag: str) -> dict | None:
    return next((t for t in all_trips(st).values() if t["name"] == tag), None)


# ── What a trip adds up to ─────────────────────────────────────────────────

def _month_name(month: str) -> str:
    return date.fromisoformat(month + "-01").strftime("%B")


def summary(st, trip: dict, txns: list[Transaction] | None = None) -> dict:
    """Totals per billing currency (no conversion, ever), the months its rows
    count in, and its categories (TR-03)."""
    by_id = {t.fingerprint: t for t in (txns if txns is not None else st.all_transactions())}
    rows = [by_id[i] for i in trip["ids"] if i in by_id]
    totals: dict[str, float] = {}
    cats: dict[str, dict] = {}
    for t in rows:
        cur = (t.currency or "").upper() or "CAD"
        totals[cur] = round(totals.get(cur, 0.0) + t.amount, 2)
        c = cats.setdefault(t.category or "Other", {"category": t.category or "Other", "count": 0, "totals": {}})
        c["count"] += 1
        c["totals"][cur] = round(c["totals"].get(cur, 0.0) + t.amount, 2)
    months = sorted({t.date[:7] for t in rows})
    return {**trip, "count": len(rows),
            "totals": [{"currency": c, "amount": a} for c, a in sorted(totals.items(), key=lambda x: -abs(x[1]))],
            "months": months, "month_names": [_month_name(m) for m in months],
            "categories": sorted(cats.values(), key=lambda c: -sum(abs(v) for v in c["totals"].values()))}


# ── Asking (TR-01) ─────────────────────────────────────────────────────────

def _skipped(st) -> list[list[str]]:
    out = _json(st, SKIPPED_KEY, [])
    return out if isinstance(out, list) else []


def _skip_dates(st, start: str, end_: str) -> bool:
    """True if these dates weren't skipped already."""
    s = _skipped(st)
    if [start, end_] in s:
        return False
    s.append([start, end_])
    _save(st, SKIPPED_KEY, s)
    return True


def _unskip_dates(st, start: str, end_: str) -> None:
    s = _skipped(st)
    if [start, end_] in s:
        s.remove([start, end_])
        _save(st, SKIPPED_KEY, s)


def _overlaps(a: tuple[str, str], b: tuple[str, str]) -> bool:
    return a[0] <= b[1] and b[0] <= a[1]


def _home_currency(txns: list[Transaction]) -> str:
    """The currency most of her spending is billed in."""
    got = Counter((t.currency or "").upper() for t in txns if _spending(t) and t.currency)
    return got.most_common(1)[0][0] if got else ""


def places(txns: list[Transaction]) -> dict[str, Place | None]:
    """txn id → where it was spent (trips@4, `trip_places.place_of`). A
    city that ends other descriptors is known, so "CAFE OLIMPICO MONTREAL
    QC" (no store number) is read as Montreal once another row says so."""
    cur = _home_currency(txns)
    first = {t.fingerprint: place_of(t, cur) for t in txns}
    known = {p.key for p in first.values() if p and p.source not in ABROAD_SOURCES}
    out = {}
    for t in txns:
        p = first[t.fingerprint]
        out[t.fingerprint] = p if p and p.source not in ABROAD_SOURCES else (place_of(t, cur, known.__contains__) or p)
    return out


def _online(t: Transaction) -> bool:
    """Bought online (Plaid's payment channel, or a web address in its name):
    its city is the shop's head office, not where she was."""
    raw = t.raw or {}
    if str(raw.get("channel") or "").lower() == "online":
        return True
    return bool(WEB.search(f"{t.description or ''} {raw.get('plaid_name') or ''} "
                           f"{raw.get('original_description') or ''}"))


def _ground(t: Transaction) -> bool:
    """A ride, a fare or parking, whatever the bank files it under."""
    return bool(GROUND.search(str((t.raw or {}).get("issuer_category") or "")))


def _travel(t: Transaction) -> bool:
    """A flight, a hotel, a ride or any Travel purchase: never a trigger."""
    issuer = str((t.raw or {}).get("issuer_category") or "").upper()
    return (t.category or "") in ("Travel", "Lodging") or issuer.startswith("TRAVEL") or _ground(t)


def _booking(t: Transaction) -> bool:
    """A flight or a hotel: bought for a trip, and joins one (trips@3)."""
    return _spending(t) and _travel(t) and not _ground(t)


def _spending(t: Transaction) -> bool:
    return t.amount > 0 and not t.excluded and (t.category or "Other") not in NON_SPEND


def _day(t: Transaction) -> str:
    return t.date[:10]


def _gap(a: str, b: str) -> int:
    return (date.fromisoformat(b) - date.fromisoformat(a)).days


def _month_no(day: str) -> int:
    return int(day[:4]) * 12 + int(day[5:7]) - 1


def _homes(txns: list[Transaction], key):
    """Her home city on a given day: the city she's mostly in (in person)
    within HOME_MONTHS either side, or her usual city overall where that
    window has too few cities to say. Never a fixed place (no city is
    hard-coded). A foreign currency is never home."""
    by_month: dict[int, Counter] = {}
    for t in txns:
        c = key(t, home=True)
        if c and not _online(t):
            by_month.setdefault(_month_no(_day(t)), Counter())[c] += 1
    overall = sum(by_month.values(), Counter())
    usual = overall.most_common(1)[0][0] if overall else ""
    homes: dict[int, str] = {}
    for m in by_month:
        near = sum((by_month.get(m + k, Counter()) for k in range(-HOME_MONTHS, HOME_MONTHS + 1)), Counter())
        homes[m] = near.most_common(1)[0][0] if sum(near.values()) >= HOME_MIN else usual
    return lambda day: homes.get(_month_no(day), usual)


def _runs(rows: list[Transaction], gap: int = RUN_GAP) -> list[list[Transaction]]:
    """Rows (in date order) no more than `gap` days apart, together."""
    runs: list[list[Transaction]] = []
    for t in rows:
        if runs and _gap(_day(runs[-1][-1]), _day(t)) <= gap:
            runs[-1].append(t)
        else:
            runs.append([t])
    return runs


def _main_city(run: list[Transaction], key) -> str:
    return Counter(key(t) for t in run).most_common(1)[0][0]


def _stints(runs: list[list[Transaction]], key) -> list[list[Transaction]]:
    """The same away city again within STINT_GAP days is the same stay: a
    month's work there with weekends off is one long stint, not four trips."""
    out: list[list[Transaction]] = []
    for run in runs:
        if out and _main_city(out[-1], key) == _main_city(run, key) \
                and _gap(_day(out[-1][-1]), _day(run[0])) <= STINT_GAP:
            out[-1] = out[-1] + run
        else:
            out.append(run)
    return out


def _windows(runs: list[list[Transaction]], key) -> list[dict]:
    """Away runs that touch (RUN_GAP days or less) as one span of dates: a
    trip to two cities is one trip."""
    out: list[dict] = []
    for run in sorted(runs, key=lambda r: (_day(r[0]), _day(r[-1]))):
        start, end_ = _day(run[0]), _day(run[-1])
        if out and _gap(out[-1]["end"], start) <= RUN_GAP:
            out[-1]["end"] = max(out[-1]["end"], end_)
            out[-1]["cities"].update(key(t) for t in run)
        else:
            out.append({"start": start, "end": end_, "cities": {key(t) for t in run}})
    return out


def _names(t: Transaction, city: str, key) -> bool:
    """The booking names the place ("HOTEL AVENIDA LISBON"), or was charged
    there. `city` is a place's key; a country or "abroad" is never named."""
    if not city:
        return False
    if key(t) == city:
        return True
    if city == "abroad" or city.startswith("country:"):
        return False
    text = city_key(f" {t.description or ''} {t.merchant or ''} {(t.raw or {}).get('plaid_name') or ''} ")
    return re.search(rf"\b{re.escape(city)}\b", text) is not None


def _book(found: list[dict], bookings: list[Transaction], places_: set[str], key) -> dict[str, list[Transaction]]:
    """trips@3: each flight or hotel joins at most one trip found from
    geography. First, one that names a trip's place, bought up to
    NAMED_BEFORE days before it (or during); then, by timing, the next trip
    after it, if that starts within BOOKED_WEEKS weeks. One that names
    another place she's spent in (her home: a night at a hotel there, or a
    trip Pearl didn't find) joins none."""
    out: dict[str, list[Transaction]] = {w["id"]: [] for w in found}
    left = []
    for t in bookings:
        named = [w for w in found if w["end"] >= _day(t)
                 and (date.fromisoformat(w["start"]) - timedelta(days=NAMED_BEFORE)).isoformat() <= _day(t)
                 and any(_names(t, c, key) for c in w["cities"])]
        if named:
            out[min(named, key=lambda w: w["start"])["id"]].append(t)
        elif not any(_names(t, c, key) for c in places_):
            left.append(t)
    for t in left:
        nxt = [w for w in found if w["end"] >= _day(t)
               and (date.fromisoformat(w["start"]) - timedelta(weeks=BOOKED_WEEKS)).isoformat() <= _day(t)]
        if nxt:
            out[min(nxt, key=lambda w: w["start"])["id"]].append(t)
    return out


def candidates(st, txns: list[Transaction], today: str, why: list | None = None) -> list[dict]:
    """Likely trips Pearl may ask about, across her whole history: in-person
    spending away from home on two days or more (geography only), none
    overlapping a trip or dates she skipped, newest first (the one she
    remembers best, and the one that matters to this month, comes first;
    each is still its own question). None while a bank's history is still
    coming in (after Start over or a new link).

    trips@4: where a row was spent is `place_of` (Plaid's location, else the
    card descriptor, else a foreign billing currency). `why`, if given, is
    filled with what was left out and why (`explain`)."""
    note = why.append if why is not None else (lambda _: None)
    if not st.plaid_history_ready(today):
        note({"why": "history_loading"})
        return []
    spend = sorted((t for t in txns if _spending(t) or FEE.search(t.description or "")),
                   key=lambda t: (t.date, t.fingerprint))
    if not spend:
        return []
    where = places(spend)

    def key(t: Transaction, home: bool = False) -> str:
        p = where.get(t.fingerprint)
        return "" if p is None or (home and p.source in ABROAD_SOURCES) else p.key

    shown: dict[str, Counter] = {}
    for t in spend:
        p = where[t.fingerprint]
        if p:
            # Plaid's spelling ("Montréal") over the descriptor's ("Montreal").
            shown.setdefault(p.key, Counter())[p.city] += 3 if p.source == "plaid" else 1

    def display(k: str | None) -> str | None:
        return shown[k].most_common(1)[0][0] if k in shown and k != "abroad" else None

    home = _homes(spend, key)
    countries = Counter(where[t.fingerprint].country for t in spend
                        if key(t, home=True) and where[t.fingerprint].country and not _online(t)
                        and key(t) == home(_day(t)))
    home_country = countries.most_common(1)[0][0] if countries else ""
    fee_rows = [t for t in spend if FEE.search(t.description or "")]
    # What she spent there, in person. Never the flight, the hotel, a ride
    # or the fee: none of them is a trigger.
    there = [t for t in spend if not _travel(t) and not FEE.search(t.description or "")]
    there_days = [_day(t) for t in there]

    def is_away(t: Transaction) -> bool:
        p = where[t.fingerprint]
        if p is None or _online(t):
            return False
        if p.source in ABROAD_SOURCES or p.key != home(_day(t)):
            return True
        return bool(home_country and p.country and p.country != home_country)

    at_home = {_day(t) for t in there if key(t) and not _online(t) and not is_away(t)}
    by_city: dict[str, list[Transaction]] = {}
    for t in there:
        if is_away(t):
            by_city.setdefault(key(t), []).append(t)
    runs = []
    for rows in by_city.values():
        for r in _stints(_runs(rows), key):
            if len(r) >= RUN_MIN and len({_day(t) for t in r}) >= 2 \
                    and len({merchant_key(t.merchant or "") for t in r}) >= AWAY_SHOPS:
                runs.append(r)
            else:
                note({"why": "too_few", "start": _day(r[0]), "end": _day(r[-1]), "place": display(key(r[0])),
                      "rows": len(r), "days": len({_day(t) for t in r}),
                      "shops": len({merchant_key(t.merchant or "") for t in r})})

    found = []
    for w in _windows(runs, key):
        start, end_ = w["start"], w["end"]
        span = _gap(start, end_) + 1
        if span > RUN_SPAN or end_ >= today:
            note({"why": "stint" if span > RUN_SPAN else "not_over", "start": start, "end": end_})
            continue                                        # a stint, or not over yet
        s, e = date.fromisoformat(start), date.fromisoformat(end_)
        days = [(s + timedelta(days=i)).isoformat() for i in range(span)]
        if sum(d in at_home for d in days) > AT_HOME_SHARE * span:
            note({"why": "at_home", "start": start, "end": end_})
            continue                                        # she spent at home on most of those days
        inside = there[bisect_left(there_days, start):bisect_right(there_days, end_)]
        top = Counter(key(t) for t in inside if is_away(t)).most_common(1)
        place = top[0][0] if top else None
        later = (e + timedelta(days=MOVED_AFTER)).isoformat()
        # (Her home's name in another country is never a move there.)
        if place and later < today and home(later) == place != home(start):
            note({"why": "moved", "start": start, "end": end_, "place": display(place)})
            continue                                        # she moved there
        found.append({**w, "id": f"{start}:{end_}", "span": span, "place": display(place), "inside": inside,
                      "away_days": {_day(t) for t in inside if is_away(t)}})
    # Bookings join a trip before any is left out, so one bought for a trip
    # she already has or skipped never joins another.
    seen = {key(t) for t in there if key(t, home=True) and not _online(t)}
    booked = _book(found, [t for t in spend if _booking(t)], seen, key)
    busy = [(t["start"], t["end"], "trip") for t in all_trips(st).values()] + \
        [(x[0], x[1], "skipped") for x in _skipped(st)]
    taken = trip_of(st)
    out = []
    for w in found:
        start, end_ = w["start"], w["end"]
        hit = next((b for b in busy if _overlaps((start, end_), b[:2])), None)
        if hit:
            note({"why": "already_" + hit[2], "start": start, "end": end_, "place": w["place"]})
            continue
        mine = booked[w["id"]]
        # A foreign fee joins on the days she spent away in person, never
        # for an online order.
        fees = [t for t in fee_rows
                if any((date.fromisoformat(_day(t)) - timedelta(days=k)).isoformat() in w["away_days"]
                       for k in range(FEE_LAG + 1))]
        picked = {t.fingerprint: t for t in sorted(w["inside"] + mine + fees, key=lambda t: t.date)}
        ids = [i for i in picked if i not in taken]
        place = w["place"]
        trip = {"id": w["id"], "key": f"trip:{w['id']}", "ids": ids,
                "booked": [t.fingerprint for t in mine if t.fingerprint in ids and _day(t) < start],
                "start": start, "end": end_, "days": w["span"], "place": place,
                "flight": any((t.category or "") != "Lodging" for t in mine),
                "hotel": any((t.category or "") == "Lodging" for t in mine), "fees": bool(fees),
                "name": f"Trip to {place}" if place else ""}
        out.append({**summary(st, trip, [picked[i] for i in ids]), **trip})
    out.sort(key=lambda c: (c["end"], c["start"]), reverse=True)
    return out


def explain(st, start: str, end_: str, today: str, txns: list[Transaction] | None = None) -> dict:
    """Why Pearl found (or didn't find) a trip between these dates. Read
    only: for a test, `python3 -m finance.trips`, and the owner's Trip check
    (`check`, GET /api/trips/check, owner only).

    `reasons` are, in order: no_location (rows Pearl can't place), online,
    too_few (an away run short of RUN_MIN rows, AWAY_SHOPS places or two
    days), looks_like_home (her home city, or most days at home, or she
    moved there), already_trip / already_skipped, queued (found, but past
    trips wait their turn, PAST_A_DAY a day), and history_loading."""
    txns = st.all_transactions() if txns is None else txns
    why: list[dict] = []
    cands = candidates(st, txns, today, why)
    rows = [t for t in txns if start <= _day(t) <= end_ and _spending(t) and not _travel(t)
            and not FEE.search(t.description or "")]
    where = places([t for t in txns if _spending(t)])
    online = [t for t in rows if _online(t)]
    unplaced = [t for t in rows if not _online(t) and where.get(t.fingerprint) is None]
    inside = (start, end_)
    found = [c for c in cands if _overlaps(inside, (c["start"], c["end"]))]
    shown = {c["id"] for c in asks(st, cands, today)}
    notes = [w for w in why if not w.get("start") or _overlaps(inside, (w["start"], w["end"]))]
    by: Counter = Counter({"no_location": len(unplaced), "online": len(online)})
    for w in notes:
        by["looks_like_home" if w["why"] in ("at_home", "moved") else w["why"]] += 1
    placed = Counter(where[t.fingerprint].city for t in rows
                     if not _online(t) and where.get(t.fingerprint) is not None)
    if placed and not found and not notes:
        by["looks_like_home"] += 1                              # every row Pearl placed is at home
    by["queued"] = sum(c["id"] not in shown for c in found)
    reasons = [r for r in ("no_location", "online", "too_few", "looks_like_home", "stint", "not_over",
                           "already_trip", "already_skipped", "queued", "history_loading") if by.get(r)]
    return {"start": start, "end": end_, "rows": len(rows), "places": dict(placed.most_common()),
            "found": [{"id": c["id"], "place": c["place"], "asked": c["id"] in shown} for c in found],
            "reasons": reasons, "counts": {r: by[r] for r in reasons},
            "notes": notes}


CHECK_CAP = 60                      # rows on the owner's Trip check

# Each reason in plain words, for the owner's Trip check (2026-11-29).
REASON_TEXT = {
    "no_location": "Pearl couldn't tell where {n} of these were spent.",
    "online": "{n} were bought online, so they don't count.",
    "too_few": f"Too few purchases away: a trip needs {RUN_MIN} at {AWAY_SHOPS} places over 2 days.",
    "looks_like_home": "Everything Pearl placed looks like home.",
    "stint": f"Away for more than {RUN_SPAN} days, so Pearl reads it as living there.",
    "not_over": "Still away: Pearl asks once the trip is over.",
    "already_trip": "These dates are already a trip.",
    "already_skipped": "You skipped a trip on these dates.",
    "queued": f"Found, but waiting its turn: Pearl asks about {PAST_A_DAY} past trips a day.",
    "history_loading": "Your bank's history is still coming in.",
}


def reason_lines(got: dict) -> list[str]:
    """`explain`'s reasons as sentences, a found trip first."""
    lines = [f"Pearl found a trip{' to ' + f['place'] if f['place'] else ''}"
             f"{'' if f['asked'] else ', not asked yet'}." for f in got["found"]]
    lines += [REASON_TEXT[r].format(n=got["counts"].get(r, 0)) for r in got["reasons"] if r in REASON_TEXT]
    return lines or (["No spending in these dates."] if not got["rows"] else ["Nothing stopped a trip here."])


def check(st, start: str, end_: str, today: str, cap: int = CHECK_CAP) -> dict:
    """The owner's "Why no trip?" (2026-11-29): `explain`'s reasons, her
    home as Pearl sees it, and each row in the range with where Pearl placed
    it and from what (plaid, descriptor, currency, foreign_amount, none).
    Read only, no AI."""
    txns = st.all_transactions()
    got = explain(st, start, end_, today, txns)
    spend = sorted((t for t in txns if _spending(t) or FEE.search(t.description or "")),
                   key=lambda t: (t.date, t.fingerprint))
    cur = _home_currency(spend)
    where = places(spend)

    def key(t: Transaction, home: bool = False) -> str:
        p = where.get(t.fingerprint)
        return "" if p is None or (home and p.source in ABROAD_SOURCES) else p.key

    names: dict[str, Counter] = {}
    for p in where.values():
        if p:
            names.setdefault(p.key, Counter())[p.city] += 1
    home = _homes(spend, key)(start) if spend else ""
    rows = sorted((t for t in txns if start <= _day(t) <= end_ and t.amount > 0),
                  key=lambda t: (t.date, t.fingerprint))
    out = []
    for t in rows[:cap]:
        raw = t.raw or {}
        p = where[t.fingerprint] if t.fingerprint in where else place_of(t, cur)
        out.append({"id": t.fingerprint, "date": _day(t), "amount": round(t.amount, 2),
                    "merchant": t.merchant or t.description or "",
                    "original_description": raw.get("original_description") or "",
                    "name": raw.get("plaid_name") or "", "currency": (t.currency or "").upper(),
                    "city": raw.get("city") or "", "region": raw.get("region") or "",
                    "country": raw.get("country") or "", "channel": raw.get("channel") or "",
                    "in_person": not _online(t),
                    "place": p.city if p else "", "source": p.source if p else "none"})
    return {"start": start, "end": end_, "reasons": got["reasons"], "counts": got["counts"],
            "lines": reason_lines(got), "found": got["found"],
            "home": {"city": names[home].most_common(1)[0][0] if home in names else "", "currency": cur},
            "total": len(rows), "rows": out}


def _past_cutoff(today: str) -> str:
    return (date.fromisoformat(today) - timedelta(days=PAST_DAYS)).isoformat()


def is_past(cand: dict, today: str) -> bool:
    """TR-20: a trip that ended more than PAST_DAYS ago (Home stays about now)."""
    return cand["end"] < _past_cutoff(today)


def _past_answered(st, today: str) -> int:
    got = _json(st, PAST_KEY, {})
    return int(got.get("n") or 0) if isinstance(got, dict) and got.get("day") == today else 0


def _count_past(st, cand: dict, today: str) -> None:
    if is_past(cand, today):
        _save(st, PAST_KEY, {"day": today, "n": _past_answered(st, today) + 1})


def asks(st, cands: list[dict], today: str) -> list[dict]:
    """TR-20 (AI4-PastTrips, THL-309): what Quick sort asks. Recent trips
    first, as found; then past ones, newest first, at most PAST_A_DAY a day
    (those she answered today count), each with `past` {n, of} for "Past
    trip · 1 of 6". After Start over that's her whole history, a few a day."""
    recent = [c for c in cands if not is_past(c, today)]
    past = [c for c in cands if is_past(c, today)]
    done = _past_answered(st, today)
    room = max(PAST_A_DAY - done, 0)
    shown = [{**c, "past": {"n": done + i + 1, "of": done + len(past)}}
             for i, c in enumerate(past[:room])]
    return recent + shown


def _dates(cid: str) -> tuple[str, str] | None:
    """A question's id is its dates, "2026-03-04:2026-03-09"."""
    try:
        start, end_ = cid.split(":")
        date.fromisoformat(start), date.fromisoformat(end_)
    except ValueError:
        return None
    return (start, end_) if start <= end_ else None


def _find(cands: list[dict], cid: str) -> dict | None:
    """The question by its id, or the one its dates became: a row that came
    in since (a late charge) can stretch a trip by a day, and the card she
    was shown must still answer it (2026-11-28)."""
    exact = next((c for c in cands if c["id"] == cid), None)
    if exact is not None:
        return exact
    dates = _dates(cid)
    return next((c for c in cands if dates and _overlaps(dates, (c["start"], c["end"]))), None)


def ask_yes(st, cid: str, today: str, txns: list[Transaction] | None = None) -> dict | None:
    """Yes on TR-01: the trip, named for its place (or "Trip" with none)."""
    txns = st.all_transactions() if txns is None else txns
    cand = _find(candidates(st, txns, today), cid)
    if cand is None:
        return None
    name = cand["name"] or _free_name(st, "Trip")
    trip = create(st, cand["ids"], name, "pearl", today, place=cand["place"],
                  booked=cand.get("booked"))
    _said(st, cand, "yes", today)
    _count_past(st, cand, today)
    return trip


def _said(st, cand: dict, what: str, today: str, status: str | None = None) -> None:
    """Her answer on TR-01, against the trips detector's version (THL-310)."""
    from .signals import outcome
    from .signals.model import evidence
    outcome(st, "trips", cand["id"], "trip", what, today=today, status=status,
            txn_ids=cand["ids"], ev=evidence(count=len(cand["ids"]), first=cand["start"],
                                             last=cand["end"], place=cand.get("place")))


def _free_name(st, base: str) -> str:
    names = {t["name"].lower() for t in all_trips(st).values()}
    if base.lower() not in names:
        return base
    n = 2
    while f"{base} {n}".lower() in names:
        n += 1
    return f"{base} {n}"


def ask_skip(st, cid: str, today: str, txns: list[Transaction] | None = None) -> bool:
    """Skip on TR-01: never asked about those dates again."""
    txns = st.all_transactions() if txns is None else txns
    cand = _find(candidates(st, txns, today), cid)
    if cand is None:
        # Gone since she saw it: Skip still means never again for those dates.
        dates = _dates(cid)
        if dates is None:
            return False
        _skip_dates(st, *dates)
        return True
    _skip_dates(st, cand["start"], cand["end"])
    _said(st, cand, "skip", today, status="rejected")      # never asked about again
    _count_past(st, cand, today)
    return True


def _main(argv=None) -> None:
    """`python3 -m finance.trips explain START END [--db PATH] [--today D]`:
    why no trip was found there. Read only."""
    import argparse
    from .store import DEFAULT_DB, Store
    ap = argparse.ArgumentParser(prog="python3 -m finance.trips")
    ap.add_argument("cmd", choices=["explain"])
    ap.add_argument("start")
    ap.add_argument("end")
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--today", default=date.today().isoformat())
    a = ap.parse_args(argv)
    print(json.dumps(explain(Store(a.db), a.start, a.end, a.today), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    _main()

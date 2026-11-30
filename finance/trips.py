"""Trips (product owner, 2026-11-15; THL-122, THL-123, THL-226, THL-263).

A trip is its own thing: a name, its transactions, their dates, a total and
a page. It adds a tag with the same name, and the two stay in step: renaming
the trip renames the tag, and taking the tag off (Tags, TR-09) ends the trip.
A trip never moves money between months: each row still counts in its own.

Only she makes trips (product owner, 2026-11-29): Pearl no longer detects
or asks about them. She makes one from Select › Make a trip (TR-07, TR-08)
or by its dates, Trips › + (TR-41 to TR-43, `in_range`). Trips Pearl made
before then, and her old answers, stay as they are. There is no currency
conversion anywhere in Pearl: each amount is as its card was billed, so a
trip across currencies is totalled per currency.
"""

from __future__ import annotations

import json
import uuid
from collections import Counter
from datetime import date, datetime, timezone

from .models import Transaction

TRIPS_KEY = "trips"                 # {id: trip}
ENDED_KEY = "trip_ended"            # {id: {trip}}: what Undo on TR-13 puts back
ENDED_KEEP = 20                     # the last few ended trips, for Undo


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
    trip, but doesn't make it two months long."""
    rows = [t for t in (st.get_transaction(i) for i in ids) if t is not None]
    days = sorted(t.date[:10] for t in rows if t.fingerprint not in set(booked)) \
        or sorted(t.date[:10] for t in rows)
    return days[0], days[-1]


def create(st, ids: list[str], name: str, by: str, today: str, place: str | None = None,
           booked: list[str] | None = None) -> dict:
    """Make a trip of these rows (Select › Make a trip, or Trips › + by dates).
    `booked`: rows bought ahead for it (trips Pearl made before 2026-11-29)."""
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
    transactions stay as they are, in their own months. Kept for Undo
    (TR-13), which puts it back exactly.

    `skip=False` is Undo after Make a trip (TR-02c, TR-43): she only just
    made it, so there's nothing to put back."""
    trips = all_trips(st)
    trip = trips.pop(trip_id, None)
    if trip is None:
        return None
    st.tag_rows(trip["ids"], [], [trip["name"]])
    _save(st, TRIPS_KEY, trips)
    if skip:
        ended = _json(st, ENDED_KEY, {})
        ended = ended if isinstance(ended, dict) else {}
        ended[trip_id] = {"trip": trip, "at": _now()}
        keep = sorted(ended, key=lambda k: ended[k].get("at") or "")[-ENDED_KEEP:]
        _save(st, ENDED_KEY, {k: ended[k] for k in keep})
    return trip


def restore(st, trip_id: str) -> dict | None:
    """Undo on "Not a trip" (TR-13): the same trip back (its id, name, rows,
    place, who made it and when) with its tag. None if there's nothing to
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


# ── Make a trip by its dates (TR-41, TR-42) ─────────────────────────────

# TR-42 "Usually not a trip": shown unticked, one tap puts any back. The
# reason is the row's own kind or category, never a guess about the trip.
OFF_REASONS = {"bills": "Bills", "income": "Income", "card_payment": "Card payment",
               "transfer": "Transfer", "savings": "Savings"}
BILL_CATEGORIES = {"Rent & Housing", "Utilities", "Phone & Internet", "Insurance", "Taxes"}


def off_reason(row: dict) -> str | None:
    """Why a row in the dates is usually not part of a trip, or None."""
    if row.get("card_payment"):
        return "card_payment"
    group = row.get("group")
    if group == "savings":
        return "savings"
    if group == "income":
        return "income"
    if group == "transfer":
        return "transfer"
    if row.get("kind") == "fixed" or row.get("category") in BILL_CATEGORIES or row.get("recurring"):
        return "bills"
    return None


def _free_name(st, base: str) -> str:
    names = {t["name"].lower() for t in all_trips(st).values()}
    if base.lower() not in names:
        return base
    n = 2
    while f"{base} {n}".lower() in names:
        n += 1
    return f"{base} {n}"


def _place(txns: list[Transaction], ids: set[str]) -> str | None:
    """Where the trip was, only when her bank said so: the city most of the
    picked rows give, if it isn't the one most of her spending gives. Her
    bank gives none today, so this is usually None and the name is "Trip"."""
    def city(t: Transaction) -> str:
        return str((t.raw or {}).get("city") or "").strip()
    everywhere = Counter(city(t) for t in txns if t.amount > 0 and city(t))
    here = Counter(city(t) for t in txns if t.fingerprint in ids and city(t))
    if not here:
        return None
    top = here.most_common(1)[0][0]
    home = everywhere.most_common(1)[0][0] if everywhere else ""
    return top if top.lower() != home.lower() else None


def in_range(st, rows: list[tuple[Transaction, dict]], start: str, end_: str) -> dict:
    """TR-42: every row between the dates (oldest first) that isn't in a
    trip already, each with `suggest_off` and its `off_reason`, and the
    name to start from ("Trip to Montréal" when her bank named the place,
    else "Trip", or "Trip 2" when she has a "Trip")."""
    taken = trip_of(st)
    out = []
    for t, r in rows:
        if not (start <= t.date[:10] <= end_) or t.fingerprint in taken:
            continue
        why = off_reason(r)
        out.append({**r, "currency": (t.currency or "").upper() or "CAD",
                    "suggest_off": why is not None, "off_reason": OFF_REASONS.get(why or "")})
    out.sort(key=lambda r: (r["date"], r["id"]))
    on = {r["id"] for r in out if not r["suggest_off"]}
    place = _place([t for t, _ in rows], on)
    return {"start": start, "end": end_, "place": place,
            "name": _free_name(st, f"Trip to {place}" if place else "Trip"), "rows": out}

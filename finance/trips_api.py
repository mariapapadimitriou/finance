"""Trips: the endpoints (finance/trips.py).

* GET    /api/trips                    every trip, with its totals
* POST   /api/trips                    Make a trip {ids, name, by?} (TR-07, TR-08; by "her" from TR-42)
* GET    /api/trips/range?start&end    TR-42: the rows between two dates, each with suggest_off
* GET    /api/trips/<id>               the trip's page (TR-02, TR-03): totals, months, categories, rows
* PUT    /api/trips/<id>               Rename {name} (renames its tag too) · Add {add} · Remove some {remove}
* DELETE /api/trips/<id>               It wasn't a trip: the trip and its tag go, the rows stay
                                        (?undo=1: Undo after Make a trip; its dates aren't skipped)
* POST   /api/trips/<id>/restore       Undo on "Not a trip" (TR-13): the same trip back, dates unskipped

Pearl no longer detects trips (product owner, 2026-11-29): only she makes them.
"""

from __future__ import annotations

from datetime import date

from flask import jsonify, request

from . import api as core
from . import trips
from .api import bp, store


def _ids(body) -> list[str]:
    ids = body.get("ids") if isinstance(body, dict) else None
    return [str(i) for i in ids] if isinstance(ids, list) else []


@bp.get("/trips")
def trips_list():
    st = store()
    txns = st.all_transactions()
    out = [trips.summary(st, t, txns) for t in trips.all_trips(st).values()]
    return jsonify({"trips": sorted(out, key=lambda t: t["start"], reverse=True)})


@bp.post("/trips")
def trips_make():
    st = store()
    body = request.get_json(silent=True) or {}
    try:
        by = "her" if body.get("by") == "her" else "you"
        trip = trips.create(st, _ids(body), body.get("name") or "", by, core._today_iso())
    except trips.Problem as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "trip": trips.summary(st, trip)})


def _iso(text: str | None) -> str | None:
    try:
        return date.fromisoformat(text or "").isoformat()
    except ValueError:
        return None


@bp.get("/trips/range")
def trips_range():
    """TR-42: what she spent between the dates she picked on TR-41."""
    start, end = _iso(request.args.get("start")), _iso(request.args.get("end"))
    if start is None or end is None:
        return jsonify({"error": "Pick both dates."}), 400
    if start > end:
        start, end = end, start
    st = store()
    return jsonify(trips.in_range(st, core._txlist_rows(st), start, end))


@bp.get("/trips/<trip_id>")
def trips_one(trip_id: str):
    st = store()
    trip = trips.all_trips(st).get(trip_id)
    if trip is None:
        return jsonify({"error": "That trip isn’t there any more."}), 404
    # TR-02m: each row says its billing currency, so one in another reads "−$142.00 USD".
    rows = {t.fingerprint: {**r, "currency": (t.currency or "").upper() or "CAD"}
            for t, r in core._txlist_rows(st, everything=True)}
    return jsonify({"trip": trips.summary(st, trip),
                    "rows": sorted((rows[i] for i in trip["ids"] if i in rows),
                                   key=lambda r: r["date"], reverse=True)})


@bp.put("/trips/<trip_id>")
def trips_change(trip_id: str):
    st = store()
    body = request.get_json(silent=True) or {}
    try:
        if body.get("name") is not None:
            trip = trips.rename(st, trip_id, body["name"])
        else:
            add = [str(i) for i in body.get("add") or []]
            remove = [str(i) for i in body.get("remove") or []]
            trip = trips.change(st, trip_id, add, remove)
            if trip.get("ended"):
                return jsonify({"ok": True, "ended": True})
    except KeyError:
        return jsonify({"error": "That trip isn’t there any more."}), 404
    except trips.Problem as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "trip": trips.summary(st, trip)})


@bp.delete("/trips/<trip_id>")
def trips_end(trip_id: str):
    st = store()
    # TR-02c: Undo on "Trip to Montréal made" takes back only what she just did.
    undo = request.args.get("undo") in ("1", "true")
    trip = trips.end(st, trip_id, skip=not undo)
    if trip is None:
        return jsonify({"error": "That trip isn’t there any more."}), 404
    return jsonify({"ok": True, "count": len(trip["ids"])})


@bp.post("/trips/<trip_id>/restore")
def trips_restore(trip_id: str):
    st = store()
    try:
        trip = trips.restore(st, trip_id)
    except trips.Problem as exc:
        return jsonify({"error": str(exc)}), 400
    if trip is None:
        return jsonify({"error": "There’s nothing to put back."}), 404
    return jsonify({"ok": True, "trip": trips.summary(st, trip)})

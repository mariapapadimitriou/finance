"""Profile › Trip check, owner only (product owner, 2026-11-29): why Pearl
found no trip between two dates (`trips.check`).

GET /api/trips/check?start=YYYY-MM-DD&end=YYYY-MM-DD (default: the last 7
days). The same owner gate as AI usage (`PEARL_OWNER_EMAILS`,
finance/ai_usage_api.py): 404 for anyone else, and Profile hides the row.
Read only, no AI call.
"""

from __future__ import annotations

from datetime import date, timedelta

from flask import g, jsonify, request

from . import trips
from .ai_usage_api import is_owner
from .api import bp, store


def _day(text: str | None, default: date) -> str | None:
    if not text:
        return default.isoformat()
    try:
        return date.fromisoformat(text).isoformat()
    except ValueError:
        return None


@bp.get("/trips/check")
def trips_check():
    if not is_owner(g.get("user")):
        return jsonify({"error": "Not found."}), 404
    today = date.today()
    end = _day(request.args.get("end"), today)
    start = _day(request.args.get("start"), today - timedelta(days=6))
    if start is None or end is None or start > end:
        return jsonify({"error": "Pick a start date on or before the end date."}), 400
    return jsonify(trips.check(store(), start, end, today.isoformat()))

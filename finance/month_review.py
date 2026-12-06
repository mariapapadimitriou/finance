"""The monthly review (AI Phase 5, THL-311; Pearl redesign canvas, Home
page, MR-A1 to MR-A3, direction A).

* GET  /api/month-review               {"card": {...} | null}  Home's card (MR-01)
* GET  /api/month-review/months        {"months": [...]}       Cash flow's rows (MR-04d)
* GET  /api/month-review/<YYYY-MM>     the page (MR-02, MR-03a to c)
* POST /api/month-review/<YYYY-MM>/dismiss    {"how": "close" | "done"}
* POST /api/month-review/<YYYY-MM>/undismiss  Undo on the ✕ toast (MR-04a)

Python computes every number and picks every row (product owner,
2026-11-30):

* How it went: the month on its own, Cash flow's month card to the cent
  (`api._month_results`: came in, spent, saved, and left over or over),
  with what the month before carried in as its own line (2026-12-05).
* Into <month>: the From last month row of the next month's Allowance, the
  very row How it adds up (H-30) shows (`safe_to_spend.from_last_month` on
  `api._month_results`), so the two can't differ.
* What changed: at most three rows, the biggest moves against her usual
  month (`usual_month.usual` before that month), a new subscription and a
  price rise (Worth a look's own detections, THL-309 / THL-310).
* Worth a look: at most one open question, Worth a look's own item, so an
  answer in either place clears both. Only on the review of last month.

The card shows from the 1st to the 7th, until she taps ✕ or Done (kept on
the server), and only for a month with at least 14 days of data and an
Allowance. It replaces Worth a look's "New month · Allowance is $X". No
notification and no dot anywhere: the review only informs.

Claude writes one line under the figure (review@1, the `review` route),
only when Ask Pearl or Smart sorting is on. It is sent Python's facts as
words with no figures at all, once per account per month, and the result is
kept, so it is never asked again for that month. A reply with a figure of
its own or a placeholder (the router's mask check), or more than a line, is
thrown away; any fallback is the same page without the line.
"""

from __future__ import annotations

import calendar
import json
import re
from datetime import date, datetime, timedelta, timezone

from flask import current_app, g, jsonify, request

from . import api as core
from .api import bp, store

ROUTE = "review"
PROMPT = "review@1"
CARD_DAYS = 7            # the card shows from the 1st to the 7th
MIN_DAYS = 14            # a month with fewer days of data has no review (MR-03d)
MAX_CHANGES = 3
MAX_MONTHS = 24          # Cash flow's rows go back two years at most
# A move against the usual month worth a row: at least this much, and this share.
MOVE_MIN, MOVE_SHARE = 25.0, 0.15
MAX_LINE = 160
DISMISSED_KEY = "month_review_dismissed"   # {month: {"how", "on"}}
LINES_KEY = "month_review_lines"           # {month: {"line", "reason", "at", "prompt"}}
QUESTION_KINDS = ("forgotten", "price_rise", "subscription")
# Fallbacks that never reached a model through no fault of the month: not
# kept, so the line can still come once they're fixed.
_NOT_KEPT = ("off", "killed", "no_route", "no_prompt")
_USE_ENV = object()
_BANNED = re.compile(r"safe to spend|\bAI\b|claude|pearl|[\"“”!?]", re.IGNORECASE)


# ── Months ───────────────────────────────────────────────────────────────

def _first(month: str) -> date:
    return date.fromisoformat(month + "-01")


def _last(month: str) -> date:
    d = _first(month)
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def _next(month: str) -> str:
    return (_last(month) + timedelta(days=1)).strftime("%Y-%m")


def _prev(month: str) -> str:
    return (_first(month) - timedelta(days=1)).strftime("%Y-%m")


def _name(month: str) -> str:
    return calendar.month_name[int(month[5:7])]


def review_month(today: date) -> str:
    """The month the review is about: last month."""
    return _prev(today.strftime("%Y-%m"))


def _whole(x: float) -> str:
    return f"${round(abs(x)):,}"


def _money(x: float) -> str:
    return f"${abs(x):,.2f}"


def _json(st, key: str) -> dict:
    got = core._json_setting(st, key, {})
    return got if isinstance(got, dict) else {}


# ── The numbers ──────────────────────────────────────────────────────────

def facts(st, txns, month: str, today: date, carry: bool = True) -> dict | None:
    """How `month` went, or None when it has no review: not closed yet, under
    MIN_DAYS days of data (MR-03d), or no Allowance that month.

    {month, first_month, since, came_in, spent, saved, under, by, share,
    allowance, carried_in, carried_from, carry}
    `by` is how far the month on its own left over (or over, `under` false);
    `carried_in` what the month before carried into it (None with nothing);
    `carry` is the From last month row of the month after (None with
    nothing carried), so carry = -by or by, plus carried_in, plus late lines."""
    if not txns or month >= today.strftime("%Y-%m"):
        return None
    first = min(t.date[:10] for t in txns)
    start = max(date.fromisoformat(first), _first(month))
    end = _last(month)
    if (end - start).days + 1 < MIN_DAYS:
        return None
    sts = core._home_sts(st, txns, end)
    if sts.get("state") not in ("ok", "over") or sts.get("allowance") is None:
        return None
    # The month on its own, Cash flow's card to the cent (2026-12-05: the
    # review said "$11,225 over" beside Cash flow's "Over $460" because it
    # was the Allowance with October's carry in it). What the month before
    # carried in is its own line, and Into <next> still adds both.
    res = core._month_results(st, txns).get(month) or {}
    came_in = round(float(res.get("income") or 0.0), 2)
    spent = round(float(res.get("spent") or 0.0), 2)
    saved = round(float(res.get("saved") or 0.0), 2)
    own = round(came_in - spent - saved, 2)
    carried_in = round(float(res.get("left") or 0.0) - own, 2) if res else 0.0
    if sts.get("period") == "month":
        # Home's This month (2026-12-06): nothing carries, so no carry line.
        carried_in = 0.0
    out = {"month": month, "first_month": first[:7] == month,
           "since": first if first[:7] == month else None,
           "came_in": came_in, "spent": spent, "saved": saved,
           "under": own >= 0, "by": abs(own),
           # Kept for apps from before 2026-12-05, which still decode it.
           "allowance": float(sts["allowance"]),
           # The meter (MR-02): spent and saved as a share of what came in, full when over.
           "share": 1.0 if came_in <= 0 else round(min(max((spent + saved) / came_in, 0.0), 1.0), 4),
           "carried_in": carried_in if abs(carried_in) >= 0.005 else None,
           "carried_from": _name(_prev(month)),
           "carry": None}
    if carry:
        nxt = _next(month)
        at = min(today, _last(nxt))
        after = core._home_sts(st, txns, at)
        row = next((r for r in after.get("rows") or [] if r.get("key") == "from_last_month"), None)
        if row is not None:
            out["carry"] = round(float(row["amount"]), 2)
    return out


def _spent_by_category(txns, month: str) -> tuple[dict[str, float], set[str]]:
    from .analytics import counts_as_spending, spend_amount
    out: dict[str, float] = {}
    one_off: set[str] = set()
    for t in txns:
        if t.month != month or not counts_as_spending(t):
            continue
        cat = t.category or "Other"
        out[cat] = out.get(cat, 0.0) + spend_amount(t)
        if t.one_off:
            one_off.add(cat)
    return out, one_off


def _moves(st, txns, month: str) -> list[dict]:
    """Categories that moved most against her usual month, biggest first."""
    from . import usual_month
    usual = usual_month.usual(txns, _first(month), unusual=core._unusual_months(st))
    if not usual.get("months"):
        return []
    now, one_off = _spent_by_category(txns, month)
    out = []
    for cat, u in (usual.get("categories") or {}).items():
        base = float(u.get("usual") or 0.0)
        if base <= 0:
            continue
        diff = round(now.get(cat, 0.0) - base, 2)
        if abs(diff) < max(MOVE_MIN, base * MOVE_SHARE):
            continue
        up = diff > 0
        line = f"{_whole(diff)} {'more' if up else 'less'} than usual"
        if up and cat in one_off:
            line += ", one-off"
        out.append({"kind": "category", "id": f"category:{cat}", "title": cat, "line": line,
                    "went": "up" if up else "down", "one_off": up and cat in one_off,
                    "tone": "rose" if up else "good", "icon": "up" if up else "down",
                    "target": {"screen": "category", "name": cat, "month": month},
                    "_size": abs(diff)})
    out.sort(key=lambda r: (-r["_size"], r["title"]))
    return out


def _rose_in(rec: dict, month: str) -> bool:
    """The first charge at the latest amount was in `month`."""
    dates, amounts = rec.get("dates") or [], rec.get("amounts") or []
    if len(dates) < 2 or len(dates) != len(amounts):
        return False
    latest = amounts[-1]
    i = len(amounts) - 1
    while i > 0 and abs(amounts[i - 1] - latest) < 0.005:
        i -= 1
    return i > 0 and dates[i][:7] == month


def _bill_changes(st, today: date, month: str) -> tuple[list[dict], list[dict]]:
    """(new subscriptions, price rises) that happened in `month`, from Worth
    a look's own detections."""
    from . import worth_a_look as wl
    ctx = wl._Ctx(st, today)
    recs = {r["key"]: r.get("rec") or {} for r in ctx.bills()}
    subs = []
    for it in wl._subscriptions(ctx):
        rec = recs.get(it["_data"]["key"]) or {}
        if (rec.get("first_seen") or "")[:7] != month:
            continue
        subs.append({"kind": "subscription", "id": it["id"], "title": f"{it['_data']['name']} is new",
                     "line": f"{_money(rec.get('amount') or 0)} {wl._EACH.get(rec.get('cadence'), 'a month')}",
                     "went": "new", "tone": "rose", "icon": "subscription",
                     "target": {"screen": "bill", "name": it["_data"]["name"], "month": month},
                     "_key": it["_data"]["key"]})
    rises = []
    for it in wl._price_rises(ctx):
        d = it["_data"]
        if not _rose_in(d.get("rec") or {}, month):
            continue
        each = wl._EACH.get(d.get("cadence") or "monthly", "a month")
        rises.append({"kind": "price_rise", "id": it["id"], "title": f"{d['name']} went up",
                      "line": f"Now {_money(d['amount'])} {each}, was {_money(d['before'])}",
                      "went": "up", "tone": "rose", "icon": "price",
                      "target": {"screen": "bill", "name": d["name"], "month": month},
                      "_key": d["key"]})
    return subs, rises


def changes(st, txns, month: str, today: date, skip_keys: set[str] = frozenset()) -> list[dict]:
    """What changed (MR-02): at most three rows. A price rise and a new
    subscription keep a place each; the biggest moves fill the rest. Shown
    moves first, then the subscription, then the price rise."""
    moves = _moves(st, txns, month)
    subs, rises = _bill_changes(st, today, month)
    subs = [r for r in subs if r["_key"] not in skip_keys][:1]
    rises = [r for r in rises if r["_key"] not in skip_keys][:1]
    room = MAX_CHANGES - len(subs) - len(rises)
    rows = moves[:max(room, 0)] + subs + rises
    return [{k: v for k, v in r.items() if not k.startswith("_")} for r in rows[:MAX_CHANGES]]


def _question(st, today: date) -> dict | None:
    """Worth a look's one open question (MR-02), the same item Home shows."""
    from . import worth_a_look as wl
    found = wl.candidates(st, today)
    data = {it["id"]: it["_data"] for it in found}
    for it in wl.items(st, today, found):
        if it["kind"] in QUESTION_KINDS and it.get("yes"):
            d = data.get(it["id"]) or {}
            return {"item": it, "name": d.get("name") or "", "key": d.get("key")}
    return None


# ── Claude's line ────────────────────────────────────────────────────────

def opted_in(st, user) -> bool:
    """Ask Pearl or Smart sorting is on (product owner: no new consent)."""
    from . import ask_api, smart_sort
    try:
        if ask_api.on_for(user):
            return True
    except Exception:                                        # noqa: BLE001
        pass
    return smart_sort.mode(st, user) == smart_sort.SMART


def _by_words(f: dict) -> str:
    share = f["by"] / f["came_in"] if f["came_in"] > 0 else 1.0
    return "just" if share < 0.02 else "a little" if share < 0.10 else "some" if share < 0.25 else "a lot"


def words(f: dict, rows: list[dict]) -> dict:
    """The facts as words, no figures: all the model is sent."""
    out_rows = []
    for r in rows:
        if r["kind"] == "category":
            out_rows.append({"category": r["title"], "went": r["went"], "one_off": r.get("one_off", False)})
        else:
            out_rows.append({"subscription": True, "went": r["went"]})
    carry = f.get("carry")
    return {"result": "under" if f["under"] else "over", "by": _by_words(f),
            "first_month": f["first_month"], "changes": out_rows,
            "carry": None if not carry else "adds" if carry > 0 else "takes off"}


def _accept(reply) -> bool:
    text = (reply.text or "").strip()
    return (0 < len(text) <= MAX_LINE and "\n" not in text and not reply.tool_calls
            and not _BANNED.search(text))


def line(st, month: str, f: dict, rows: list[dict], *, user, base, user_id,
         client=_USE_ENV, now: float | None = None) -> str | None:
    """Claude's one line for `month`, asked once and kept (MR-02). None with
    no line: not opted in, AI off, over the cap, an error, or a reply that
    breaks the rules (MR-03b)."""
    kept = _json(st, LINES_KEY)
    if month in kept:
        return kept[month].get("line")
    if not opted_in(st, user):
        return None
    from .ai import router
    # Kept before the call, so a second open while it's on its way doesn't ask again.
    kept[month] = {"line": None, "reason": "pending", "at": _now(), "prompt": PROMPT}
    st.set_setting(LINES_KEY, json.dumps(kept, sort_keys=True))
    kw = {} if client is _USE_ENV else {"client": client}
    a = router.ask(ROUTE, None, [{"role": "user", "content": json.dumps(words(f, rows), sort_keys=True)}],
                   base=base, user_id=user_id, accept=_accept, now=now, **kw)
    kept = _json(st, LINES_KEY)
    if a.fall_back and a.reason in _NOT_KEPT:
        kept.pop(month, None)
        st.set_setting(LINES_KEY, json.dumps(kept, sort_keys=True))
        return None
    said = " ".join(a.text.split()) if a.ok else None
    if said and said[-1] not in ".":
        said += "."
    kept[month] = {"line": said, "reason": a.reason, "at": _now(), "prompt": PROMPT}
    st.set_setting(LINES_KEY, json.dumps(kept, sort_keys=True))
    return said


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ── What the app draws ───────────────────────────────────────────────────

def dismissed(st, month: str) -> bool:
    return month in _json(st, DISMISSED_KEY)


def card(st, today: date) -> dict | None:
    """Home's card (MR-01), the 1st to the 7th, until ✕ or Done."""
    if today.day > CARD_DAYS:
        return None
    month = review_month(today)
    if dismissed(st, month):
        return None
    f = facts(st, st.all_transactions(), month, today)
    if f is None:
        return None
    return {"month": month, "name": _name(month), "next_name": _name(_next(month)),
            "under": f["under"], "by": f["by"], "carry": f["carry"]}


def page(st, month: str, today: date, *, user=None, base=None, user_id=None,
         client=_USE_ENV) -> dict | None:
    txns = st.all_transactions()
    f = facts(st, txns, month, today)
    if f is None:
        return None
    current = month == review_month(today)
    ask = _question(st, today) if current else None
    skip = {ask["key"]} if ask and ask["item"]["kind"] == "price_rise" and ask.get("key") else set()
    rows = [] if f["first_month"] else changes(st, txns, month, today, skip)
    if current and base is not None:
        said = line(st, month, f, rows, user=user, base=base, user_id=user_id, client=client)
    else:
        said = _json(st, LINES_KEY).get(month, {}).get("line")
    return {
        "month": month, "name": _name(month), "next_name": _name(_next(month)),
        "first_month": f["first_month"], "since": f["since"],
        "came_in": f["came_in"], "spent": f["spent"], "saved": f["saved"],
        "under": f["under"], "by": f["by"], "share": f["share"], "allowance": f["allowance"],
        # What the month before left, already in Into <next>: "Plus $X over from October".
        "carried_in": (None if f["carried_in"] is None
                       else {"amount": f["carried_in"], "from": f["carried_from"]}),
        # Tapping it opens How it adds up, which is this month's: only on
        # the review of last month.
        "carry": None if f["carry"] is None else {"amount": f["carry"], "opens": current},
        "changes": rows,
        "worth": ({"item": ask["item"], "name": ask["name"]} if ask else None),
        "line": said, "current": current,
    }


def months(st, today: date) -> list[dict]:
    """Every closed month with a review, newest first (MR-04d)."""
    txns = st.all_transactions()
    if not txns:
        return []
    first = min(t.date[:7] for t in txns)
    out = []
    m = review_month(today)
    while m >= first and len(out) < MAX_MONTHS:
        f = facts(st, txns, m, today, carry=False)
        if f is not None:
            out.append({"month": m, "name": _name(m), "under": f["under"], "by": f["by"]})
        m = _prev(m)
    return out


# ── The endpoints ────────────────────────────────────────────────────────

_MONTH = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


def _today() -> date:
    return date.fromisoformat(core._today_iso())


def _account():
    """(the signed-in user or None, the id the gateway's caps are kept by)."""
    user = g.get("user")
    return user, (user.id if user is not None else None)


@bp.get("/month-review")
def month_review_card():
    return jsonify({"card": card(store(), _today())})


@bp.get("/month-review/months")
def month_review_months():
    return jsonify({"months": months(store(), _today())})


@bp.get("/month-review/<month>")
def month_review_page(month: str):
    if not _MONTH.match(month):
        return jsonify({"error": "Which month?"}), 400
    user, user_id = _account()
    got = page(store(), month, _today(), user=user, base=current_app.config["STORE"],
               user_id=user_id)
    if got is None:
        return jsonify({"error": "There’s no review for that month."}), 404
    return jsonify(got)


@bp.post("/month-review/<month>/dismiss")
def month_review_dismiss(month: str):
    """✕ on the card or Done on the page (MR-04a, MR-04c): the card goes."""
    if not _MONTH.match(month):
        return jsonify({"error": "Which month?"}), 400
    body = request.get_json(silent=True)
    how = (body or {}).get("how") if isinstance(body, dict) else None
    st = store()
    kept = _json(st, DISMISSED_KEY)
    kept.setdefault(month, {"how": how if how in ("close", "done") else "done",
                            "on": _today().isoformat()})
    st.set_setting(DISMISSED_KEY, json.dumps(kept, sort_keys=True))
    return jsonify({"ok": True, "card": card(st, _today())})


@bp.post("/month-review/<month>/undismiss")
def month_review_undismiss(month: str):
    """Undo on the ✕ toast: the card comes back."""
    if not _MONTH.match(month):
        return jsonify({"error": "Which month?"}), 400
    st = store()
    kept = _json(st, DISMISSED_KEY)
    kept.pop(month, None)
    st.set_setting(DISMISSED_KEY, json.dumps(kept, sort_keys=True))
    return jsonify({"ok": True, "card": card(st, _today())})

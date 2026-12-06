"""HTTP API.

Every route is read-only against your local SQLite file except the import,
category and budget endpoints. Nothing here reaches the network apart from the
optional Claude call on the Savings tab and a Plaid sync you configure.
"""

from __future__ import annotations

from datetime import timedelta
from collections.abc import Mapping

import json

from flask import Blueprint, current_app, g, has_request_context, jsonify, request

from .analytics import (
    share_amount,
    spend_amount,
    summary as build_summary,
)
from .categorize import CATEGORIES, TRAVEL_BANK_CATEGORIES, is_spend_category
from .db import storage_mode
from .insights import detect_recurring, recurring_summary
from .categorize import apply_categories, group_of
from .dedupe import split_new
from . import manual, spend_plan
from .store import Store

bp = Blueprint("api", __name__, url_prefix="/api")


def store() -> Store:
    """The signed-in account's ledger, or the only one when nobody signs in."""
    from flask import g
    user = g.get("user")
    if user is None:
        return current_app.config["STORE"]
    return current_app.config["STORE_FOR"](user)


def _txns():
    return store().all_transactions()


# ── Meta ─────────────────────────────────────────────────────────────────────

@bp.get("/health")
def health():
    # `storage` says how durable this instance's ledger is: on a serverless
    # instance with no database, it lasts only until the instance is recycled.
    return jsonify({
        "ok": True,
        "transactions": len(_txns()),
        "storage": storage_mode(),
    })


@bp.get("/categories")
def categories():
    from collections import Counter
    from .marks import hidden_categories
    hidden = hidden_categories(store())
    # G1-WhatWasThis-r (T-04n): how often she has used each, so What was
    # this? can lead with her four likeliest. Hers, never a fixed list.
    uses = Counter(t.category for t in store().all_transactions() if t.category)
    return jsonify({
        "categories": [
            # The group (Essentials, Lifestyle…) is what Change category
            # (R-02) lays its chips out by. `hidden` is a category she never
            # uses (Profile › Categories and rules): out of the pickers, but
            # still a category wherever it already is.
            {"name": name, "group": group_of(name), "hidden": name in hidden, "uses": uses.get(name, 0), **meta}
            for name, meta in CATEGORIES.items()
        ],
        "overrides": store().overrides(),
        "hidden": sorted(hidden),
    })


# ── Transactions ─────────────────────────────────────────────────────────────

# The Category filter's "Not sure" option.
UNSURE_FILTER = "__unsure__"
# Rows you left out, wherever they are.
EXCLUDED_FILTER = "__excluded__"


@bp.get("/transactions")
def transactions():
    from .categorize import is_unsure
    limit = min(int(request.args.get("limit", 200)), 1000)
    offset = int(request.args.get("offset", 0))
    category = request.args.get("category")
    excluded_only = category == EXCLUDED_FILTER
    unsure_only = category == UNSURE_FILTER or excluded_only
    txns, total = store().query_transactions(
        month=request.args.get("month"),
        category=None if unsure_only else category,
        account_id=request.args.get("account"),
        search=request.args.get("q"),
        start=request.args.get("start"),
        end=request.args.get("end"),
        limit=100000 if unsure_only else limit,
        offset=0 if unsure_only else offset,
    )
    if unsure_only:
        # Categories Plaid itself wasn't sure of: worth a second look.
        txns = [t for t in txns if (t.excluded if excluded_only else is_unsure(t))]
        total = len(txns)
        txns = txns[offset:offset + limit]
    rows = []
    for t in txns:
        row = t.to_dict()
        row["logo"] = (t.raw or {}).get("logo_url") or ""
        row["unsure"] = is_unsure(t)
        rows.append(row)
    # Money that paid back a charge says which one, so the row can read
    # "paid back · Uber Eats $80" without the page looking it up.
    charges = {}
    for row in rows:
        cid = row.get("repays")
        if cid:
            if cid not in charges:
                charges[cid] = store().get_transaction(cid)
            c = charges[cid]
            row["repays_merchant"] = c.merchant if c else ""
            row["repays_amount"] = c.amount if c else None
    return jsonify({
        "transactions": rows,
        "total": total,
    })


def _txlist_rows(st, excluded: bool = False, joint: bool = False, everything: bool = False,
                 only: str | set | None = None, folded: bool = False):
    """Every row of yours, described for the transactions list — or, with
    `excluded`, only the rows you left out; with `joint`, only the rows on a
    joint account that are someone else's."""
    from datetime import date as _date
    from . import kinds, marks, txlist
    txns = st.all_transactions()
    ctx = txlist.Context(txns, st.confirmed_categories(), st.notes(),
                         {b.id: b.name for b in st.piggy_banks()}, splits=st.splits(),
                         kinds=kinds.kind_map(st, txns, _date.fromisoformat(_today_iso())),
                         tags=st.tags(), saved_to=st.saved_to(), refunds=st.refunds(),
                         payback_kinds=st.payback_kinds(), names=st.merchant_names(),
                         accounts=marks.account_labels(st), payer=st.payback_people(),
                         recurring=st.recurring_transfers())
    if everything:
        rows = txlist.visible(txns) + txlist.left_out(txns) + txlist.theirs(txns)
    elif excluded:
        rows = txlist.left_out(txns)
    elif joint:
        rows = txlist.theirs(txns)
    else:
        # `folded` (2026-11-23): the list's rows, a payback-only deposit
        # standing in for its parts.
        rows = txlist.listed(txns) if folded else txlist.visible(txns)
    from . import trips as _trips
    in_trip = _trips.trip_of(st)

    def _with_trip(t, r):
        # TR-05 / TR-06: which trip a row is in ("Shopping · Trip to Montréal").
        trip = in_trip.get(t.fingerprint)
        if trip is not None:
            # G7-TripMore TR-06: "Mar 4–9 · 23 transactions".
            r["trip"] = {"id": trip["id"], "name": trip["name"], "start": trip["start"], "end": trip["end"],
                         "count": len(trip.get("ids") or [])}
        return r
    if only is not None:
        # One transaction's page (2026-11-08), or the rows a write touched:
        # describing every row to show one was most of the time it took to
        # open. The rest are described when asked for (the other end of a
        # transfer).
        wanted = {only} if isinstance(only, str) else set(only)
        return [(t, _Lazy(t, ctx) if t.fingerprint not in wanted
                 else _with_trip(t, txlist.describe(t, ctx))) for t in rows]
    return [(t, _with_trip(t, txlist.describe(t, ctx))) for t in rows]


def _splitting(t, split: dict, txns, payer) -> dict:
    """Who a split charge is with, and what each owes (S-04).

    JOINT-B (S-04j): `base` is what was split, her part of a joint
    purchase, with `joint` saying who else is on the account and the
    words for the row (`label`). SPLIT-C (S-04u, S-46c): `still` is what
    a Not sure yet split still costs her, `closed_at` when she said That's
    everything."""
    from . import splits as sp
    mine: dict = {}
    # Decision 6: a refund on it is shared the way the purchase is.
    # people_status shrinks each person's row by this; "Your share" shrinks
    # the same way, or $60.00 sat beside Priya's $45.00 on a $120.00 purchase
    # with $30.00 back (2026-11-17 acceptance).
    back = getattr(t, "refunded", 0.0) or 0.0
    factor = max(1.0 - back / t.amount, 0.0) if t.amount > 0 and back else 1.0
    out = {
        "mode": split["mode"], "watch": split["watch"],
        "you": round((t.my_share if t.my_share is not None else t.amount) * factor, 2),
        "people": sp.people_status(t, split, txns, payer, mine=mine),
        # SPLIT-22b (S-05u): paybacks here credited to no one yet.
        "uncredited": sp.uncredited_rows(t, split, txns, payer),
        "base": sp.split_base(t),
        "closed_at": split.get("closed_at"),
        # TEST-18 (THL-303): is she in it ("I had some too")?
        "me": split.get("me", True),
    }
    # TEST-18b (S-48e): what of each payer's money she called a gift, so
    # their ••• can offer to change it.
    from .parts_api import extra_gift
    for person in out["people"]:
        gift = extra_gift(store(), t.fingerprint, person["name"]) if person.get("paid") else 0.0
        if gift >= 0.005:
            person["gift"] = round(gift, 2)
    if mine.get("ids"):
        # TEST-31 (S-04w, S-04w2): her own share, reimbursed. `reimbursed`
        # is what work paid of it, `on` the day; `stays` what's still hers.
        # S-40w's REIMBURSED BY rows come from `links` (unlink.add_links).
        paid = round(min(mine["paid"], mine["amount"]), 2)
        # TEST-31 Money back (S-04m): "refund" when shop refunds covered it,
        # so her row says Refunded; "reimbursement" for work.
        kinds = store().payback_kinds()
        kind = "refund" if all(kinds.get(i) == "refund_share" for i in mine["ids"]) else "reimbursement"
        out["mine"] = {"amount": mine["amount"], "reimbursed": paid, "on": mine["on"], "kind": kind,
                       "stays": round(max(mine["amount"] - paid, 0.0), 2), "ids": mine["ids"]}
    if split["mode"] == sp.UNSURE:
        out["still"] = sp.still_yours(t)
        out["paid"] = round(t.unsure_paid or 0.0, 2)
    if t.joint:
        out["joint"] = {"label": t.joint, "people": list(t.joint_people or []),
                        "share": t.joint_split if t.joint_split is not None else t.joint_share,
                        "part": sp.split_base(t), "theirs": round(t.amount - sp.split_base(t), 2)}
    return out


def _income_facts(t, pays: list) -> dict:
    """THL-198: what kind of income it is, and the regular pay it is, when
    its payer is one of hers in Income and bills."""
    from . import income_bills as ib
    payer_name = ib.clean_name(t.merchant)
    pay = next((p for p in pays if payer_name and p.get("payer") == payer_name), None)
    return {"income_type": t.income_type,
            "regular_pay": ({k: pay.get(k) for k in ("id", "name", "amount", "cadence", "next")}
                            if pay else None)}


def _income_rule(t, kind_rules: dict) -> dict:
    """What Always needs on income (2026-11-08): who the payer is, if anyone
    can be named, and whether Always is on for them."""
    from .pay_rules import key_of
    found = key_of(t)
    return {"payer": found[1] if found else None,
            "on": bool(found and found[0] in kind_rules)}


def _with_rules(st, rows) -> list[dict]:
    """Each row with what its Always switch needs (2026-11-08): whether a rule
    could match the merchant, whether she sorts it more than one way, and
    whether a rule is there already. The page has them as it opens, instead
    of the switch appearing a moment later (GET /transactions/<id>/cases)."""
    from .categorize import is_generic_transfer_name, merchant_key
    from .review import mixed_merchants
    txns = st.all_transactions()
    mixed = mixed_merchants(txns, st.confirmed_categories())
    rules = st.overrides()
    # A split's people too, so they're on the page as it opens (2026-11-08).
    splits = st.splits()
    payer = st.payback_people() if any(t.fingerprint in splits for t, _ in rows) else {}
    kind_rules = pays = None
    out = []
    for t, r in rows:
        if t.amount < 0:
            if kind_rules is None:
                from . import income_bills as ib
                from . import income_kind_rules
                kind_rules = income_kind_rules.rules(st)
                pays = ib.load(st)["pays"]
            # Its kind and regular pay too (2026-11-08): the page opened on
            # "Income" and turned into "Salary" when its own answer came.
            r = {**r, "income_rule": _income_rule(t, kind_rules), **_income_facts(t, pays)}
        split = splits.get(t.fingerprint)
        if split and t.amount > 0:
            r = {**r, "splitting": _splitting(t, split, txns, payer)}
        out.append({**r, "rule": {
            "learnable": not is_generic_transfer_name(t.merchant),
            "why": _no_rule_why(t),
            "mixed": merchant_key(t.merchant or "") in mixed,
            "has_rule": " ".join((t.merchant or "").lower().split()) in rules}})
    return out


def _no_rule_why(t) -> str | None:
    """Why no rule can be made, when the page can say it truthfully:
    "common" for a name every transfer shares ("Interac e-Transfer"). Not for
    an e-Transfer the page shows by a person's name (REFRESH-17)."""
    from .categorize import is_generic_transfer_name
    from .etransfers import party
    if not is_generic_transfer_name(t.merchant) or (party(t) or {}).get("name"):
        return None
    return "common"


class _Lazy(Mapping):
    """A row described only if something reads it. A whole mapping, so
    `{**row}` works too (2026-11-25: `own_arrival` copied the other end of
    a transfer into a joint account, and the page wouldn't open)."""

    def __init__(self, t, ctx):
        self._t, self._ctx, self._r = t, ctx, None

    def _row(self) -> dict:
        if self._r is None:
            from . import txlist
            self._r = txlist.describe(self._t, self._ctx)
        return self._r

    def get(self, *a):
        return self._row().get(*a)

    def __getitem__(self, key):
        return self._row()[key]

    def __iter__(self):
        return iter(self._row())

    def __len__(self):
        return len(self._row())


def _needs_a_look(st):
    """What Needs a look asks about, and how a row says so.

    Needs a look is the review's own set (2026-10-22), whatever the month, so
    the filter shows the same number as the badge; a dashed chip only ever
    marks one of them; and money in it's still asking about is "Not sorted
    yet", not a Transfer. The list and the detail mark rows the same way, so
    opening one never changes what it says (2026-11-02)."""
    from . import txlist
    from .review import for_store, ids_in
    rev = for_store(st)
    looking = ids_in(rev)
    asking = {it["txn"]["id"]: it for it in rev.get("money_in") or []}
    asking_in = set(asking)

    def mark(r: dict) -> dict:
        r = txlist.still_asking(r, asking_in)
        if r.get("suggested") and r["id"] not in looking:
            r = {**r, "suggested": False, "chip": {**(r.get("chip") or {}), "suggested": False}}
        it = asking.get(r["id"])
        if it is not None:
            # PQ-03p on the row itself (2026-11-20): the deposit's page opened
            # as a plain "Not sorted yet" card and turned into "Paying you
            # back for Añejo?" when its own call came back. The review has
            # already worked the question out (payback_question.annotate);
            # the key is there, null or not, so the phone needn't ask again.
            r = {**r, "payback_question": it.get("payback")}
        return r
    return looking, mark


# The release month of the Leftover carry (product owner, 2026-11-29): no
# history from before it piles in. October 2026, so November, the launch
# month, gets October's own Leftover (pay that landed on Oct 30 among it).
# A new user starts from her own first month instead, when that is later.
CARRY_RELEASE_MONTH = "2026-10"


def _carry_from(st, first: str) -> str:
    """The month the Leftover starts carrying from, kept in the "carry_from"
    setting so it doesn't shift as history comes in: the later of the
    release month and her first month. Start over clears it, so it starts
    afresh from the history that comes back."""
    kept = st.setting("carry_from")
    if kept:
        return str(kept)
    start = max(CARRY_RELEASE_MONTH, first)
    # Not while a bank's history is still coming in (after Start over or a
    # new link): her first month isn't known yet.
    if st.setting(st.HISTORY_PENDING_KEY) not in (None, "", "{}") and st.plaid_history_pending():
        return start
    try:
        from flask import after_this_request, g, has_request_context
    except ImportError:                                           # pragma: no cover
        has_request_context = lambda: False                       # noqa: E731
    if not has_request_context():
        st.set_setting("carry_from", start)
        return start
    # Kept once the answer is ready: a write now would make the rest of
    # this request work everything out again.
    if not g.get("_carry_from_kept"):
        g._carry_from_kept = True

        @after_this_request
        def _keep(response):
            if not st.setting("carry_from"):
                st.set_setting("carry_from", start)
            return response
    return start


def _month_results(st, txns) -> dict[str, dict]:
    """Each month's result, the one Leftover the month picker and Home's
    From last month share (2026-11-28): {month: {income, spent, saved,
    left, carries}}, oldest first and every month from her first, empty
    ones too.

    left = came in - spent (bills among it) - moved to savings. From the
    carry's start month (`_carry_from`, 2026-11-29) on, it adds what the
    month before left, so a surplus or a deficit keeps running; `carries`
    says so. Months before it are their own result, and the start month
    carries nothing in. Money already moved to savings is out of it, and pay
    that came early counts in the month it landed, once."""
    from .memo import remember_for
    return remember_for(txns, ("month_results", st.path, st.url, st.schema),
                        lambda: _compute_month_results(st, txns))


def _compute_month_results(st, txns) -> dict[str, dict]:
    from . import txlist
    rows = _txlist_rows(st)
    seen = sorted({t.date[:7] for t, _ in rows})
    out: dict[str, dict] = {}
    if not seen:
        return out
    start = _carry_from(st, seen[0])
    m, carry = seen[0], 0.0
    while m <= seen[-1]:
        tot = txlist.totals(txlist.select(rows, month=m))
        saved = round(_invested_in(txns, m), 2)
        # This year (2026-12-06): the carry starts afresh each January.
        carries_in = m > start and not m.endswith("-01")
        left = round(tot["income"] - tot["spent"] - saved + (carry if carries_in else 0.0), 2)
        out[m] = {"income": tot["income"], "spent": tot["spent"], "saved": saved, "left": left,
                  "rows": tot["count"], "carries": m >= start}
        carry = left
        y, mo = int(m[:4]), int(m[5:7])
        m = f"{y + mo // 12}-{mo % 12 + 1:02d}"
    return out


@bp.get("/transactions/months")
def transactions_months():
    """T-47 Choose a month (G1-Months, TEST-41): each month's result in one
    call, the same numbers as the month card: Came in, Spent and Saved, and
    Leftover = came in - spent - saved (negative is Over).

    This month, once Home has an Allowance, `left` is Home's Left (the tap
    audit, 2026-11-26: the picker said "Leftover $1,851 so far" beside the
    tab's "Left $7,622"): what the Allowance has left, negative when over,
    with `allowance: true`. Past months are `_month_results`: came in -
    spent - saved, plus what the month before left (2026-11-28), the same
    Leftover Home carries into the next month as From last month."""
    from datetime import date as _date
    st = store()
    every = st.all_transactions()
    results = _month_results(st, every)
    months = sorted((m for m, r in results.items() if r["rows"]), reverse=True)[:24]
    today = _date.fromisoformat(_today_iso())
    sts = _home_sts(st, every, today)
    out = []
    for m in months:
        row = {**{k: v for k, v in results[m].items() if k not in ("rows", "carries")},
               "month": m, "allowance": False}
        if sts.get("period") == "month":
            # This month (2026-12-06): each month on its own, nothing carried.
            row["left"] = round(row["income"] - row["spent"] - row["saved"], 2)
        if m == sts.get("month") and sts.get("state") in ("ok", "over"):
            row["left"] = (-sts["over_by"] if sts["state"] == "over"
                           else sts.get("shown") if sts.get("shown") is not None else sts["amount"])
            row["allowance"] = True
        out.append(row)
    return jsonify({"months": out})


@bp.get("/transactions/list")
def transactions_list():
    """The transactions list (THL-122): one page of rows and the totals above.

    Filters combine: month (YYYY-MM), account, group (essentials, lifestyle,
    income, savings, transfer) or category, counts (spending | income | none)
    and q, which searches merchant, description, your note and amount.
    excluded=1 lists the rows you left out instead, and joint=1 the rows on a
    joint account that are someone else's; recurring=1 keeps only the
    subscriptions' charges. The totals cover every
    matching row, not just the page.
    """
    from . import txlist
    from .categorize import CATEGORY_GROUPS
    a = request.args
    group = (a.get("group") or "").lower() or None
    if group and group not in CATEGORY_GROUPS and group not in ("fixed", "variable"):
        return jsonify({"error": "Unknown group."}), 400
    try:
        limit = max(1, min(int(a.get("limit", txlist.PAGE)), 1000))
        offset = max(0, int(a.get("offset", 0)))
    except ValueError:
        return jsonify({"error": "limit and offset are numbers."}), 400
    month = a.get("month") or None
    counts = a.get("counts") or None
    if counts not in (None, "spending", "income", "none"):
        return jsonify({"error": "counts is spending, income or none."}), 400
    # CF-SCROLL: a card chip (Spent, Came in, Saved · a month) lists exactly
    # the rows the card's figure adds up, each with its `card_amount`.
    kind = a.get("kind") or None
    if kind is not None and kind not in txlist.CARD_KINDS:
        return jsonify({"error": "kind is spent, income or saved."}), 400

    def _amount(key):
        raw = a.get(key)
        if raw in (None, ""):
            return None
        try:
            return round(abs(float(raw)), 2)
        except ValueError:
            return None

    filters = {"month": month, "account": a.get("account") or None, "group": group,
               "category": a.get("category") or None, "counts": counts,
               "q": a.get("q") or None, "tag": a.get("tag") or None,
               "merchant": a.get("merchant") or None,
               "amount_min": _amount("amount_min"), "amount_max": _amount("amount_max"),
               "pending": a.get("pending") in ("1", "true"),
               "look": a.get("look") in ("1", "true"),
               "day": a.get("day") or None,
               "first": a.get("first") or None, "last": a.get("last") or None}
    st = store()
    rows = _txlist_rows(st, folded=True, excluded=a.get("excluded") in ("1", "true"),
                        joint=a.get("joint") in ("1", "true"))
    # "Priya owes you $194.20 for 2 purchases" (WW-01), and the rows behind it.
    owed = txlist.owed([t for t, _ in rows], st.splits(), st.payback_people())
    if a.get("owed") in ("1", "true"):
        filters["ids"] = set(owed["ids"]) if owed else set()
    if a.get("recurring") in ("1", "true"):
        # "Review subscriptions" (THL-63, R3): the subscriptions' charges only.
        from datetime import date as _date
        from .recommendations import subscription_records
        charges = {(r["merchant"], d)
                   for r in subscription_records([t for t, _ in rows],
                                                 _date.fromisoformat(_today_iso()))
                   for d in r["dates"]}
        rows = [(t, r) for t, r in rows if (t.merchant, t.date[:10]) in charges]
    looking, mark = _needs_a_look(st)
    rows = [(t, mark(r)) for t, r in rows]
    if filters["look"]:
        filters["ids"] = looking if "ids" not in filters else (filters["ids"] & looking)
        filters["look"] = False
        for k in ("month", "day", "first", "last"):
            filters[k] = None
    chosen = txlist.select(rows, **filters)
    # The month's cards stay the month's when Spent or Came in filters the
    # list (2026-10-26): what counts is a view of the rows, not of the totals.
    whole = txlist.select(rows, **{**filters, "counts": None}) if filters.get("counts") else chosen
    # A transfer between two of her accounts is one line, not two (2026-10-22).
    from .transfers import transfer_pairs
    pairs = transfer_pairs(st.all_transactions(), today=_today_iso())
    merged: list = []
    if kind:
        # Each row the figure counts, on its own line (no transfer merging,
        # so none of them is hidden in another's line), with its part. Every
        # row Saved counts is listed: it is never left out or someone else's
        # (analytics.saved_part), so it is always one of `txlist.visible`.
        chosen = [(t, {**r, "card_amount": round(part, 2)}) for t, r in chosen
                  for part in [txlist.card_part(t, r, kind)] if part is not None]
        every = chosen
    else:
        every = chosen      # the totals keep both ends: money moved, nothing counted
        chosen = txlist.collapse_transfers(chosen, pairs, merged)
    filters.pop("ids", None)
    on_page = {t.fingerprint for t, _ in chosen[offset:offset + limit]}
    by = a.get("by") or "day"
    if by not in ("day", "merchant", "category"):
        return jsonify({"error": "by is day, merchant or category."}), 400
    out = {
        "transactions": _with_rules(st, chosen[offset:offset + limit]) if by == "day" else [],
        # The arrivals merged into those lines (2026-11-15), for a filter on
        # the phone that keeps the arrival's end and not the line's.
        "merged": (_with_rules(st, [(t, r) for t, r in merged if r["merged_into"] in on_page])
                   if by == "day" else []),
        "owed": owed,
        "total": len(chosen),
        "totals": txlist.totals(every),
        # T-01r (TEST-05): Spent / Saved / Leftover under the month's bar.
        "month_totals": {**txlist.totals(whole),
                         **({"saved": round(_invested_in(st.all_transactions(), month), 2)} if month else {}),
                         # T-01r3 (TEST-05): before this month's pay is in.
                         **({"pay": _pay_to_come(st)} if month and month[:7] == _today_iso()[:7] else {})},
        # ALT-04: the Outflows and Inflows cards.
        "flows": txlist.flows(rows, filters, _date_today()),
        "focus": txlist.focus(rows, month=month, account=filters["account"],
                              group=group, category=filters["category"],
                              tag=filters["tag"], merchant=filters["merchant"]),
        # Copies waiting for "Is this the same purchase?" (THL-165 D-01).
        "duplicates": sum(1 for _, r in rows
                          if (r.get("duplicate") or {}).get("state") == "pending"),
        "groups": CATEGORY_GROUPS,
        "kinds": {"fixed": "Fixed", "variable": "Variable"},
        # Her tags, for the filter (every row, not just the month's), with
        # what each comes to (VF-02).
        "tags": [g["tag"] for g in txlist.tag_totals(rows)],
        "tag_totals": txlist.tag_totals(rows),
        "by": by,
    }
    # By merchant or by category (VF-01): the rows under headers, the whole
    # selection (capped), so "I didn't know I spent that much at X" shows up.
    if by != "day":
        out["groups_of"] = txlist.grouped(chosen[:500], by)
    return jsonify(out)


@bp.get("/transactions/<txn_id>")
def transaction_detail(txn_id: str):
    """One row as the list describes it, for the detail panel — with, for a
    split charge, who owes what (S-04), and for money in, the split it
    probably pays back and the others it could (S-02, S-03)."""
    from . import splits as sp
    st = store()
    rows = _txlist_rows(st, everything=True, only=txn_id)
    for t, r in rows:
        if t.fingerprint != txn_id:
            continue
        # Each row once (JOINT-B): a row on a joint account that's someone
        # else's is both listed and "theirs", and a payback twice over
        # would count twice on the split card.
        txns = list({x.fingerprint: x for x, _ in rows}.values())
        splits, payer = st.splits(), st.payback_people()
        r = dict(_needs_a_look(st)[1](r))
        # THL-291: a deposit split into parts, or a part of one.
        from . import parts as dp
        if st.parts().get(txn_id):
            r["parts"] = dp.listed(st, txn_id)
        part_of = (t.raw or {}).get("part_of")
        if part_of:
            whole = st.get_transaction(part_of)
            r["part_of"] = ({"id": part_of, "amount": round(-whole.amount, 2), "date": whole.date[:10],
                             "parts": dp.listed(st, part_of)} if whole else None)
            r["left_to_sort"] = t.excluded == dp.REST
        if t.amount < 0:
            from . import income_kind_rules
            r["income_rule"] = _income_rule(t, income_kind_rules.rules(st))
            # THL-198: what kind of income it is, and the regular pay it is,
            # when its payer is one of hers in Income and bills.
            from . import income_bills as ib
            r.update(_income_facts(t, ib.load(st)["pays"]))
        # U-03: when it was left out, and a usual month of its group.
        from .transactions_extras_api import one_off_line
        r["one_off_line"] = one_off_line(st, txns, t)
        split = splits.get(txn_id)
        if split and t.amount > 0:
            r["splitting"] = _splitting(t, split, txns, payer)
        if t.amount > 0:
            # `paid`: how much of each went to this charge (S-26: $228 of $600),
            # including one that paid it as its second or third (SPLIT-25).
            # `link`: what S-05o and the Unlink? sheet say about it.
            from . import unlink as ul
            by_id = {x.fingerprint: x for x in txns}
            kinds, stored = st.payback_kinds(), st.parts()
            r["repaid_by"] = [dict(_txn_brief(x), person=payer.get(x.fingerprint),
                                   paid=round(x.part_for(txn_id), 2),
                                   link=ul.inflow_link(st, t, x, payer.get(x.fingerprint), by_id, kinds, stored))
                              for x in sorted(txns, key=lambda x: x.date) if txn_id in x.repays_all]
            if r.get("refunded_by"):
                r["refunded_by"] = [dict(f, link=ul.refund_link(t, by_id[f["id"]])) if f.get("id") in by_id
                                    else f for f in r["refunded_by"]]
            if r.get("splitting"):
                # S-05v: every PAID BACK row on the split card opens S-05o.
                ul.add_links(st, t, r["splitting"], txns, payer)
        # The other end of a transfer between her accounts (2026-10-22).
        from .transfers import transfer_pairs
        from .txlist import _is_card_payment as txlist_card_payment
        pairs = transfer_pairs(st.all_transactions(), today=_today_iso())
        back = {arr: out for out, arr in pairs.items()}
        other_id = pairs.get(txn_id) or back.get(txn_id)
        other = next((x for x, xr in rows if x.fingerprint == other_id), None) if other_id else None
        if other is not None:
            orow = next(xr for x, xr in rows if x.fingerprint == other_id)
            if txn_id in back:
                # Her own money arriving in a joint account reads as the
                # transfer it is, not "Whose?" (2026-11-22).
                from .txlist import own_arrival
                r.update(own_arrival(t, r))
            r["transfer"] = {"from": r.get("account", "") if txn_id in pairs else orow.get("account", ""),
                             "to": orow.get("account", "") if txn_id in pairs else r.get("account", ""),
                             "other_id": other_id, "other_date": other.date[:10]}
            if txn_id in pairs:
                # The first leg of a chain says where the money ended up and
                # what it passed through (2026-11-22).
                from .txlist import chain_line, chains
                legs = chains(rows, pairs).get(txn_id)
                if legs:
                    r["transfer"].update(chain_line({x.fingerprint: (x, xr) for x, xr in rows}, legs))
            if (r.get("chip") or {}).get("label") == "Transfer" and not txlist_card_payment(t):
                r["note"] = "Transfer between your accounts · not counted"
            if txn_id in back and txn_id not in pairs:
                # Paybacks 2 (TP-01, TP-05): on the money in, who on the joint
                # account it came from could have paid her back; between two
                # accounts only hers, why there's no Paid back.
                from .joint import payback_offer
                offer = payback_offer(t, other)
                if offer:
                    r["transfer"]["joint"] = {"people": offer["people"], "account": offer["account"]}
                elif not t.joint and not other.joint:
                    r["transfer"]["mine_only"] = True
        if t.unpaired:
            # A leg she took apart from its line (2026-11-22).
            r["unpaired"] = True
        if t.transfer_link:
            # Link transfers (2026-11-22): the other legs she linked this with.
            r["links"] = [_leg_brief(x) for x in txns
                          if x.transfer_link == t.transfer_link and x.fingerprint != txn_id]
        if r.get("recurring"):
            # The rule that sorted it (2026-11-24): the page's Recurring row
            # and its sheet ("Every month, around the 1st", "Into savings ·
            # 3 so far, since September").
            from . import recurring_transfers as _rt
            rule = next((x for x in st.recurring_transfers() if x["id"] == r["recurring"]), None)
            if rule is not None:
                pays = _rt.paydays(txns) if rule["cadence"] == "payday" else []
                days = sorted(x.date[:10] for x in txns if _rt.matches(x, rule, pays))
                when = _rt.when_words(rule["cadence"], _rt._d(rule["anchor"]))
                r["recurring_rule"] = {"id": rule["id"], "when": when[:1].upper() + when[1:],
                                       "category": rule["category"], "count": len(days),
                                       "first": days[0] if days else None}
        if t.amount < 0:
            # TP-04: money in that a joint account's other owner paid her back with.
            from .joint import payback_of
            jp = payback_of(st, txn_id)
            out = st.get_transaction(jp[0]) if jp else None
            if out is not None:
                r["joint_payback"] = {"person": jp[1]["person"], "out_id": out.fingerprint,
                                      "account": (out.account_label or "Joint").replace("••", "··"),
                                      "into": (t.account_label or "").replace("••", "··")}
        if t.repays:
            charge = next((x for x in txns if x.fingerprint == t.repays), None)
            if charge is not None:
                # TEST-31 (T-41w): `paid`, what this put toward it ("Your
                # share · $60.00" when the person is "me").
                # T-41w: `kind`, how she answered it ("reimbursement" for Work
                # paying me back; none for a friend's payback).
                r["repays_charge"] = dict(_txn_brief(charge),
                                          person=payer.get(txn_id),
                                          paid=round(t.part_for(charge.fingerprint), 2),
                                          kind=st.payback_kinds().get(txn_id))
                # A split purchase shows its split (2026-11-08): whose share
                # this paid, beside everyone else's, not the whole charge.
                split = splits.get(charge.fingerprint)
                if split and charge.amount > 0:
                    r["repays_charge"]["split"] = _splitting(charge, split, txns, payer)
                    # PB-41o (REFRESH-18): what of it is over their share.
                    from .over_under import over_of
                    over = over_of(charge, split, t, txns, payer)
                    if over:
                        r["repays_charge"]["over"] = over
                    # S-34kr1o: Unlink from here says what they owe again: the
                    # share, never what was over it, with a let go back.
                    who = _credited(st, charge, t, txns)
                    if who and who not in sp.SELF and not (t.raw or {}).get("part_of"):
                        from . import unlink as ul
                        r["repays_charge"]["link"] = ul.inflow_link(
                            st, charge, t, who, {x.fingerprint: x for x in txns},
                            st.payback_kinds(), st.parts())
                if payer.get(txn_id) in sp.SELF:
                    # TEST-31 (T-41w): Unlink opens the same sheet as from the
                    # split card (S-34kr7, "Unlink? Work paying me back").
                    from . import unlink as ul
                    by_id = {x.fingerprint: x for x in txns}
                    r["repays_charge"]["link"] = ul.inflow_link(st, charge, t, None, by_id,
                                                                st.payback_kinds(), st.parts())
        elif t.amount < 0 and not t.excluded:
            options, by_name = sp.for_inflow(t, txns, splits, payer)
            r["repayment"] = {"suggestion": sp.suggest(t, txns, splits, payer),
                              "splits": options, "from_sender": by_name}
        if t.amount > 0 and (t.category or "Other") == "Other":
            # P3d (TP-P3-NoGuess): the page's four tiles, likeliest for this
            # purchase from her own ledger (finance/likely.py). Tiles she
            # taps; nothing is sorted by them.
            from . import likely
            from .marks import hidden_categories
            r["likely"] = likely.likeliest(t, txns, hidden_categories(st))
        return jsonify(r)
    return jsonify({"error": "No such transaction."}), 404


@bp.put("/transactions/<txn_id>/split")
def set_transaction_split(txn_id: str):
    """Split a charge with people, evenly or by amount (S-01). Your part
    becomes your share, so only it counts anywhere; each other person's
    part is a repayment to watch for."""
    from . import splits as sp
    body = request.get_json(silent=True) or {}
    st = store()
    t = st.get_transaction(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    if t.amount <= 0 or t.repays:
        return jsonify({"error": "Only a charge can be split."}), 400
    base = None
    if t.joint:
        # JOINT-B (2026-11-09): the joint share comes off first, then her
        # part is split. None of it hers leaves nothing to split.
        base = sp.split_base(t)
        if base < 0.005:
            return jsonify({"error": "None of it is yours to split."}), 400
        from .joint import holder
        for p in body.get("people") or []:
            who = holder(t, str((p or {}).get("name") or "") if isinstance(p, dict) else "")
            if who:
                # PO 2026-11-09 (3): a joint account holder's part is already off.
                # S-17j (REFRESH-03): "Sam Lee’s part is already off."
                return jsonify({"error": f"{who}{'’' if who.lower().endswith('s') else '’s'} part is already off."}), 400
    mode = body.get("mode")
    include_me = body.get("include_me", True) is not False
    # S-47e first: "Your share can be up to $45.00" says more than "That's
    # $1.00 more than the charge".
    problem = _your_share_room(st, t, st.splits().get(txn_id), body, base)
    if problem:
        return jsonify({"error": problem}), 400
    people, problem = sp.validate(t, mode, body.get("people"), body.get("you"), include_me, base=base)
    if problem:
        return jsonify({"error": problem}), 400
    problem = _locked_problem(st, t, st.splits().get(txn_id), mode, people, body, include_me, base)
    if problem:
        return jsonify({"error": problem}), 400
    from .categorize import CATEGORIES, is_unsure
    from .impact import snapshot, undo_payload
    category = body.get("category")
    if category is not None and category not in CATEGORIES:
        return jsonify({"error": "Choose a category."}), 400
    before = snapshot(st, st.all_transactions())
    was = {"split": st.splits().get(txn_id), "share": t.my_share if t.share_set else None}
    if t.joint:
        was["joint_part"] = st.joint_parts().get(txn_id)
    extra = body.get("extra")
    if extra is not None:
        # S-45e (SPLIT-C decision 6): a settled share below what someone paid,
        # with what the extra was said, checked before anything is saved.
        extra, problem = _settle_extra_check(st, t, was["split"], people, extra)
        if problem:
            return jsonify({"error": problem}), 400
    edited, problem = _edit_split(st, t, was["split"], people)
    if problem:
        return jsonify({"error": problem}), 400
    if t.joint and was["split"] is None and t.share_set:
        # Her Whose was it? answer is her part now; the split's result
        # takes its place in txn_shares (JOINT-B handoff).
        st.set_joint_part(txn_id, t.joint_part)
    st.set_split(txn_id, mode, people, bool(body.get("watch", True)), me=include_me)
    if mode == sp.UNSURE:
        # SPLIT-C: no shares, so nothing is typed as hers; what it costs her
        # is what's left after paybacks (Store._unsure_shares).
        st.set_share(txn_id, None)
    else:
        st.set_share(txn_id, sp.your_part(t, people, base))
    from . import over_under as ou
    if extra:
        edited = ou.merge(edited, _settle_extra(st, txn_id, extra))
        for name, pieces in extra.items():
            ou.say(st, txn_id, name, pieces, edited, again=True)
    if was["split"] is None:
        # REFRESH-18: paid before it was split, and more than their share: a
        # question, never You owe until she says.
        split = st.splits().get(txn_id) or {"people": []}
        for s in sp.people_status(t, split, st.all_transactions(), st.payback_people()) if split["people"] else []:
            if s["over"] >= 0.005:
                ou.set_extra(st, txn_id, next(q for q in split["people"] if q["name"] == s["name"]), edited,
                             state=ou.ASK)
    # Split from the sort card (2026-10-23): a split is an answer, so the
    # category it counts toward is settled too — the one she picked, or the
    # guess it already had — and it stops being asked about.
    if category or (body.get("settle") and (is_unsure(t) or (t.category or "Other") in ("Other", "Unsorted transfers"))):
        st.set_transaction_category(txn_id, category or t.category or "Other")
    out = transaction_detail(txn_id)
    data = out.get_json() if hasattr(out, "get_json") else None
    if isinstance(data, dict):
        undo = undo_payload(before, snapshot(st, st.all_transactions()))
        undo["marks"] = {"splits": {txn_id: was}, **edited}
        # REFRESH-02 (S-44d): someone taken off, whether or not they had
        # paid: "Priya removed" (REFRESH-03 words), with this Undo.
        kept = {p["name"] for p in people}
        gone = [p for p in (was["split"] or {}).get("people", []) if p["name"] not in kept]
        toast = None
        if len(gone) == 1:
            toast = f"{gone[0]['name']} removed"
        elif gone:
            toast = f"{len(gone)} people removed"
        return jsonify(dict(data, undo=undo, **({"toast": toast} if toast else {})))
    return out


def _locked_problem(st, t, old: dict | None, mode: str, people: list[dict], body: dict,
                    include_me: bool, base: float | None) -> str | None:
    """THL-303 (TEST-18), product owner 2026-11-10: when a Not sure yet split
    is settled (Settle up, or Set your share), anyone with a linked payback
    or cash marked paid is locked at exactly what they paid; only she and
    the people who haven't paid change. With `your_share` (S-47) her share
    is what she typed: it can't be more than the purchase less the locked
    paybacks, and the rest has to be given out in full."""
    from . import splits as sp
    if not old or old.get("mode") != sp.UNSURE or mode == sp.UNSURE:
        return None
    status = {p["name"]: p for p in sp.people_status(t, old, st.all_transactions(), st.payback_people())}
    whole = sp._cents(base if base is not None else t.amount)
    locked = 0
    # TEST-18b (option C, product owner 2026-11-10): on Settle up a payer's
    # share may differ from what they paid, but only as she answered when
    # Pearl asked (S-48a/b): "Ask Sam for $13.33" (`ask`), or for money
    # over the share, what the extra is (`extra`: they overpaid, a gift).
    # S-47 (`your_share`) never asks, so there payers stay exactly as paid.
    asked = {str(n) for n in (body.get("ask") or []) if isinstance(n, str)}
    extra = body.get("extra") if isinstance(body.get("extra"), dict) else {}
    for p in people:
        paid = sp._cents((status.get(p["name"]) or {}).get("paid", 0.0))
        if paid >= 1:
            locked += paid
            share = sp._cents(p["amount"])
            if share == paid:
                continue
            name = p["name"]
            if body.get("your_share"):
                return (f"{possessive_name(name)} ${paid / 100:,.2f} is linked. "
                        f"Unlink the payback to change {possessive_name(name)} share.")
            if share > paid and name not in asked:
                return (f"{name} paid ${paid / 100:,.2f}. Ask {name} for ${(share - paid) / 100:,.2f}, "
                        f"or make {possessive_name(name)} share ${paid / 100:,.2f}.")
            if share < paid and not extra.get(name):
                return f"Say what {possessive_name(name)} extra ${(paid - share) / 100:,.2f} is."
    if body.get("your_share"):
        given = sum(sp._cents(p["amount"]) for p in people) + sp._cents(float(body.get("you")))
        if given < whole:
            return f"${(whole - given) / 100:,.2f} left to assign."
    return None


def _your_share_room(st, t, old: dict | None, body: dict, base: float | None) -> str | None:
    """S-47 (TEST-18): her typed share against what's left, the purchase
    less what's been paid back (S-47e)."""
    from . import splits as sp
    if not body.get("your_share"):
        return None
    if body.get("include_me", True) is False or body.get("you") is None:
        return "What was your share?"
    try:
        mine = sp._cents(float(body.get("you")))
    except (TypeError, ValueError):
        return "What was your share?"
    if mine < 0:
        return "Your share can’t be less than nothing."
    whole = sp._cents(base if base is not None else t.amount)
    paid = 0
    if old:
        paid = sum(sp._cents(p["paid"]) for p in
                   sp.people_status(t, old, st.all_transactions(), st.payback_people()))
    room = max(whole - paid, 0)
    if mine > room:
        return f"Your share can be up to ${room / 100:,.2f}."
    return None


def possessive_name(name: str) -> str:
    """"Priya’s", "James’"."""
    return f"{name}’" if name.lower().endswith("s") else f"{name}’s"


def _merge_marks(a: dict, b: dict) -> dict:
    """Two sets of undo marks as one: lists joined, maps merged (the first
    one's entry kept, as it's the older state)."""
    out = dict(a)
    for k, v in (b or {}).items():
        if isinstance(v, list):
            out[k] = list(out.get(k) or []) + v
        elif isinstance(v, dict):
            out[k] = {**v, **(out.get(k) or {})}
        else:
            out.setdefault(k, v)
    return out


SETTLE_KINDS = ("overpaid", "payback", "gift", "returned")


def _settle_extra_check(st, t, old: dict | None, people: list[dict], extra) -> tuple[dict | None, str | None]:
    """S-45e (SPLIT-C decision 6): when Settle up sets someone's share below
    what they've paid, what the extra is, as SPLIT-19 asks it (S-11c):
    they overpaid (she owes it back), it pays their share on another
    purchase, a gift, or she gave it back. `extra` maps each name to its
    pieces, which add up to the extra. Returns ({name: pieces}, None) or
    (None, the problem)."""
    from . import splits as sp
    if not old:
        return None, "There’s no split to settle."
    if not isinstance(extra, dict):
        return None, "Say what the extra is."
    txns = st.all_transactions()
    payer = st.payback_people()
    status = {p["name"]: p for p in sp.people_status(t, old, txns, payer)}
    splits = st.splits()
    by_id = {x.fingerprint: x for x in txns}
    out: dict = {}
    for p in people:
        paid = sp._cents((status.get(p["name"]) or {}).get("paid", 0.0))
        over = paid - sp._cents(p["amount"])
        pieces = extra.get(p["name"])
        if over < 1:
            if pieces:
                return None, f"{p['name']} didn’t pay more than their share."
            continue
        if not isinstance(pieces, list) or not pieces:
            continue
        given, clean = 0, []
        for e in pieces:
            if not isinstance(e, dict) or e.get("kind") not in SETTLE_KINDS:
                return None, "Say what each piece of the extra is."
            try:
                cents = sp._cents(e.get("amount"))
            except (TypeError, ValueError):
                return None, "Give each piece of the extra an amount."
            if cents < 1:
                return None, "A piece of the extra has to be more than nothing."
            piece = {"kind": e["kind"], "amount": cents / 100}
            if e["kind"] == "payback":
                cid = str(e.get("charge") or "")
                charge, other = by_id.get(cid), splits.get(cid)
                if charge is None or other is None or cid == t.fingerprint:
                    return None, "Pick the share it pays back."
                who = next((q for q in other["people"] if sp.same_person(q["name"], p["name"])), None)
                if who is None:
                    return None, f"{p['name']} isn’t in that split."
                owes = next((x["owes"] for x in sp.people_status(charge, other, txns, payer)
                             if x["name"] == who["name"]), 0.0)
                if cents > sp._cents(owes):
                    return None, f"That’s more than {who['name']} owes on {charge.merchant}."
                piece.update(charge=cid, person=who["name"])
            given += cents
            clean.append(piece)
        if given != over:
            return None, (f"${(over - given) / 100:,.2f} of {possessive_name(p['name'])} extra isn’t said yet."
                          if given < over else f"That’s ${(given - over) / 100:,.2f} more than the extra.")
        # What can give up the extra here: their cash and app payments, and
        # bank paybacks of this purchase alone that aren't part of a deposit.
        person = next((q for q in old["people"] if q["name"] == p["name"]), {})
        room = sum(sp._cents(c["amount"]) for c in person.get("cash") or [] if not c.get("deposit_id"))
        room += sum(sp._cents(x.part_for(t.fingerprint)) for x in txns
                    if t.fingerprint in x.repays_all and len(x.repays_all) == 1 and not (x.raw or {}).get("part_of")
                    and (sp.same_person(payer.get(x.fingerprint) or "", p["name"])
                         or (not payer.get(x.fingerprint) and sp.from_person(x, p["name"]))))
        moving = sum(sp._cents(x["amount"]) for x in clean if x["kind"] != "overpaid")
        if moving > room:
            return None, (f"Part of what {p['name']} paid is in a deposit or paid back other purchases too. "
                          f"Say {p['name']} overpaid, or change it there first.")
        out[p["name"]] = clean
    return out, None


def possessive_name(name: str) -> str:
    return f"{name}’" if name.lower().endswith("s") else f"{name}’s"


def _settle_extra(st, charge_id: str, extra: dict) -> dict:
    """Save what `_settle_extra_check` allowed, after the split is saved.
    The extra comes off the person's payments here, newest first: a cash
    or app payment gives up that much to the piece (SPLIT-19's records);
    a bank payback becomes parts of its deposit (THL-291), this purchase
    keeping what's left. "They overpaid" changes nothing: the card shows
    it, and Owed to you lists it under You owe. Returns undo marks."""
    from . import parts as dp
    from . import splits as sp
    from .parts_api import _gift_row
    marks: dict = {}
    for name, pieces in extra.items():
        todo = [dict(x) for x in pieces if x["kind"] != "overpaid"]
        if not todo:
            continue
        split = st.splits().get(charge_id) or {}
        person = next((q for q in split.get("people", []) if q["name"] == name), None)
        if person is None:
            continue
        # Cash and app payments first, newest first; then bank paybacks.
        for c in sorted(person.get("cash") or [], key=lambda c: (c["day"], c["id"]), reverse=True):
            if not todo or c.get("deposit_id"):
                continue
            room = sp._cents(c["amount"])
            for x in list(todo):
                if room < 1:
                    break
                take = min(room, sp._cents(x["amount"]))
                marks.setdefault("settle_cash", {}).setdefault("restore", {}).setdefault(str(c["id"]), c["amount"])
                room -= take
                st.set_split_cash_amount(c["id"], room / 100)
                via = c.get("via")
                if x["kind"] == "payback":
                    nid = st.add_split_cash(x["charge"], x["person"], take / 100, c["day"], via, c.get("app"), c["id"])
                else:
                    nid = st.add_split_cash(charge_id, name, take / 100, c["day"], via, c.get("app"), c["id"], x["kind"])
                    if x["kind"] == "gift":
                        _gift_row(st, nid, c["id"], name, take / 100, c["day"], via, c.get("app"))
                marks["settle_cash"].setdefault("remove", []).append(nid)
                x["amount"] = round(x["amount"] - take / 100, 2)
                if x["amount"] < 0.005:
                    todo.remove(x)
        if not todo:
            continue
        txns = st.all_transactions()
        payer = st.payback_people()
        mine = [x for x in txns if charge_id in x.repays_all and len(x.repays_all) == 1
                and not (x.raw or {}).get("part_of")
                and (sp.same_person(payer.get(x.fingerprint) or "", name)
                     or (not payer.get(x.fingerprint) and sp.from_person(x, name)))]
        for x in sorted(mine, key=lambda x: x.date, reverse=True):
            if not todo:
                break
            here = x.part_for(charge_id)
            room = sp._cents(here)
            parts, used = [], 0
            for piece in list(todo):
                if room - used < 1:
                    break
                take = min(room - used, sp._cents(piece["amount"]))
                used += take
                if piece["kind"] == "payback":
                    parts.append({"kind": "payback", "charge": piece["charge"], "amount": take / 100,
                                  "person": piece["person"]})
                elif piece["kind"] == "gift":
                    parts.append({"kind": "gift", "amount": take / 100})
                else:
                    # Given back: money that came and went, not new money.
                    parts.append({"kind": "moved", "amount": take / 100})
                piece["amount"] = round(piece["amount"] - take / 100, 2)
                if piece["amount"] < 0.005:
                    todo.remove(piece)
            if not parts:
                continue
            whole = round(-x.amount, 2)
            keep = round(here - used / 100, 2)
            rest = round(whole - here, 2)
            asked = ([{"kind": "payback", "charge": charge_id, "amount": keep, "person": name}] if keep >= 0.005 else []) + parts
            marks.setdefault("paybacks", {})[x.fingerprint] = {
                "charge": x.repays, "kind": st.payback_kinds().get(x.fingerprint),
                "person": payer.get(x.fingerprint), "amount": x.repays_amount}
            dp.apply(st, x, asked, later=rest >= 0.005)
            marks.setdefault("unparts", []).append(x.fingerprint)
    if marks:
        _reclassify(st)
    return marks


def _edit_split(st, t, old: dict | None, people: list[dict]) -> tuple[dict, str | None]:
    """Edit split once people have paid or been let go (SPLIT-02, S-03e,
    S-03f, 2026-11-09). Returns undo marks for what it unlinked, or a
    problem in words, before anything changes.

    * Someone taken out: their e-Transfers on this purchase are unlinked
      (back to Needs a look), their cash or app records go, and so does
      what was let go. Cash a deposit holds has to be unlinked there first.
    * Someone kept who was let go: what she typed is their share. A small
      let go of Pearl's comes back first; one she said stays as much as it
      was, or less, and never grows (REFRESH-18); at or below what they've
      paid it goes, and anything paid over the share is "they overpaid".
    * Changing `people` in place: the stored amount of a let-go person is
      what they paid, as Let it go writes it."""
    from . import splits as sp
    if not old:
        return {}, None
    txns = st.all_transactions()
    payer = st.payback_people()
    status = {p["name"]: p for p in sp.people_status(t, old, txns, payer)}
    kept = {p["name"] for p in people}
    gone = [p for p in old["people"] if p["name"] not in kept]
    linked = [x for x in txns if t.fingerprint in x.repays_all]
    theirs: list = []
    for p in gone:
        if any(c.get("deposit_id") for c in p.get("cash") or []):
            return {}, "That cash is in a deposit. Unlink the deposit first."
        for x in linked:
            who = payer.get(x.fingerprint)
            if (who and (who == p["name"] or sp.same_person(who, p["name"]))) or \
                    (not who and sp.from_person(x, p["name"])):
                if (x.raw or {}).get("part_of"):
                    return {}, f"{p['name']}’s payback is part of a deposit. Unlink the deposit first."
                theirs.append(x)
    marks: dict = {}
    kinds = st.payback_kinds()
    from . import parts as dp
    for x in theirs:
        more = st.payback_more(x.fingerprint)
        marks.setdefault("paybacks", {})[x.fingerprint] = {
            "charge": x.repays, "kind": kinds.get(x.fingerprint),
            "person": payer.get(x.fingerprint), "amount": x.repays_amount}
        if more:
            marks.setdefault("payback_more", {})[x.fingerprint] = more
        # SPLIT-16 (2026-11-09): only the part that pays back this purchase
        # comes off. A payback that also paid back other purchases keeps
        # those links, as parts of the deposit, and what paid this one is
        # "$28.04 left to sort" in Needs a look. Undo puts it back whole.
        others = [(c, x.part_for(c)) for c in x.repays_all if c != t.fingerprint]
        st.unlink_payback(x.fingerprint)
        if not others:
            continue
        who = payer.get(x.fingerprint)
        fresh = st.get_transaction(x.fingerprint) or x
        dp.apply(st, fresh, [{"kind": "payback", "charge": c, "amount": a, **({"person": who} if who else {})}
                             for c, a in others], later=True)
        marks.setdefault("unparts", []).append(x.fingerprint)
    for p in gone:
        for c in p.get("cash") or []:
            st.remove_split_cash(c["id"])
        if p.get("let_go"):
            st.clear_let_go(t.fingerprint, p["name"])
        if p.get("extra"):
            st.set_split_extra(t.fingerprint, p["name"], None)
    from . import over_under as ou
    for p in people:
        before = next((q for q in old["people"] if q["name"] == p["name"]), None)
        if not before or not before.get("let_go"):
            continue
        paid = status[p["name"]]["paid"]
        p["amount"], gone = ou.edited(before, p["amount"], paid, ou.factor_of(t))
        if gone and p["amount"] < gone["was"] - 0.005:
            st.set_let_go(t.fingerprint, p["name"], gone["was"], gone["day"], auto=bool(gone.get("auto")))
        else:
            st.clear_let_go(t.fingerprint, p["name"])
    return marks, None


@bp.delete("/transactions/<txn_id>/split")
def clear_transaction_split(txn_id: str):
    """It was all mine after all: the split goes, and the whole charge counts.

    JOINT-B (S-41j): on a joint purchase her part counts as hers again (her
    Whose was it? answer, or the account's), the joint share doesn't move,
    and each payback here goes back to Needs a look as left to sort (SPLIT-16,
    SPLIT-25). Cash and app payments marked on it are forgotten. Undo puts
    it all back."""
    from . import splits as sp
    from . import unlink as ul
    st = store()
    t = st.get_transaction(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    split = st.splits().get(txn_id)
    was = {"split": split, "share": t.my_share if t.share_set else None}
    marks: dict = {}
    if t.joint and split:
        parts = st.joint_parts()
        was["joint_part"] = parts.get(txn_id)
        if any(c.get("deposit_id") for p in split["people"] for c in p.get("cash") or []):
            return jsonify({"error": "That cash is in a deposit. Unlink the deposit first."}), 400
        for x in [x for x in st.all_transactions() if txn_id in x.repays_all]:
            marks = _merge_marks(marks, ul.unlink_payback(st, txn_id, st.get_transaction(x.fingerprint) or x))
        from .parts_api import GIFT_SOURCE
        rows = [c for c in st.split_cash() if c["txn_id"] == txn_id]
        if rows:
            ids = {c["id"] for c in rows}
            marks["cash_rows"] = {"roots": [], "rows": rows,
                                  "gifts": [c["id"] for c in rows if c.get("kind") == "gift"]}
            for x in st.all_transactions():
                if x.source == GIFT_SOURCE and (x.raw or {}).get("split_gift") in ids:
                    st.delete_transaction(x.fingerprint)
            for c in rows:
                st.remove_split_cash(c["id"])
        for p in split["people"]:
            if p.get("let_go"):
                st.clear_let_go(txn_id, p["name"])
    st.clear_split(txn_id)
    if t.joint and split and was.get("joint_part") is not None:
        st.set_share(txn_id, was["joint_part"])
        st.set_joint_part(txn_id, None)
    else:
        st.set_share(txn_id, None)
    out = transaction_detail(txn_id)
    data = out.get_json() if hasattr(out, "get_json") else None
    if isinstance(data, dict) and split:
        _reclassify(st)
        undo = {"rows": [], "marks": _merge_marks({"splits": {txn_id: was}}, marks)}
        # S-41j1 (REFRESH-03): "Split removed", with Undo.
        return jsonify(dict(data, undo=undo, toast="Split removed"))
    return out


@bp.get("/people/recent")
def people_recent():
    """JOINT-A (S-17 v2, AM-08p): the people she has split with, newest
    split first, each once (the split name matcher: "Sam Lee" is Sam), with
    her last split with them ("Split Pizza Nova · Nov 13"). Names only, as
    she typed them; her contacts never come here, the app merges them.

    `txn` (S-17j, PO 2026-11-09 (3)): Split my part leaves out the people on
    that purchase's joint account, whose part is already off."""
    from . import splits as sp
    st = store()
    txns = {t.fingerprint: t for t in st.all_transactions()}
    hide: list[str] = []
    asked = request.args.get("txn")
    if asked and asked in txns and txns[asked].joint:
        hide = list(txns[asked].joint_people or [])
    rows = []
    for cid, split in st.splits().items():
        charge = txns.get(cid)
        if charge is None:
            continue
        for p in split["people"]:
            rows.append((charge.date[:10], charge.merchant, p["name"], cid))
    rows.sort(key=lambda r: r[0], reverse=True)
    # PP-01 (Paybacks 2): "Your joint account · 4 splits", "Last split Oct 2".
    holders = [p for people in st.joint_people().values() for p in people or []]
    out: list[dict] = []
    for day, merchant, name, cid in rows:
        if any(sp.same_person(name, h) for h in hide):
            continue
        same = next((o for o in out if sp.same_person(name, o["name"])), None)
        if same is not None:
            same["splits"] += 1
            continue
        out.append({"name": name, "merchant": merchant, "date": day, "charge_id": cid, "splits": 1,
                    "joint": any(sp.same_person(name, h) for h in holders)})
    return jsonify({"people": out[:50], "hidden": hide})


@bp.post("/transactions/<txn_id>/split/close")
def close_transaction_split(txn_id: str):
    """S-46 That's everything (SPLIT-C): a Not sure yet split is closed.
    What nobody paid back stays hers, nobody counts as owing, and it leaves
    Owed to you and the Home nudge. Links stay. Spending doesn't move: it
    already counted what she actually paid. Undo opens it again."""
    from . import splits as sp
    st = store()
    t = st.get_transaction(txn_id)
    split = st.splits().get(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    if not split or split.get("mode") != sp.UNSURE:
        return jsonify({"error": "Only a Not sure yet split can be closed."}), 400
    if split.get("closed_at"):
        return jsonify({"error": "That split is closed already."}), 400
    st.set_split_closed(txn_id, _today_iso())
    data = transaction_detail(txn_id).get_json()
    # S-46b (REFRESH-03): "Split closed", with Undo.
    return jsonify(dict(data, toast="Split closed",
                        undo={"rows": [], "marks": {"split_closed": {txn_id: None}}}))


@bp.delete("/transactions/<txn_id>/split/close")
def reopen_transaction_split(txn_id: str):
    """S-46c Reopen split: track paybacks for it again, every link intact."""
    st = store()
    split = st.splits().get(txn_id)
    if st.get_transaction(txn_id) is None:
        return jsonify({"error": "No such transaction."}), 404
    if not split or not split.get("closed_at"):
        return jsonify({"error": "That split is open."}), 400
    day = split["closed_at"]
    st.set_split_closed(txn_id, None)
    data = transaction_detail(txn_id).get_json()
    # S-46d (REFRESH-03).
    return jsonify(dict(data, toast="Split reopened",
                        undo={"rows": [], "marks": {"split_closed": {txn_id: day}}}))



@bp.put("/transactions/<txn_id>/confirm")
def confirm_transaction(txn_id: str):
    """"Yes, that's right": the category stops being a suggestion, and the
    review queue stops asking about it."""
    st = store()
    t = st.get_transaction(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    already = st.confirmed_categories().get(txn_id) == (t.category or "Other")
    st.confirm_category(txn_id, t.category or "Other")
    st.dismiss_review("cat:" + txn_id)
    # Undo takes it back to a question (2026-10-23): without this, Undo on
    # "Yes, Groceries" did nothing and the card left Needs a look.
    return jsonify({"ok": True, "category": t.category or "Other",
                    "undo": None if already else {"rows": [], "unconfirm": [txn_id]}})


@bp.delete("/transactions/<txn_id>/confirm")
def unconfirm_transaction(txn_id: str):
    store().unconfirm_category(txn_id)
    return jsonify({"ok": True})


@bp.put("/transactions/<txn_id>/note")
def set_transaction_note(txn_id: str):
    """Your private note on a transaction; empty removes it."""
    from .txlist import NOTE_MAX
    st = store()
    if st.get_transaction(txn_id) is None:
        return jsonify({"error": "No such transaction."}), 404
    note = " ".join(str((request.get_json(silent=True) or {}).get("note") or "").split())
    if len(note) > NOTE_MAX:
        return jsonify({"error": f"A note is {NOTE_MAX} characters at most."}), 400
    st.set_note(txn_id, note)
    return jsonify({"ok": True, "note": note})


# ── Changing a category, and what it did (THL-123) ─────────────────────────

def _safe_left(st, txns) -> float:
    """Safe to spend: what is left of this week, as Allowance shows it."""
    # Home's Allowance, so the message and the number she sees agree (gap 30).
    from datetime import date as _date
    return _home_sts(st, txns, _date.fromisoformat(_today_iso())).get("amount") or 0.0


def _month_spent(txns, month: str) -> float:
    """Spent in a month, as the transactions list totals it."""
    from .analytics import counts_as_spending
    return round(sum(spend_amount(t) for t in txns
                     if t.date[:7] == month and counts_as_spending(t)), 2)


def _month_name(month: str) -> str:
    from datetime import date as _date
    return _date.fromisoformat(month + "-01").strftime("%B")


def _impact(st, before_txns, after_txns, cat_from: str, cat_to: str, month: str) -> dict:
    from .impact import describe
    return describe(_safe_left(st, before_txns), _safe_left(st, after_txns),
                    cat_from, cat_to, _month_spent(before_txns, month),
                    _month_spent(after_txns, month), _month_name(month))


def _merchant_rows(t, txns) -> list:
    """The rows "Apply to all from <merchant>" re-files: the same name, and
    the same Plaid merchant under another spelling (as `set_override` does).
    Not names that merely start the same (2026-10-24): a rule is for one name."""
    key = (t.merchant or "").strip().lower()
    names = [x for x in txns if (x.merchant or "").strip().lower() == key]
    entities = {(x.raw or {}).get("merchant_entity_id") for x in names} - {None, ""}
    return names + [x for x in txns if x not in names and x.category_source != "user"
                    and (x.raw or {}).get("merchant_entity_id") in entities]


@bp.post("/transactions/<txn_id>/category/preview")
def preview_category(txn_id: str):
    """What choosing this category would do, before it is saved: the line
    under the chips on Change category. Nothing is written."""
    from dataclasses import replace
    body = request.get_json(silent=True) or {}
    category = body.get("category")
    if not category or category not in CATEGORIES:
        return jsonify({"error": "A valid category is required."}), 400
    st = store()
    txns = st.all_transactions()
    t = next((x for x in txns if x.fingerprint == txn_id), None)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    from .transfers import kept_from_rule, linked_accounts
    # Her own transfers under the same name don't move (2026-11-25).
    rows = _merchant_rows(t, txns)
    kept = kept_from_rule(txns, rows, category, linked_accounts(st)) - {txn_id}
    rows = [x for x in rows if x.fingerprint not in kept]
    ids = {x.fingerprint for x in rows} if body.get("apply_to_merchant") else {txn_id}
    after = [replace(x, category=category, category_source="user")
             if x.fingerprint in ids else x for x in txns]
    out = _impact(st, txns, after, t.category or "Other", category, t.date[:7])
    return jsonify(dict(out, merchant=t.merchant, merchant_count=len(rows)))


@bp.patch("/transactions/<txn_id>")
def update_transaction(txn_id: str):
    from .impact import snapshot, undo_payload
    body = request.get_json(silent=True) or {}
    category = body.get("category")
    if not category or category not in CATEGORIES:
        return jsonify({"error": "A valid category is required."}), 400

    st = store()
    txn = st.get_transaction(txn_id)
    if txn is None:
        return jsonify({"error": "No such transaction."}), 404
    before_txns = st.all_transactions()
    before = snapshot(st, before_txns)

    # "Apply to merchant" is what makes correction worth doing once rather than
    # every month: it teaches the categorizer permanently.
    from .categorize import is_generic_transfer_name
    if body.get("apply_to_merchant") and not is_generic_transfer_name(txn.merchant):
        updated = st.set_override(txn.merchant, category)
        # The rule leaves her own transfers alone; this one she is answering.
        now = st.get_transaction(txn_id)
        if now is not None and now.category != category and now.category_source != "user":
            st.set_transaction_category(txn_id, category)
            updated += 1
        out = {"ok": True, "updated": updated, "scope": "merchant",
               "merchant": txn.merchant}
    else:
        st.set_transaction_category(txn_id, category)
        out = {"ok": True, "updated": 1, "scope": "transaction"}
    # A joint deposit she gave a category to is hers (2026-10-25): "Who put
    # this in?" is answered, and it counts.
    from .joint import claim_deposit
    claimed: dict = {}
    claim_deposit(st, txn, claimed)
    after_txns = st.all_transactions()
    out["impact"] = _impact(st, before_txns, after_txns, txn.category or "Other",
                            category, txn.date[:7])
    out["undo"] = undo_payload(before, snapshot(st, after_txns))
    if claimed:
        out["undo"]["marks"] = claimed
    return jsonify(out)


@bp.post("/transactions/undo")
def undo_change():
    """Put back what a change of category did: the rows it re-filed, and any
    rule it wrote ("Apply to all", "Remember where these go"). The body is the
    `undo` a change returned."""
    from .impact import SOURCE
    from .transfers import apply_transfer_matches
    body = request.get_json(silent=True) or {}
    if isinstance(body.get("cash_payment"), int):
        # A cash or app payment and every piece of its extra (SPLIT-19).
        from .parts_api import remove_payment
        st = store()
        problem = remove_payment(st, body["cash_payment"])
        if problem:
            return jsonify({"error": problem}), 400
        if isinstance(body.get("marks"), dict):
            # What it settled goes back with it (REFRESH-18).
            from .marks import undo_marks
            undo_marks(st, body["marks"])
        _reclassify(st)
        return jsonify({"ok": True})
    if isinstance(body.get("parts"), str):
        # A deposit split into parts (THL-291): one deposit again.
        from . import parts as dp
        st = store()
        if not dp.undo(st, body["parts"]):
            return jsonify({"error": "Nothing to undo."}), 400
        if isinstance(body.get("marks"), dict):
            # A purchase split in the same save (SPLIT-07, S-12d): one Undo
            # puts the parts, the link and the split back.
            from .marks import undo_marks
            undo_marks(st, body["marks"])
        _reclassify(st)
        return jsonify({"ok": True})
    rows = body.get("rows") or []
    overrides = body.get("overrides") or {}
    dests = body.get("destinations") or {}
    if not isinstance(rows, list) or not isinstance(overrides, dict) \
            or not isinstance(dests, dict) or len(rows) > 5000:
        return jsonify({"error": "Nothing to undo."}), 400
    st = store()
    known = {t.fingerprint for t in st.all_transactions()}
    changes = {}
    for r in rows:
        if not isinstance(r, dict):
            return jsonify({"error": "Nothing to undo."}), 400
        rid, cat, src = r.get("id"), r.get("category"), r.get("source")
        if rid not in known or cat not in CATEGORIES or not isinstance(src, str) \
                or not SOURCE.fullmatch(src):
            return jsonify({"error": "That change can’t be undone."}), 400
        changes[rid] = (cat, src)
    for key, cat in overrides.items():
        if not isinstance(key, str) or len(key) > 200 or (cat is not None and cat not in CATEGORIES):
            return jsonify({"error": "That change can’t be undone."}), 400
    for key, d in dests.items():
        if not isinstance(key, str) or len(key) > 200 or (
                d is not None and (not isinstance(d, dict) or d.get("category") not in CATEGORIES)):
            return jsonify({"error": "That change can’t be undone."}), 400
    # One-offs, duplicate answers and confirmations (THL-71, THL-165, THL-83).
    from .transactions_extras_api import undo_extras
    extra, problem = undo_extras(st, body)
    if problem:
        return jsonify({"error": problem}), 400
    for key, cat in overrides.items():
        st.restore_override(key, cat)
    for key, d in dests.items():
        if d is None:
            st.clear_destination(key)
        else:
            st.set_destination(key, d["category"], str(d.get("label") or "")[:200])
    st.write_categories(changes)
    apply_transfer_matches(st)
    if isinstance(body.get("marks"), dict) and body["marks"].get("income_type"):
        # A kind Pearl had guessed (a bonus, say) comes back as Pearl's
        # guess again, so its question does too (2026-10-26).
        from .income import apply_income_types
        apply_income_types(st)
    return jsonify({"ok": True, "undone": len(changes) + extra})


@bp.put("/transactions/<txn_id>/invested")
def set_transaction_invested(txn_id: str):
    """How much of a transaction went into investments.

    For when only part of it did — a transfer split between an investment
    account and something else. The rest still counts as whatever it is. A
    transaction that was put away in full is categorised Saved
    instead.
    """
    body = request.get_json(silent=True) or {}
    st = store()
    txn = st.get_transaction(txn_id)
    if txn is None:
        return jsonify({"error": "No such transaction."}), 404
    if txn.amount <= 0:
        return jsonify({"error": "Only money going out can be invested."}), 400

    raw = body.get("amount")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        st.set_invested(txn_id, None)
        return jsonify({"ok": True, "invested": None})
    try:
        amount = round(float(raw), 2)
    except (TypeError, ValueError):
        return jsonify({"error": "The invested amount has to be a number."}), 400
    if amount < 0:
        return jsonify({"error": "The invested amount can't be below zero."}), 400
    if amount > txn.amount + 0.005:
        return jsonify({"error": "You can't invest more than the transaction."}), 400
    st.set_invested(txn_id, amount or None)
    return jsonify({"ok": True, "invested": st.get_transaction(txn_id).invested})


@bp.put("/transactions/<txn_id>/share")
def set_transaction_share(txn_id: str):
    """How much of a charge was yours, when friends paid you back the rest.

    Only your share counts toward your week, your month and your budgets, in
    the month you spent it. Empty or null puts the whole charge back.
    """
    body = request.get_json(silent=True) or {}
    st = store()
    txn = st.get_transaction(txn_id)
    if txn is None:
        return jsonify({"error": "No such transaction."}), 404
    raw = body.get("my_share")
    if txn.joint and txn.split_mode is not None and txn.amount > 0:
        return _whose_on_split(st, txn, raw, body)
    if txn.joint:
        # On a joint account the share is what says whose it was: the whole
        # of it (yours), nothing (theirs, the default) or part — and that
        # applies to money coming in as much as going out.
        from .impact import snapshot, undo_payload
        from .transfers import apply_transfer_matches
        rule = ""
        # POLISH-01: Whose was it? answers with a toast and Undo, which puts
        # her share back as it was (a split-always rule she set stays).
        before = snapshot(st, st.all_transactions())
        # What she set on this row, if anything; none follows the account's share.
        was_share = txn.my_share if txn.share_set else None
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            # "Mine" on a charge from a name she always splits: all hers this
            # once, said outright, or the split would come straight back.
            st.set_share(txn_id, txn.amount if txn.joint_split is not None and txn.amount > 0
                         else None)
        else:
            try:
                share = round(float(raw), 2)
            except (TypeError, ValueError):
                return jsonify({"error": "Your share has to be an amount."}), 400
            if abs(share) > abs(txn.amount) + 0.005 or (share * txn.amount) < 0:
                return jsonify({"error": "Your share has to be between nothing "
                                         "and the whole amount."}), 400
            st.set_share(txn_id, share)
            # Split once, split always (2026-10-26): part of a charge says
            # how she shares that name on this account, so every charge
            # there from it is split the same way, unless she says no.
            part = txn.amount > 0 and 0.005 < share < txn.amount - 0.005
            if part and body.get("always", True) is not False:
                pct = share / txn.amount * 100
                st.set_joint_split(txn.account_id, txn.merchant, pct)
                rule = (f"Every {txn.merchant} charge on this joint account is split "
                        f"this way from now on: {pct:.0f}% yours.")
            elif part or body.get("always") is False:
                st.set_joint_split(txn.account_id, txn.merchant, None)
        apply_transfer_matches(st)
        undo = undo_payload(before, snapshot(st, st.all_transactions()))
        undo["marks"] = {"shares": {txn_id: was_share}}
        return jsonify({"ok": True, "my_share": st.get_transaction(txn_id).my_share, "rule": rule,
                        "undo": undo})
    if txn.amount <= 0:
        return jsonify({"error": "Only a charge can be split. This is money "
                                 "that came back."}), 400

    if raw is None or (isinstance(raw, str) and not raw.strip()):
        st.set_share(txn_id, None)
        return jsonify({"ok": True, "my_share": None})
    try:
        share = round(float(raw), 2)
    except (TypeError, ValueError):
        return jsonify({"error": "Your share has to be an amount."}), 400
    if share < 0:
        return jsonify({"error": "Your share can't be below zero."}), 400
    if share > txn.amount + 0.005:
        return jsonify({"error": "Your share can't be more than the charge."}), 400
    # The whole charge is the same as no split at all.
    st.set_share(txn_id, None if abs(share - txn.amount) < 0.005 else share)
    # Saying her share answers the row (2026-10-25): its category stops
    # being a question, as a split from the sort card does.
    from .categorize import is_unsure
    if txn.category_source != "user" and (is_unsure(txn) or (txn.category or "Other") == "Other"):
        st.confirm_category(txn_id, txn.category or "Other")
        st.dismiss_review("cat:" + txn_id)
    return jsonify({"ok": True, "my_share": st.get_transaction(txn_id).my_share})


def _whose_on_split(st, txn, raw, body: dict):
    """JOINT-B: Whose was it? changed on a split joint purchase. Her part
    changes, and the split of it is worked out again (evenly, % and shares
    rescale; amounts stay and her share takes the rest). If someone has
    already paid her back, AM-21j asks first: `needs_confirm` with the
    change, unless `confirm`. More than her new part is refused."""
    from .joint import preview, save_plan
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        part = txn.amount if txn.joint_split is not None else None
    else:
        try:
            part = round(float(raw), 2)
        except (TypeError, ValueError):
            return jsonify({"error": "Your share has to be an amount."}), 400
        if part < 0 or part > txn.amount + 0.005:
            return jsonify({"error": "Your share has to be between nothing and the whole amount."}), 400
    from .joint import account_part
    new = part if part is not None else account_part(txn, txn.joint_share)
    changes, problem, plan = preview(st, [txn], lambda t: new)
    if problem:
        return jsonify({"error": problem}), 400
    if any(c["paid"] for c in changes) and body.get("confirm") is not True:
        return jsonify({"ok": False, "needs_confirm": True, "changes": changes})
    marks: dict = {"splits": {txn.fingerprint: {"split": st.splits().get(txn.fingerprint),
                                                "share": txn.my_share if txn.share_set else None,
                                                "joint_part": st.joint_parts().get(txn.fingerprint)}}}
    st.set_joint_part(txn.fingerprint, part)
    save_plan(st, plan, marks)
    _reclassify(st)
    fresh = st.get_transaction(txn.fingerprint)
    return jsonify({"ok": True, "my_share": fresh.my_share, "rule": "", "changes": changes,
                    "undo": {"rows": [], "marks": marks},
                    "toast": f"Your part is {_money2(new)} now"})


# ── Where transfers went, and who paid you back ──────────────────────────────

def _txn_brief(t) -> dict:
    out = {"id": t.fingerprint, "date": t.date, "merchant": t.merchant,
           "description": t.description, "amount": t.amount,
           "account_id": t.account_id, "account_name": t.account_name or "",
           "category": t.category}
    if t.repays:
        # How much of it paid its charge back (2026-10-26).
        out["paid_part"] = t.paid_part
    return out


@bp.get("/transfers/unsorted")
def unsorted_transfers():
    """Money that left a bank account for somewhere Spendie can't see, waiting
    for you to say whether it was spent or saved. Counted as spent meanwhile.

    Also grouped by who it went to, so twelve e-transfers to one person are
    one decision, not twelve.
    """
    from .review import unsorted_groups
    return jsonify(unsorted_groups(_txns()))


@bp.post("/transfers/sort")
def sort_transfers():
    """Say where transfers went: Saved, a spending category, or Transfers
    (moved between your own accounts). `remember` makes it the rule for those
    names from now on. Says what that did to safe to spend, with an undo."""
    from .impact import snapshot, undo_payload
    from .transfers import apply_transfer_matches
    body = request.get_json(silent=True) or {}
    category = body.get("category")
    ids = [i for i in (body.get("ids") or []) if isinstance(i, str)]
    if category not in CATEGORIES:
        return jsonify({"error": "A valid category is required."}), 400
    if not ids:
        return jsonify({"error": "Nothing to sort."}), 400
    from .transfers import destination
    st = store()
    rows = [t for t in (st.get_transaction(i) for i in ids) if t is not None]
    if not rows:
        return jsonify({"error": "Nothing to sort."}), 404
    before_txns = st.all_transactions()
    before = snapshot(st, before_txns)
    learned = 0
    for t in rows:
        where = destination(t) if body.get("remember") else None
        if where:
            # A rule for where it went, applied only to what matching leaves
            # unmatched — so a transfer whose other end turns up stays neutral.
            st.set_destination(where[0], category, where[1])
            learned += 1
        else:
            st.set_transaction_category(t.fingerprint, category)
    apply_transfer_matches(st)
    after_txns = st.all_transactions()
    first = rows[0]
    return jsonify({"ok": True, "sorted": len(rows), "learned": learned,
                    "impact": _impact(st, before_txns, after_txns,
                                      first.category or "Other", category, first.date[:7]),
                    "undo": undo_payload(before, snapshot(st, after_txns))})


@bp.get("/transfers/saved")
def saved_transfers():
    """What counts as saved over the last few months, so it can be checked
    and undone: transfers marked Saved, and the saved part of anything else."""
    from datetime import date as _date
    try:
        months = max(1, min(int(request.args.get("months", 2)), 24))
    except (TypeError, ValueError):
        months = 2
    d = _date.today().replace(day=1)
    for _ in range(months - 1):
        d = (d - timedelta(days=1)).replace(day=1)
    since = d.isoformat()
    rows = []
    for t in _txns():
        if t.date < since:
            continue
        if t.category == "Saved":
            rows.append(dict(_txn_brief(t), saved=t.amount, part=False))
        elif t.invested:
            rows.append(dict(_txn_brief(t), saved=t.invested, part=True))
    rows.sort(key=lambda r: r["date"], reverse=True)
    return jsonify({"since": since, "rows": rows,
                    "total": round(sum(r["saved"] for r in rows), 2)})


@bp.post("/transactions/<txn_id>/unsort")
def unsort_transaction(txn_id: str):
    """Undo where you said something went.

    If the choice was remembered for its name, the rule goes too and every
    row of that name is sorted afresh; otherwise just this row is. A partly
    saved row loses its saved part. Whatever Spendie would have chosen comes
    back, so a transfer to nowhere it can see is waiting to be sorted again.
    """
    from .categorize import apply_categories
    from .transfers import RULED, apply_transfer_matches, destination
    st = store()
    t = st.get_transaction(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    if t.invested and t.category != "Saved":
        st.set_invested(txn_id, None)
        return jsonify({"ok": True, "undone": 1})
    if t.category_source == RULED:
        where = destination(t)
        if where:
            st.clear_destination(where[0])
        apply_transfer_matches(st)
        return jsonify({"ok": True, "undone": 1,
                        "category": st.get_transaction(txn_id).category})
    key = t.merchant.strip().lower()
    if key in st.overrides():
        st.clear_override(t.merchant)
        rows = [r for r in st.all_transactions() if r.merchant.strip().lower() == key]
    else:
        rows = [t]
    for r in rows:
        if r.category_source in ("user", "merchant_override"):
            r.category_source = "rule"
    apply_categories(rows, st.overrides())
    st.write_categories({r.fingerprint: (r.category, r.category_source) for r in rows})
    apply_transfer_matches(st)
    return jsonify({"ok": True, "undone": len(rows),
                    "category": st.get_transaction(txn_id).category})


# How far either side of a purchase a repayment is looked for: friends often
# pay before a card purchase posts.
_PAYBACK_BEFORE_DAYS = 7
_PAYBACK_AFTER_DAYS = 45
_PAYBACK_NAMES = ("e-transfer", "etransfer", "e-tfr", "etfr", "interac",
                  "transfer", "venmo", "zelle", "wise")


def _pay_to_come(st) -> dict | None:
    """T-01r3 (TEST-05, section 20): this month's pay still to come, as the
    Allowance counts it (THL-127): `to_come` and the day it's `expected`
    (the next unpaid payday; None when what she told Pearl has no day).
    None once it has all come in, so Cash flow goes back to T-01r."""
    today = _date_today()
    sts = _home_sts(st, st.all_transactions(), today)
    income = next((r for r in sts.get("rows") or [] if r.get("key") == "income"), None)
    if not income:
        return None
    waiting = [ln for ln in income.get("lines") or [] if not ln.get("arrived")]
    to_come = round(sum(ln.get("amount") or 0.0 for ln in waiting), 2)
    if to_come < 0.5:
        return None
    days = sorted(ln["date"] for ln in waiting if ln.get("date") and ln["date"] >= today.isoformat())
    return {"to_come": to_come, "expected": days[0] if days else sts.get("next_pay")}


def _invested_in(txns, month: str) -> float:
    from .analytics import invested_in
    return invested_in(txns, month[:7])


def _names_person(sender: str | None, person: str | None) -> bool:
    """TEST-20: is this e-Transfer from them? "Priya Shah" is Priya's; Sam's
    $30.00 never is, whatever the amount, and Georgia Pappas's never Georgia
    Klev's (2026-11-25)."""
    from .splits import sender_is
    return bool(sender and person) and sender_is(person, sender)


def _payback_candidates(charge, txns, person: str | None = None,
                        owes: float | None = None) -> list[dict]:
    """The money in that could pay this charge back, best first.

    TEST-20: for a person (S-06rb, "From Priya"), their own payments lead,
    and only theirs is `likely` (SUGGESTED, never ticked): on a set split any
    amount, since what's over their share is asked about (REFRESH-18; `match`
    "amount" when it is what they owe), on Not sure yet when it fits what
    still counts as hers. Someone else's money is never likely, even when the
    amount would fit. `owes` is what's left of their share, let go included."""
    from datetime import date as _date
    from .splits import bought_on
    start = bought_on(charge)
    # What can still be paid back: the others' part of a split, else all of it.
    theirs = charge.amount - charge.my_share if charge.my_share is not None else charge.amount
    remaining = round(theirs - (charge.paid_back or 0.0), 2)
    if charge.split_mode == "unknown":
        # SPLIT-C: any amount, up to what it still costs her (decision 2).
        from .splits import still_yours
        remaining = still_yours(charge)
    elif person is not None and owes is not None:
        remaining = owes
    out = []
    for t in txns:
        if t.amount >= 0 or t.repays or t.fingerprint == charge.fingerprint:
            continue
        if t.category not in ("Transfers", "Income", "Other"):
            continue
        gap = (_date.fromisoformat(t.date[:10]) - start).days
        if gap < -_PAYBACK_BEFORE_DAYS or gap > _PAYBACK_AFTER_DAYS:
            continue
        amount = -t.amount
        name = f"{t.merchant} {t.description}".lower()
        by_name = any(k in name for k in _PAYBACK_NAMES)
        # More than is left can still pay part of it (S-26: $228 of Dad's
        # $600), from someone sending money; a bigger paycheque can't.
        if amount > remaining + 0.005 and not by_name:
            continue
        # $20 back on an $80 charge is a quarter: one of four people.
        even = any(abs(charge.amount / n - amount) < 0.51 for n in range(2, 11))
        out.append((0 if by_name else 1, 0 if even else 1, abs(gap), t))
    out.sort(key=lambda r: r[:3])
    from .etransfers import party

    def who(t) -> str | None:
        # TEST-13: the sender, as Cash flow names them ("Priya Shah", not
        # "E-transfer From Priya Shah").
        p = party(t)
        return (p or {}).get("name") or None

    if person is None:
        return [dict(_txn_brief(t), likely=(a == 0 and b == 0 and -t.amount <= remaining + 0.005),
                     part=round(min(-t.amount, remaining), 2), party=who(t))
                for a, b, _, t in out[:12]]
    rows = []
    for a, b, gap, t in out:
        sender = who(t)
        theirs = _names_person(sender, person) or _names_person(t.party, person)
        amount = -t.amount
        exact = owes is not None and abs(amount - owes) < 0.005
        fits = amount <= remaining + 0.005
        likely = theirs and (fits or owes is not None)
        rows.append(((0 if theirs else 1, 0 if exact else 1, a, b, gap), t, sender, likely,
                     "amount" if (theirs and exact) else None))
    rows.sort(key=lambda r: r[0])
    return [dict(_txn_brief(t), likely=likely, match=match,
                 part=round(min(-t.amount, remaining), 2), party=sender)
            for _, t, sender, likely, match in rows[:12]]


@bp.get("/transactions/<txn_id>/paybacks")
def list_paybacks(txn_id: str):
    st = store()
    charge = st.get_transaction(txn_id)
    if charge is None:
        return jsonify({"error": "No such transaction."}), 404
    txns = st.all_transactions()
    linked = [t for t in txns if t.repays == txn_id]
    # TEST-20: "Which payment was it?" for one person: theirs first, and
    # what they owe on a set split (none on Not sure yet: any amount).
    person = (request.args.get("person") or "").strip() or None
    owes = None
    split = st.splits().get(txn_id) if person else None
    if person and split and charge.split_mode != "unknown":
        from . import over_under as ou
        from . import splits as sp
        owes = next((p["owes"] for p in sp.people_status(charge, split, txns, st.payback_people())
                     if p["name"] == person), None)
        theirs = next((p for p in split["people"] if p["name"] == person), None)
        if owes is not None and theirs is not None:
            owes = round(owes + ou.let_go_left(theirs, ou.factor_of(charge)), 2)
    return jsonify({
        "charge": _txn_brief(charge),
        "paid_back": round(charge.paid_back or 0.0, 2),
        "share": round(share_amount(charge), 2) if charge.amount > 0 else None,
        "linked": [_txn_brief(t) for t in sorted(linked, key=lambda t: t.date)],
        "candidates": (_payback_candidates(charge, txns, person, owes)
                       if charge.amount > 0 else []),
    })


@bp.post("/transactions/<txn_id>/paybacks/<inflow_id>")
def add_payback(txn_id: str, inflow_id: str):
    """Say this money coming in was a friend paying you back for that charge.

    The charge then costs you what is left, and the money in counts as
    nothing — not income, not money in — because it was never yours.
    """
    from .transfers import apply_transfer_matches
    st = store()
    charge = st.get_transaction(txn_id)
    inflow = st.get_transaction(inflow_id)
    if charge is None or inflow is None:
        return jsonify({"error": "No such transaction."}), 404
    if charge.amount <= 0:
        return jsonify({"error": "Only a charge can be paid back."}), 400
    if inflow.amount >= 0:
        return jsonify({"error": "Only money coming in can pay back a charge."}), 400
    if inflow.repays and inflow.repays != txn_id:
        return jsonify({"error": "That money already paid back another charge."}), 400
    body = request.get_json(silent=True) or {}
    # Part of it (2026-10-26): how much of the money in paid this back; all
    # of it unless she says less, and the rest counts as money in.
    from .marks import Problem, _payback_part
    try:
        part = _payback_part(inflow, body)
    except Problem as e:
        return jsonify({"error": str(e)}), 400
    # REFRESH-18: on someone's share, all of it is theirs; what's over the
    # share is extra, asked about, never money in and never refused.
    from . import over_under as ou
    from .etransfers import known_people, party as etransfer_party
    txns = st.all_transactions()
    sender = body.get("person") or (etransfer_party(inflow, known_people(
        txns, st.splits(), st.payback_people())) or {}).get("name")
    theirs = ou.covers(st, charge, inflow, sender, part)
    if theirs:
        part = None
    had = ou.paid_now(st, inflow_id)
    paying = part if part is not None else -inflow.amount
    already = (charge.paid_back or 0.0) - (inflow.paid_part if inflow.repays == txn_id else 0.0)
    from .splits import cap_problem, reopen_closed
    problem = cap_problem(st, txn_id, paying, inflow_id)
    if problem:
        return jsonify({"error": problem}), 400
    if not theirs and already + paying > charge.amount + 0.005:
        return jsonify({"error": "That's more than the charge — friends can't pay "
                                 "back more than it cost."}), 400
    person = body.get("person")
    if person is not None:
        names = [p["name"] for p in (st.splits().get(txn_id) or {}).get("people", [])]
        if person not in names:
            return jsonify({"error": "That person isn't in this split."}), 400
    from .impact import snapshot, undo_payload
    before = snapshot(st, st.all_transactions())
    was = {"charge": inflow.repays, "kind": st.payback_kinds().get(inflow_id),
           "person": st.payback_people().get(inflow_id), "amount": inflow.repays_amount}
    split_was = {}
    if inflow.repays and inflow.repays != txn_id:
        from .splits import drop_payer_all
        split_was.update(drop_payer_all(st, inflow))
    st.link_payback(txn_id, inflow_id, person, part)
    closed: dict = {}
    reopened = reopen_closed(st, txn_id, closed)
    ou.unpaid(st, had, closed)
    rows = ou.settle(st, closed, links=[(inflow_id, txn_id)])
    # Never income: Plaid sometimes calls an e-transfer in "income".
    if inflow.category != "Transfers":
        st.set_transaction_category(inflow_id, "Transfers")
    apply_transfer_matches(st)
    out = list_paybacks(txn_id)
    # An Undo for the link (2026-10-23), as every other answer has.
    data = out.get_json() if hasattr(out, "get_json") else None
    if isinstance(data, dict):
        undo = undo_payload(before, snapshot(st, st.all_transactions()))
        undo["marks"] = ou.merge({"paybacks": {inflow_id: was}, **({"splits": split_was} if split_was else {})},
                                 closed)
        # REFRESH-02 (S-44b): "Priya paid back $30.00", with this Undo.
        toast = ou.line(rows) or (f"{person} paid back {_money2(paying)}" if person
                                  else f"Linked · {_money2(paying)} paid back")
        if reopened:
            # SPLIT-C decision 4: "Pizza Nova is open again" with the same Undo.
            toast += f" · {charge.merchant} is open again"
        return jsonify(dict(data, undo=undo, toast=toast))
    return out


@bp.delete("/transactions/<inflow_id>/refund")
def unlink_refund(inflow_id: str):
    """Forget which purchase a refund is of (2026-10-24). It stays in its
    category, so it still comes off that category's spending, in its month.
    From either side (SPLIT-25): the refund or the purchase's REFUNDED BY
    row, with an Undo that links it again."""
    st = store()
    if st.get_transaction(inflow_id) is None:
        return jsonify({"error": "No such transaction."}), 404
    was = st.refunds().get(inflow_id)
    inflow = st.get_transaction(inflow_id)
    if not was and inflow.repays and st.payback_kinds().get(inflow_id) == "refund_share":
        # TEST-31 Money back (S-40m, T-41m): her share's refund is a link for
        # her; Unlink refund takes it off, with the same Undo.
        marks = {"paybacks": {inflow_id: {"charge": inflow.repays, "kind": "refund_share",
                                          "person": st.payback_people().get(inflow_id),
                                          "amount": inflow.repays_amount}},
                 "payback_more": {inflow_id: st.payback_more(inflow_id)}}
        charge = inflow.repays
        st.unlink_payback(inflow_id)
        st.set_payback_kind(inflow_id, None)
        out = transaction_detail(inflow_id)
        data = out.get_json() if hasattr(out, "get_json") else None
        if isinstance(data, dict):
            return jsonify(dict(data, title="Refund unlinked", charge=charge,
                                undo={"rows": [], "marks": marks}))
        return out
    if not was:
        return jsonify({"error": "That refund isn't linked to a purchase."}), 404
    st.link_refund(inflow_id, None)
    out = transaction_detail(inflow_id)
    data = out.get_json() if hasattr(out, "get_json") else None
    if isinstance(data, dict):
        return jsonify(dict(data, title="Refund unlinked", charge=was,
                            undo={"rows": [], "marks": {"refunds": {inflow_id: was}}}))
    return out


@bp.delete("/transactions/<txn_id>/paybacks/<inflow_id>")
def remove_payback(txn_id: str, inflow_id: str):
    """Unlink a payback from this purchase (SPLIT-25, THL-291), from either
    side. Only this purchase's part comes off: a payback that also paid
    other purchases keeps those, and this part is left to sort. `?whole=1`
    is the payback's own Unlink (S-34): every purchase it paid. Returns the
    purchase's paybacks, the toast's `title` and its `undo`."""
    from .impact import snapshot, undo_payload
    from .transfers import apply_transfer_matches
    from . import unlink as ul
    st = store()
    inflow = st.get_transaction(inflow_id)
    if inflow is None or txn_id not in inflow.repays_all:
        return jsonify({"error": "That money isn't linked to this charge."}), 404
    whole = request.args.get("whole") in ("1", "true")
    charge = st.get_transaction(txn_id)
    txns = st.all_transactions()
    by_id = {t.fingerprint: t for t in txns}
    who = _credited(st, charge, inflow, txns)
    said = ul.inflow_link(st, charge, inflow, who, by_id, st.payback_kinds(), st.parts()) if charge else {}
    before = snapshot(st, txns)
    # REFRESH-18: a let go on a share it paid comes back.
    from . import over_under as ou
    had = {(c, name): 0.0 for c in (inflow.repays_all if whole else [txn_id])
           if (name := ou.credited_name(st, inflow_id, c))}
    marks = ul.unlink_payback(st, txn_id, inflow, whole=whole)
    back: dict = {}
    for c, name in had:
        ou.released(st, c, name, back)
    marks = ou.merge(marks, back)
    apply_transfer_matches(st)
    _reclassify(st)
    title = said.get("toast")
    if not title:
        owes = _owes_now(st, txn_id, who)
        title = f"Unlinked · {who} owes {_money2(owes)}" if who and owes is not None else "Unlinked"
    data = list_paybacks(txn_id).get_json()
    after = st.all_transactions()
    undo = undo_payload(before, snapshot(st, after))
    # Parts taken down and saved again aren't rows to re-file.
    here = {t.fingerprint for t in after}
    undo["rows"] = [r for r in undo.get("rows") or [] if r.get("id") in here]
    undo["marks"] = marks
    return jsonify(dict(data, title=title, undo=undo))


def _money2(x: float) -> str:
    return f"${abs(x):,.2f}"


def _credited(st, charge, inflow, txns) -> str | None:
    """Who a payback counts for on this purchase: the person she said, or
    the one the split card credits it to."""
    payer = st.payback_people()
    split = st.splits().get(charge.fingerprint) if charge else None
    if split:
        from . import splits as sp
        credited: dict[str, str] = {}
        sp.people_status(charge, split, txns, payer, credited_to=credited)
        if inflow.fingerprint in credited:
            return credited[inflow.fingerprint]
    return payer.get(inflow.fingerprint)


def _owes_now(st, charge_id: str, who: str | None) -> float | None:
    """What `who` owes on the purchase now (S-05t's "Jo owes $30.00")."""
    from . import splits as sp
    charge = st.get_transaction(charge_id)
    split = st.splits().get(charge_id)
    if charge is None or not split or not who:
        return None
    for p in sp.people_status(charge, split, st.all_transactions(), st.payback_people()):
        if p["name"] == who:
            return p["owes"]
    return None


# Plaid's account subtypes, as a person would say them.
_KIND_LABELS = {
    "credit card": "Credit card", "checking": "Chequing", "savings": "Savings",
    "money market": "Savings", "cd": "GIC", "gic": "GIC", "mortgage": "Mortgage",
    "line of credit": "Line of credit", "student": "Student loan",
    "paypal": "PayPal", "prepaid": "Prepaid card",
}
_TYPE_LABELS = {"credit": "Credit card", "depository": "Bank account",
                "investment": "Investment", "brokerage": "Investment",
                "loan": "Loan"}
# A statement format that says nothing about the bank.
_GENERIC_FORMATS = {"csv / statement export", "pdf statement", "plaid", "manual",
                    "empty file", "csv", ""}


def _statement_bank(format_label: str) -> str:
    """The bank a statement format names: "Scotiabank statement (PDF)" →
    "Scotiabank", "American Express" → "American Express"."""
    import re
    name = re.sub(r"\s*\((?:pdf|csv|headerless)\)\s*$", "", format_label or "", flags=re.I)
    name = re.sub(r"\s+statement$", "", name, flags=re.I).strip()
    return "" if name.lower() in _GENERIC_FORMATS else name


def _label_account(row: dict, banks: dict[str, str], imported: dict[str, dict]) -> None:
    """Add what a person needs to tell accounts apart: the bank, what kind of
    account it is, and its last four digits — or, for a statement, the file."""
    import re
    name = row.get("account_name") or ""
    m = re.search(r"••\s*(\d{2,4})\s*$", name)
    row["mask"] = m.group(1) if m else ""
    subtype = (row.get("plaid_subtype") or "").lower()
    ptype = (row.get("plaid_type") or "").lower()
    if row.get("source") == "plaid":
        row["institution"] = banks.get(row.get("item_id") or "", "")
        if ptype == "investment" or subtype in ("tfsa", "rrsp", "fhsa", "resp",
                                                "brokerage", "rrif", "lira"):
            row["kind_label"] = "Investment"
        else:
            row["kind_label"] = (_KIND_LABELS.get(subtype) or _TYPE_LABELS.get(ptype)
                                 or (subtype.title() if subtype else "Account"))
        row["imported_from"] = None
    else:
        imp = imported.get(row.get("account_id") or "") or {}
        row["institution"] = _statement_bank(imp.get("format_label", ""))
        row["kind_label"] = ("Added by hand" if row.get("source") == "manual"
                             else "Card statement")
        row["imported_from"] = imp or None


@bp.put("/accounts/<account_id>/joint")
def set_account_joint(account_id: str):
    """Say an account is shared, and with whom; null says it's yours alone.

    On a joint account, a row that can't be matched to your own accounts is
    another member's — not your spending, income or money in — until you say
    it was yours.
    """
    from .transfers import apply_transfer_matches
    body = request.get_json(silent=True) or {}
    label = body.get("label")
    if label is not None:
        label = " ".join(str(label).split())[:40]
        if not label:
            return jsonify({"error": "Say who it's shared with."}), 400
    st = store()
    st.set_joint(account_id, label)
    apply_transfer_matches(st)
    return jsonify({"ok": True, "joint": label})


@bp.put("/transactions/<txn_id>/mine-always")
def set_mine_always(txn_id: str):
    """On joint accounts, purchases at this name are always yours."""
    body = request.get_json(silent=True) or {}
    st = store()
    t = st.get_transaction(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    st.set_joint_mine(t.merchant, bool(body.get("on")))
    return jsonify({"ok": True})


@bp.put("/transactions/<txn_id>/party")
def set_transaction_party(txn_id: str):
    """Who an e-Transfer was from or to, when the bank didn't say (or said it
    wrong); an empty name goes back to the bank's."""
    from .etransfers import is_etransfer
    name = " ".join(str((request.get_json(silent=True) or {}).get("name") or "").split())[:60]
    st = store()
    t = st.get_transaction(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    if not is_etransfer(t):
        return jsonify({"error": "Only an e-Transfer has someone it was from or to."}), 400
    st.set_party(txn_id, name or None)
    return jsonify({"ok": True, "name": name or None})


@bp.put("/transactions/<txn_id>/joint-from")
def set_joint_from(txn_id: str):
    """Who put this money into a joint account: "me" (hers: her pay, or her
    own money from an account not in Pearl), "them" (the other person's),
    "both" (pay that's both of theirs: her share of it counts, T-33), or
    null to ask again. With "me", `kind` says which (product owner,
    2026-11-21: a deposit into a joint account isn't always pay): "pay"
    counts as her income, "transfer" is her own money moved in, not income.
    `remember` answers for every deposit from that sender too. `person` is
    which of the people she shares the account with put it in."""
    from .joint import BOTH, ME, THEM
    body = request.get_json(silent=True) or {}
    who = body.get("who")
    if who not in (ME, THEM, BOTH, None):
        return jsonify({"error": "Say who put it in: you, or the other person."}), 400
    st = store()
    t = st.get_transaction(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    if not t.joint or t.amount >= 0:
        return jsonify({"error": "Only money into a joint account is asked about."}), 400
    person = " ".join(str(body.get("person") or "").split()) or None
    if person and (who != THEM or person not in t.joint_people):
        return jsonify({"error": "Choose one of the people you share this account with."}), 400
    from .impact import snapshot, undo_payload
    before = snapshot(st, st.all_transactions())
    was = {"who": t.joint_from, "person": t.joint_person}
    st.set_joint_deposit(txn_id, who, person)
    if body.get("remember"):
        st.set_joint_deposit_rule(t.account_id, t.merchant, who, person)
    # Her own money into the joint account is her money moving: a transfer,
    # never savings (2026-10-23). Her pay stays income: "Whose pay is this?
    # Me" (T-33).
    # Her rule waited for her to say it was hers: a Costco refund she claims
    # now comes off Groceries, as her rule for Costco says.
    title = None
    kind = body.get("kind")
    if kind not in ("pay", "transfer", None):
        return jsonify({"error": "Say whether it was pay or a transfer."}), 400
    from .categorize import merchant_key
    rule = st.overrides().get(merchant_key(t.merchant or "")) if who in (ME, BOTH) else None
    if rule:
        st.set_transaction_category(txn_id, rule)
        title = f"Yours. Comes off {rule}."
    elif who == ME and kind == "transfer":
        st.set_transaction_category(txn_id, "Transfers")
        title = "Yours. Money moved in, not income."
    elif who == ME and kind == "pay" and t.category != "Income":
        st.set_transaction_category(txn_id, "Income")
        title = "Yours. Counts as your pay."
    elif who == ME and t.category in ("Saved", "Other", "Unsorted transfers"):
        st.set_transaction_category(txn_id, "Transfers")
    undo = undo_payload(before, snapshot(st, st.all_transactions()))
    undo["marks"] = {"joint_from": {txn_id: was}}
    return jsonify({"ok": True, "who": who, "person": person, "undo": undo, "title": title})


# Link transfers (product owner, 2026-11-22): $200 moved from one account to
# a second and on into a joint one; two legs paired and one was left on its
# own, with no way to say they were one movement of money.
LINK_DAYS = 7


def _leg_brief(t) -> dict:
    """A leg as the sheet lists it: the account's label, not the bank's name."""
    return dict(_txn_brief(t), account_name=(t.account_label or "").replace("\u2022\u2022", "\u00b7\u00b7"))


def _link_rows(t, txns) -> list:
    """What could be another leg of `t`: the same amount within LINK_DAYS,
    on any account, either way round; nearest first."""
    from .transfers import _cents, _days
    cents = _cents(abs(t.amount))
    return sorted((x for x in txns
                   if x.fingerprint != t.fingerprint and _cents(abs(x.amount)) == cents
                   and _days(t.date, x.date) <= LINK_DAYS),
                  key=lambda x: (_days(t.date, x.date), x.date, x.fingerprint))


@bp.get("/transactions/<txn_id>/link-candidates")
def link_candidates(txn_id: str):
    """The rows this one could be linked with (`_link_rows`), the legs
    already in its link first and `linked`; `elsewhere` when a row is in
    some other link (linking it moves it here)."""
    st = store()
    t = st.get_transaction(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    txns = st.all_transactions()
    rows = [dict(_leg_brief(x), linked=bool(t.transfer_link) and x.transfer_link == t.transfer_link,
                 elsewhere=bool(x.transfer_link) and x.transfer_link != t.transfer_link)
            for x in _link_rows(t, txns)]
    rows.sort(key=lambda r: not r["linked"])
    return jsonify({"rows": rows, "days": LINK_DAYS})


@bp.put("/transactions/<txn_id>/links")
def set_transfer_links(txn_id: str):
    """Link this row with `ids` as one movement of money: every leg is a
    transfer, none is asked about or paired with anything else, and the
    list shows the legs as transfer lines. An empty `ids` unlinks it, and
    the legs go back to what Pearl's rules make of them. Undo puts each row
    back in the link it was in."""
    body = request.get_json(silent=True) or {}
    ids = [i for i in (body.get("ids") or []) if isinstance(i, str)]
    out, status = link_rows(store(), txn_id, ids)
    return jsonify(out), status


def link_rows(st, txn_id: str, ids: list[str]) -> tuple[dict, int]:
    """PUT …/links's work, for Quick sort's pair card too (TR-30)."""
    t = st.get_transaction(txn_id)
    if t is None:
        return {"error": "No such transaction."}, 404
    txns = st.all_transactions()
    by_id = {x.fingerprint: x for x in txns}
    if txn_id in ids or any(i not in by_id for i in ids):
        return {"error": "Pick transactions Pearl knows."}, 400
    links = st.transfer_links()
    group = [txn_id] + ids
    # Every row this changes: the group, and whatever shared a link with one of them.
    shared = {links[g] for g in group if g in links}
    touched = set(group) | {i for i, link in links.items() if link in shared}
    was = {i: links.get(i) for i in touched}
    from .impact import snapshot, undo_payload
    before = snapshot(st, txns)
    unpaired_was = {i: True for i in group if by_id[i].unpaired}
    if ids:
        link_id = st.link_transfers(group)
        title = "Linked. One transfer, not spending or income."
        # Linking a leg she had taken apart pairs it again.
        for i in unpaired_was:
            st.set_unpaired(i, False)
        # A leg she had sorted by hand: the match never writes over her
        # answer, so the link says it itself.
        for i in group:
            if by_id[i].category_source in ("user", "merchant_override", "pay_rule") \
                    and by_id[i].category != "Transfers":
                st.set_transaction_category(i, "Transfers")
    else:
        link_id = None
        # TR-30 (THL-309): legs she took out of a link aren't asked about as a pair again.
        from .pair_asks import forget_pairs
        forget_pairs(st, [i for i, link in was.items() if link and link == links.get(txn_id)])
        st.unlink_transfer(txn_id)
        title = "Unlinked. Pearl sorts each one again."
    # Legs the link had decided go back to the rules; the match below then
    # makes the linked ones transfers, and the others whatever they are.
    from .categorize import apply_categories
    rows = [by_id[i] for i in touched if by_id[i].category_source == "transfer_match"]
    if rows:
        apply_categories(rows, st.overrides())
        st.set_categories({x.fingerprint: (x.category, x.category_source) for x in rows})
    _reclassify(st)
    undo = undo_payload(before, snapshot(st, st.all_transactions()))
    undo["marks"] = {"transfer_links": was, **({"unpaired": unpaired_was} if unpaired_was else {})}
    return {"ok": True, "link": link_id, "title": title, "undo": undo}, 200


@bp.post("/transactions/<txn_id>/unpair")
def unpair_transfer(txn_id: str):
    """Take a transfer line apart (product owner, 2026-11-22): the legs in
    `ids` (the ⋯ beside a leg on the transfer page), or every leg of the
    line this row is on when none are named, are their own rows in Cash
    flow again. Each stays a transfer, paired with nothing and asked about
    nothing, until she links it (PUT …/links, which pairs it again). A leg
    she had linked by hand comes out of its link. Undo puts the line back."""
    st = store()
    t = st.get_transaction(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    from .transfers import transfer_pairs
    from .txlist import line_of
    txns = st.all_transactions()
    rows = _txlist_rows(st, everything=True)
    line = line_of(txn_id, rows, transfer_pairs(txns, today=_today_iso()))
    if not line:
        return jsonify({"error": "This isn't paired with anything."}), 400
    body = request.get_json(silent=True) or {}
    ids = [i for i in (body.get("ids") or []) if isinstance(i, str)]
    if any(i not in line for i in ids):
        return jsonify({"error": "Pick legs of this transfer."}), 400
    legs = ids or line
    links = st.transfer_links()
    was_links = {i: links[i] for i in legs if i in links}
    from .impact import snapshot, undo_payload
    before = snapshot(st, txns)
    for i in legs:
        st.set_unpaired(i, True)
    if was_links:
        st.restore_transfer_links({i: None for i in was_links})
    _reclassify(st)
    undo = undo_payload(before, snapshot(st, st.all_transactions()))
    undo["marks"] = {"unpaired": {i: False for i in legs},
                     **({"transfer_links": was_links} if was_links else {})}
    return jsonify({"ok": True, "legs": legs, "title": "Unlinked. Each leg is its own row.", "undo": undo})


@bp.get("/accounts")
def accounts():
    """Every account this app knows about, and whether it syncs.

    Two sets that mostly overlap: accounts with transactions in the ledger,
    and accounts a bank has handed over. An account can be in either alone —
    an imported statement has rows but no bank behind it, and an account
    switched off before its first sync has a decision recorded and no rows.
    Both belong in one list, because the question being asked of it is "what
    is in here, and what keeps arriving", and a list missing the second kind
    cannot answer why a removed account came back.
    """
    st = store()
    from .analytics import currency_mix, ledger_currency
    txns = st.all_transactions()
    return jsonify({
        "accounts": _account_rows(st),
        "currency": ledger_currency(txns),
        # Totals add amounts together, so two currencies in one ledger make
        # every total wrong in a way no label can rescue. Said plainly here
        # rather than silently formatted as whichever is commoner.
        "currency_mix": currency_mix(txns),
    })


def _account_rows(st) -> list[dict]:
    """Every account with rows or a sync decision, labelled, with how it
    counts (AM-02): `counted`, `nickname`, `removed` and her joint share."""
    kinds = st.account_kinds()
    rules = st.account_sync_rules()

    rows = []
    for a in st.accounts():
        kind = kinds.get(a["account_id"], {})
        rule = rules.get(a["account_id"])
        plaid_type = kind.get("type", "") or (rule or {}).get("account_type", "")
        rows.append({
            **a,
            "plaid_type": plaid_type,
            "plaid_subtype": (kind.get("subtype", "")
                              or (rule or {}).get("account_subtype", "")),
            # Only Plaid rows carry a type, so an imported statement is never
            # mislabelled as "not a card" for want of one.
            "is_card": (plaid_type or ("credit" if a.get("source") != "plaid"
                                       else "")) == "credit",
            "syncs": rule["enabled"] if rule else None,
            "decided_by": (rule or {}).get("decided_by", ""),
            "item_id": (rule or {}).get("item_id", ""),
        })

    seen = {a["account_id"] for a in rows}
    for aid, rule in rules.items():
        if aid in seen:
            continue
        rows.append({
            "account_id": aid,
            "account_name": rule["account_name"],
            "transactions": 0,
            "first_date": None,
            "last_date": None,
            "total_spend": 0.0,
            "currency": "",
            "source": "plaid",
            "plaid_type": rule["account_type"],
            "plaid_subtype": rule["account_subtype"],
            "is_card": rule["account_type"] == "credit",
            "syncs": rule["enabled"],
            "decided_by": rule["decided_by"],
            "item_id": rule["item_id"],
        })

    banks = {i["item_id"]: i.get("institution") or "" for i in st.plaid_items()}
    imported = st.imports_by_account()
    joint = st.joint_accounts()
    shares = st.joint_shares()
    people = st.joint_people()
    balances = st.balances()
    settings = st.account_settings()
    for row in rows:
        _label_account(row, banks, imported)
        row["joint"] = joint.get(row["account_id"])
        row["joint_share"] = shares.get(row["account_id"])
        row["joint_people"] = people.get(row["account_id"], [])
        # What the bank says the account holds (or, for a card, what's owed).
        row["balance"] = balances.get(row["account_id"])
        mine = settings.get(row["account_id"], {})
        row["counted"] = mine.get("counted", True)
        row["nickname"] = mine.get("nickname", "")
        row["removed"] = mine.get("removed", False)
    return rows


@bp.delete("/accounts/<path:account_id>")
def delete_account(account_id: str):
    """Remove an account and everything imported from it.

    Deleting the rows is only half of it for a connected account: the bank
    still holds it, and the next sync fetches the lot again. So removal also
    records that this account is not to be synced, which is what the person
    meant. `stop_syncing=0` deletes the rows and leaves the connection alone.
    """
    st = store()
    known = any(a["account_id"] == account_id for a in st.accounts())
    rules = st.account_sync_rules()
    if not known and account_id not in rules:
        return jsonify({"error": "No such account."}), 404

    stop = request.args.get("stop_syncing", "1") != "0"
    removed = st.clear_transactions(account_id) if known else 0
    if stop:
        st.set_account_sync(account_id, False,
                            name=rules.get(account_id, {}).get("account_name", ""),
                            item_id=rules.get(account_id, {}).get("item_id", ""))
    return jsonify({"ok": True, "removed": removed, "stopped_syncing": stop})


@bp.put("/accounts/<path:account_id>/sync")
def set_account_sync(account_id: str):
    """Turn syncing for one account on or off.

    Recorded as the person's decision, which the per-sync defaults will not
    revise — so switching a chequing account back on survives the next sync,
    and switching a card off survives it too.
    """
    body = request.get_json(silent=True) or {}
    if "enabled" not in body:
        return jsonify({"error": "Send {\"enabled\": true} or false."}), 400

    st = store()
    rule = st.account_sync_rules().get(account_id, {})
    name = rule.get("account_name") or next(
        (a["account_name"] for a in st.accounts()
         if a["account_id"] == account_id), "")
    enabling = bool(body["enabled"]) and not rule.get("enabled", True)
    st.set_account_sync(account_id, bool(body["enabled"]),
                        name=name, item_id=rule.get("item_id", ""))
    # Switched on after being off: its transactions were dropped while it was
    # off and the bank's cursor moved past them, so the next sync has to start
    # from the beginning to bring its history in.
    rewound = False
    if enabling and rule.get("item_id"):
        st.rewind_plaid_cursor(rule["item_id"])
        rewound = True
    return jsonify({"ok": True, "account_id": account_id,
                    "enabled": bool(body["enabled"]), "resync": rewound})


@bp.delete("/transactions")
def clear():
    account = request.args.get("account")
    deleted = store().clear_transactions(account)
    return jsonify({"ok": True, "deleted": deleted})


# ── Analytics ────────────────────────────────────────────────────────────────

@bp.get("/summary")
def summary():
    return jsonify(build_summary(_txns(), store().budgets()))


@bp.get("/recurring")
def recurring():
    found = detect_recurring(_txns())
    return jsonify({"recurring": found, "summary": recurring_summary(found)})


# ── The weekly allowance (spend_plan) ────────────────────────────────────
# The pages that showed it (Today, the Plan, the prototype Projections) are
# gone, but two things still read it: Change category's impact line (R-02,
# `_safe_left`) and Goals' "this month" figure (`_goals_safe_to_spend`). See
# finance/spend_plan.py for the model.

def _plan_month(default_from_data: bool = True) -> str:
    """The month the plan is being asked about. Defaults to the real one."""
    asked = request.args.get("month")
    if asked:
        return asked
    from datetime import date as _d
    return _d.today().strftime("%Y-%m")


def _bank_monthly(st) -> float:
    """What the piggy banks take out of this month, for the plan's arithmetic.

    Includes the catch-up on any bank that has been spent ahead of its funding,
    since that is money genuinely leaving this month.
    """
    from . import piggy
    return piggy.total_monthly(st.piggy_banks(), st.bank_charges_by_month())


def _allowance(st, txns=None) -> tuple[float, bool]:
    """What may be spent day to day this month, and whether the plan set it.

    Derived from the plan every time it is asked for, so the Today tab and the
    Plan tab cannot drift apart: change your income, add a commitment or open a
    piggy bank and the weekly number moves with it.

    Before the plan has an income in it there is nothing to derive, and a brand
    new ledger should still show something, so the fallback is your own median
    discretionary month. The second return value says which of the two you are
    looking at, because a budget taken from last year's spending deserves to be
    labelled as one.
    """
    from . import money_plan

    txns = st.all_transactions() if txns is None else txns
    income = st.float_setting("monthly_income", 0.0)
    if income > 0 and _focus(st) is not None:
        # Once you have split the monthly total yourself, the weekly number is
        # the part of that split that goes to discretionary categories.
        from . import groups as budget_lines
        lines = budget_lines.lines(st.category_groups())
        return money_plan.weekly_pool(st.budgets(), lines, txns), True
    if income > 0:
        amount = money_plan.monthly_allowance(
            income, st.fixed_costs(), st.float_setting("savings_target", 0.0),
            _bank_monthly(st), txns, bank_funded=st.bank_funded_categories())
        if amount > 0:
            return amount, True
    return spend_plan.suggest_monthly_amount(txns), False


def _plan_state(st, month: str) -> dict:
    txns = st.all_transactions()
    amount, _ = _allowance(st, txns)
    return spend_plan.compute(txns, amount, month, covered=st.covered_in(month))


# ── Plaid ────────────────────────────────────────────────────────────────
# The access token never crosses this boundary. Link hands the browser a
# public token, the browser hands it here, and what comes back is an item id.
# See finance/plaid_link.py.

@bp.get("/plaid/items")
def plaid_items():
    from . import plaid_link, secrets_box
    st = store()
    return jsonify({
        "configured": plaid_link.configured(),
        "environment": plaid_link.environment(),
        "encryption_ready": secrets_box.available(),
        "items": st.plaid_items(),
    })


@bp.post("/plaid/link-token")
def plaid_link_token():
    from . import plaid_link, secrets_box
    if not plaid_link.configured():
        return jsonify({"error": "Plaid isn't configured on this deployment."}), 501
    # Checked before Link opens rather than after: finishing the bank login
    # only to be told the token can't be stored would be a wasted trip, and
    # the alternative — storing it unencrypted — is not on the table.
    if not secrets_box.available():
        return jsonify({
            "error": "No encryption key is set, so a bank token can't be "
                     "stored safely. Set SPENDIE_SECRET_KEY and redeploy.",
        }), 503
    # With an item_id, Link opens in update mode to sign in to that bank again
    # (THL-120 C-04); the connection, its accounts and its history stay.
    item_id = str((request.get_json(silent=True) or {}).get("item_id") or "")
    access_token = None
    if item_id:
        access_token = store().plaid_token(item_id)
        if not access_token:
            return jsonify({"error": "That bank isn't linked any more."}), 404
    try:
        return jsonify(plaid_link.create_link_token(access_token=access_token))
    except Exception as exc:                          # noqa: BLE001
        return jsonify({"error": plaid_link.explain(exc),
                        "environment": plaid_link.environment()}), 502


@bp.post("/plaid/exchange")
def plaid_exchange():
    from . import plaid_link, secrets_box
    if not plaid_link.configured():
        return jsonify({"error": "Plaid isn't configured on this deployment."}), 501
    if not secrets_box.available():
        return jsonify({"error": "No encryption key is set."}), 503

    body = request.get_json(silent=True) or {}
    public_token = (body.get("public_token") or "").strip()
    if not public_token:
        return jsonify({"error": "No public_token supplied."}), 400

    try:
        item = plaid_link.exchange_public_token(
            store(), public_token, (body.get("institution") or "").strip())
    except Exception as exc:                          # noqa: BLE001
        return jsonify({"error": plaid_link.explain(exc)}), 502
    # THL-312: the toast says the bank's short name, not Plaid's long one.
    from .account_names import short_bank
    item = {**item, "short_bank": short_bank(item.get("institution") or "")}

    # Pull straight away so the card isn't linked-but-empty.
    try:
        synced = plaid_link.sync_all(store())
    except Exception as exc:                          # noqa: BLE001
        return jsonify({**item, "linked": True,
                        "sync_error": str(exc)})
    return jsonify({**item, "linked": True, "sync": synced})


@bp.post("/plaid/sync")
def plaid_sync():
    from . import plaid_link
    if not plaid_link.configured():
        return jsonify({"error": "Plaid isn't configured on this deployment."}), 501
    st = store()
    # Opening the app asks without `force`; linking, reconnecting and
    # switching an account on ask with it.
    if not (request.get_json(silent=True) or {}).get("force") and plaid_link.synced_recently(st):
        # Synced a moment ago, but a bank may still be owed its one-time
        # details refresh (2026-10-22): run just that, not a whole sync.
        refreshed = plaid_link.refresh_details_once(st, st.plaid_items())
        # New sorting rules apply at once, not only after the next full sync.
        from .categorize import RULES_VERSION
        from .pipeline import recategorize_all
        if st.setting("categories_version") != str(RULES_VERSION):
            recategorize_all(st)
            st.set_setting("categories_version", RULES_VERSION)
        return jsonify({"items": [], "imported": 0, "recent": True, "details_refreshed": refreshed})
    return jsonify(plaid_link.sync_all(st))


@bp.delete("/plaid/items/<item_id>")
def plaid_unlink(item_id: str):
    from . import plaid_link
    st = store()
    if not any(i["item_id"] == item_id for i in st.plaid_items()):
        return jsonify({"error": "No such linked bank."}), 404
    revoked = plaid_link.unlink(st, item_id)
    return jsonify({"ok": True, "revoked_at_plaid": revoked})


# ── Manual transactions ──────────────────────────────────────────────────

@bp.post("/transactions")
def add_manual_transaction():
    """Add a purchase by hand, refusing to create a duplicate silently.

    `account` (T-23) is "cash" or an account added by hand ("hand:3"): what
    it was paid with, or for money in (a negative amount, T-61) where it
    went. `income_kind` says what kind of income money in is."""
    from .parts import INCOME_KINDS
    body = request.get_json(silent=True) or {}
    st = store()

    where = {}
    account = body.get("account")
    if account == "cash":
        where = {"account_id": "cash", "account_name": "Cash"}
    elif account:
        hand = next((m for m in st.manual_accounts() if m["account_id"] == account), None)
        if hand is None:
            return jsonify({"error": "No such account."}), 400
        where = {"account_id": hand["account_id"], "account_name": hand["name"]}
    kind = body.get("income_kind")
    if kind is not None and kind not in INCOME_KINDS:
        return jsonify({"error": "Choose what kind of income it is."}), 400

    candidate = manual.build(
        body.get("date", ""), body.get("description", ""), body.get("amount"),
        category=body.get("category", ""), **where,
    )
    if candidate is None:
        return jsonify({"error": "Need a valid date, description and amount."}), 400
    if body.get("category") and body["category"] not in CATEGORIES:
        return jsonify({"error": f"Unknown category '{body['category']}'."}), 400

    existing = st.all_transactions()

    # An exact match is a duplicate outright; anything looser is reported so
    # you can decide, unless you already said to add it anyway.
    new, dupes = split_new([candidate], existing)
    if not new:
        return jsonify({
            "error": "That looks like a transaction already in your ledger.",
            "duplicate": True,
            "matches": manual.find_possible_duplicates(candidate, existing),
        }), 409

    matches = manual.find_possible_duplicates(candidate, existing)
    if matches and not body.get("confirm"):
        return jsonify({
            "needs_confirmation": True,
            "message": "Found something similar already — add it anyway?",
            "matches": matches,
            "preview": {"merchant": candidate.merchant, "date": candidate.date,
                        "amount": candidate.amount},
        }), 409

    if not candidate.category:
        apply_categories([candidate], st.overrides())
    st.add_transactions([candidate])
    if matches and body.get("confirm"):
        # She said it's a different purchase: never ask again (THL-165).
        st.add_duplicate(candidate.fingerprint, matches[0]["id"], state="different")
    if kind and candidate.amount < 0:
        st.set_income_type(candidate.fingerprint, kind)

    return jsonify({"ok": True, "id": candidate.fingerprint,
                    "merchant": candidate.merchant,
                    "category": candidate.category})


@bp.delete("/transactions/<txn_id>")
def delete_transaction(txn_id: str):
    if not store().delete_transaction(txn_id):
        return jsonify({"error": "No such transaction."}), 404
    return jsonify({"ok": True})


# ── Counted accounts ─────────────────────────────────────────────────────────
# The accounts whose balances count (AM-02), for the Anchor, debts and
# Growth › Projections' next 30 days.


def _counted_rules(st) -> dict[str, dict]:
    """The bank accounts whose balances count (AM-02), with the balances
    added by hand (AM-05) beside them as if a bank had reported them."""
    hidden = st.not_counted() | {aid for aid, s in st.account_settings().items()
                                 if s["removed"]}
    rules = {aid: r for aid, r in st.account_sync_rules().items() if aid not in hidden}
    for m in st.manual_accounts():
        if not m["counted"]:
            continue
        rules[m["account_id"]] = {
            "account_id": m["account_id"], "account_name": m["name"], "item_id": "",
            "enabled": True, "decided_by": "user",
            "account_type": "credit" if m["kind"] == "credit" else "depository",
            "account_subtype": "credit card" if m["kind"] == "credit" else m["kind"]}
    return rules


def _counted_balances(st) -> dict[str, dict]:
    """Bank-reported balances, with those added by hand (AM-05)."""
    out = dict(st.balances())
    for m in st.manual_accounts():
        out[m["account_id"]] = {"current": m["balance"], "available": None, "limit": None,
                                "currency": "", "as_of": m["updated_on"]}
    return out


# ── Piggy banks ──────────────────────────────────────────────────────────────
# Annual costs turned into a monthly commitment, and spending charged to them
# instead of to the month it fell in. See finance/piggy.py for the arithmetic.

def _bank_status(st) -> list[dict]:
    """Every bank with its derived figures, biggest contribution first."""
    from . import piggy

    charges = st.bank_charges_by_month()
    owned = st.bank_categories()
    rows = [{**b.to_dict(piggy.status(b, charges.get(b.id, {}))),
             "categories": owned.get(b.id, [])}
            for b in st.piggy_banks()]
    rows.sort(key=lambda r: (-r["monthly"], r["name"]))
    return rows


def _bank_categories(st, body: dict, bank_id: int | None):
    """The categories a bank form asked for, or the error to send back.

    `None` with no error means the form did not say, so nothing changes.
    """
    from . import groups as budget_lines

    if "categories" not in body:
        return None, None
    wanted = body.get("categories") or []
    if not isinstance(wanted, list) or not all(isinstance(c, str) for c in wanted):
        return None, "Categories must be a list of names."
    wanted = sorted({c.strip() for c in wanted if c.strip()})

    allowed = set(budget_lines.spend_categories())
    for category in wanted:
        if category not in allowed:
            return None, f"'{category}' is not spending a bank can pay for."

    names = {b.id: b.name for b in st.piggy_banks()}
    for other, categories in st.bank_categories().items():
        if other == bank_id:
            continue
        taken = [c for c in wanted if c in categories]
        if taken:
            return None, (f"{', '.join(taken)} {'is' if len(taken) == 1 else 'are'} "
                          f"already paid for by your {names.get(other, 'other')} "
                          "bank. A category can belong to one bank.")

    # A budget line holds either categories a bank pays for or ones with a
    # budget, never both — see groups.validate. Checked against the
    # ownership this change would leave.
    funded = {c for other, cats in st.bank_categories().items()
              if other != bank_id for c in cats} | set(wanted)
    _, error = budget_lines.validate(st.category_groups(), funded)
    if error:
        return None, error + " Choose the whole line instead."
    return wanted, None


def _travel_last_year(txns) -> float:
    """What travel cost over the last twelve months the ledger covers.

    Gross, not netted against a bank: this is the size of the cost a bank
    would have to be collecting for, which is the question being asked of it.
    """
    recent = set(sorted({t.month for t in txns})[-12:])
    return round(sum(share_amount(t) for t in txns if t.month in recent
                     and t.amount > 0 and (t.category or "") == "Travel"), 2)


def _suggested_bank(txns, banks: list) -> dict | None:
    """The bank to offer when there is not one yet.

    Travel, because it is the category the budget deliberately has no line
    for: its share is excluded from the split on the understanding that a
    bank is collecting for it instead. Offering anything else first would
    leave the one cost the plan does not cover uncovered.

    The target comes from her own last year of travel, rounded up to a round
    number, because a figure she can recognise is one she can correct. With
    no travel in the ledger there is nothing to suggest and the field is left
    empty rather than filled with a number from nowhere.
    """
    import math

    if banks:
        return None
    annual = _travel_last_year(txns)
    target = int(math.ceil(annual / 100.0) * 100) if annual >= 240 else None
    return {"name": "Travel", "cadence": "annual",
            "target": target, "annual_spend": annual,
            "categories": list(TRAVEL_BANK_CATEGORIES)}


@bp.get("/piggy")
def list_banks():
    st = store()
    rows = _bank_status(st)
    return jsonify({
        "banks": rows,
        "monthly_total": round(sum(r["monthly"] for r in rows), 2),
        "balance_total": round(sum(r["balance"] for r in rows), 2),
        # What opening one costs the month, so the Plan tab's leftover and this
        # page quote the same figure.
        "income": st.float_setting("monthly_income", 0.0),
        # The first bank anyone should open, prefilled from their own history.
        "suggested": _suggested_bank(st.all_transactions(), rows),
        "bank_funded": sorted(st.bank_funded_categories()),
        # What a bank can be told to pay for: any spending category.
        "spend_categories": _spend_categories(),
    })


def _spend_categories() -> list[str]:
    from . import groups as budget_lines
    return budget_lines.spend_categories()


@bp.post("/piggy")
def add_bank():
    from . import piggy

    body = request.get_json(silent=True) or {}
    name = str(body.get("name", "")).strip()
    cadence = str(body.get("cadence") or piggy.ANNUAL)
    target_date = (str(body.get("target_date")).strip()
                   if body.get("target_date") else None)
    try:
        target = float(body.get("target", 0))
        opening = float(body.get("opening", 0) or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Amounts must be numbers."}), 400

    error = piggy.validate(name, target, cadence, target_date)
    if error:
        return jsonify({"error": error}), 400
    if opening < 0:
        return jsonify({"error": "What is already set aside cannot be negative."}), 400
    if opening > target:
        return jsonify({"error": "That is already more than the target. "
                                 "Raise the target, or lower what is set aside."}), 400

    from datetime import date as _d
    st = store()
    if any(b.name.lower() == name.lower() for b in st.piggy_banks()):
        return jsonify({"error": f"You already have a piggy bank called {name}."}), 400
    categories, error = _bank_categories(st, body, None)
    if error:
        return jsonify({"error": error}), 400

    from . import anchor as anchor_math
    today = _d.fromisoformat(_today_iso())
    # A treasure chest fills from the Anchor on the 1st (THL-230): one
    # started today (`from: next_first`, the Save page) takes its first
    # amount on the next 1st, unless today is the 1st. A piggy bank opened
    # the older way still starts this month.
    start = today.strftime("%Y-%m")
    if body.get("from") == "next_first" and today.day != 1:
        start = anchor_math.add_months(start, 1)
    bank_id = st.add_piggy_bank(
        name, target, cadence, target_date if cadence == piggy.ONCE else None,
        start, opening, str(body.get("note") or ""))
    if categories is not None:
        st.set_bank_categories(bank_id, categories)
    return jsonify({"ok": True, "id": bank_id})


@bp.patch("/piggy/<int:bank_id>")
def edit_bank(bank_id: int):
    from . import piggy

    body = request.get_json(silent=True) or {}
    st = store()
    bank = st.piggy_bank(bank_id)
    if bank is None:
        return jsonify({"error": "No such piggy bank."}), 404

    name = str(body.get("name", bank.name)).strip()
    cadence = str(body.get("cadence") or bank.cadence)
    target_date = body.get("target_date", bank.target_date)
    target_date = str(target_date).strip() if target_date else None
    try:
        target = float(body.get("target", bank.target))
        opening = float(body.get("opening", bank.opening) or 0)
    except (TypeError, ValueError):
        return jsonify({"error": "Amounts must be numbers."}), 400

    # A bank already past its date keeps that date on an unrelated edit:
    # re-validating it would reject renaming a trip you have come back from.
    check_date = target_date if target_date != bank.target_date else None
    error = piggy.validate(name, target, cadence,
                           target_date if cadence == piggy.ONCE else None,
                           today=None if check_date else bank.start_month + "-01")
    if error:
        return jsonify({"error": error}), 400
    if any(b.name.lower() == name.lower() and b.id != bank_id
           for b in st.piggy_banks()):
        return jsonify({"error": f"You already have a piggy bank called {name}."}), 400
    categories, error = _bank_categories(st, body, bank_id)
    if error:
        return jsonify({"error": error}), 400

    st.update_piggy_bank(bank_id, name, target, cadence,
                         target_date if cadence == piggy.ONCE else None,
                         opening, str(body.get("note", bank.note) or ""))
    if categories is not None:
        st.set_bank_categories(bank_id, categories)
    return jsonify({"ok": True})


@bp.delete("/piggy/<int:bank_id>")
def remove_bank(bank_id: int):
    """Close a bank, putting whatever was charged to it back into its months."""
    st = store()
    charged = st.charged_to_banks().get(bank_id, 0.0)
    if not st.delete_piggy_bank(bank_id):
        return jsonify({"error": "No such piggy bank."}), 404
    return jsonify({"ok": True, "released": round(charged, 2)})


@bp.post("/piggy/<int:bank_id>/allocate")
def allocate_to_bank(bank_id: int):
    """Charge a transaction to a bank: her share of it, never more.

    With savings in her Anchor the whole share leaves the month, even past
    what the bank holds: the shortfall comes off the Anchor until she moves
    the money, and the reply says how much (`short`). With no Anchor savings
    the bank pays what it holds and the rest stays in the month (decision 1).
    """
    from . import piggy

    body = request.get_json(silent=True) or {}
    txn_id = str(body.get("txn_id", "")).strip()
    if not txn_id:
        return jsonify({"error": "Which transaction?"}), 400

    st = store()
    bank = st.piggy_bank(bank_id)
    if bank is None:
        return jsonify({"error": "No such piggy bank."}), 404
    txn = st.get_transaction(txn_id)
    if txn is None:
        return jsonify({"error": "No such transaction."}), 404
    if txn.amount <= 0:
        return jsonify({"error": "Only a charge can come out of a piggy bank. "
                                 "A refund or a payment is money coming back."}), 400

    # Part of a charge, when the bank paid only some of it (the redesign's
    # Pay from a piggy bank). Left out, the whole charge.
    amount = txn.amount
    explicit = body.get("amount") is not None
    if body.get("amount") is not None:
        try:
            amount = round(float(body["amount"]), 2)
        except (TypeError, ValueError):
            return jsonify({"error": "Enter an amount."}), 400
        if amount <= 0 or amount > txn.amount + 0.005:
            return jsonify({"error": "That’s more than the charge."}), 400
    # More than the chest holds (decision 1): with savings in her Anchor the
    # chest pays it all and the shortfall comes off the Anchor until she moves
    # the money; with none, the chest pays what it holds and the rest stays in
    # the month.
    # Only her part of the charge is the bank's to pay: on a shared or joint
    # charge, her share (the logic review, gap 5).
    from .analytics import share_amount
    amount = round(min(amount, max(share_amount(txn), 0.0)), 2)
    before = piggy.status(bank, st.bank_charges_by_month().get(bank_id, {}))
    held = before.get("held", before["available"])
    short = round(max(amount - max(held, 0.0), 0.0), 2)
    if short and not _json_setting(st, "anchor_accounts", []):
        amount = round(max(held, 0.0), 2)
        if amount <= 0:
            return jsonify({"error": f"{bank.name} is empty, so this stays in your month."}), 400
        short = 0.0
    st.allocate(txn_id, bank_id, amount)
    played = piggy.status(bank, st.bank_charges_by_month().get(bank_id, {}))
    return jsonify({
        "ok": True,
        "charge": round(txn.amount, 2),
        # What leaves the month, whatever the bank holds. What is worth
        # reporting is what the bank has left this year.
        "covered": round(amount, 2),
        # What the chest paid beyond what it held, now off the Anchor.
        "short": short,
        "available": played["available"],
        "over": played["over"],
        "behind_by": played["behind_by"],
        "monthly": played["monthly"],
        "base_monthly": played["base_monthly"],
        "caught_up_by": played["caught_up_by"],
        "behind": played["behind"],
        "bank": bank.name,
    })


@bp.delete("/piggy/allocations/<txn_id>")
def unallocate_from_bank(txn_id: str):
    """Put a charge back into the month it happened in."""
    if not store().unallocate(txn_id):
        return jsonify({"error": "That charge isn't allocated to a piggy bank."}), 404
    return jsonify({"ok": True})


@bp.delete("/piggy/draws/<int:draw_id>")
def undo_draw(draw_id: int):
    """Put back money a bank lent the month.

    Asking "can I buy this?" used to take the money out there and then, before
    anything was bought. It no longer does; this undoes the ones it took.
    """
    if not store().delete_draw(draw_id):
        return jsonify({"error": "No such draw."}), 404
    return jsonify({"ok": True})


# ── Goals: the Anchor, treasure chests and the saving goal ──────────────────
# The Save page (Pearl Handoff, THL-131, THL-132, THL-179; THL-229/THL-230).
# The Anchor is the cash savings she picks, less what her treasure chests
# hold; chests are the piggy banks above under the name the page gives them,
# filling from the Anchor each month; the saving goal is the plan's. See
# finance/anchor.py.

# Plaid subtypes the Anchor can count. Chequing is offered but unticked: it is
# everyday spending, usually best left out. Investment accounts aren't offered.
_ANCHOR_SAVINGS = {"savings", "money market", "hsa", "cash management"}
_ANCHOR_CHEQUING = {"checking", "chequing", "prepaid", "paypal"}


def _date_today():
    from datetime import date as _d
    return _d.fromisoformat(_today_iso())


def _today_iso() -> str:
    from datetime import date as _d
    return _d.today().isoformat()


def _json_setting(st, key: str, default):
    import json
    raw = st.setting(key)
    if raw in (None, ""):
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default


def _unusual_months(st) -> set[str]:
    """Months she left out of her usual (THL-59): a move, a car repair. One
    list, read by the Anchor's pace, the usual month (Home's snapshot,
    budgets) and Growth › Insights."""
    return set(_json_setting(st, "anchor_unusual", []))


def _anchor_accounts(st) -> list[dict]:
    """Accounts the Anchor could count, with what each holds now: linked
    savings and chequing accounts, and savings accounts added by hand
    (AM-10's "Part of my Anchor")."""
    import re
    balances = _counted_balances(st)
    hand = {m["account_id"]: m for m in st.manual_accounts()}
    out = []
    for aid, rule in _counted_rules(st).items():
        ptype = (rule["account_type"] or "").lower()
        subtype = (rule["account_subtype"] or "").lower()
        if ptype != "depository" and subtype not in _ANCHOR_SAVINGS | _ANCHOR_CHEQUING:
            continue
        held = (balances.get(aid) or {}).get("current")
        if held is None:
            continue
        name = rule["account_name"]
        m = re.search(r"••\s*(\d{2,4})\s*$", name)
        by_hand = hand.get(aid)
        out.append({
            "account_id": aid,
            "name": rule.get("label") or name,
            "mask": (by_hand.get("last4") or "") if by_hand else (m.group(1) if m else ""),
            "kind": "savings" if subtype in _ANCHOR_SAVINGS else "chequing",
            "balance": round(float(held), 2),
            "suggested": subtype in _ANCHOR_SAVINGS,
            "source": "hand" if by_hand else "linked",
        })
    out.sort(key=lambda a: (a["kind"] != "savings", a["name"].lower()))
    return out


def _chests_held(st, rows: list[dict] | None = None) -> float:
    """What the treasure chests hold now, together (never below nothing)."""
    rows = _bank_status(st) if rows is None else rows
    return round(sum(max(r["held"], 0.0) for r in rows), 2)


def _anchor(st, txns, today: str) -> dict:
    """Everything the Anchor card, its detail and its projection need
    (THL-230): the picked savings less what the chests hold, how many months
    of Essentials that covers, and when it is likely to cover three."""
    from . import anchor as anchor_math
    from .analytics import invested_in
    from .growth_insights import chest_monthly

    available = _anchor_accounts(st)
    chosen = set(_json_setting(st, "anchor_accounts", []))
    started = st.setting("anchor_started") not in (None, "") or bool(chosen)
    counting = [a for a in available if a["account_id"] in chosen]
    savings = sum(a["balance"] for a in counting)
    banks = _bank_status(st)
    # A chest that paid more than it held lent the rest from her savings: it
    # comes off the Anchor until she moves the money (decision 1).
    chests = _chests_held(st, banks) + round(sum(max(-r["held"], 0.0) for r in banks), 2)
    unusual = _unusual_months(st)
    suggestion = anchor_math.essentials(txns, today, unusual=unusual)
    usual = suggestion["amount"] if suggestion else None
    earned = st.setting("anchor_earned_on") not in (None, "")
    status = anchor_math.status(savings, chests, usual, earned)
    # Three months is reached once: the first time it is, say so for good.
    if started and status["full"] and not earned:
        st.set_setting("anchor_earned_on", today)

    charges = st.bank_charges_by_month()
    piggy_banks = st.piggy_banks()

    def chests_took(month: str) -> float:
        return chest_monthly(piggy_banks, charges, month) / 100.0

    months = anchor_math.saved_by_month(txns, today, chests_by_month=chests_took)
    pace = anchor_math.pace(months, unusual)
    projection = anchor_math.projection(status["to_go"], pace, today) if started else None
    if projection and projection["state"] == "none":
        from .insights.recurring import detect_recurring, recurring_summary
        projection["subscriptions_monthly"] = round(
            recurring_summary(detect_recurring(txns))["monthly_total"], 2)

    return {
        "started": started,
        "started_on": st.setting("anchor_started") or None,
        "earned_on": st.setting("anchor_earned_on") or None,
        "accounts": sorted(chosen),
        **status,
        "counting": counting,
        "available_accounts": available,
        "suggestion": suggestion,
        "pace_months": [{**m, "unusual": m["month"] in unusual} for m in months[:6]],
        "unusual": sorted(unusual),
        "pace": pace,
        "projection": projection,
        "recent": anchor_math.recent_saves(txns),
        # This month so far, for the hero's "+$300 this month": transfers
        # marked Saved, less any taken back out.
        "saved_this_month": invested_in(txns, today[:7]) if started else 0.0,
        # What the chests take from the Anchor each month now.
        "chests_monthly": round(chests_took(today[:7]), 2),
    }


def _chest(row: dict) -> dict:
    """A piggy bank as the Goals page shows it: a treasure chest.

    What is in it is what has been set aside less what it has paid for, never
    shown below nothing. It is ready to open once that reaches the target.
    Ready by is the date for a dated chest, and the end of its year for one
    that comes round every year.
    """
    held = max(row["held"], 0.0)
    target = row["target"]
    # Before its first 1st a chest takes nothing yet; the card still says what
    # it will take, never "$0 a month".
    monthly = row["monthly"] if row["monthly"] > 0.005 else row["base_monthly"]
    ready_by = (row["target_date"][:7] if row["cadence"] == "once" and row["target_date"]
                else row["year_end"])
    return {
        "id": row["id"],
        "name": row["name"],
        "target": target,
        "cadence": row["cadence"],
        "target_date": row["target_date"],
        "start_month": row["start_month"],
        "opening": row["opening"],
        "monthly": round(monthly, 2),
        "base_monthly": row["base_monthly"],
        "catch_up": row["catch_up"],
        "catching_up": row["catch_up"] > 0.005,
        "caught_up_by": row["caught_up_by"],
        "held": round(held, 2),
        "to_go": round(max(target - held, 0.0), 2),
        "share": round(min(held / target, 1.0), 4) if target > 0 else 0.0,
        "ready": target > 0 and held >= target - 0.005,
        "ready_by": ready_by,
        "categories": row.get("categories", []),
    }


@bp.get("/home")
def home():
    """What the bare Home draws (2026-10-21), and the month's numbers behind
    the rest of the app: safe to spend, the usual month, savings so far,
    how many transactions need a look, and any bank connection that needs
    her. The path, wins, calendar strip, carry-over question, cards, budgets
    and snapshot that the old Home drew are gone with it.
    """
    from datetime import date as _date
    from . import milestones, safe_to_spend, savings, usual_month, weekly

    st = store()
    today = _date.fromisoformat(_today_iso())
    txns = st.all_transactions()
    told_income = st.float_setting("home_income", 0.0)
    told_rent = st.float_setting("home_rent", 0.0)
    debts = _debts(st, txns, today)
    sts = _home_sts(st, txns, today, debts)
    types = {aid: r.get("account_type") or ""
             for aid, r in st.account_sync_rules().items() if r.get("enabled")}
    failed = any(i.get("last_error") for i in st.plaid_items())
    state = safe_to_spend.home_state(
        txns, today, sts, account_types=types, linking_failed=failed,
        told_income=told_income, told_rent=told_rent)
    from . import kinds as kinds_mod
    kinds = kinds_mod.kind_map(st, txns, today)
    usual = usual_month.usual(txns, today, unusual=_unusual_months(st), kinds=kinds)
    from .review import for_store
    review = for_store(st)
    return jsonify({
        "month": today.strftime("%Y-%m"),
        "today": today.isoformat(),
        "safe_to_spend": sts,
        "data_state": state,
        # TEST-35: one number on every screen. Needs a look lists rows; the
        # pattern questions are Quick sort's own cards, so Home's "to sort"
        # leaves them out, as the tab badge does.
        "review_count": max(0, review.get("count", 0) - len(review.get("pattern_asks") or [])),
        "pearl_sorted": review.get("pearl_sorted", 0),
        # REDESIGN-18: the streak's "sorted": her answers plus what Pearl
        # sorted itself, over the same window as the count to sort.
        "sorted": review.get("pearl_sorted", 0) + review.get("you_sorted", 0),
        # AI-01 (Pearl sorts for you, P1a): how many it sorted in the last 7 days.
        "pattern_week": __import__("finance.pattern_sort", fromlist=["this_week"]).this_week(st, today.isoformat()),
        # A note on Home, not a question (the redesign, decision 8).
        "paycheque_note": next((it for it in review.get("three_pay_month") or [] if not it.get("skipped")), None),
        "savings": savings.this_month(st, txns, today),
        "connections": milestones.connections(st.plaid_items(), st.account_sync_rules()),
        "usual_month": usual,
        "week": weekly.week(txns, today, sts),
        "debts": debts,
        # Insights' "For you" cards and the usual-month snapshot read here too.
        "recommendations": _recommendations(st, txns, today, sts, usual),
        "snapshot": usual_month.snapshot(
            txns, today, sts, usual,
            comparisons_from=state["comparisons_from"],
            saved=savings.put_away_month(st, txns, today.strftime("%Y-%m")), kinds=kinds),
    })


def _home_sts(st, txns, today, debts: dict | None = None) -> dict:
    """Safe to spend this month, from the ledger and what she told us, with
    debt minimums among the bills (THL-49 D1, D2). Remembered for the request
    (finance/memo.py): the list, Quick sort and a change's impact ask too."""
    from .memo import remember_for
    return remember_for(txns, ("sts", st.path, st.url, st.schema, today, debts is None),
                        lambda: _compute_home_sts(st, txns, today, debts))


ALLOWANCE_PERIODS = ("month", "year")


def _allowance_period(st) -> str:
    """Home's This month / This year switch (product owner, 2026-12-06).
    "month": the Allowance is this month on its own, nothing carried in.
    "year": last month's Leftover carries in (2026-11-28), afresh each
    January. Kept per person in the "allowance_period" setting."""
    got = str(st.setting("allowance_period") or "")
    return got if got in ALLOWANCE_PERIODS else "year"


def _compute_home_sts(st, txns, today, debts: dict | None = None) -> dict:
    from . import debts as debt_math, income_bills, safe_to_spend, savings, your_plan
    debts = debts if debts is not None else _debts(st, txns, today)
    period = _allowance_period(st)
    return {**safe_to_spend.compute(
        txns, today,
        entered_income=st.float_setting("monthly_income", 0.0),
        told_income=st.float_setting("home_income", 0.0),
        told_rent=st.float_setting("home_rent", 0.0),
        overridden=bool(_json_setting(st, "income_overrides", [])),
        debt_bills=debt_math.bills(debts["debts"], txns, today,
                                   safe_to_spend.recurring_bills(txns, today)),
        confirm=income_bills.load(st),
        # From last month (2026-11-28): last month's Leftover, as the
        # month picker has it.
        leftover=_last_month_left(st, txns, today) if period == "year" else None,
        carry=period == "year",
        moved_to_savings=savings.put_away_month(st, txns, today.strftime("%Y-%m")),
        # Your plan, only once she uses it (YP-02): {} until then.
        plan=your_plan.in_use(your_plan.load(st)),
        # Her savings % from set-up (O-10s) is set aside automatically.
        saving_rate=st.float_setting("savings_rate", 0.0),
    ), "period": period}


@bp.put("/home/allowance-period")
def home_allowance_period():
    """Home's This month / This year switch: {"period": "month" | "year"}.
    Answers with the Allowance it gives."""
    from datetime import date as _date
    period = (request.get_json(silent=True) or {}).get("period")
    if period not in ALLOWANCE_PERIODS:
        return jsonify({"error": "Choose This month or This year."}), 400
    st = store()
    st.set_setting("allowance_period", period)
    txns = st.all_transactions()
    return jsonify({"safe_to_spend": _home_sts(st, txns, _date.fromisoformat(_today_iso()))})


def _last_month_left(st, txns, today) -> float | None:
    """Last month's Leftover (`_month_results`), or None before her history
    or before the carry starts (only its refunds and late charges come in)."""
    last = (today.replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
    got = _month_results(st, txns).get(last) or {}
    return got["left"] if got.get("carries") else None


def _recommendations(st, txns, today, sts: dict, usual: dict) -> list[dict]:
    """Up to two cards (THL-12 E08), the biggest yearly impact first."""
    from . import anchor as anchor_math, recommendations as rec
    anchor = _anchor(st, txns, today.isoformat())
    chequing = {a["account_id"]: a["balance"] for a in _anchor_accounts(st)
                if a["kind"] == "chequing"}
    income = next((r for r in sts.get("rows", []) if r["key"] == "income"), None)
    essentials = anchor_math.essentials(txns, today.isoformat())
    cards = [
        rec.trend(txns, today, usual),
        rec.subscriptions(txns, today),
        rec.pace(anchor, (income or {}).get("paycheques") or 1),
        rec.idle(anchor, rec.lowest_balance(chequing, txns, today),
                 essentials["average"] if essentials else None),
    ]
    return rec.choose(cards, _json_setting(st, "rec_dismissed", {}), today)


@bp.put("/recommendations/<kind>/dismiss")
def dismiss_recommendation(kind):
    """ "Not for me" (THL-62): hide this type for 30 days."""
    import json
    from . import recommendations as rec
    if kind not in rec.TYPES:
        return jsonify({"error": "No such suggestion."}), 404
    st = store()
    dismissed = _json_setting(st, "rec_dismissed", {})
    dismissed[kind] = _today_iso()
    st.set_setting("rec_dismissed", json.dumps(dismissed))
    return jsonify({"type": kind, "hidden_until": _hidden_until(dismissed[kind])})


@bp.delete("/recommendations/<kind>/dismiss")
def undo_dismiss_recommendation(kind):
    """Undo on the toast: show this type again."""
    import json
    from . import recommendations as rec
    if kind not in rec.TYPES:
        return jsonify({"error": "No such suggestion."}), 404
    st = store()
    dismissed = _json_setting(st, "rec_dismissed", {})
    dismissed.pop(kind, None)
    st.set_setting("rec_dismissed", json.dumps(dismissed))
    return jsonify({"type": kind, "hidden_until": None})


def _hidden_until(on: str) -> str:
    from datetime import date as _date, timedelta
    from . import recommendations as rec
    return (_date.fromisoformat(on) + timedelta(days=rec.DISMISS_DAYS)).isoformat()


def _debts(st, txns, today) -> dict:
    """Remembered for the request (finance/memo.py); see `_compute_debts`."""
    from .memo import remember_for
    return remember_for(txns, ("debts", st.path, st.url, st.schema, today),
                        lambda: _compute_debts(st, txns, today))


def _compute_debts(st, txns, today) -> dict:
    """Every debt (THL-49), with the rate and minimum she added (D-03)."""
    from . import debts as debt_math
    return debt_math.build(_counted_rules(st), _counted_balances(st), st.first_balances(),
                           txns, _json_setting(st, "debt_details", {}), today)


def _category_budgets(st, txns, today, sts: dict, usual: dict | None = None,
                      comparisons_from: str | None = None) -> dict:
    """Budgets per category (THL-168), from her usual month and the % she set."""
    from . import category_budgets, usual_month
    usual = (usual if usual is not None
             else usual_month.usual(txns, today, unusual=_unusual_months(st)))
    bills = next((r["lines"] for r in sts.get("rows", []) if r["key"] == "bills"), [])
    return category_budgets.build(txns, today, usual, _json_setting(st, "category_budgets", {}),
                                  bills, comparisons_from)


@bp.get("/category-budgets")
def category_budgets_page():
    """B-01: every budget this month, largest first."""
    from datetime import date as _date
    from . import safe_to_spend, usual_month
    st = store()
    today = _date.fromisoformat(_today_iso())
    txns = st.all_transactions()
    sts = _home_sts(st, txns, today)
    covered = usual_month.covered_months(txns, today, unusual=_unusual_months(st))
    starts = None
    if not covered:
        state = safe_to_spend.home_state(txns, today, sts,
                                         told_income=st.float_setting("home_income", 0.0),
                                         told_rent=st.float_setting("home_rent", 0.0))
        starts = state.get("comparisons_from")
    return jsonify(_category_budgets(st, txns, today, sts, comparisons_from=starts))


@bp.put("/category-budgets")
def set_category_budget():
    """B-02: one budget as a percent of usual, 50% to 150% in 5% steps (B3).
    100% clears it back to the usual month."""
    import json
    from . import category_budgets

    body = request.get_json(silent=True) or {}
    category = str(body.get("category") or "").strip()
    pct = body.get("pct")
    if not category:
        return jsonify({"error": "Choose a category."}), 400
    if isinstance(pct, bool) or not category_budgets.valid_pct(pct):
        return jsonify({"error": "Choose a share of usual from 50% to 150%, in steps of 5%."}), 400
    st = store()
    pcts = _json_setting(st, "category_budgets", {})
    if int(pct) == 100:
        pcts.pop(category, None)
    else:
        pcts[category] = int(pct)
    st.set_setting("category_budgets", json.dumps(pcts))
    return category_budgets_page()


@bp.get("/debts")
def debts_page():
    """D-02: every debt, the total, and this month's minimums."""
    from datetime import date as _date
    st = store()
    return jsonify(_debts(st, st.all_transactions(), _date.fromisoformat(_today_iso())))


@bp.put("/debts/<account_id>")
def debt_details(account_id):
    """D-03: the rate, minimum and due day the bank doesn't share. Each can
    be cleared by sending it empty."""
    import json
    from . import debts as debt_math

    st = store()
    rule = st.account_sync_rules().get(account_id)
    if not rule or not debt_math.kind_of(rule):
        return jsonify({"error": "That account isn't one Pearl sees as a debt."}), 404
    body = request.get_json(silent=True) or {}
    details = _json_setting(st, "debt_details", {})
    entry = dict(details.get(account_id) or {})
    limits = {"rate": (0, 100, "Enter the interest rate as a percent, like 5.7."),
              "minimum": (0, 1_000_000, "Enter the minimum payment, like 120."),
              "due_day": (1, 31, "Enter the day of the month it's due, from 1 to 31.")}
    for key, (low, high, message) in limits.items():
        if key not in body:
            continue
        raw = body[key]
        if raw in (None, ""):
            entry.pop(key, None)
            continue
        try:
            value = float(str(raw).replace("%", "").replace("$", "").replace(",", ""))
        except ValueError:
            return jsonify({"error": message, "field": key}), 400
        if not low <= value <= high or (key == "due_day" and value != int(value)):
            return jsonify({"error": message, "field": key}), 400
        entry[key] = int(value) if key == "due_day" else round(value, 2)
    if entry:
        details[account_id] = entry
    else:
        details.pop(account_id, None)
    st.set_setting("debt_details", json.dumps(details))
    return debts_page()


FOCUS_KEY = "budget_focus"


def _focus(st) -> list[str] | None:
    """The budget lines you chose to focus on, or None before you have.

    None is the state before setup: the plan's own split still drives the
    weekly number until you have divided the monthly total yourself.
    """
    import json

    raw = st.setting(FOCUS_KEY)
    if raw is None:
        return None
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else None


# ── Exclusions ───────────────────────────────────────────────────────────────
# Leave a transaction out, or every transaction like it. An exclusion is your
# decision and wins over every rule; excluded rows stay listed and can be put
# back. See finance/exclusions.py.

def _reclassify(st) -> None:
    """Sort the ledger again after a change. Once per request unless
    something was written since (2026-11-19): a mark could run it twice."""
    from .pipeline import classify_ledger
    from .store import dirty_seq
    key = (st.path, st.url, st.schema)
    done = g.get("_classified", {}) if has_request_context() else {}
    if done.get(key) == dirty_seq():
        return
    classify_ledger(st)
    if has_request_context():
        done[key] = dirty_seq()
        g._classified = done


@bp.put("/transactions/<txn_id>/exclude")
def exclude_transaction(txn_id: str):
    st = store()
    if st.get_transaction(txn_id) is None:
        return jsonify({"error": "No such transaction."}), 404
    body = request.get_json(silent=True) or {}
    reason = " ".join(str(body.get("reason") or "").split())[:200]
    if not reason:
        return jsonify({"error": "Say why, so you can tell later."}), 400
    st.exclude(txn_id, reason)
    _reclassify(st)
    return jsonify({"ok": True, "transaction": st.get_transaction(txn_id).to_dict()})


@bp.delete("/transactions/<txn_id>/exclude")
def include_transaction(txn_id: str):
    st = store()
    if not st.include(txn_id):
        t = st.get_transaction(txn_id)
        if t is not None and t.account_id in st.not_counted():
            return jsonify({"error": "This account isn’t in your budget. You can count "
                                     "it again from Profile › Accounts."}), 409
        return jsonify({"error": "That transaction isn't excluded."}), 404
    _reclassify(st)
    return jsonify({"ok": True, "transaction": st.get_transaction(txn_id).to_dict()})


@bp.get("/exclusions")
def list_exclusions():
    st = store()
    rules = st.exclusion_rules()
    if any(r.get("account_id") for r in rules):
        names = {}
        for t in st.all_transactions():
            names.setdefault(t.account_id, t.account_label)
        for r in rules:
            r["account_name"] = names.get(r.get("account_id") or "", r.get("account_id"))
    return jsonify({"rules": rules})


@bp.post("/exclusions")
def add_exclusion():
    """A rule for every transaction like this, now and later. `?dry=1` says
    how many it would catch without saving it."""
    from .exclusions import clean, matching
    st = store()
    rule, problem = clean(request.get_json(silent=True) or {})
    if problem:
        return jsonify({"error": problem}), 400
    txns = st.all_transactions()
    caught = [t for t in matching(rule, txns)]
    if request.args.get("dry"):
        return jsonify({"matches": len(caught),
                        "total": round(sum(abs(t.amount) for t in caught), 2),
                        "sample": [_txn_brief(t) for t in caught[:5]]})
    rule_id = st.add_exclusion_rule(rule)
    _reclassify(st)
    return jsonify({"ok": True, "id": rule_id, "matches": len(caught)}), 201


@bp.delete("/exclusions/<int:rule_id>")
def delete_exclusion(rule_id: int):
    st = store()
    if not st.delete_exclusion_rule(rule_id):
        return jsonify({"error": "No such rule."}), 404
    _reclassify(st)
    return jsonify({"ok": True})


# ── Income types ─────────────────────────────────────────────────────────────

@bp.put("/transactions/<txn_id>/income-type")
def set_income_type(txn_id: str):
    from .income import KINDS
    st = store()
    t = st.get_transaction(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    kind = (request.get_json(silent=True) or {}).get("kind")
    if kind not in KINDS:
        return jsonify({"error": "Choose a kind of income."}), 400
    from .impact import snapshot, undo_payload
    before = snapshot(st, st.all_transactions())
    was = t.income_type if t.income_type_source == "user" else None
    if t.category != "Income":
        # Calling something a gift or a paycheque makes it income.
        st.set_transaction_category(txn_id, "Income")
    st.set_income_type(txn_id, kind, "user")
    # With Always on for this payer, the rule follows her new answer.
    from . import income_kind_rules
    if income_kind_rules.rule_for(st, t):
        income_kind_rules.remember(st, t, kind)
    from .joint import claim_deposit
    claimed: dict = {}
    claim_deposit(st, t, claimed)
    _reclassify(st)
    undo = undo_payload(before, snapshot(st, st.all_transactions()))
    undo["marks"] = {"income_type": {txn_id: was}, **claimed}
    return jsonify({"ok": True, "transaction": st.get_transaction(txn_id).to_dict(), "undo": undo})


@bp.put("/transactions/<txn_id>/income-always")
def set_income_always(txn_id: str):
    """Always for the payer, on income (2026-11-08): on, every deposit from
    them counts as this one's kind; off, the rule goes and what it sorted stays."""
    from . import income_kind_rules
    from .income import KINDS
    st = store()
    t = st.get_transaction(txn_id)
    if t is None:
        return jsonify({"error": "No such transaction."}), 404
    if t.amount >= 0:
        return jsonify({"error": "Only money coming in."}), 400
    if (request.get_json(silent=True) or {}).get("on"):
        kind = t.income_type or "other"
        if kind not in KINDS:
            kind = "other"
        if not income_kind_rules.remember(st, t, kind):
            return jsonify({"error": "Pearl can’t tell who sent this, so it can’t remember them."}), 400
        _reclassify(st)
        name = (income_kind_rules.rule_for(st, t) or {}).get("name") or t.merchant
        return jsonify({"ok": True, "on": True, "title": f"Always {KINDS[kind]} from {name}."})
    income_kind_rules.forget(st, t)
    return jsonify({"ok": True, "on": False, "title": "Pearl will ask about the next one."})


# ── Review ───────────────────────────────────────────────────────────────────

@bp.get("/review")
def review_queue():
    from .review import for_store
    return jsonify(for_store(store()))


@bp.get("/review/sorted")
def review_sorted():
    """Sorted today (view=today) or Pearl sorted (view=pearl), as rows."""
    from .review import sorted_view
    view = request.args.get("view")
    if view not in ("today", "pearl"):
        return jsonify({"error": "Which list?"}), 400
    return jsonify({"rows": sorted_view(store(), view, _today_iso())})


@bp.before_request
def _already_have_it():
    """A read the phone already holds this version of is a 304; a write the
    phone already made gets its earlier answer (finance/changed.py)."""
    from . import changed
    if not changed.concerns(request.path, request.method):
        return None
    try:
        st = store()
    except Exception:                                            # noqa: BLE001
        return None
    if request.method == "GET":
        return changed.not_modified(st, _today_iso())
    return changed.claim(st)


@bp.after_request
def _remember_the_answer(response):
    """Registered first, so it runs last: the answer kept for a repeated
    write is the one the phone saw, envelope and Undo entry included."""
    from . import changed
    if g.get("_op_id") is None:
        return response
    try:
        st = store()
    except Exception:                                            # noqa: BLE001
        return response
    return changed.record(st, response)


def _changed_rows(st, ids: set[str]) -> dict[str, dict]:
    """The rows a write touched, as the transactions list describes them.
    Only the rows the list shows (2026-11-20): one that the write left out
    (a deposit split into parts, a row she excluded) is reported removed,
    so the phone drops it instead of keeping a stale copy."""
    from . import txlist
    looking, mark = _needs_a_look(st)
    rows = _txlist_rows(st, everything=True, only=ids)
    shown = {t.fingerprint for t in txlist.listed([t for t, _ in rows])}
    picked = [(t, mark(r)) for t, r in rows if t.fingerprint in ids and t.fingerprint in shown]
    return {t.fingerprint: r for t, r in zip((t for t, _ in picked), _with_rules(st, picked))}


@bp.after_request
def _note_an_answer(response):
    """Every answer lands in Sorted today, whichever way it was given."""
    from . import sorted_log
    if response.status_code != 200 or request.args.get("dry"):
        return response
    body = request.get_json(silent=True) if request.is_json else None
    body = body if isinstance(body, dict) else {}
    if request.path.endswith("/transactions/undo"):
        if isinstance(body.get("entry"), str):
            sorted_log.forget(store(), _today_iso(), body["entry"])
        return response
    txn_id = sorted_log.answered(request.method, request.path, body)
    if not txn_id or not response.is_json:
        return response
    reply = response.get_json(silent=True)
    if not isinstance(reply, dict):
        return response
    entry = sorted_log.record(store(), _today_iso(), txn_id, reply)
    if isinstance(reply.get("undo"), dict):
        reply["undo"]["entry"] = entry
        response.set_data(json.dumps(reply))
        # The log keeps the Undo as sent, entry included.
        sorted_log.record_undo(store(), _today_iso(), entry, reply["undo"])
    return response


@bp.after_request
def _say_what_changed(response):
    """Writes carry what they changed; reads carry their ETag (finance/changed.py).
    Registered after `_note_an_answer`, so it runs first: what changed is
    worked out before the Sorted-today log is written."""
    from . import changed
    from datetime import date as _date
    if not changed.concerns(request.path, request.method) or response.status_code >= 400:
        return response
    try:
        st = store()
    except Exception:                                            # noqa: BLE001
        return response
    today = _today_iso()

    def allowance():
        txns = st.all_transactions()
        return _home_sts(st, txns, _date.fromisoformat(today))

    def review_count():
        from .review import for_store
        review = for_store(st, today)
        return review.get("open", review.get("count", 0))

    response = changed.envelope(st, today, response, lambda ids: _changed_rows(st, ids),
                                allowance, review_count)
    return changed.tag_response(st, today, response)



@bp.post("/review/dismiss")
def dismiss_review():
    key = str((request.get_json(silent=True) or {}).get("key") or "")
    if not key or ":" not in key:
        return jsonify({"error": "Which item?"}), 400
    store().dismiss_review(key)
    return jsonify({"ok": True})


@bp.post("/review/skip")
def skip_review():
    """Needs a look's "Skip for now" (THL-213): into Skipped, kept between
    visits; `{"skip": false}` puts it back in the queue."""
    body = request.get_json(silent=True) or {}
    key = str(body.get("key") or "")
    if not key or ":" not in key:
        return jsonify({"error": "Which item?"}), 400
    store().skip_review(key, body.get("skip", True) is not False)
    return jsonify({"ok": True})


# The Profile pages, Growth › Insights and Growth › Projections register on this
# blueprint too; imported last so they can use the helpers above.
from . import income_bills_api, insights_api, privacy_api, profile_api  # noqa: E402,F401,I001
from . import marks_api, ranges_api, transactions_extras_api  # noqa: E402,F401
from . import calendar_api, parts_api, quick_sort_api  # noqa: E402,F401
from . import many_api  # noqa: E402,F401
from . import pattern_sort_api  # noqa: E402,F401
from . import trips_api  # noqa: E402,F401
from . import recurring_api  # noqa: E402,F401
from . import older_transfers_api  # noqa: E402,F401
from . import chat_api  # noqa: E402,F401
from . import ask_api  # noqa: E402,F401
from . import ai_usage_api  # noqa: E402,F401
from . import your_plan_api  # noqa: E402,F401
from . import worth_a_look  # noqa: E402,F401
from . import month_review  # noqa: E402,F401

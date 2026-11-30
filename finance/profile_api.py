"""Profile: the accounts page, how each account counts, balances added by
hand, removing an account, and the saved sorting rules.

Pearl Handoff, page "Accounts & settings": S-01 (the hub's counts), S-03
(Categories and rules), AM-01 to AM-07 and C-01 / C-06 (Accounts).

How an account counts is one decision, "Count in my budget", recorded beside
the account rather than on its rows (`account_settings.counted`). An account
left out keeps syncing — its transactions stay in Pearl — but every row on it
loads as excluded, so `analytics.counts_as_spending` (the one gate for
spending) and everything that reads income or the snapshot leave it out
without having to know. Its balance leaves the position, the debts and the
Anchor too.

An account the bank handed over that was never synced (switched off under the
old Sync switch) reads as not counted; counting it switches syncing on and
fetches its history.
"""

from __future__ import annotations

import json
import re
from datetime import date

from flask import jsonify, request

from .api import (_account_rows, _anchor_accounts, _home_sts, _json_setting,
                  _reclassify, _today_iso, _txlist_rows, bp, store)

_MASK = re.compile(r"\s*(?:••|\*{2,}|x{2,})\s*\d{2,4}\s*$", re.I)
_SAVINGS = {"savings", "money market", "hsa", "cash management", "hisa", "tfsa savings"}
SHARE_MIN, SHARE_MAX = 1, 99


def _kind(row: dict) -> str:
    """card, savings, chequing, loan, investment or account."""
    ptype = (row.get("plaid_type") or "").lower()
    sub = (row.get("plaid_subtype") or "").lower()
    if ptype == "credit" or row.get("is_card"):
        return "card"
    if ptype == "loan":
        return "loan"
    if row.get("kind_label") == "Investment" or ptype in ("investment", "brokerage"):
        return "investment"
    if sub in _SAVINGS:
        return "savings"
    if ptype == "depository" or sub in ("checking", "chequing"):
        return "chequing"
    return "account"


def _base_name(name: str) -> str:
    return _MASK.sub("", name or "").strip() or "Account"


def _safe_to_spend(st) -> float | None:
    """Safe to spend this month as Home shows it, for the toast (AM-03)."""
    try:
        today = date.fromisoformat(_today_iso())
        sts = _home_sts(st, st.all_transactions(), today)
    except Exception:                                    # noqa: BLE001
        return None
    if sts.get("state") != "ok" or sts.get("amount") is None:
        return None
    return sts.get("shown", sts["amount"])


def _anchor_ids(st) -> set[str]:
    return set(_json_setting(st, "anchor_accounts", []))


def _set_anchor(st, account_id: str, on: bool) -> None:
    ids = _anchor_ids(st)
    ids = (ids | {account_id}) if on else (ids - {account_id})
    st.set_setting("anchor_accounts", json.dumps(sorted(ids)))


def _linked_rows(st) -> list[dict]:
    """Every account with rows or a bank behind it, as the Accounts page
    lists it. Accounts removed with their history kept are left out."""
    from . import milestones
    items = {i["item_id"]: i for i in st.plaid_items()}
    anchor = _anchor_ids(st)
    anchorable = {a["account_id"] for a in _anchor_accounts(st)}
    out = []
    for row in _account_rows(st):
        if row.get("removed"):
            continue
        aid = row["account_id"]
        plaid = row.get("source") == "plaid"
        item = items.get(row.get("item_id") or "")
        state = milestones.connection_state(item) if item else None
        if plaid and not item:
            state = "disconnected"
        kind = _kind(row)
        counted = bool(row.get("counted", True)) and row.get("syncs") is not False
        joint = bool(row.get("joint"))
        if not plaid:
            status = "manual"
        elif state == "needs_sign_in":
            status = "sign_in"
        elif state == "bank_down":
            status = "retrying"
        elif state == "disconnected":
            status = "disconnected"
        elif kind == "investment":
            # Balance only: Plaid's Transactions product doesn't carry its
            # activity, and money moved into it is Saved, never spending.
            status = "investment"
        elif not counted:
            status = "not_counted"
        elif joint:
            status = "joint"
        else:
            status = "up_to_date"
        balance = row.get("balance") or {}
        updated = (item or {}).get("last_synced") or balance.get("as_of")
        out.append({
            "id": aid,
            "name": row.get("nickname") or _base_name(row.get("account_name") or aid),
            "bank_name": _base_name(row.get("account_name") or aid),
            "nickname": row.get("nickname") or "",
            "mask": row.get("mask") or "",
            "institution": row.get("institution") or "",
            "logo": (item or {}).get("logo") or "",
            "kind": kind,
            "source": "plaid" if plaid else "statement",
            "status": status,
            "counted": counted,
            "syncs": row.get("syncs"),
            "joint": joint,
            "joint_share": row.get("joint_share"),
            "joint_people": row.get("joint_people") or [],
            "anchor": aid in anchor,
            "can_anchor": kind == "savings" and aid in anchorable,
            "balance": balance.get("current"),
            "owing": kind in ("card", "loan"),
            "updated_at": updated,
            "disconnected_on": (((updated or "")[:10] or None)
                                if state == "disconnected" else None),
            "history_from": row.get("first_date"),
            "transactions": row.get("transactions") or 0,
            "item_id": row.get("item_id") or "",
        })
    rank = {"card": 1, "loan": 2, "investment": 3}
    out.sort(key=lambda a: (a["source"] != "plaid", a["institution"].lower(),
                            rank.get(a["kind"], 0), a["name"].lower()))
    return out


def _hand_rows(st) -> list[dict]:
    anchor = _anchor_ids(st)
    return [{
        "id": m["account_id"], "name": m["name"], "bank_name": m["name"], "nickname": "",
        # The last four digits she gave it (2026-10-14): a transfer naming
        # them is Saved, like one to an investment account Plaid pulled in.
        "mask": m.get("last4") or "", "institution": "", "logo": "",
        "kind": "card" if m["kind"] == "credit" else m["kind"],
        "source": "hand", "status": "manual", "counted": m["counted"], "syncs": None,
        "joint": False, "joint_share": None, "joint_people": [],
        "anchor": m["account_id"] in anchor,
        "can_anchor": m["kind"] == "savings", "balance": m["balance"],
        "owing": m["kind"] == "credit", "updated_at": m["updated_on"],
        "disconnected_on": None, "history_from": None, "transactions": 0, "item_id": "",
    } for m in st.manual_accounts()]


def _last4(value) -> str | None:
    """Four digits, or "" for none; None when it isn't four digits."""
    digits = re.sub(r"\D", "", str(value or ""))
    if not digits:
        return ""
    return digits[-4:] if len(digits) >= 4 else None


def _all_rows(st) -> list[dict]:
    """Every account, each with its short name (account_names.py: AS-01 v2
    and AS-02's header), told apart across linked and added ones."""
    from .account_names import add_short_names
    return add_short_names(_linked_rows(st) + _hand_rows(st))


def _find(st, account_id: str) -> dict | None:
    return next((a for a in _all_rows(st) if a["id"] == account_id), None)


NEEDS_YOU = {"sign_in", "disconnected"}


@bp.get("/accounts/overview")
def accounts_overview():
    """AM-01 / C-01: linked accounts, those added by hand, and what needs her."""
    from . import plaid_link, secrets_box
    from .analytics import currency_mix
    st = store()
    rows = _all_rows(st)
    return jsonify({
        "linked": [a for a in rows if a["source"] == "plaid"],
        "added": [a for a in rows if a["source"] != "plaid"],
        "needs_you": sum(1 for a in rows if a["status"] in NEEDS_YOU),
        "plaid": {"configured": plaid_link.configured(),
                  "environment": plaid_link.environment(),
                  "encryption_ready": secrets_box.available()},
        "currency_mix": currency_mix(st.all_transactions()),
    })


def _apply_share_change(st, account_id: str, apply: str, marks: dict | None = None) -> dict:
    """Before the account's share changes: "from_today" fixes each earlier
    purchase at what it counts now, so only today's and later ones change;
    "all" clears a purchase marked just "Mine" (the old default said out
    loud), so it takes the new share too. Someone else's, a part she set
    and names always hers are her answers, and stay. Returns counts."""
    from datetime import date as _date
    today = _date.today().isoformat()
    held = st.kept_joint_shares()
    kept = changed = 0
    for t in st.all_transactions():
        if t.account_id != account_id or t.amount <= 0 or t.excluded:
            continue
        if apply == "from_today":
            # A name always split her way isn't moved by the account's share.
            if t.split_mode is not None:
                continue
            if t.date[:10] < today and not t.share_set and (t.joint_split is None):
                if marks is not None:
                    marks.setdefault("shares", {}).setdefault(t.fingerprint, None)
                st.keep_joint_share(t.fingerprint, t.my_share if t.my_share is not None else t.amount)
                kept += 1
        elif t.split_mode is None and (t.fingerprint in held or (t.share_set and abs((t.my_share or 0.0) - t.amount) < 0.005)):
            if marks is not None:
                marks.setdefault("shares", {}).setdefault(t.fingerprint, t.my_share)
            st.set_share(t.fingerprint, None)
            changed += 1
    return {"apply": apply, "kept": kept, "cleared": changed}


@bp.put("/accounts/<path:account_id>/settings")
def account_settings(account_id: str):
    """How one account counts (AM-02 to AM-04, AM-06): `counted`,
    `joint_share` (1–99, or null for not joint), `anchor` and `nickname`.

    Answers with the account as listed and safe to spend afterwards, so the
    page can say what changed (AM-03)."""
    st = store()
    account = _find(st, account_id)
    if account is None:
        return jsonify({"error": "No such account."}), 404
    body = request.get_json(silent=True) or {}
    hand = account["source"] == "hand"
    resync = False
    reclassify = False

    if "nickname" in body:
        if hand:
            name = " ".join(str(body.get("nickname") or "").split())[:40]
            if not name:
                return jsonify({"error": "Give it a name."}), 400
            st.update_manual_account(account_id, name=name)
        else:
            nickname = " ".join(str(body.get("nickname") or "").split())[:40]
            st.set_account_setting(account_id, nickname=nickname)

    if "last4" in body:
        if not hand or account["kind"] not in ("savings", "investment"):
            return jsonify({"error": "Digits go on a savings or investment account you "
                                     "added by hand."}), 400
        last4 = _last4(body.get("last4"))
        if last4 is None:
            return jsonify({"error": "The last four digits, like 3333."}), 400
        st.update_manual_account(account_id, last4=last4 or None)
        reclassify = True

    applied = None
    undo_marks: dict = {}
    toast = None
    if "joint_share" in body:
        if hand:
            return jsonify({"error": "Only a linked account can be joint."}), 400
        share = body.get("joint_share")
        # JOINT-B (AM-21j, AM-08n): split purchases on this account are
        # splits of her part, so a change of her share changes them. Asked
        # first when someone has paid her back on one (or, for not joint,
        # whenever there's one); refused when people would be over her part.
        plan, problem, asking = _joint_split_plan(st, account_id, share, body)
        if problem:
            return jsonify({"error": problem}), 400
        if asking is not None:
            return jsonify(asking)
        undo_marks["joint_accounts"] = {account_id: _joint_state(st, account_id)}
        # How a change of how purchases count applies (2026-10-26): to every
        # purchase on the account, or to purchases from today on, earlier
        # ones counting as they do now.
        apply = body.get("apply") or "all"
        if apply not in ("all", "from_today"):
            return jsonify({"error": "Apply it to every purchase, or from today."}), 400
        if share == "auto":
            # AM-08: joint, every purchase hers unless she marks it.
            applied = _apply_share_change(st, account_id, apply, undo_marks)
            st.clear_joint_share(account_id)
            reclassify = True
        else:
            if share is not None:
                try:
                    share = float(share)
                except (TypeError, ValueError):
                    share = -1
                if not (SHARE_MIN <= share <= SHARE_MAX):
                    return jsonify({"error": "Enter a share between 1% and 99%."}), 400
                share = round(share, 2)
                applied = _apply_share_change(st, account_id, apply, undo_marks)
            st.set_joint_share(account_id, share)
            reclassify = True
        if plan:
            from .joint import save_plan
            save_plan(st, plan["save"], undo_marks, joint=share is not None)
            for t in plan["hold"]:
                undo_marks.setdefault("splits", {}).setdefault(t.fingerprint, {
                    "split": st.splits().get(t.fingerprint), "share": t.my_share if t.share_set else None,
                    "joint_part": None})
                st.set_joint_part(t.fingerprint, t.joint_part)
        # REFRESH-03: AM-08n1 "Not joint now"; AM-21j1 "Share 60% · 2 splits updated".
        if share is None:
            toast = "Not joint now"
        elif plan and plan["save"]:
            n = len(plan["save"])
            pct = f"{int(share)}%" if share == int(share) else f"{share:g}%"
            toast = f"Share {pct} · {n} split{'' if n == 1 else 's'} updated"
        else:
            toast = None

    if "joint_people" in body:
        if hand:
            return jsonify({"error": "Only a linked account can be joint."}), 400
        raw = body.get("joint_people")
        if not isinstance(raw, list):
            return jsonify({"error": "Name the people you share it with."}), 400
        people = []
        for p in raw:
            name = " ".join(str(p or "").split())[:40]
            if name and name.lower() not in {x.lower() for x in people}:
                people.append(name)
        if not people and raw:
            # Names that are only spaces are a mistake, not "nobody".
            return jsonify({"error": "Name at least one person you share it with."}), 400
        # PO 2026-11-09 (5): taking the last person off leaves it joint, with
        # no names (AM-08r1). Earlier answers keep the name (marks.py).
        undo_marks.setdefault("joint_accounts", {}).setdefault(account_id, _joint_state(st, account_id))
        st.set_joint_people(account_id, people[:6])
        reclassify = True

    if "anchor" in body:
        on = bool(body.get("anchor"))
        if on and not account["can_anchor"]:
            return jsonify({"error": "Only a savings account can count toward your "
                                     "Anchor."}), 400
        _set_anchor(st, account_id, on)

    if "counted" in body and account["kind"] == "investment":
        return jsonify({"error": "Spending doesn’t happen from an investment account, so it "
                                 "isn’t counted in your budget."}), 400
    if "counted" in body:
        on = bool(body.get("counted"))
        if hand:
            st.update_manual_account(account_id, counted=on)
        else:
            st.set_account_setting(account_id, counted=on)
            rules = st.account_sync_rules()
            rule = rules.get(account_id)
            if on and rule and not rule["enabled"]:
                # Never synced: counting it means bringing it in.
                st.set_account_sync(account_id, True, name=rule["account_name"],
                                    item_id=rule["item_id"])
                if rule["item_id"]:
                    st.rewind_plaid_cursor(rule["item_id"])
                    resync = True
            reclassify = True

    if reclassify:
        _reclassify(st)
    # AS-04 (Account setup, 2026-11-15): saving any account after Start over
    # answers "Check your accounts", as "These look right" does.
    from . import setup_again
    setup_again.mark(st, "accounts")
    out = {"ok": True, "account": _find(st, account_id),
           "safe_to_spend": _safe_to_spend(st), "resync": resync,
           **({"applied": applied} if applied else {})}
    if undo_marks:
        # AM-08x1, AM-21j1, AM-08n1: one Undo for the change.
        out["undo"] = {"rows": [], "marks": undo_marks}
    if toast:
        out["toast"] = toast
    return jsonify(out)


def _joint_state(st, account_id: str):
    from .joint import account_state
    return account_state(st, account_id)


def _joint_split_plan(st, account_id: str, share, body: dict):
    """JOINT-B: what a change of the account's share does to the split
    purchases on it. Returns (plan, problem, asking): `plan` holds what to
    save ({"save": preview's plan, "hold": purchases whose part stays as it
    is now}), `asking` the needs_confirm answer to send instead."""
    from datetime import date as _date
    from .joint import account_part, preview
    txns = [t for t in st.all_transactions()
            if t.account_id == account_id and t.joint and t.split_mode is not None
            and t.amount > 0 and not t.excluded]
    if not txns:
        return None, None, None
    apply = body.get("apply") or "all"
    today = _date.today().isoformat()
    held = st.joint_parts()
    hold = []
    if share is None:
        def part(t):
            return round(t.amount, 2)
    else:
        new_share = None
        if share != "auto":
            try:
                new_share = float(share)
            except (TypeError, ValueError):
                return None, None, None
        if apply == "from_today":
            hold = [t for t in txns if t.fingerprint not in held and t.date[:10] < today]

        def part(t):
            if t.fingerprint in held:
                return held[t.fingerprint]
            if apply == "from_today" and t.date[:10] < today:
                return t.joint_part if t.joint_part is not None else t.amount
            return account_part(t, new_share)
    changes, problem, plan = preview(st, txns, part, keep=share is None)
    if problem:
        return None, problem, None
    ask = (bool(changes) and share is None) or any(c["paid"] for c in changes)
    if ask and body.get("confirm") is not True:
        return None, None, {"ok": False, "needs_confirm": True, "not_joint": share is None,
                            "share": share, "changes": changes}
    return {"save": plan, "hold": hold}, None, None


def _parse_balance(value) -> float | None:
    from .models import parse_amount
    n = parse_amount(value)
    if n is None or n != n or abs(n) > 1e9:
        return None
    return round(abs(n), 2)


@bp.post("/accounts/manual")
def add_manual_account():
    """AM-05: a balance for a bank Pearl can't link."""
    st = store()
    body = request.get_json(silent=True) or {}
    name = " ".join(str(body.get("name") or "").split())[:40]
    kind = str(body.get("kind") or "")
    balance = _parse_balance(body.get("balance"))
    if not name:
        return jsonify({"error": "Give it a name, like the bank and account.",
                        "field": "name"}), 400
    if kind not in st.MANUAL_KINDS:
        return jsonify({"error": "Choose what kind of account it is.", "field": "kind"}), 400
    if balance is None:
        return jsonify({"error": "Enter the balance today, like 3,000.",
                        "field": "balance"}), 400
    last4 = _last4(body.get("last4"))
    if last4 is None:
        return jsonify({"error": "The last four digits, like 3333.", "field": "last4"}), 400
    account_id = st.add_manual_account(name, kind, balance, _today_iso(),
                                       last4 if kind in ("savings", "investment") else "")
    if last4:
        _reclassify(st)
    return jsonify({"ok": True, "account": _find(st, account_id)}), 201


@bp.put("/accounts/<path:account_id>/balance")
def update_manual_balance(account_id: str):
    """AM-06 "Update balance": what a hand-added account holds today."""
    st = store()
    if st.manual_account(account_id) is None:
        return jsonify({"error": "Only a balance you added can be updated here."}), 404
    balance = _parse_balance((request.get_json(silent=True) or {}).get("balance"))
    if balance is None:
        return jsonify({"error": "Enter the balance today, like 3,000."}), 400
    st.update_manual_account(account_id, balance=balance, updated_on=_today_iso())
    return jsonify({"ok": True, "account": _find(st, account_id)})


def _remove_linked(st, account: dict, what: str) -> int:
    """The steps that take one bank-linked account off the Accounts page:
    stop syncing it, mark it removed, drop its joint share, and delete its
    rows when asked. Returns how many rows were deleted. The bank login
    itself is left to the caller."""
    _set_anchor(st, account["id"], False)
    deleted = st.clear_transactions(account["id"]) if what == "delete" else 0
    rule = st.account_sync_rules().get(account["id"])
    if rule:
        st.set_account_sync(account["id"], False, name=rule["account_name"],
                            item_id=rule["item_id"])
    st.set_account_setting(account["id"], removed=True)
    st.set_joint_share(account["id"], None)
    return deleted


@bp.post("/accounts/<path:account_id>/remove")
def remove_account(account_id: str):
    """AM-07: stop syncing an account and disconnect it, keeping its past
    transactions (`transactions: "keep"`) or deleting them too ("delete").

    Plaid disconnects a whole bank login, not one account, so the login is
    disconnected once no other account on it is still listed."""
    from . import plaid_link
    st = store()
    account = _find(st, account_id)
    if account is None:
        return jsonify({"error": "No such account."}), 404
    what = (request.get_json(silent=True) or {}).get("transactions", "keep")
    if what not in ("keep", "delete"):
        return jsonify({"error": "Say whether to keep its transactions or delete them."}), 400
    if account["source"] == "hand":
        _set_anchor(st, account_id, False)
        st.delete_manual_account(account_id)
        return jsonify({"ok": True, "removed": 0, "disconnected": False})

    deleted = _remove_linked(st, account, what)
    disconnected = False
    item_id = account["item_id"]
    if item_id:
        still = [a for a in _linked_rows(st) if a["item_id"] == item_id]
        if not still and any(i["item_id"] == item_id for i in st.plaid_items()):
            plaid_link.unlink(st, item_id)
            disconnected = True
    _reclassify(st)
    return jsonify({"ok": True, "removed": deleted, "disconnected": disconnected})


@bp.post("/banks/<item_id>/remove")
def remove_linked_bank(item_id: str):
    """Remove a bank entirely (2026-10-21): every account on that bank login
    comes off the Accounts page at once — keeping their past transactions
    (`transactions: "keep"`) or deleting them too ("delete") — and the login
    is disconnected and revoked at Plaid, so the bank can be linked again
    from scratch. For a connection that has gone wrong, this is the clean
    alternative to Reconnect."""
    from . import plaid_link
    st = store()
    if not any(i["item_id"] == item_id for i in st.plaid_items()):
        return jsonify({"error": "No such linked bank."}), 404
    what = (request.get_json(silent=True) or {}).get("transactions", "keep")
    if what not in ("keep", "delete"):
        return jsonify({"error": "Say whether to keep its transactions or delete them."}), 400
    accounts = [a for a in _linked_rows(st) if a.get("item_id") == item_id]
    deleted = 0
    for a in accounts:
        deleted += _remove_linked(st, a, what)
    revoked = plaid_link.unlink(st, item_id)
    _reclassify(st)
    return jsonify({"ok": True, "accounts": len(accounts), "removed": deleted,
                    "revoked_at_plaid": revoked})


def _merge_pair(st, account_id: str, into_id: str):
    """The copy and the account she keeps, or the refusal to give instead."""
    account, into = _find(st, account_id), _find(st, into_id)
    if account is None or into is None or account_id == into_id:
        return None, None, (jsonify({"error": "Choose the other account to keep."}), 404)
    if "hand" in (account["source"], into["source"]):
        return None, None, (jsonify({"error": "An account you added by hand has no transactions to merge."}), 400)
    if account["kind"] != into["kind"]:
        return None, None, (jsonify({"error": "Only the same kind of account can be merged."}), 400)
    return account, into, None


@bp.get("/accounts/<path:account_id>/merge/preview")
def merge_account_preview(account_id: str):
    """AM-09: how many rows are in both and how many only the copy has, before
    she combines them. Changes nothing."""
    from . import merge
    st = store()
    into_id = request.args.get("into") or ""
    _, _, refused = _merge_pair(st, account_id, into_id)
    if refused:
        return refused
    return jsonify(merge.preview(st, account_id, into_id))


@bp.post("/accounts/<path:account_id>/merge")
def merge_account(account_id: str):
    """"Same account as…": merge this account into another one (`into`),
    for two copies of one card the automatic check didn't recognise. See
    finance/merge.py. The kept account keeps its own settings, and takes this
    one's joint share, nickname and Anchor where it has none."""
    from . import merge, plaid_link
    st = store()
    into_id = str((request.get_json(silent=True) or {}).get("into") or "")
    account, into, refused = _merge_pair(st, account_id, into_id)
    if refused:
        return refused
    out = merge.merge(st, account_id, into_id)
    if account["joint"] and not into["joint"]:
        st.set_joint(into_id, (st.joint_accounts() or {}).get(account_id) or "Joint")
        if account["joint_share"] is not None:
            st.set_joint_share(into_id, account["joint_share"])
    if account["nickname"] and not into["nickname"]:
        st.set_account_setting(into_id, nickname=account["nickname"])
    if account["anchor"]:
        _set_anchor(st, account_id, False)
        _set_anchor(st, into_id, True)
    # The copy goes: no more syncing, off the list, and a connection with
    # nothing else listed is disconnected (as AM-07 does).
    rule = st.account_sync_rules().get(account_id)
    if rule:
        st.set_account_sync(account_id, False, name=rule["account_name"], item_id=rule["item_id"])
    st.set_account_setting(account_id, removed=True)
    st.set_joint_share(account_id, None)
    item_id = account["item_id"]
    if item_id and item_id != into["item_id"]:
        still = [a for a in _linked_rows(st) if a["item_id"] == item_id]
        if not still and any(i["item_id"] == item_id for i in st.plaid_items()):
            plaid_link.unlink(st, item_id)
    _reclassify(st)
    return jsonify({"ok": True, **out, "account": _find(st, into_id)})


@bp.post("/accounts/<path:account_id>/keep-as-manual")
def keep_as_manual(account_id: str):
    """C-06 "Keep it as a manual account": a disconnected account becomes a
    balance added by hand, at its last known balance. Its past transactions
    stay in Pearl."""
    st = store()
    account = _find(st, account_id)
    if account is None or account["source"] != "plaid":
        return jsonify({"error": "No such linked account."}), 404
    kind = {"card": "credit", "savings": "savings"}.get(account["kind"], "chequing")
    new_id = st.add_manual_account(
        account["name"], kind, round(abs(account["balance"] or 0.0), 2),
        (account["updated_at"] or _today_iso())[:10])
    if account["anchor"]:
        _set_anchor(st, account_id, False)
        if kind == "savings":
            _set_anchor(st, new_id, True)
    rule = st.account_sync_rules().get(account_id)
    if rule:
        st.set_account_sync(account_id, False, name=rule["account_name"],
                            item_id=rule["item_id"])
    st.set_account_setting(account_id, removed=True)
    return jsonify({"ok": True, "account": _find(st, new_id)})


# ── S-01: the hub's counts ───────────────────────────────────────────────

@bp.get("/profile")
def profile_summary():
    st = store()
    rows = _all_rows(st)
    return jsonify({"accounts": len(rows),
                    "needs_you": sum(1 for a in rows if a["status"] in NEEDS_YOU),
                    "rules": len(_rules(st)),
                    "recurring": len(st.recurring_transfers()),
                    # AU-01: the AI usage row, for the owner only.
                    "ai_usage": _owner(),
                    # Trip check (2026-11-29): why no trip, for the owner only.
                    "trip_check": _owner()})


def _owner() -> bool:
    from flask import g

    from .ai_usage_api import is_owner
    return is_owner(g.get("user"))


# ── S-03: Categories and rules ───────────────────────────────────────────

def _merchant_names(st) -> dict[str, str]:
    names: dict[str, str] = {}
    for t in st.all_transactions():
        names.setdefault((t.merchant or "").strip().lower(), t.merchant)
    return names


def _exclusion_name(r: dict, accounts: dict[str, str]) -> str:
    parts = [p for p in (r.get("keyword"), r.get("counterparty")) if p]
    if parts:
        text = " · ".join(parts)
        return text[:1].upper() + text[1:]
    if r.get("account_id"):
        return accounts.get(r["account_id"], "An account")
    return r.get("reason") or "Left out"


def _rules(st) -> list[dict]:
    """Her saved rules, newest kinds last: merchants, transfer destinations,
    then what she leaves out."""
    names = _merchant_names(st)
    out = []
    for key, category in sorted(st.overrides().items()):
        if key.startswith("entity:"):
            continue
        out.append({"id": f"merchant:{key}", "kind": "merchant",
                    "name": names.get(key) or key.title(), "category": category})
    labels = st.destination_labels()
    for key, category in sorted(st.destinations().items()):
        label = labels.get(key) or (("••" + key[5:]) if key.startswith("acct:")
                                    else key.split(":", 1)[-1].title())
        name = (f"Transfers to {label}" if key.startswith(("to:", "acct:")) else label)
        out.append({"id": f"destination:{key}", "kind": "destination",
                    "name": name, "category": category})
    nicknames = st.account_nicknames()
    accounts = {a["account_id"]: nicknames.get(a["account_id"])
                or _base_name(a.get("account_name") or a["account_id"])
                for a in st.accounts()}
    # Recurring transfers she confirmed (2026-10-27).
    from .recurring_transfers import rule_words
    for r in st.recurring_transfers():
        out.append({"id": f"recurring:{r['id']}", "kind": "recurring",
                    "name": rule_words(r, accounts.get(r["account_id"], "")),
                    "category": r["category"]})
    # Her regular pay (2026-10-28): always income, of the salary kind.
    for key, name in st.pay_rules().items():
        out.append({"id": f"pay:{key}", "kind": "pay", "name": name, "category": "Income"})
    for r in st.exclusion_rules():
        out.append({"id": f"exclusion:{r['id']}", "kind": "exclusion",
                    "name": _exclusion_name(r, accounts), "category": None,
                    "reason": r.get("reason") or "", "matched": r.get("matched", 0)})
    return out


@bp.get("/rules")
def list_rules():
    from . import kinds, marks, txlist
    st = store()
    rules = _rules(st)
    bank_names = _merchant_names(st)
    txns = st.all_transactions()
    return jsonify({"rules": rules, "count": len(rules), "kinds": kinds.category_kinds(st),
                    "pearl_kinds": kinds.pearl_decides(st, txns, date.fromisoformat(_today_iso())),
                    # Her names for merchants, and her tags (2026-10-14).
                    "names": [{"merchant": bank_names.get(key) or key.title(), "key": key,
                               "name": name}
                              for key, name in sorted(st.merchant_names().items())],
                    "tags": txlist.tag_totals(_txlist_rows(st, everything=True)),
                    "hidden": sorted(marks.hidden_categories(st))})


@bp.put("/rules/kinds")
def set_rule_kind():
    """Mark a category always Fixed or always Variable (finance/kinds.py),
    or let Pearl decide again with `kind` null."""
    from . import kinds
    body = request.get_json(silent=True) or {}
    try:
        data = kinds.set_category_kind(store(), str(body.get("category") or ""), body.get("kind"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    return jsonify({"ok": True, "kinds": data})


def _split(rule_id: str) -> tuple[str, str]:
    kind, _, key = (rule_id or "").partition(":")
    return kind, key


def _earlier(st, rule_id: str, category: str) -> list:
    """G5b-Rule (A+, 2026-11-18): the rows a change of a sorting rule to
    `category` would move. What the rule files, or could, that she didn't
    set by hand or confirm, and that isn't in `category` already."""
    kind, key = _split(rule_id)
    txns = st.all_transactions()
    if kind == "merchant":
        confirmed = set(st.confirmed_categories())
        from .transfers import kept_from_rule, linked_accounts
        rows = [t for t in txns if (t.merchant or "").strip().lower() == key
                and t.category_source not in ("user", "range")
                and t.fingerprint not in confirmed and t.category != category]
        kept = kept_from_rule(txns, rows, category, linked_accounts(st))
        return [t for t in rows if t.fingerprint not in kept]
    if kind == "destination":
        from .transfers import RULED, destination
        return [t for t in txns if t.category_source == RULED
                and (destination(t) or ("",))[0] == key and t.category != category]
    if kind == "recurring":
        from . import recurring_transfers as rt
        rule = next((r for r in st.recurring_transfers() if r["id"] == key), None)
        if rule is None:
            return []
        pays = rt.paydays(txns)
        return [t for t in txns if rt.matches(t, rule, pays)
                and t.category_source not in ("user", "range", "merchant_override")
                and t.category != category]
    return []


@bp.get("/rules/earlier")
def rule_earlier():
    """How many earlier transactions a rule edit would move: "Also moves the
    14 earlier ones." (?id=<rule id>&category=<new category>)."""
    from .categorize import CATEGORIES
    st = store()
    rule_id = str(request.args.get("id") or "")
    category = request.args.get("category")
    if category not in CATEGORIES:
        return jsonify({"error": "Choose a category."}), 400
    if not any(r["id"] == rule_id for r in _rules(st)):
        return jsonify({"error": "No such rule."}), 404
    return jsonify({"count": len(_earlier(st, rule_id, category))})


@bp.put("/rules/<path:rule_id>")
def edit_rule(rule_id: str):
    """Change what a sorting rule files things under. With `earlier` (the
    default) the rows it sorted follow; `earlier: false` ("Only new ones")
    keeps every earlier row where it is. The answer says how many `moved`
    and carries the `undo` for POST /api/transactions/undo."""
    from .categorize import CATEGORIES
    from .impact import snapshot, undo_payload
    from .transfers import apply_transfer_matches
    st = store()
    kind, key = _split(rule_id)
    body = request.get_json(silent=True) or {}
    category = body.get("category")
    move = body.get("earlier", True) is not False
    if category not in CATEGORIES:
        return jsonify({"error": "Choose a category."}), 400
    if kind == "pay":
        return jsonify({"error": "Pay is always income. Remove the rule to sort them yourself."}), 400
    known = ((kind == "merchant" and key in st.overrides())
             or (kind == "destination" and key in st.destinations())
             or (kind == "recurring" and any(r["id"] == key for r in st.recurring_transfers())))
    if not known:
        return jsonify({"error": "No such rule."}), 404
    before = snapshot(st)
    if not move:
        # The earlier ones stay as they are, as hers, so no later pass moves them.
        keep = {t.fingerprint: (t.category, "user") for t in _earlier(st, rule_id, category)}
        if keep:
            st.write_categories(keep)
    marks = {}
    if kind == "merchant":
        st.set_override(key, category, move_rows=move)
    elif kind == "destination":
        st.set_destination(key, category, st.destination_labels().get(key, ""))
        apply_transfer_matches(st)
    else:
        rule = next(r for r in st.recurring_transfers() if r["id"] == key)
        marks = {"recurring_transfers": {key: rule}}
        st.set_recurring_transfer({**rule, "category": category})
        apply_transfer_matches(st)
    after = snapshot(st)
    moved = sum(1 for i, (c, _) in after["rows"].items()
                if before["rows"].get(i, (c, None))[0] != c)
    undo = undo_payload(before, after)
    if marks:
        undo["marks"] = marks
    rule = next((r for r in _rules(st) if r["id"] == rule_id), None)
    return jsonify({"ok": True, "rule": rule, "moved": moved, "undo": undo})


@bp.delete("/rules/<path:rule_id>")
def delete_rule(rule_id: str):
    """Delete a rule (S-03). Transactions already sorted keep their category;
    a leave-out rule puts what it left out back."""
    from .impact import snapshot, undo_payload
    from .transfers import RULED, apply_transfer_matches, destination
    st = store()
    kind, key = _split(rule_id)
    # "Rule deleted" with Undo (G5b-Rules, A+): what to put back.
    before = snapshot(st)
    marks: dict = {}
    if kind == "recurring":
        was = next((r for r in st.recurring_transfers() if r["id"] == key), None)
        if was is not None:
            marks["recurring_transfers"] = {key: was}
    elif kind == "pay" and key in st.pay_rules():
        marks["pay_rules"] = {key: st.pay_rules()[key]}
    if kind == "merchant":
        if not st.delete_override(key):
            return jsonify({"error": "No such rule."}), 404
    elif kind == "destination":
        if key not in st.destinations():
            return jsonify({"error": "No such rule."}), 404
        keep = {}
        for t in st.all_transactions():
            if t.category_source == RULED and (destination(t) or ("",))[0] == key:
                keep[t.fingerprint] = (t.category, "user")
        st.clear_destination(key)
        if keep:
            st.write_categories(keep)
        apply_transfer_matches(st)
    elif kind == "exclusion":
        try:
            rid = int(key)
        except ValueError:
            return jsonify({"error": "No such rule."}), 404
        if not st.delete_exclusion_rule(rid):
            return jsonify({"error": "No such rule."}), 404
        _reclassify(st)
    elif kind == "recurring":
        from .recurring_api import delete_recurring_transfer
        r = delete_recurring_transfer(key)
        if isinstance(r, tuple):
            return r
    elif kind == "name":
        if key not in st.merchant_names():
            return jsonify({"error": "No such rule."}), 404
        st.set_merchant_name(key, None)
    elif kind == "pay":
        # Her regular pay (2026-10-28): what it sorted stays her pay; the next
        # deposit from them is asked about again.
        from .pay_rules import SOURCE, matches
        rules = st.pay_rules()
        if key not in rules:
            return jsonify({"error": "No such rule."}), 404
        one = {key: rules[key]}
        kept = [t for t in st.all_transactions()
                if t.category_source == SOURCE and matches(t, one)]
        st.delete_pay_rule(key)
        if kept:
            st.write_categories({t.fingerprint: ("Income", "user") for t in kept})
            for t in kept:
                st.set_income_type(t.fingerprint, "salary", "user")
    else:
        return jsonify({"error": "No such rule."}), 404
    out = {"ok": True, "count": len(_rules(st))}
    if kind in ("merchant", "destination", "recurring", "pay"):
        undo = undo_payload(before, snapshot(st))
        if marks:
            undo["marks"] = marks
        out["undo"] = undo
    return jsonify(out)

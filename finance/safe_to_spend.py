"""Safe to spend for the calendar month (Pearl E05: THL-44, THL-46).

One number, and every input behind it:

    safe to spend = money coming in this month
                  − bills still to come
                  − already spent (pending included)
                  − set aside for goals

The explanation sheet (X-01) lists exactly these four rows, so the sheet adds
up to the number by construction. Every amount is held in whole cents while
it is worked out and rounded once, at the edge, so the rows always sum to the
total to the cent.

Decisions this follows (THL-9 comment, 2026-10-12):

* S8: "already spent" is all spending, pending included, Essentials and
  Lifestyle alike. Transfers between her own accounts, card payments and
  friends' share of a split never count. A bill moves out of "still to come"
  and into "already spent" once it is paid.
* S9: a suggested bill counts straight away, and one past its usual date
  stays "still to come" until the month ends. Income counts once it is a
  regular, detected paycheque or she has told us what she earns.
* THL-127 (income and bills confirmed): once she has run the check, her
  answers replace the guesses — confirmed or edited pay is what comes in,
  an unticked bill stops counting, a bill she adds counts. Before that,
  nothing changes. See `income_bills`.
* S5, Saving (product owner, 2026-11-26): her savings % from set-up
  (`savings_rate`) of the month's income is set aside automatically; money
  she actually moved to savings this month counts toward it, so the larger
  of the two comes off, never both. No share: only what she moved. See
  `saving_row`.
* S6: days left include today.
* E1: with no income detected and none given there is no number at all;
  Home asks for her income instead of guessing. Once she has skipped the
  check's I-03, though, Home makes a rough estimate from the deposits it
  has seen (H-03), rounded to the nearest $50, and asks again.
* E4 (THL-47, THL-70): when pay isn't regular, income is cautious: the
  lowest of the last three full months, or what has already arrived if that
  is more. An amount she gives instead lasts until she changes it, and each
  time she overrides the cautious figure is recorded.
* S7, E5: rough and cautious numbers are shown rounded down to $10; the
  sheet keeps the exact rows and says what was rounded.
* D1, D2 (THL-49): debt minimums due this month are bills; see `debts`.

Data states (THL-14 / E10, THL-137 E-01 to E-04) are chosen by `home_state`.
"""

from __future__ import annotations

import calendar
from collections import Counter
from datetime import date, timedelta

from .analytics import _mine, counts_as_spending, invested_in, is_others, spend_amount
from .categorize import group_of, is_spend_category
from .income import cadence, is_income, kind_of
from .insights.recurring import detect_recurring
from .models import Transaction

# A paycheque that lands a few days early is the one expected, not an extra.
PAY_TOLERANCE_DAYS = 5
# H-03: with income skipped, the deposits of this many days stand in for it.
DEPOSIT_DAYS = 30
# Pay stops counting as regular once this long has passed with none arriving
# (two cycles, plus the tolerance): a job that ended is not income to expect.
STALE_PAY_DAYS = {"weekly": 14 + PAY_TOLERANCE_DAYS,
                  "biweekly": 28 + PAY_TOLERANCE_DAYS,
                  "semimonthly": 31 + PAY_TOLERANCE_DAYS,
                  "monthly": 62 + PAY_TOLERANCE_DAYS}
# An amount this far from the usual one makes a bill an estimate (Hydro, not
# Netflix).
ESTIMATE_CENTS = 50


def _cents(x: float) -> int:
    return int(round(x * 100))


def _dollars(c: int) -> float:
    return round(c / 100, 2)


def month_end(d: date) -> date:
    return d.replace(day=calendar.monthrange(d.year, d.month)[1])


def days_left(today: date) -> int:
    """Days left in the month, today included (S6)."""
    return (month_end(today) - today).days + 1


def started_on(transactions: list[Transaction], today: date) -> date | None:
    """The day Pearl's history starts, when that's after the 1st of this
    month (O-11d, "Started mid-month"): the Allowance can only be for the
    rest of it. None when there's history from before."""
    if not transactions:
        return None
    first = date.fromisoformat(min(t.date for t in transactions)[:10])
    if first.strftime("%Y-%m") != today.strftime("%Y-%m") or first.day == 1 or first > today:
        return None
    return first


def _covered(transactions: list[Transaction], today: date) -> float:
    """The part of this month Pearl can see: all of it, or from the day
    history starts (`started_on`) to the end, of the month's days."""
    start = started_on(transactions, today)
    if start is None:
        return 1.0
    total = calendar.monthrange(today.year, today.month)[1]
    return (total - start.day + 1) / total


def _on_day(year: int, month: int, day: int) -> date:
    """`day` of a month, or its last day when the month is shorter. A pay day
    or bill on the 28th or later is taken as month end."""
    last = calendar.monthrange(year, month)[1]
    return date(year, month, last if day >= 28 else min(day, last))


def _next_month(d: date) -> date:
    return (d.replace(day=1) + timedelta(days=32)).replace(day=1)


# ── Money coming in ──────────────────────────────────────────────────────

def _counts_as_income(t: Transaction) -> bool:
    """A deposit that is income. A friend paying back their share of
    something never is (THL-125): linked to a split it comes off the charge
    instead, and an e-Transfer from a friend that isn't marked as pay looks
    like a repayment, not Income (THL-127 I-01)."""
    from .income_bills import looks_like_etransfer
    # Income she named herself counts, however it came (the logic review, gap 7).
    return (is_income(t) and not t.repays and not is_others(t)
            and not (looks_like_etransfer(t) and kind_of(t) != "salary"
                     and t.income_type_source != "user"))


def _split_gift(t: Transaction, paid_back: set[str]) -> bool:
    """A friend's extra on a split that she called a gift (TEST-24, THL-303):
    the gift part beside a payback to a split purchase on their deposit
    (S-48b), or the gift row from a cash or app payment's extra (S-11c). The
    product owner decided (2026-11-10) that "It's a gift" lowers the
    Allowance by the extra, as "I owe Priya" does, so it isn't income that
    has arrived. A gift beside a payback of something not split (Dad's $172
    with the $428 flight, S-33) is still income."""
    raw = t.raw or {}
    if raw.get("part_kind") == "gift" and raw.get("part_of") in paid_back:
        return True
    return bool(raw.get("split_gift"))


def _received(transactions: list[Transaction], month: str, today: date) -> list[Transaction]:
    """Income that has arrived this month (`_counts_as_income`), less a
    split's extra she called a gift (`_split_gift`)."""
    split = {t.fingerprint for t in transactions if t.split_mode}
    paid_back = {(t.raw or {}).get("part_of") for t in transactions
                 if (t.raw or {}).get("part_kind") == "payback" and t.repays in split}
    return sorted(
        (t for t in transactions
         if t.month == month and t.date <= today.isoformat() and _counts_as_income(t)
         and not _split_gift(t, paid_back)),
        key=lambda t: t.date)


def _pay_days_of_month(days: list[date]) -> list[int]:
    """The days of the month pay is due on, from the last four paydays.

    Pay due on the 1st lands on the 30th when the 1st is a weekend, so the
    last few days of a month count as the turn of the next one. Paydays
    within a few days of each other are the same payday.
    """
    values = []
    for d in days[-4:]:
        length = calendar.monthrange(d.year, d.month)[1]
        day = d.day - length if d.day > length - PAY_TOLERANCE_DAYS else d.day
        values.append((day, d))
    values.sort()
    groups: list[list[tuple[int, date]]] = [[values[0]]]
    for v in values[1:]:
        if v[0] - groups[-1][-1][0] <= PAY_TOLERANCE_DAYS:
            groups[-1].append(v)
        else:
            groups.append([v])
    out = []
    for g in groups:
        # Pay due on a weekend comes early, never late, so the latest day in
        # the group is the day it is due.
        day = max(v[0] for v in g)
        out.append(31 if day <= 0 else day)     # the turn of the month, at its end
    return sorted(set(out))


def _paydays_after(pay: dict, after: date, until: date) -> list[date]:
    """Paydays expected after `after` and up to `until` that haven't landed.

    A payday counts as landed when a paycheque arrived within a few days of
    it, so pay that comes early is never counted twice.
    """
    days = sorted(date.fromisoformat(d) for d in pay["paydays"])
    last = days[-1]
    out: list[date] = []
    if pay["cadence"] in ("weekly", "biweekly"):
        step = timedelta(days=7 if pay["cadence"] == "weekly" else 14)
        d = last + step
        while d <= until:
            if d > after:
                out.append(d)
            d += step
        return out
    pattern = _pay_days_of_month(days)
    if pay["cadence"] == "monthly":
        pattern = pattern[-1:]
    cursor = days[0].replace(day=1)
    while cursor <= until:
        for day in pattern:
            d = _on_day(cursor.year, cursor.month, day)
            landed = any(abs((d - p).days) <= PAY_TOLERANCE_DAYS for p in days)
            if after < d <= until and d > days[0] and not landed:
                out.append(d)
        cursor = _next_month(cursor)
    return sorted(set(out))


def _full_months_before(today: date, n: int) -> list[str]:
    """The `n` calendar months before this one, oldest first."""
    out, cursor = [], today.replace(day=1)
    for _ in range(n):
        cursor = (cursor - timedelta(days=1)).replace(day=1)
        out.append(cursor.strftime("%Y-%m"))
    return out[::-1]


def cautious_income(transactions: list[Transaction], today: date) -> dict | None:
    """The lowest month of income in the last three full months (E10).

    Needs history covering all three months and income in each; a month with
    nothing in it says the figure can't be trusted, so there is none.
    """
    if not transactions:
        return None
    months = _full_months_before(today, 3)
    first = min(t.date for t in transactions)
    if first > f"{months[0]}-01":
        return None
    totals = {m: 0 for m in months}
    for t in transactions:
        # A one-off isn't what a month usually brings (P14), as in usual_income.
        if t.month in totals and _counts_as_income(t) and not t.one_off:
            totals[t.month] += _cents(-_mine(t))
    if min(totals.values()) <= 0:
        return None
    low = min(months, key=lambda m: (totals[m], m))
    return {"lowest": _dollars(totals[low]), "month": low,
            "highest": _dollars(max(totals.values())),
            "months": [{"month": m, "amount": _dollars(totals[m])} for m in months]}


def usual_income(transactions: list[Transaction], today: date) -> dict | None:
    """Her usual monthly income: the average of the last three full months
    (2026-10-13 decision, THL-45). One-offs she marked are left out. Needs
    history covering all three months and income in each, as the cautious
    figure does: pay that stopped in July isn't expected in October."""
    if not transactions:
        return None
    months = _full_months_before(today, 3)
    first = min(t.date for t in transactions)
    if first > f"{months[0]}-01":
        return None
    totals = {m: 0 for m in months}
    for t in transactions:
        if t.month in totals and _counts_as_income(t) and not t.one_off:
            totals[t.month] += _cents(-_mine(t))
    if min(totals.values()) <= 0:
        return None
    return {"average": _dollars(sum(totals.values()) // len(months)), "months": months}


def _at_least(amount: float, received_c: int, lines: list, label: str) -> int:
    """An expected monthly figure, never less than what has already arrived;
    the part still to come becomes one line."""
    want_c = _cents(amount)
    rest_c = max(want_c - received_c, 0)
    if rest_c:
        lines.append({"label": label, "date": None, "amount": _dollars(rest_c),
                      "arrived": False, "kind": "expected"})
    return received_c + rest_c


def _confirmed_pay(pays: list[dict], received: list[Transaction], lines: list,
                   today: date, transactions: list[Transaction] | None = None) -> tuple[int, str | None]:
    """The paydays of her confirmed pay (THL-127 I-01, I-02) still to come
    this month, as lines; returns their cents and the next payday.

    Pay Pearl found keeps its payer, so a paycheque from that payer within a
    few days of a payday means it landed; late ones still count (S9). Pay
    she added by hand has no payer to watch for, so only its paydays from
    today on are still to come. Irregular pay is a monthly figure: whatever
    hasn't arrived from that payer yet."""
    from .income_bills import occurrences
    first, end = today.replace(day=1), month_end(today)
    expected_c = 0
    upcoming: list[date] = []
    for p in pays:
        each_c = _cents(p["amount"])
        # A payday on the 1st that landed on the 30th has still landed: look at
        # the last few days of last month too (the logic review, gap 3).
        since = (first - timedelta(days=PAY_TOLERANCE_DAYS)).isoformat()
        landed = received + [t for t in (transactions or [])
                             if since <= t.date[:10] < first.isoformat() and _counts_as_income(t)]
        from_payer = [date.fromisoformat(t.date[:10]) for t in landed
                      if p.get("payer") and (t.merchant or t.description) == p["payer"]]
        if p["cadence"] == "irregular" or not p.get("next"):
            if p.get("payer"):
                got_c = sum(_cents(-_mine(t)) for t in received
                            if (t.merchant or t.description) == p["payer"])
            else:
                # Added by hand, with no payer to watch: what came in this month
                # that isn't her other pay counts toward it (gap 14).
                others = {q.get("payer") for q in pays if q.get("payer")}
                got_c = sum(_cents(-_mine(t)) for t in received
                            if (t.merchant or t.description) not in others)
            rest_c = max(each_c - got_c, 0)
            if rest_c:
                lines.append({"label": p["name"], "date": None, "amount": _dollars(rest_c),
                              "arrived": False, "kind": "salary"})
                expected_c += rest_c
            continue
        anchor = date.fromisoformat(p["next"])
        start = first if p.get("payer") else today
        # Pay she added by hand has no payer to watch, so a deposit of about
        # its amount within a few days says that payday landed (gap 14).
        like = [date.fromisoformat(t.date[:10]) for t in received
                if not p.get("payer") and abs(-_mine(t) - p["amount"]) <= max(1.0, p["amount"] * 0.05)]
        for d in occurrences(anchor, p["cadence"], start, end):
            if any(abs((d - a).days) <= PAY_TOLERANCE_DAYS for a in from_payer + like):
                continue
            lines.append({"label": p["name"], "date": d.isoformat(),
                          "amount": _dollars(each_c), "arrived": False, "kind": "salary"})
            expected_c += each_c
        upcoming += [d for d in occurrences(anchor, p["cadence"], today + timedelta(days=1),
                                            end + timedelta(days=62))]
    nxt = min(upcoming).isoformat() if upcoming else None
    return expected_c, nxt


def received_income(transactions: list[Transaction], month: str) -> float:
    """Income that arrived in a month, by the one rule (`_counts_as_income`)."""
    return round(sum(-_mine(t) for t in transactions
                     if t.month == month and _counts_as_income(t)), 2)


def income_for_month(store, transactions: list[Transaction], month: str,
                     today: date) -> tuple[float, bool]:
    """One month's income, the way Home counts it, for every screen that
    names a month's income (Insights, the Path, Savings so far; 2026-10-14).

    What arrived, when Pearl can see deposits — a chequing or savings account
    is linked, or income has ever arrived in the ledger — so a month with
    none really had none. Otherwise (cards only) the planned figure Home and
    Profile use (`income_bills.income_each_month`: her own amount, else her
    confirmed pay, else Pearl's estimate), flagged as an estimate. Returns
    (amount, estimate)."""
    from .income_bills import income_each_month, load
    received = received_income(transactions, month)
    sees_deposits = (any((r.get("account_type") or "").lower() == "depository"
                         for r in store.account_sync_rules().values() if r.get("enabled"))
                     or any(_counts_as_income(t) for t in transactions))
    if sees_deposits:
        return received, False
    usual = usual_income(transactions, today)
    planned = income_each_month(load(store), store.float_setting("home_income", 0.0),
                                usual["average"] if usual else None)
    if planned is None or planned <= 0:
        return received, False
    return round(float(planned), 2), True


def _came_early(transactions: list[Transaction], today: date, told: float) -> int:
    """Cents of this month's pay that landed early, in last month's last few
    days, so last month's Leftover (From last month) already has it.

    Told income is a monthly figure that counts whether or not her pay has
    landed, so without this a payday on the 1st paid Oct 30 counts in
    October's Leftover and again in November's told figure. The window is
    the same PAY_TOLERANCE_DAYS Pearl uses everywhere for pay that comes
    early on a weekend or holiday (`_pay_days_of_month`, `_confirmed_pay`):
    told income has no paydays of its own to read a cadence from, and a
    payday never moves by more than that. Only what last month received
    beyond her told figure counts as early, so pay that always lands at the
    end of the month (October's own pay on Oct 30) stays October's."""
    first = today.replace(day=1)
    end = first - timedelta(days=1)
    last = end.strftime("%Y-%m")
    since = (first - timedelta(days=PAY_TOLERANCE_DAYS)).isoformat()
    got = _received(transactions, last, end)
    late_c = sum(_cents(-_mine(t)) for t in got if t.date[:10] >= since)
    extra_c = sum(_cents(-_mine(t)) for t in got) - _cents(told)
    return max(min(late_c, extra_c), 0)


def income_this_month(transactions: list[Transaction], today: date,
                      entered_monthly: float = 0.0, *, told: float = 0.0,
                      overridden: bool = False, pays: list[dict] | None = None,
                      varies: bool = False, checked: bool = False,
                      skipped: bool = False, carried_in: bool = False) -> dict:
    """What comes in this month: what has arrived plus what is still expected.

    In order (2026-10-13, THL-45): the cautious figure, when she said her
    income varies and there is history for it; what she told us (I-03's
    expected income, the starter questions, or "Use a different amount") —
    her amount overrides the rest; the pay she confirmed (THL-127 I-01,
    I-02); detected regular pay, until she has answered the check
    (`checked`) — after that only what she confirmed counts; her usual
    income, the average of the last three months; the monthly income from the older plan page; then, once she has
    skipped I-03 (`skipped`), the deposits of the last 30 days (H-03).
    Never less than what has already arrived. With none, `amount` is None.
    `carried_in` says last month's Leftover comes in as From last month;
    told income then leaves out pay that came early (`_came_early`).
    """
    month = today.strftime("%Y-%m")
    end = month_end(today)
    # A month's worth of income, for only the part of the month Pearl can
    # see when history starts partway through it (O-11d). Pay with dates
    # (confirmed or detected) already counts only what lands from then.
    part = _covered(transactions, today)
    received = _received(transactions, month, today)
    received_c = sum(_cents(-_mine(t)) for t in received)
    lines = [{"label": t.merchant or t.description, "date": t.date,
              "amount": _dollars(_cents(-_mine(t))), "arrived": True,
              "kind": kind_of(t)} for t in received]

    pay = cadence(transactions, today.isoformat())
    none = {"payer": "", "paycheques": 0, "next_pay": None,
            "cadence": pay["cadence"] if pay else None, "cautious": None,
            "overridden": False}
    careful = cautious_income(transactions, today)
    # She asked for caution: the lowest of the last three months, once there
    # is history for it (I-03's "My income varies").
    if varies and careful:
        amount_c = _at_least(careful["lowest"] * part, received_c, lines,
                             "Still expected, being cautious")
        return {**none, "amount": _dollars(amount_c), "source": "cautious",
                "lines": lines, "cautious": careful}
    if told and told > 0:
        early_c = _came_early(transactions, today, told) if carried_in else 0
        amount_c = _at_least(max(told * part - _dollars(early_c), 0.0), received_c, lines,
                             "Still expected this month")
        return {**none, "amount": _dollars(amount_c), "source": "told", "lines": lines,
                "cautious": careful, "overridden": overridden}
    if pays:
        expected_c, next_pay = _confirmed_pay(pays, received, lines, today, transactions)
        names = {p.get("payer") for p in pays if p.get("payer")}
        paycheques = sum(1 for line in lines
                         if (line["kind"] == "salary" and not line["arrived"])
                         or (line["arrived"] and line["label"] in names))
        return {"amount": _dollars(received_c + expected_c), "source": "confirmed",
                "payer": pays[0]["name"], "paycheques": paycheques, "lines": lines,
                "next_pay": next_pay, "cadence": pays[0]["cadence"], "cautious": None,
                "overridden": False}
    regular = not checked and (pay is not None and pay["cadence"] in STALE_PAY_DAYS
               and (today - date.fromisoformat(max(pay["paydays"]))).days
               <= STALE_PAY_DAYS[pay["cadence"]])
    next_pay = None
    if regular:
        salary_rows = [t for t in transactions
                       if is_income(t) and kind_of(t) == "salary"]
        payer = Counter(t.merchant or t.description for t in salary_rows).most_common(1)
        payer = payer[0][0] if payer else ""
        # Paydays this month that haven't landed, late ones included (S9).
        expected = _paydays_after(pay, today.replace(day=1) - timedelta(days=1), end)
        each_c = _cents(pay["paycheque"])
        for d in expected:
            lines.append({"label": payer, "date": d.isoformat(),
                          "amount": _dollars(each_c), "arrived": False, "kind": "salary"})
        upcoming = _paydays_after(pay, today, end + timedelta(days=62))
        next_pay = upcoming[0].isoformat() if upcoming else None
        amount_c = received_c + each_c * len(expected)
        paycheques = sum(1 for line in lines if line["kind"] == "salary")
        return {"amount": _dollars(amount_c), "source": "detected", "payer": payer,
                "paycheques": paycheques, "lines": lines, "next_pay": next_pay,
                "cadence": pay["cadence"], "cautious": None, "overridden": False}

    usual = usual_income(transactions, today)
    if usual:
        amount_c = _at_least(usual["average"] * part, received_c, lines,
                             "Still expected, from your usual month")
        return {**none, "amount": _dollars(amount_c), "source": "usual",
                "lines": lines, "usual": usual}
    if entered_monthly and entered_monthly > 0:
        amount_c = _at_least(entered_monthly * part, received_c, lines, "Still expected this month")
        return {**none, "amount": _dollars(amount_c), "source": "entered", "lines": lines}
    if skipped:
        since = (today - timedelta(days=DEPOSIT_DAYS - 1)).isoformat()
        seen_c = sum(_cents(-_mine(t)) for t in transactions
                     if since <= t.date <= today.isoformat() and _counts_as_income(t))
        if seen_c > 0:
            amount_c = _at_least(_dollars(seen_c), received_c, lines,
                                 "Still expected, from deposits we’ve seen")
            return {**none, "amount": _dollars(amount_c), "source": "deposits",
                    "lines": lines}
    return {**none, "amount": None, "source": None, "lines": lines}


# ── Bills still to come ──────────────────────────────────────────────────

def _is_bill(rec: dict) -> bool:
    """A live recurring spending charge. Something bought every week or two
    is a bill only when it is an Essential (childcare, a transit pass); a
    weekly coffee is a habit, and counting it as a bill would hold money back
    twice, once here and again when it is spent."""
    category = rec.get("category") or "Other"
    if not (rec.get("active", False) and is_spend_category(category)):
        return False
    if rec["cadence"] in ("weekly", "biweekly"):
        return group_of(category) == "essentials"
    return True


RENT = "Rent & Housing"


def _due(rec: dict, today: date) -> list[date]:
    """When a recurring charge is still due this month, from its history."""
    month = today.strftime("%Y-%m")
    first, end = today.replace(day=1), month_end(today)
    dates = [date.fromisoformat(d) for d in rec["dates"]]
    last = dates[-1]
    charged_this_month = any(d.strftime("%Y-%m") == month for d in dates)
    due: list[date] = []
    if rec["cadence"] in ("weekly", "biweekly"):
        step = timedelta(days=7 if rec["cadence"] == "weekly" else 14)
        d = last + step
        while d <= end:
            if d >= first:
                due.append(d)
            d += step
    elif rec["cadence"] == "monthly":
        # A charge belongs to the month whose usual day it's nearest, so rent
        # paid early on Oct 30 is November's, and a bill on the 30th that
        # posts Nov 2 is October's (the logic review, gap 11).
        usual = sorted(_month_day(d) for d in dates[-6:])[len(dates[-6:]) // 2]
        here = _usual_date(today.year, today.month, usual)
        before, after = _usual_date(*_shift(today, -1), usual), _usual_date(*_shift(today, 1), usual)
        paid = any(abs((d - here).days) < min(abs((d - before).days), abs((d - after).days))
                   for d in dates)
        if not paid:
            due.append(here)
    else:                                   # bimonthly, quarterly, semiannual, annual
        d = date.fromisoformat(rec["next_expected"])
        if first <= d <= end and not charged_this_month:
            due.append(d)
    return due


def _month_day(d: date) -> int:
    """A charge's day of the month, the last few days counted back from the
    end (-1 is the last day), so the 30th and the 31st are one day."""
    length = calendar.monthrange(d.year, d.month)[1]
    return d.day - length - 1 if d.day > length - PAY_TOLERANCE_DAYS else d.day


def _usual_date(year: int, month: int, day: int) -> date:
    length = calendar.monthrange(year, month)[1]
    return date(year, month, length + day + 1 if day < 0 else min(day, length))


def _shift(d: date, months: int) -> tuple[int, int]:
    m = d.month - 1 + months
    return d.year + m // 12, m % 12 + 1


def _answered(confirm: dict | None) -> bool:
    return bool(confirm and (confirm.get("bills") or confirm.get("added")
                             or confirm.get("rent") or confirm.get("shares")))


def _bill_parts(transactions: list[Transaction], today: date, confirm: dict | None) -> dict[str, float]:
    """Her part of each bill that isn't all hers, by merchant: what the
    charge paying it counts at (decision 5)."""
    if not _answered(confirm):
        return {}
    from .categorize import merchant_key
    from .income_bills import bills
    out = {}
    for b in bills(transactions, today, confirm):
        full = float(b.get("full") or 0)
        if b.get("merchant") and b["counts"] is not False and full > 0 and b["amount"] < full - 0.005:
            out[merchant_key(b["merchant"])] = round(b["amount"] / full, 6)
    return out


def _confirmed_bills(transactions: list[Transaction], today: date,
                     confirm: dict) -> tuple[list[dict], bool]:
    """Bills still to come once she has answered I-04 or I-05 (THL-127).

    A bill she unticked never counts; one she ticked or edited counts with
    her amount and schedule; one she added counts from its next due date,
    each date from today on (one before today is taken as paid, and is in
    "already spent" if it was). One she hasn't answered counts as a
    suggestion (S9)."""
    from .income_bills import bills, occurrences
    first, end = today.replace(day=1), month_end(today)
    out, rent_seen = [], False
    for b in bills(transactions, today, confirm):
        if b["counts"] is False:
            continue
        rent_seen = rent_seen or b["category"] == RENT
        if b["source"] == "added":
            due = occurrences(date.fromisoformat(b["next"]), b["cadence"], today, end)
            # A bill she added is paid by a charge from its merchant: this
            # month's for a monthly bill, one close by for the rest (gap 12).
            who = " ".join((b.get("merchant") or b["name"] or "").lower().split())
            paid = [date.fromisoformat(t.date[:10]) for t in transactions
                    if t.amount > 0 and who and " ".join((t.merchant or "").lower().split()) == who
                    and t.date[:10] <= today.isoformat() and counts_as_spending(t)]
            if b["cadence"] == "monthly":
                due = [d for d in due if not any((c.year, c.month) == (d.year, d.month) for c in paid)]
            else:
                due = [d for d in due if not any(abs((d - c).days) <= PAY_TOLERANCE_DAYS for c in paid)]
        elif b["edited"]:
            charged = [date.fromisoformat(d) for d in b["dates"]]
            due = [d for d in occurrences(date.fromisoformat(b["next"]), b["cadence"], first, end)
                   if not any(abs((d - c).days) <= PAY_TOLERANCE_DAYS for c in charged)]
        else:
            due = _due(b["rec"], today)
        for d in due:
            out.append({"label": b["name"], "date": d.isoformat(),
                        "amount": b["amount"], "estimate": b["varies"],
                        "late": d < today, "category": b["category"],
                        "suggested": b["counts"] is None,
                        "confirmed": b["counts"] is True,
                        "added": b["source"] == "added"})
    return out, rent_seen


def bills_to_come(transactions: list[Transaction], today: date,
                  told_rent: float = 0.0, confirm: dict | None = None) -> list[dict]:
    """Recurring charges expected between now and the month's end that
    haven't been charged yet, suggested ones included (S9).

    A monthly bill already charged this month is paid; one that hasn't come
    by its usual day is still to come until the month ends, marked late.
    Rent she told us about (E-02's starter questions) is a bill until rent is
    seen: as a recurring charge, or paid this month. Once she has confirmed
    her bills (`confirm`, THL-127) her answers decide which count.
    """
    month = today.strftime("%Y-%m")
    out = []
    rent_seen = False
    if _answered(confirm):
        out, rent_seen = _confirmed_bills(transactions, today, confirm)
    else:
        for rec in detect_recurring(transactions, as_of=today.isoformat()):
            if not _is_bill(rec):
                continue
            rent_seen = rent_seen or rec["category"] == RENT
            estimate = abs(_cents(rec["amount"]) - _cents(rec["typical_amount"])) >= ESTIMATE_CENTS
            each_c = _cents(rec["typical_amount"] if estimate else rec["amount"])
            for d in _due(rec, today):
                out.append({"label": rec["merchant"], "date": d.isoformat(),
                            "amount": _dollars(each_c), "estimate": estimate,
                            "late": d < today, "category": rec["category"],
                            "suggested": True})
    if told_rent and told_rent > 0 and not rent_seen:
        # Rent paid by e-Transfer and not sorted yet is still rent paid: about
        # the amount she told us, this month (gap 17).
        paid_c = sum(_cents(spend_amount(t)) for t in transactions
                     if t.month == month and counts_as_spending(t)
                     and (t.category == RENT or (t.category == "Unsorted transfers"
                                                 and abs(t.amount - told_rent) <= told_rent * 0.1)))
        if paid_c < _cents(told_rent) * 0.8:
            out.append({"label": "Rent or mortgage", "date": None,
                        "amount": _dollars(_cents(told_rent)), "estimate": False,
                        "late": False, "category": RENT, "told": True})
    out.sort(key=lambda b: (b["date"] or "9999", b["label"]))
    return out


def recurring_bills(transactions: list[Transaction], today: date) -> list[dict]:
    """Every recurring charge that is a bill (`_is_bill`)."""
    return [r for r in detect_recurring(transactions, as_of=today.isoformat()) if _is_bill(r)]


def bill_charges(transactions: list[Transaction], today: date) -> set[tuple[str, str]]:
    """(merchant, date) of every charge that was a bill: a recurring bill's
    charges, and rent. The week leaves these out, because the month already
    takes bills out before it is split into weeks (W3)."""
    out = set()
    for rec in recurring_bills(transactions, today):
        out.update((rec["merchant"], d) for d in rec["dates"])
    out.update((t.merchant, t.date) for t in transactions if t.category == RENT)
    return out


# ── Already spent ────────────────────────────────────────────────────────

GROUP_LABELS = {"essentials": "Essentials", "lifestyle": "Lifestyle",
                "transfer": "Transfers we couldn't place"}


def already_spent(transactions: list[Transaction], today: date,
                  parts: dict[str, float] | None = None,
                  bills: set[tuple[str, str]] | None = None) -> dict:
    """Everything spent this month so far, pending included (S8).

    `parts` is her part of a bill by merchant (a share she gave, less what a
    roommate covers): the charge that pays the bill counts at that part, as
    the bill was held back at it (decision 5, gap 10). `bills` is
    `bill_charges`: the part of the total that paid a bill comes back as
    `bills_c` (the Allowance gauge counts it with the bills, not as spending)."""
    from .categorize import merchant_key
    month = today.strftime("%Y-%m")
    by_group: dict[str, int] = {}
    pending_c = bills_c = 0
    for t in transactions:
        if t.month != month or t.date > today.isoformat() or not counts_as_spending(t):
            continue
        part = (parts or {}).get(merchant_key(t.merchant or ""))
        amount = spend_amount(t)
        if part is not None and t.my_share is None:
            amount = round(amount * part, 2)
        c = _cents(amount)
        g = group_of(t.category or "Other")
        by_group[g] = by_group.get(g, 0) + c
        if (t.raw or {}).get("pending"):
            pending_c += c
        if bills and (t.merchant, t.date) in bills:
            bills_c += c
    total_c = sum(by_group.values())
    lines = [{"label": GROUP_LABELS.get(g, g.title()), "amount": _dollars(c)}
             for g, c in sorted(by_group.items(), key=lambda kv: -kv[1]) if c]
    return {"amount_c": total_c, "pending": _dollars(pending_c), "lines": lines,
            "bills_c": bills_c}


# The gauge's zones (n-home-gauge, 2026-11-21): on track up to 80% of the
# Allowance spent, getting close up to 100%, over past it.
CLOSE_AT = 0.8


def gauge(shown_c: int, spent_c: int) -> dict:
    """Home's gauge and Cash flow's meter (H-00r v2, T-01r): the month's
    Allowance as she starts it (bills, savings and the plan already out),
    what she has spent of it, and the zone that puts her in.

    `shown_c` is Left as shown; the Allowance is Left plus spent, so the
    three always read as one sum, a rounded estimate's included."""
    allowance_c = shown_c + spent_c
    if shown_c < 0 or allowance_c <= 0:
        zone = "over"
    elif spent_c > allowance_c * CLOSE_AT:
        zone = "close"
    else:
        zone = "ok"
    return {"allowance": _dollars(allowance_c), "spent": _dollars(spent_c), "zone": zone}


# ── The number ───────────────────────────────────────────────────────────

# Under this many days of history the number is a rough estimate (E10).
LEARNING_DAYS = 30


def history_days(transactions: list[Transaction], today: date) -> int:
    """Days of history, counting the first day and today; 0 with none."""
    if not transactions:
        return 0
    first = date.fromisoformat(min(t.date for t in transactions))
    return max((today - first).days + 1, 0)


def round_down_10(amount: float) -> int:
    """Rough and cautious numbers are shown rounded down to $10 (S7)."""
    return int(amount // 10) * 10


def round_50(amount: float) -> int:
    """A number from deposits alone is shown to the nearest $50 (H-03)."""
    return int((amount + 25) // 50) * 50


def from_last_month(transactions: list[Transaction], today: date,
                    leftover: float | None = None) -> dict | None:
    """From last month (product owner, 2026-11-28; replaces decision 4): what
    last month closed on, carried into this one, in up to three lines.

    `leftover` is last month's Leftover as the month picker has it
    (`api._month_results`: came in, less spent (bills among it), less moved
    to savings, plus what last month carried in, so it adds up over the
    months). No last month in her history carries nothing. None (last month
    is before the carry starts, 2026-11-29) carries only the two lines
    below. The picker already counts, by the charge's month, two things that
    only arrived this month; they're shown apart so the total stays the
    picker's:

    - Refunds for October: money back this month for October's charges
      (a payback, a refund, a reimbursement). Adds.
    - Late charges from October: a charge Pearl dates in October that the
      bank posted this month (its post date, from a statement). Subtracts.
      A bank feed dates a charge by when it posted, so one bought Oct 30 that
      posted Nov 2 is November's and already in Spent; Pearl keeps no
      "first seen" date, so a charge dated October without a later post date
      can't be told apart and stays in the October line.

    Pay that came early stays in the month it landed (no line of its own).
    Returns {"amount_c", "lines"}, or None with nothing to carry."""
    first = today.replace(day=1)
    last = (first - timedelta(days=1)).strftime("%Y-%m")
    month = today.strftime("%Y-%m")
    if not any(t.date[:7] <= last for t in transactions):
        return None
    name = calendar.month_name[int(last[5:7])]
    by_id = {t.fingerprint: t for t in transactions}
    refunds_c = late_c = 0
    for t in transactions:
        if t.date[:10] > today.isoformat() or is_others(t):
            continue
        if t.amount < 0 and t.month == month:
            charge = by_id.get(t.repays or getattr(t, "refund_of", None) or "")
            if charge is not None and charge.month == last:
                refunds_c += _cents(abs(t.repays_amount) if t.repays and t.repays_amount else -t.amount)
        elif (t.amount > 0 and t.month == last and (t.post_date or "")[:7] == month
              and t.post_date[:10] <= today.isoformat() and counts_as_spending(t)):
            late_c += _cents(spend_amount(t))
    if leftover is None:
        # Before the carry starts: last month's Leftover stays there.
        total_c, lines = refunds_c - late_c, []
    else:
        total_c = _cents(leftover)
        closed_c = total_c - refunds_c + late_c
        lines = [{"key": "leftover",
                  "label": f"{'Over' if closed_c < 0 else 'Left over'} in {name}",
                  "amount": _dollars(closed_c)}]
    if not (total_c or refunds_c or late_c):
        return None
    if refunds_c:
        lines.append({"key": "refunds", "label": f"Refunds for {name}", "amount": _dollars(refunds_c)})
    if late_c:
        lines.append({"key": "late", "label": f"Late charges from {name}", "amount": _dollars(-late_c)})
    return {"amount_c": total_c, "lines": lines}


def saving_row(income_c: int, rate: float | None, moved_c: int) -> dict:
    """The Saving row (key "saved", kept so How it adds up still reads it):
    what comes off the Allowance for saving this month.

    The rule (2026-11-26): set aside the larger of her target (her savings
    share of the month's income, the same income the Allowance starts from)
    and what she has actually moved to savings this month. Money she moves
    fills the target first, so it never comes off twice: $300 target and
    $100 moved takes off $300; $500 moved takes off $500. With no share
    chosen (or 0%) the target is 0 and only money actually moved comes off,
    as before."""
    rate = float(rate or 0.0)
    rate = min(max(rate, 0.0), 1.0)
    target_c = int(rate * max(income_c, 0) + 0.5) if rate else 0
    moved_c = max(moved_c, 0)
    return {"key": "saved", "amount_c": max(target_c, moved_c),
            "rate": rate or None, "target": _dollars(target_c),
            "moved": _dollars(moved_c), "lines": []}


def compute(transactions: list[Transaction], today: date, *,
            entered_income: float = 0.0, told_income: float = 0.0,
            told_rent: float = 0.0, overridden: bool = False,
            debt_bills: dict | None = None, confirm: dict | None = None,
            leftover: float | None = None, moved_to_savings: float | None = None,
            plan: dict[str, float] | None = None, saving_rate: float = 0.0,
            carry: bool = True) -> dict:
    """Safe to spend this month and the four rows behind it.

    `debt_bills` (from `debts.bills`) adds this month's debt minimums: the
    ones still to come join the bills, and what's been paid of them joins
    what's already spent (D1, D2). `confirm` is her income and bills check
    (`income_bills.load`, THL-127): confirmed pay drives what comes in, and
    the bills she ticked or added are the bills. `leftover` is last month's
    Leftover as the month picker has it; it comes in as From last month
    (`from_last_month`, 2026-11-28), a row of its own, so the rows still add
    up. A deficit there can open the month over.
    `moved_to_savings` is what she actually moved to savings this month
    (THL-230: transfers marked Saved, less any taken back out; chests fill
    from her Anchor, not from the month), worked out here from the ledger
    when the caller doesn't have it.
    `plan` is Your plan while it's in use ({category: amount a month},
    `your_plan.in_use`; YP-02): each category's amount, less what's been
    spent on it this month, is set aside in a "plan" row, as a bill is. With
    no plan in use nothing here changes.
    `saving_rate` is the share of her pay she chose to save in set-up
    (O-10s, `savings_rate`, 0 to 0.5): that share of the month's income is
    set aside automatically. See `saving_row`.
    `carry` False is Home's This month (2026-12-06): no From last month row
    at all, not even last month's refunds and late charges."""
    month = today.strftime("%Y-%m")
    left = days_left(today)
    income = income_this_month(transactions, today, entered_income,
                               told=told_income, overridden=overridden,
                               pays=(confirm or {}).get("pays") or None,
                               varies=bool((confirm or {}).get("varies")),
                               checked=bool((confirm or {}).get("income_on")),
                               skipped=bool((confirm or {}).get("income_skipped")),
                               carried_in=leftover is not None)
    days = history_days(transactions, today)
    estimate = ("rough" if days < LEARNING_DAYS or income["source"] == "deposits"
                else income["source"] if income["source"] in ("cautious", "usual") else None)
    start = started_on(transactions, today)
    base = {"month": month, "today": today.isoformat(), "days_left": left,
            # O-11d: history starts partway through the month, so the
            # Allowance is for the rest of it, from this day.
            "from": start.isoformat() if start else None,
            "next_pay": income["next_pay"], "income_source": income["source"],
            "estimate": estimate, "cautious": income["cautious"],
            # Pearl's own estimate, for "Use Pearl's estimate" when she has
            # given her own amount.
            "usual": income.get("usual") or usual_income(transactions, today),
            "overridden": income["overridden"]}
    if income["amount"] is None:
        return {**base, "state": "needs_income", "amount": None, "shown": None,
                "per_day": None, "over_by": None, "rows": [],
                "saving": None, "saving_rate": None, "saving_target": None,
                "saving_moved": None}

    bills = bills_to_come(transactions, today, told_rent, confirm)
    spent = already_spent(transactions, today, _bill_parts(transactions, today, confirm),
                          bills=bill_charges(transactions, today))
    debt_paid_c = 0
    if debt_bills:
        bills = sorted(bills + debt_bills["lines"], key=lambda b: (b["date"] or "9999", b["label"]))
        debt_paid_c = _cents(debt_bills["paid"])
        if debt_paid_c:
            spent["amount_c"] += debt_paid_c
            spent["lines"].append({"label": "Debt payments", "amount": _dollars(debt_paid_c)})
    dated = [b for b in bills if b["date"]]
    rows = [
        {"key": "income", "amount_c": _cents(income["amount"]),
         "paycheques": income["paycheques"], "payer": income["payer"],
         "source": income["source"], "cautious": income["cautious"],
         "lines": income["lines"]},
        {"key": "bills", "amount_c": sum(_cents(b["amount"]) for b in bills),
         "count": len(bills),
         "first": dated[0]["date"] if dated else None,
         "last": dated[-1]["date"] if dated else None, "lines": bills},
        {"key": "spent", "amount_c": spent["amount_c"], "pending": spent["pending"],
         "debt_paid": _dollars(debt_paid_c), "lines": spent["lines"]},
    ]
    # Saving (2026-11-26, product owner): her savings % of the month's
    # income is set aside on its own; money she actually moved to savings
    # this month (THL-230, finance/savings.py) counts toward it.
    saved_c = max(_cents(moved_to_savings if moved_to_savings is not None
                         else invested_in(transactions, month)), 0)
    saving = saving_row(rows[0]["amount_c"], saving_rate, saved_c)
    rows.append(saving)
    # Your plan, once she uses it (YP-02, YP-03): the rest of each planned
    # category's amount this month is held back, so the Allowance follows it.
    if plan:
        from .your_plan import set_aside
        held = set_aside(transactions, today, plan, bill_charges(transactions, today))
        if held:
            rows.append({"key": "plan", "amount_c": held["amount_c"], "lines": held["lines"]})

    total_c = rows[0]["amount_c"] - sum(r["amount_c"] for r in rows[1:])
    # From last month (2026-11-28): last month's Leftover, carried over,
    # with the refunds and late charges inside it shown apart.
    carried = from_last_month(transactions, today, leftover) if carry else None
    if carried:
        total_c += carried["amount_c"]
        rows.append({"key": "from_last_month", "amount_c": carried["amount_c"],
                     "lines": carried.get("lines") or []})
    for r in rows:
        r["amount"] = _dollars(r.pop("amount_c"))
    over = total_c < 0
    amount = _dollars(total_c)
    shown = (amount if over or not estimate
             else round_50(amount) if income["source"] == "deposits"
             else round_down_10(amount))
    return {
        **base,
        "state": "over" if over else "ok",
        "amount": amount,
        # What the card shows: rounded down to $10 for an estimate (S7, E5),
        # or to the nearest $50 from deposits alone (H-03).
        "shown": shown,
        "per_day": None if over else _dollars(_cents(shown) // left),
        "over_by": _dollars(-total_c) if over else None,
        "rows": rows,
        # The gauge (H-00r v2, T-01r): bills paid so far, debt payments
        # among them, count with the bills, so spent is everything else.
        # `bills_paid` is that part of the spent row, for How it adds up.
        "bills_paid": _dollars(spent["bills_c"] + debt_paid_c),
        # The Saving line of How it adds up (the "saved" row): what comes
        # off for saving, the share she chose (None with none), the target
        # that share comes to, and what she actually moved this month.
        "saving": saving["amount"], "saving_rate": saving["rate"],
        "saving_target": saving["target"], "saving_moved": saving["moved"],
        **gauge(_cents(shown), spent["amount_c"] - spent["bills_c"] - debt_paid_c),
    }


# ── Which Home to draw (E10, THL-137) ────────────────────────────────────

def home_state(transactions: list[Transaction], today: date, sts: dict, *,
               account_types: dict[str, str] | None = None,
               linking_failed: bool = False, told_income: float = 0.0,
               told_rent: float = 0.0) -> dict:
    """Which of E-01 to E-04 Home is in, and the dates it promises.

    * no_data (E-01): nothing linked or imported, and no answers yet.
    * card_only (E-04): every account synced is a credit card, so nothing
      that comes in can be seen and there is no safe-to-spend.
    * learning (E-02): under 30 days of history (or answers but no data).
    * irregular (E-03): income is an estimate from past months — the cautious
      figure (she said it varies) or her usual income (the 3-month average).
    * normal.

    `account_types` maps each synced account to its Plaid type.
    """
    days = history_days(transactions, today)
    first = (date.fromisoformat(min(t.date for t in transactions))
             if transactions else None)
    types = {t.lower() for t in (account_types or {}).values() if t}
    if not transactions and not told_income:
        kind = "no_data"
    elif transactions and types and types <= {"credit"}:
        kind = "card_only"
    elif days < LEARNING_DAYS:
        kind = "learning"
    elif sts.get("income_source") in ("cautious", "usual"):
        kind = "irregular"
    else:
        kind = "normal"

    learning_until = comparisons_from = None
    if first:
        learning_until = (first + timedelta(days=LEARNING_DAYS)).isoformat()
        # Comparisons with a usual month start after one full month (E2).
        full = first.replace(day=1) if first.day == 1 else _next_month(first)
        comparisons_from = _next_month(full).isoformat()

    out = {
        "kind": kind, "history_days": days,
        "first_date": first.isoformat() if first else None,
        "learning_until": learning_until, "comparisons_from": comparisons_from,
        "linking_failed": linking_failed and not transactions,
        "answers": {"income": told_income or None, "rent": told_rent or None},
        # Starter questions (E-02, E3) until she has given her income.
        "asks_questions": kind in ("learning", "no_data", "normal", "irregular")
                          and sts.get("state") == "needs_income",
    }
    # What Home can say before the snapshot can (E-02, E-04).
    spent = already_spent(transactions, today)
    out["spent_so_far"] = _dollars(spent["amount_c"])
    out["bills_found"] = sum(1 for rec in detect_recurring(transactions, as_of=today.isoformat())
                             if _is_bill(rec)) if transactions else 0
    if kind == "card_only":
        out["card_spending"] = {"amount": _dollars(spent["amount_c"]),
                                "lines": spent["lines"]}
    return out

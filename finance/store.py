"""Ledger persistence.

Locally everything lives in one SQLite file (default `ledger.db` beside the
code, or wherever `LEDGER_DB` points) and your transaction history never leaves
the machine unless you explicitly ask for the optional Claude narrative.

Set `DATABASE_URL` to a Postgres instance and the same store runs against that
instead — which is what a serverless deployment needs, since its disk is
discarded when the function instance is recycled. Every query below is written
once, in SQLite's dialect; `db.py` translates the few constructs Postgres
spells differently.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from contextlib import contextmanager

from datetime import datetime, timezone

from . import db, timing
from .models import Transaction

# Writes are counted per request (2026-11-08, on `g` since 2026-11-19), so a
# copy of the ledger kept for one request is never read after something
# changed it. A statement that changed no row (an UPDATE that found nothing,
# a DELETE of what wasn't there) doesn't count: a request-long transaction
# runs many of those and the ledger it read is still right.
_READS = ("SELECT", "WITH", "PRAGMA")


_SETTINGS_WRITE = re.compile(r"^\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|UPDATE|DELETE\s+FROM)\s+settings\b",
                             re.IGNORECASE)


def _dirty(cur, key=None, sql: str = "", watched=None) -> None:
    """Note a write. A write to `settings` counts separately: the ledger's
    rows don't depend on it, so the copy of them kept for the request stays
    good (2026-11-19); what reads settings is remembered against both."""
    rowcount = getattr(cur, "rowcount", -1)
    if watched is not None and (rowcount is None or rowcount != 0):
        watched.wrote = True
    try:
        from flask import g, has_request_context
    except ImportError:                                           # pragma: no cover
        return
    if not has_request_context():
        return
    if rowcount is None or rowcount != 0:
        if _SETTINGS_WRITE.match(sql or ""):
            g._settings_seq = g.get("_settings_seq", 0) + 1
        else:
            g._dirty_seq = g.get("_dirty_seq", 0) + 1
        if key is not None:
            keys = g.setdefault("_dirty_keys", {})
            keys[key] = keys.get(key, 0) + 1


def dirty_stores() -> list:
    """The stores this request changed, for the version bump at the end."""
    try:
        from flask import g, has_request_context
    except ImportError:                                           # pragma: no cover
        return []
    if not has_request_context():
        return []
    stores = g.get("_stores", {})
    return [stores[k] for k in g.get("_dirty_keys", {}) if k in stores]


def dirty_seq() -> int:
    """How many times this request has changed the ledger's rows (0 outside one)."""
    try:
        from flask import g, has_request_context
    except ImportError:                                           # pragma: no cover
        return 0
    return g.get("_dirty_seq", 0) if has_request_context() else 0


def settings_seq() -> int:
    """How many times this request has changed a setting."""
    try:
        from flask import g, has_request_context
    except ImportError:                                           # pragma: no cover
        return 0
    return g.get("_settings_seq", 0) if has_request_context() else 0


def request_scoped() -> bool:
    """Whether this request runs as one transaction (finance/request_tx.py)."""
    try:
        from flask import g, has_request_context
    except ImportError:                                           # pragma: no cover
        return False
    return has_request_context() and bool(g.get("_tx_enabled", False))



def remembered(method):
    """A read-only Store method whose answer is kept for the rest of the
    request, until something is written (finance/memo.py). The list, Home
    and a write's answer each asked for the splits, the notes and the rest
    several times over; now once. Answers come back as copies."""
    import functools

    @functools.wraps(method)
    def wrapper(self, *args):
        from .memo import remember_across
        return remember_across(self, ("store", method.__name__) + args,
                               lambda: method(self, *args))
    return wrapper


class _Watched:
    """A connection that notes when it writes; everything else passes through."""

    def __init__(self, c, key=None):
        self._c = c
        self._key = key
        self.wrote = False

    def execute(self, sql, *args, **kw):
        began = time.perf_counter()
        try:
            cur = self._c.execute(sql, *args, **kw)
        finally:
            timing.statement(time.perf_counter() - began)
        if not sql.lstrip().upper().startswith(_READS):
            _dirty(cur, self._key, sql, self)
        return cur

    def executemany(self, sql, *args, **kw):
        began = time.perf_counter()
        try:
            cur = self._c.executemany(sql, *args, **kw)
        finally:
            timing.statement(time.perf_counter() - began)
        _dirty(cur, self._key, sql, self)
        return cur

    def execute_quietly(self, sql, *args, **kw):
        """A write that is bookkeeping, not a change (the version bump)."""
        began = time.perf_counter()
        try:
            return self._c.execute(sql, *args, **kw)
        finally:
            timing.statement(time.perf_counter() - began)

    def executescript(self, *args, **kw):
        began = time.perf_counter()
        try:
            cur = self._c.executescript(*args, **kw)
        finally:
            timing.statement(time.perf_counter() - began)
        _dirty(cur, self._key, "", self)
        return cur

    def __getattr__(self, name):
        return getattr(self._c, name)


def _people(raw) -> list[str]:
    try:
        out = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    return [str(p) for p in out if str(p).strip()] if isinstance(out, list) else []


def _people_label(people: list[str]) -> str:
    """"Sam", "Sam and Alex", "Sam, Alex and Jo"."""
    people = [p for p in people if p]
    if len(people) <= 1:
        return people[0] if people else ""
    return f"{', '.join(people[:-1])} and {people[-1]}"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")

DEFAULT_DB = os.environ.get(
    "LEDGER_DB", os.path.join(os.path.dirname(os.path.dirname(__file__)), "ledger.db")
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS transactions (
    id              TEXT PRIMARY KEY,
    date            TEXT NOT NULL,
    post_date       TEXT,
    description     TEXT NOT NULL,
    merchant        TEXT NOT NULL,
    amount          REAL NOT NULL,
    currency        TEXT NOT NULL DEFAULT 'USD',
    account_id      TEXT NOT NULL,
    account_name    TEXT,
    category        TEXT,
    category_source TEXT,
    source          TEXT,
    seq             INTEGER DEFAULT 0,
    raw             TEXT
);
CREATE INDEX IF NOT EXISTS idx_txn_date     ON transactions(date);
CREATE INDEX IF NOT EXISTS idx_txn_merchant ON transactions(merchant);
CREATE INDEX IF NOT EXISTS idx_txn_category ON transactions(category);
CREATE INDEX IF NOT EXISTS idx_txn_account  ON transactions(account_id);

CREATE TABLE IF NOT EXISTS merchant_overrides (
    merchant_key TEXT PRIMARY KEY,
    category     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS budgets (
    category TEXT PRIMARY KEY,
    monthly  REAL NOT NULL
);

-- Categories folded into one budget line. A row says "budget this category as
-- part of that line"; a category with no row is a line of its own. The line
-- may be another category (Lodging under Travel) or a name of your own
-- (Health and Personal Care under "Health & care"). Budgeting only — the
-- transactions keep their own categories everywhere else.
CREATE TABLE IF NOT EXISTS category_groups (
    category TEXT PRIMARY KEY,
    parent   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS imports (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    filename     TEXT,
    format_key   TEXT,
    format_label TEXT,
    account_id   TEXT,
    account_name TEXT,
    imported     INTEGER,
    duplicates   INTEGER,
    skipped      INTEGER,
    created_at   TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Piggy banks: the costs that do not arrive monthly. See finance/piggy.py.
--
-- `target` and the horizon are what you decide; the monthly contribution and
-- the balance are derived from them and from the calendar, never stored, so
-- they cannot drift from what the Plan has been subtracting.
--
-- `opening` is money already set aside when the bank was made. It reduces
-- what has to be collected rather than adding to the target.
CREATE TABLE IF NOT EXISTS piggy_banks (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    target      REAL NOT NULL,
    cadence     TEXT NOT NULL DEFAULT 'annual',
    target_date TEXT,
    start_month TEXT NOT NULL,
    opening     REAL NOT NULL DEFAULT 0,
    note        TEXT,
    created_at  TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Spending charged to a bank instead of to the month it fell in.
--
-- A row here is a decision about an existing transaction, like a merchant
-- override, so it is keyed by the transaction and survives a re-import: the
-- id is the fingerprint, which is stable across exports.
--
-- `amount` is how much of the charge the bank actually paid, which is not
-- always the whole of it: a bank holding $400 can only take $400 of a $2,000
-- flight, and the remaining $1,600 stays in the month it was spent. Stored
-- rather than derived, because it is a record of what the bank held at the
-- moment you charged it, and that balance moves afterwards.
CREATE TABLE IF NOT EXISTS piggy_allocations (
    txn_id     TEXT PRIMARY KEY,
    bank_id    INTEGER NOT NULL,
    amount     REAL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- How much of a charge was really yours, when friends paid you back for the
-- rest. Kept beside the transaction rather than written into it, so the row
-- stays exactly what the card reported and a re-import or a sync can't undo it.
CREATE TABLE IF NOT EXISTS txn_shares (
    txn_id   TEXT PRIMARY KEY,
    my_share REAL NOT NULL
);

-- How much of a transaction went into investments, when only part of it did.
-- Beside the row for the same reason as a share: a sync can't undo it.
CREATE TABLE IF NOT EXISTS txn_invested (
    txn_id TEXT PRIMARY KEY,
    amount REAL NOT NULL
);

-- Where a transfer you can't see the other end of goes, decided once: an
-- e-transfer recipient, an account number, a brokerage. Applied only to what
-- matching left unmatched — see finance/transfers.py.
CREATE TABLE IF NOT EXISTS transfer_destinations (
    key      TEXT PRIMARY KEY,
    label    TEXT,
    category TEXT NOT NULL
);

-- What each connected account holds, as the bank last reported it. Comes with
-- every sync at no extra cost. Credit cards and loans report what is owed.
CREATE TABLE IF NOT EXISTS account_balance (
    account_id   TEXT PRIMARY KEY,
    current      REAL,
    available    REAL,
    credit_limit REAL,
    currency     TEXT,
    as_of        TEXT
);

-- One reading per account per day, so the history becomes exact over time.
CREATE TABLE IF NOT EXISTS account_balance_days (
    account_id TEXT NOT NULL,
    day        TEXT NOT NULL,
    current    REAL,
    PRIMARY KEY (account_id, day)
);

-- Accounts you share. A row on one that can't be matched to your own
-- accounts is another member's unless you say it was yours.
CREATE TABLE IF NOT EXISTS joint_accounts (
    account_id TEXT PRIMARY KEY,
    label      TEXT NOT NULL
);

-- Purchases on a joint account held at what they counted when she changed
-- how purchases count "from today" (2026-10-26). Their share rows are
-- Pearl's, not hers, so "every purchase" later moves them too.
CREATE TABLE IF NOT EXISTS joint_shares_kept (
    txn_id TEXT PRIMARY KEY
);

-- Recurring transfers she confirmed (2026-10-27, finance/recurring_transfers.py):
-- the same amount out of one account on a schedule, sorted as `category`.
CREATE TABLE IF NOT EXISTS recurring_transfers (
    id         TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    amount     REAL NOT NULL,
    cadence    TEXT NOT NULL,
    anchor     TEXT NOT NULL,
    dest_key   TEXT,
    label      TEXT,
    category   TEXT NOT NULL
);

-- Payers whose deposits are always her regular pay (2026-10-28,
-- finance/pay_rules.py): sorted as income, of the salary kind.
CREATE TABLE IF NOT EXISTS pay_rules (
    payer_key TEXT PRIMARY KEY,
    name      TEXT NOT NULL
);

-- Names where a purchase on a joint account is always yours.
CREATE TABLE IF NOT EXISTS joint_mine (
    merchant_key TEXT PRIMARY KEY
);

-- Names whose purchases on a joint account she splits (2026-10-26): once
-- she gives one charge a part, every charge there from that name is split
-- the same way, `pct` of it hers, unless she sets that charge herself.
CREATE TABLE IF NOT EXISTS joint_split_rules (
    account_id   TEXT NOT NULL,
    merchant_key TEXT NOT NULL,
    pct          REAL NOT NULL,
    PRIMARY KEY (account_id, merchant_key)
);

-- Money that came into a joint account from outside: who put it in, "me"
-- (from an account not in Pearl) or "them" (the other person), for one row
-- or for every deposit from that sender to that account. What "them" puts
-- in pays for that much of the month's joint spending. See finance/joint.py.
CREATE TABLE IF NOT EXISTS joint_deposits (
    txn_id TEXT PRIMARY KEY,
    who    TEXT NOT NULL
);
-- Who an e-Transfer was from or to, when she named them (finance/etransfers.py).
CREATE TABLE IF NOT EXISTS txn_party (
    txn_id TEXT PRIMARY KEY,
    name   TEXT NOT NULL
);
-- Rows she linked as one movement of money (2026-11-22): a transfer whose
-- other end Pearl couldn't pair, or a chain through several accounts.
CREATE TABLE IF NOT EXISTS transfer_links (
    txn_id  TEXT PRIMARY KEY,
    link_id TEXT NOT NULL
);
-- Legs she took apart (2026-11-22): each its own row, a transfer still,
-- paired with nothing until she links it again.
CREATE TABLE IF NOT EXISTS transfer_unpaired (
    txn_id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS joint_deposit_rules (
    account_id TEXT NOT NULL,
    sender_key TEXT NOT NULL,
    who        TEXT NOT NULL,
    PRIMARY KEY (account_id, sender_key)
);

-- Money friends sent back for a charge you paid for everyone. An inflow repays
-- at most one charge; the charge's share is what is left once they have: an
-- $80 dinner with $60 sent back cost you $20, and the $60 is neither income
-- nor money in — it was always theirs.
CREATE TABLE IF NOT EXISTS txn_paybacks (
    inflow_id TEXT PRIMARY KEY,
    charge_id TEXT NOT NULL,
    -- How much of the inflow paid it back (2026-10-26); NULL is all of it.
    -- The rest of the inflow counts as money in.
    amount    REAL
);
CREATE INDEX IF NOT EXISTS idx_payback_charge ON txn_paybacks(charge_id);

-- One payback for several purchases (2026-10-28): a lump sum from her sister
-- for months of gym. The first purchase stays in txn_paybacks; the others
-- are here, each with how much of the inflow went to it.
CREATE TABLE IF NOT EXISTS txn_payback_more (
    inflow_id TEXT NOT NULL,
    charge_id TEXT NOT NULL,
    amount    REAL NOT NULL,
    PRIMARY KEY (inflow_id, charge_id)
);
CREATE INDEX IF NOT EXISTS idx_payback_more_charge ON txn_payback_more(charge_id);

-- Rows you left out, and why. A row is either excluded on its own (rule_id
-- NULL) or because a rule of yours matched it. `kept` = 1 is a row a rule
-- matched that you put back: it stays here so the rule never takes it again.
CREATE TABLE IF NOT EXISTS txn_exclusions (
    txn_id     TEXT PRIMARY KEY,
    reason     TEXT NOT NULL,
    rule_id    INTEGER,
    kept       INTEGER NOT NULL DEFAULT 0,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- "Leave out every transaction like this": an account, words in the
-- description, the person it was with, and optionally dates and amounts.
-- Applied to every row now and to every row that arrives later.
CREATE TABLE IF NOT EXISTS exclusion_rules (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id   TEXT,
    keyword      TEXT,
    counterparty TEXT,
    date_from    TEXT,
    date_to      TEXT,
    amount_min   REAL,
    amount_max   REAL,
    reason       TEXT NOT NULL,
    created_at   TEXT DEFAULT CURRENT_TIMESTAMP
);

-- What kind of income a row is (salary, bonus, interest, gifts, government,
-- tax_refund, other). Beside the row, like a share, so a sync can't undo it.
CREATE TABLE IF NOT EXISTS txn_income_type (
    txn_id TEXT PRIMARY KEY,
    kind   TEXT NOT NULL,
    source TEXT NOT NULL DEFAULT 'rule'
);

-- Review items you settled without changing anything ("yes, that's right").
CREATE TABLE IF NOT EXISTS review_dismissed (
    item_key   TEXT PRIMARY KEY,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Needs a look items she skipped (THL-213): still asked, but in Skipped.
CREATE TABLE IF NOT EXISTS review_skipped (
    item_key   TEXT PRIMARY KEY,
    skipped_on TEXT DEFAULT CURRENT_TIMESTAMP
);

-- A category Pearl suggested that you said was right. Kept with the category
-- you confirmed: if a later sync files the row somewhere else, that new
-- category is a suggestion again.
CREATE TABLE IF NOT EXISTS txn_confirmed (
    txn_id     TEXT PRIMARY KEY,
    category   TEXT NOT NULL,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- One-offs (THL-71): a transaction she marked as unusual, with the day she
-- did. Left out of her usual month, projections and trend suggestions; still
-- counted in its own month and in safe to spend.
CREATE TABLE IF NOT EXISTS txn_oneoff (
    txn_id TEXT PRIMARY KEY,
    since  TEXT NOT NULL
);

-- Likely duplicates (THL-165): the copy, the row it repeats, and her answer.
-- pending = counted once until she answers; same = the copy is soft-hidden
-- (kept, with its link to the twin, so Undo works); different = both count.
CREATE TABLE IF NOT EXISTS txn_duplicates (
    txn_id     TEXT PRIMARY KEY,
    twin_id    TEXT NOT NULL,
    state      TEXT NOT NULL DEFAULT 'pending',
    found_on   TEXT,
    decided_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_dup_twin ON txn_duplicates(twin_id);

-- Your private note on a transaction (140 characters at most).
CREATE TABLE IF NOT EXISTS txn_notes (
    txn_id     TEXT PRIMARY KEY,
    note       TEXT NOT NULL,
    updated_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_alloc_bank ON piggy_allocations(bank_id);

-- What each bank pays for: a category belongs to at most one bank. Every
-- charge in it, dated from the month the bank opened, is paid by that bank
-- without anyone having to allocate it — big spending is not habit spending,
-- so it stays out of the weekly number. See `_CHARGES`.
CREATE TABLE IF NOT EXISTS piggy_bank_categories (
    category TEXT PRIMARY KEY,
    bank_id  INTEGER NOT NULL
);

-- Charges in a bank's categories that you chose to pay from the week anyway:
-- "count this one as everyday". Keyed by the transaction, like an allocation.
CREATE TABLE IF NOT EXISTS piggy_optouts (
    txn_id     TEXT PRIMARY KEY,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Money drawn from a bank to cover a month's overspend, as opposed to a
-- specific charge allocated to it. Kept per month so the spend plan can add
-- it back to that month's budget and nowhere else.
CREATE TABLE IF NOT EXISTS piggy_draws (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    bank_id   INTEGER NOT NULL,
    month     TEXT NOT NULL,
    amount    REAL NOT NULL,
    note      TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS idx_draw_month ON piggy_draws(month);

-- The two tables piggy banks replaced. They exist only so the one-time copy
-- in `_migrate_buckets` has something to read on a database that predates
-- them; the copy empties them, so on every database made since they stay
-- empty. Nothing else reads or writes them.
CREATE TABLE IF NOT EXISTS buckets (
    id      INTEGER PRIMARY KEY AUTOINCREMENT,
    name    TEXT NOT NULL UNIQUE,
    balance REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS bucket_draws (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    bucket_id INTEGER NOT NULL,
    month     TEXT NOT NULL,
    amount    REAL NOT NULL,
    note      TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- One row per bank connection made through Plaid Link.
--
-- `access_token` is stored encrypted (see finance/secrets_box.py) because it
-- is a live credential, not a record of something that already happened.
-- `cursor` is Plaid's position in the change feed for this item: /transactions
-- /sync returns everything added, modified or removed since it, so the cursor
-- is what makes a sync incremental rather than a re-download.
CREATE TABLE IF NOT EXISTS plaid_items (
    item_id      TEXT PRIMARY KEY,
    access_token TEXT NOT NULL,
    institution  TEXT,
    cursor       TEXT,
    last_synced  TEXT,
    last_error   TEXT,
    created_at   TEXT DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS dismissed_insights (
    insight_id TEXT PRIMARY KEY,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- The fixed monthly commitments the plan subtracts from income.
--
-- Declared rather than detected. The recurring-charge detector finds a lot
-- of these on its own, but a commitment you have decided on is not the same
-- as a pattern noticed in the data: rent paid from a chequing account this
-- app never sees is still a commitment, and a gym membership detected
-- correctly is still yours to call fixed or not.
CREATE TABLE IF NOT EXISTS fixed_costs (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    name     TEXT NOT NULL,
    amount   REAL NOT NULL,
    category TEXT DEFAULT 'Other',
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);

-- Whether each account a bank handed over should be synced.
--
-- A bank's consent screen is all-or-nothing at some institutions: you grant
-- the whole login or nothing, and every chequing, savings and investment
-- account arrives with the card you actually wanted. Removing those accounts
-- is not enough on its own, because the next sync fetches them again.
--
-- So the decision is recorded per account and outlives the rows. `decided_by`
-- separates a default this app chose ('auto' — keep cards, skip the rest)
-- from one the person made ('user'), which matters because only the first may
-- be revised: re-deriving a default is housekeeping, overruling a choice is a
-- bug. The account_id is Plaid's own, which is also the ledger's id for the
-- rows, so one key serves both.
CREATE TABLE IF NOT EXISTS account_sync (
    account_id   TEXT PRIMARY KEY,
    account_name TEXT,
    item_id      TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1,
    decided_by   TEXT NOT NULL DEFAULT 'auto',
    account_type TEXT,
    account_subtype TEXT,
    updated_at   TEXT DEFAULT CURRENT_TIMESTAMP
);
-- A charge split with other people (Pearl S-01, THL-124): how it was split
-- and whether to watch for their repayments. Your share is written to
-- txn_shares as before, so everything that counts spending already counts
-- only your part. The people are first names you typed, nothing more, and
-- are used only to match an e-Transfer from the same name to this split.
CREATE TABLE IF NOT EXISTS txn_splits (
    txn_id TEXT PRIMARY KEY,
    mode   TEXT NOT NULL,
    watch  INTEGER NOT NULL DEFAULT 1,
    closed_at TEXT
);
-- JOINT-B (2026-11-09): her part of a joint-account purchase she split,
-- when it was an answer of hers (Whose was it?, or a share held at what it
-- was). The split is of this part; without a row the part is the account's
-- (its share, the name's rule, or all of it). `txn_shares` holds what the
-- split leaves her, so Allowance and spending count only that.
CREATE TABLE IF NOT EXISTS txn_joint_parts (
    txn_id TEXT PRIMARY KEY,
    part   REAL NOT NULL
);
-- Paybacks 2 (TP-03, approved 2026-11-16): money out of a joint account
-- that was the other owner paying her back. `txn_id` is that money out;
-- `inflow_id` the money in it paid her with; `person` the owner; `was`
-- her share of the money out before (txn_shares, NULL for none), for Undo
-- and Unlink all. While the row is here the money out is theirs (her share
-- 0) and comes off their contributions that month (finance/joint.py).
CREATE TABLE IF NOT EXISTS txn_joint_paybacks (
    txn_id    TEXT PRIMARY KEY,
    inflow_id TEXT NOT NULL,
    person    TEXT NOT NULL,
    was       REAL
);
CREATE TABLE IF NOT EXISTS txn_split_people (
    txn_id TEXT NOT NULL,
    pos    INTEGER NOT NULL,
    name   TEXT NOT NULL,
    amount REAL NOT NULL,
    weight REAL,
    PRIMARY KEY (txn_id, pos)
);
-- Cash in hand (THL-291): someone in a split paid her back in cash, with no
-- bank transaction. It counts as paid at once; a later cash deposit that
-- holds it links to it (`deposit_id`) so it's never counted twice.
CREATE TABLE IF NOT EXISTS txn_split_cash (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    txn_id     TEXT NOT NULL,
    name       TEXT NOT NULL,
    amount     REAL NOT NULL,
    day        TEXT NOT NULL,
    deposit_id TEXT,
    via        TEXT,
    app        TEXT,
    origin     INTEGER,
    kind       TEXT
);
-- Let the rest go (THL-291): what someone's part was before she let the
-- rest of it go, so it can be put back.
-- TEST-18 (THL-303): a split she isn't in ("I had some too" off). Without
-- a row she is in it, as every split before this was.
CREATE TABLE IF NOT EXISTS txn_split_not_me (
    txn_id TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS txn_split_let_go (
    txn_id TEXT NOT NULL,
    name   TEXT NOT NULL,
    was    REAL NOT NULL,
    day    TEXT NOT NULL,
    auto   INTEGER,
    PRIMARY KEY (txn_id, name)
);
-- REFRESH-18 (2026-11-25): what someone paid over their share, and whether
-- their small differences are hers to settle (finance/over_under.py).
-- `state` is 'small', 'ask' or 'owe'; a share with no row (or no state) is
-- one linked before this, which reads as 'owe'. `said` is the JSON list of
-- what she said each piece of the extra was. `hers` is 1 once she undid a
-- let go on this share: Pearl never settles it by itself again.
CREATE TABLE IF NOT EXISTS txn_split_extra (
    txn_id TEXT NOT NULL,
    name   TEXT NOT NULL,
    state  TEXT,
    said   TEXT,
    hers   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (txn_id, name)
);
-- A deposit split into parts (THL-291): each part is a row of its own,
-- `part_of` the deposit, which is left out so nothing counts twice.
CREATE TABLE IF NOT EXISTS txn_parts (
    txn_id  TEXT NOT NULL,
    pos     INTEGER NOT NULL,
    part_id TEXT NOT NULL,
    kind    TEXT NOT NULL,
    amount  REAL NOT NULL,
    detail  TEXT NOT NULL DEFAULT '{}',
    PRIMARY KEY (txn_id, pos)
);
-- Which person in a split a repayment came from, when you said.
CREATE TABLE IF NOT EXISTS txn_payback_person (
    inflow_id TEXT PRIMARY KEY,
    person    TEXT NOT NULL
);
-- How each account counts (Pearl AM-02, AM-03, AM-07), whoever it came from.
-- `counted` = 0 keeps an account's rows in the ledger but out of safe to
-- spend, spending, income and the snapshot ("Count in my budget"), the same
-- way an exclusion does. `removed` = 1 is an account taken off the Accounts
-- page whose past rows were kept: they stay counted, nothing new comes in.
CREATE TABLE IF NOT EXISTS account_settings (
    account_id TEXT PRIMARY KEY,
    counted    INTEGER NOT NULL DEFAULT 1,
    nickname   TEXT,
    removed    INTEGER NOT NULL DEFAULT 0
);
-- A balance added by hand for a bank Pearl can't link (AM-05, AM-06). No
-- transactions: it counts in the snapshot (and, for savings, toward the
-- Anchor) and never in spending. Its account id is "hand:<id>".
CREATE TABLE IF NOT EXISTS manual_accounts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    kind       TEXT NOT NULL,
    balance    REAL NOT NULL,
    updated_on TEXT NOT NULL,
    counted    INTEGER NOT NULL DEFAULT 1,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- What was this? (2026-10-14, finance/marks.py). The answers that aren't a
-- category: a tag of her own ("Ibiza", "Kitchen reno") that groups rows
-- without moving them; which savings or investment account a Saved transfer
-- went to (or came out of); a refund linked to the purchase it refunds; and
-- a repayment that was a reimbursement (work, insurance) rather than a
-- friend's share. Each beside the row, like a share, so a sync can't undo it.
CREATE TABLE IF NOT EXISTS txn_tags (
    txn_id TEXT NOT NULL,
    tag    TEXT NOT NULL,
    PRIMARY KEY (txn_id, tag)
);

-- Which ledger this is (2026-11-19): bumped once by every request that
-- changed something. Answers carry it as their ETag, so the phone can ask
-- whether anything is new since version N for the cost of one statement,
-- and keep what it has when the answer is no. Its one row is seeded by
-- `_init`: the schema script is one statement to Postgres, and the
-- translator's ON CONFLICT would land on the script's last line.
CREATE TABLE IF NOT EXISTS ledger_meta (
    id        INTEGER PRIMARY KEY,
    version   INTEGER NOT NULL DEFAULT 0,
    bumped_at TEXT,
    ledger_id TEXT
);

-- Writes the phone has already made (2026-11-19). The phone queues an edit
-- while offline and sends it with an id of its own; a send that reaches
-- the server twice (a timeout, a retry) finds its row here and gets the
-- same answer back instead of doing the work again.
CREATE TABLE IF NOT EXISTS applied_ops (
    op_id        TEXT PRIMARY KEY,
    base_version INTEGER,
    version      INTEGER,
    status       INTEGER NOT NULL DEFAULT 0,
    result       TEXT,
    applied_at   TEXT
);
CREATE INDEX IF NOT EXISTS idx_tag ON txn_tags(tag);
CREATE TABLE IF NOT EXISTS txn_saved_to (
    txn_id     TEXT PRIMARY KEY,
    account_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS txn_refunds (
    inflow_id TEXT PRIMARY KEY,
    charge_id TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS txn_payback_kind (
    inflow_id TEXT PRIMARY KEY,
    kind      TEXT NOT NULL
);
-- Her name for a merchant ("SQ *THE ROASTED NUT" → "Roasted Nut"), shown
-- wherever the merchant is named. The ledger keeps the bank's spelling.
CREATE TABLE IF NOT EXISTS merchant_names (
    merchant_key TEXT PRIMARY KEY,
    name         TEXT NOT NULL
);
-- Sort a date range (DR-01, DR-02; 2026-10-15): every purchase between two
-- dates given one category, like a trip. The rows it sorted keep what they
-- were before, so removing the range puts each one back.
CREATE TABLE IF NOT EXISTS sorted_ranges (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL,
    first      TEXT NOT NULL,
    last       TEXT NOT NULL,
    category   TEXT NOT NULL,
    bank_id    INTEGER,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
-- Opt-in challenges (THL-250): short, from her own spending, stoppable.
-- Progress is worked out live from the transactions in the window; the
-- row keeps what she agreed to and how it ended.
CREATE TABLE IF NOT EXISTS challenges (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,
    title      TEXT NOT NULL,
    category   TEXT,
    merchant   TEXT,
    target     REAL NOT NULL,
    baseline   REAL,
    starts_on  TEXT NOT NULL,
    ends_on    TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'active',
    ended_on   TEXT,
    result     TEXT,
    created_at TEXT DEFAULT CURRENT_TIMESTAMP
);
CREATE TABLE IF NOT EXISTS sorted_range_rows (
    range_id INTEGER NOT NULL,
    txn_id   TEXT NOT NULL,
    category TEXT,
    source   TEXT,
    PRIMARY KEY (range_id, txn_id)
);
-- Worth a look on Home (finance/worth_a_look.py): the day each item was
-- first shown (it drops off 7 days later) and what she did with it (NULL
-- shown, seen, not_now, cleared, yes). `undo` is what Undo on a Yes puts back.
CREATE TABLE IF NOT EXISTS worth_a_look_state (
    item_id     TEXT PRIMARY KEY,
    first_shown TEXT NOT NULL,
    state       TEXT,
    at          TEXT,
    undo        TEXT
);
-- Signals (finance/signals, THL-310): what each detector noticed, by
-- `detector:key`, with its rows, evidence, detector@version and status
-- (proposed, confirmed, rejected, undone). A row Pearl sorted by itself is
-- one too, under the pattern it applied (`parent`, the old record in
-- `payload`): this replaces the `pattern_sort_log` setting going forward.
CREATE TABLE IF NOT EXISTS detections (
    seq        INTEGER PRIMARY KEY AUTOINCREMENT,
    id         TEXT NOT NULL UNIQUE,
    kind       TEXT NOT NULL,
    detector   TEXT NOT NULL,
    version    TEXT NOT NULL,
    key        TEXT NOT NULL,
    parent     TEXT,
    txn_ids    TEXT NOT NULL DEFAULT '[]',
    evidence   TEXT NOT NULL DEFAULT '{}',
    score      REAL,
    status     TEXT NOT NULL,
    day        TEXT,
    payload    TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_detections_detector ON detections (detector);
-- Every Yes, Skip, Not this, Undo and Stop, and each row sorted by itself,
-- against detector@version. Appended, never rewritten.
CREATE TABLE IF NOT EXISTS detection_outcomes (
    seq       INTEGER PRIMARY KEY AUTOINCREMENT,
    at        TEXT NOT NULL,
    day       TEXT NOT NULL,
    detection TEXT NOT NULL,
    kind      TEXT NOT NULL,
    detector  TEXT NOT NULL,
    version   TEXT NOT NULL,
    outcome   TEXT NOT NULL,
    how       TEXT
);
CREATE INDEX IF NOT EXISTS idx_detection_outcomes_detector ON detection_outcomes (detector, version);
"""


# Every charge a bank pays, one row per transaction: `bank_id`, how much of it
# the bank paid (`charged`) and whether it got there by itself (`auto`).
#
# Two ways in. An allocation is a decision about one charge and always wins.
# Otherwise a charge whose category a bank owns is that bank's, from the month
# the bank opened, unless it was opted out. That second half is derived on
# every read rather than written, so an import, a sync, a recategorisation or
# a change of what a bank pays for is reflected at once, with no write path
# that could forget to keep it up to date.
_CHARGES = """(
    SELECT t.id AS txn_id,
           COALESCE(m.bank_id, o.bank_id) AS bank_id,
           CASE WHEN m.amount IS NOT NULL
                     AND m.amount < _MINE_
                     THEN m.amount
                WHEN _MINE_ < 0
                     THEN 0
                ELSE _MINE_
                END AS charged,
           CASE WHEN m.txn_id IS NULL THEN 1 ELSE 0 END AS auto
      FROM transactions t
      LEFT JOIN piggy_allocations m ON m.txn_id = t.id
      LEFT JOIN txn_shares s ON s.txn_id = t.id
      LEFT JOIN txn_invested iv ON iv.txn_id = t.id
      LEFT JOIN _PAYBACKS_ pb ON pb.charge_id = t.id
      LEFT JOIN _REFUNDS_ rf ON rf.charge_id = t.id
      LEFT JOIN (SELECT bc.category AS category, b.id AS bank_id,
                        b.start_month AS start_month
                   FROM piggy_bank_categories bc
                   JOIN piggy_banks b ON b.id = bc.bank_id) o
             ON o.category = t.category
            AND SUBSTR(t.date, 1, 7) >= o.start_month
            AND NOT EXISTS (SELECT 1 FROM piggy_optouts x WHERE x.txn_id = t.id)
            AND (s.txn_id IS NOT NULL OR NOT EXISTS
                 (SELECT 1 FROM joint_accounts j WHERE j.account_id = t.account_id))
     WHERE (m.txn_id IS NOT NULL OR o.bank_id IS NOT NULL)
       AND NOT EXISTS (SELECT 1 FROM txn_exclusions e
                        WHERE e.txn_id = t.id AND e.kept = 0)
       AND NOT EXISTS (SELECT 1 FROM txn_duplicates d
                        WHERE d.txn_id = t.id AND d.state != 'different')
)"""

# Tables of what she said about one row, keyed by its id (`txn_id`).
# SPLIT-C: a split made with Not sure yet (no amounts).
UNSURE = "unknown"

_ROW_TABLES = ("txn_shares", "txn_invested", "piggy_allocations", "piggy_optouts",
               "txn_exclusions", "txn_income_type", "txn_confirmed", "txn_notes",
               "txn_splits", "txn_split_people", "txn_oneoff", "txn_duplicates",
               "joint_deposits", "txn_party", "txn_tags", "txn_saved_to", "sorted_range_rows",
               "txn_split_cash", "txn_split_let_go", "txn_split_extra", "txn_split_not_me", "txn_parts", "txn_joint_parts",
               "txn_joint_paybacks", "transfer_links", "transfer_unpaired")

# What friends have sent back for each charge, as a positive total.
_PAYBACKS = """(
    SELECT p.charge_id AS charge_id, SUM(COALESCE(p.amount, -r.amount)) AS total
      FROM txn_paybacks p
      JOIN transactions r ON r.id = p.inflow_id
     GROUP BY p.charge_id
)"""
# What linked refunds gave back for each charge, as a positive total.
_REFUNDS = """(
    SELECT f.charge_id AS charge_id, SUM(-r.amount) AS total
      FROM txn_refunds f
      JOIN transactions r ON r.id = f.inflow_id
     GROUP BY f.charge_id
)"""
# Her part of a charge: her share, or what's left after paybacks, less linked
# refunds (shared the way the purchase was, decision 6) and what was invested.
# A bank is never charged for money that came back (the logic review, gap 5).
_MINE = """(CASE WHEN s.my_share IS NOT NULL
                  THEN s.my_share * (1 - COALESCE(COALESCE(rf.total, 0) / NULLIF(t.amount, 0), 0))
                  ELSE t.amount - COALESCE(pb.total, 0) - COALESCE(rf.total, 0)
             END - COALESCE(iv.amount, 0))"""
_CHARGES = (_CHARGES.replace("_MINE_", _MINE).replace("_PAYBACKS_", _PAYBACKS)
            .replace("_REFUNDS_", _REFUNDS))

# The columns every transaction loader adds, joined as `a` on `_CHARGES`.
# A bank pays your share of a charge, never more: friends who paid you back
# for the rest are not the bank's to cover.
_CHARGE_COLUMNS = """sh.my_share AS my_share,
                          ivx.amount AS invested,
                          pbx.total AS paid_back,
                          rpx.charge_id AS repays,
                          rpx.amount AS repays_amount,
                          jax.label AS joint,
                          jax.share AS joint_share,
                          jsx.pct AS joint_split,
                          jax.people AS joint_people,
                          COALESCE(jdx.person, jrx.person) AS joint_person,
                          CASE WHEN jmx.merchant_key IS NULL THEN 0 ELSE 1 END
                              AS joint_mine,
                          COALESCE(jdx.who, jrx.who) AS joint_from,
                          ptx.name AS party,
                          tlx.link_id AS transfer_link,
                          CASE WHEN upx.txn_id IS NULL THEN 0 ELSE 1 END AS unpaired,
                          a.bank_id AS bank_id,
                          CASE WHEN a.bank_id IS NULL THEN 0 ELSE a.charged
                          END AS bank_amount,
                          COALESCE(a.auto, 0) AS bank_auto,
                          COALESCE(exx.reason,
                                   CASE WHEN dpx.state IN ('pending', 'same')
                                   THEN 'Possible duplicate' END,
                                   CASE WHEN acs.counted = 0
                                   THEN 'Not in your budget' END) AS excluded,
                          itx.kind AS income_type,
                          itx.source AS income_type_source,
                          oox.since AS one_off_since,
                          dpx.twin_id AS duplicate_of,
                          dpx.state AS duplicate_state,
                          acs.nickname AS account_nickname,
                          jpx.part AS joint_part_set,
                          spx.mode AS split_mode"""


class Store:
    def __init__(self, path: str = DEFAULT_DB, url: str | None = None,
                 schema: str = "public"):
        self.path = path
        # Resolved once, at construction, so a Store keeps talking to the
        # database it was opened against even if the environment changes.
        self.url = url if url is not None else db.database_url()
        # One account's ledger. On Postgres a schema per account; on SQLite
        # the account's own file is the path, and this stays "public".
        self.schema = db.valid_schema(schema)
        self._initialising = True
        try:
            self._init()
        finally:
            self._initialising = False

    @contextmanager
    def conn(self, *, standalone: bool = False):
        """One transaction, or the request's one (finance/request_tx.py).

        `standalone` keeps out of the request's transaction: schema creation
        and migrations run in their own short ones, because an `ALTER TABLE`
        that is expected to fail would abort a Postgres transaction for
        everything after it, and the schema lock must not be held for a
        whole request."""
        scoped = not standalone and not self._initialising and request_scoped()
        key = (self.path, self.url, self.schema)
        if scoped:
            from flask import g
            g.setdefault("_stores", {})[key] = self
        with db.connect(self.path, self.url, self.schema, request_scope=scoped) as c:
            watched = _Watched(c, key)
            yield watched
            # Outside a request (tests, seeding, the command line) and on the
            # requests that keep their own short transactions, a write moves
            # the version on here, so what is remembered across requests
            # for the old version is never served again.
            if watched.wrote and not scoped and not self._initialising:
                watched.execute_quietly(
                    "UPDATE ledger_meta SET version = version + 1, bumped_at = ? WHERE id = 1",
                    (_now(),))

    # ── Writes the phone already made ─────────────────────────────────────

    def claim_op(self, op_id: str, base_version: int | None) -> dict | None:
        """Start applying the phone's write `op_id`. None when it is new;
        otherwise the earlier attempt: {status, result, version}, where
        status 0 means it is still being applied."""
        with self.conn() as c:
            cur = c.execute_quietly(
                "INSERT OR IGNORE INTO applied_ops (op_id, base_version, status, applied_at) "
                "VALUES (?, ?, 0, ?)", (op_id, base_version, _now()))
            if (cur.rowcount or 0) > 0:
                return None
            row = c.execute("SELECT status, result, version FROM applied_ops WHERE op_id = ?",
                            (op_id,)).fetchone()
        return dict(row) if row else None

    def finish_op(self, op_id: str, status: int, result: str | None, version: int) -> None:
        with self.conn() as c:
            c.execute_quietly("UPDATE applied_ops SET status = ?, result = ?, version = ?, "
                              "applied_at = ? WHERE op_id = ?",
                              (status, result, version, _now(), op_id))

    def forget_op(self, op_id: str) -> None:
        """The attempt failed on the server's side: the phone may try again."""
        with self.conn() as c:
            c.execute_quietly("DELETE FROM applied_ops WHERE op_id = ?", (op_id,))

    # ── Ledger version ────────────────────────────────────────────────────

    def version(self) -> int:
        """Which ledger this is: bumped by every request that changed it."""
        return self.identity()[1]

    def identity(self) -> tuple:
        """(ledger id, version): what an answer about this ledger is an
        answer about. Read once per request until something is written."""
        from .memo import remember
        return remember(("identity", self.path, self.url, self.schema), self._identity)

    def _identity(self) -> tuple:
        with self.conn() as c:
            row = c.execute("SELECT ledger_id, version FROM ledger_meta WHERE id = 1").fetchone()
        if not row:
            return (f"{self.path}|{self.url}|{self.schema}", 0)
        return (row["ledger_id"] or f"{self.path}|{self.url}|{self.schema}", int(row["version"]))

    def bump_version(self) -> int:
        """Note that the ledger changed; the new version."""
        with self.conn() as c:
            c.execute_quietly("UPDATE ledger_meta SET version = version + 1, bumped_at = ? "
                              "WHERE id = 1", (_now(),))
            row = c.execute("SELECT version FROM ledger_meta WHERE id = 1").fetchone()
        version = int(row["version"]) if row else 0
        try:
            from flask import g, has_request_context
            if has_request_context():
                g.get("_memo", {}).pop(("identity", self.path, self.url, self.schema), None)
        except ImportError:                                       # pragma: no cover
            pass
        return version

    @property
    def is_postgres(self) -> bool:
        return bool(self.url)

    def _init(self) -> None:
        if self.is_postgres and self.schema != "public":
            # Created before anything is pointed at it: with no schema on the
            # search path there is nowhere for the tables below to go.
            with self.conn() as c:
                c.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
        with self.conn() as c:
            c.executescript(SCHEMA)
        with self.conn() as c:
            # A ledger_meta made before the ledger had an id (2026-11-19).
            try:
                c.execute_quietly("ALTER TABLE ledger_meta ADD COLUMN ledger_id TEXT")
            except Exception:                                    # noqa: BLE001
                pass
        with self.conn() as c:
            # Its own id: two fresh ledgers at version 0 are not the same
            # ledger to what is remembered across requests (finance/memo.py).
            c.execute_quietly("INSERT OR IGNORE INTO ledger_meta (id, version, ledger_id) "
                              "VALUES (1, 0, ?)", (uuid.uuid4().hex,))
            c.execute_quietly("UPDATE ledger_meta SET ledger_id = ? WHERE id = 1 AND ledger_id IS NULL",
                              (uuid.uuid4().hex,))
        self._migrate_buckets()
        self._migrate_allocation_amounts()
        self._migrate_exclusion_whole_name()
        self._migrate_plaid_error_code()
        self._migrate_plaid_logo()
        self._migrate_joint_share()
        self._migrate_split_weight()
        self._migrate_split_closed()
        self._migrate_split_cash_via()
        self._migrate_split_cash_app_origin()
        self._migrate_let_go_auto()
        self._migrate_joint_people()
        self._migrate_travel_ownership()
        self._drop_bank_funded_budgets()
        self._migrate_saved()
        self._forget_mortgage_terms()
        self._retire_trips()
        self._retire_bulk_edits()
        self._migrate_manual_digits()
        self._drop_self_twins()
        self._migrate_challenge_dates()
        self._migrate_range_banks()

    def _migrate_challenge_dates(self) -> None:
        """`challenges.start`/`end` became `starts_on`/`ends_on` (2026-10-15):
        `end` is a reserved word in Postgres, so the old schema could not be
        created there at all. A SQLite ledger made before keeps its rows."""
        if self.is_postgres:
            return
        with self.conn() as c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(challenges)").fetchall()}
            if "end" in cols:
                c.execute('ALTER TABLE challenges RENAME COLUMN "start" TO starts_on')
                c.execute('ALTER TABLE challenges RENAME COLUMN "end" TO ends_on')

    def _migrate_range_banks(self) -> None:
        """`sorted_ranges.bank_id` (2026-10-16): the treasure chest a sorted
        range is paid from, if she chose one (CAL-07, CAL-08)."""
        try:
            with self.conn() as c:
                c.execute("ALTER TABLE sorted_ranges ADD COLUMN bank_id INTEGER")
        except Exception:                                        # noqa: BLE001
            return

    def _migrate_manual_digits(self) -> None:
        """`manual_accounts.last4`: the last four digits of a savings or
        investment account added by hand (2026-10-14), so a transfer that
        names them is Saved (finance/transfers.py `own_account`)."""
        try:
            with self.conn() as c:
                c.execute("ALTER TABLE manual_accounts ADD COLUMN last4 TEXT")
        except Exception:                                        # noqa: BLE001
            return

    def _drop_self_twins(self) -> None:
        """Clear "same purchase?" questions that pair a row with itself.

        Merging two copies of an account (reconnect, `rekey_rows`) used to
        carry the question between a row's copies onto the kept row, so the
        row was asked about — and hidden as a copy — against itself.
        """
        with self.conn() as c:
            c.execute("DELETE FROM txn_duplicates WHERE txn_id = twin_id")

    def _migrate_buckets(self) -> None:
        """Carry the buckets that piggy banks replaced into piggy banks.

        A bucket was a name and a balance: money already set aside, drawn on
        to cover an overspent month. That is a piggy bank whose target has
        already been met, so it becomes one — target and opening both the old
        balance, which derives a monthly contribution of zero and leaves the
        balance exactly where it was. Nothing is asked of the next month on
        account of a pot that is already full.

        Runs on every open and does nothing after the first, because it
        empties what it copies.
        """
        from datetime import date

        with self.conn() as c:
            old = c.execute("SELECT id, name, balance FROM buckets").fetchall()
            if not old:
                return

            this_month = date.today().isoformat()[:7]
            moved: dict[int, int] = {}
            for row in old:
                c.execute(
                    """INSERT INTO piggy_banks
                           (name, target, cadence, target_date, start_month,
                            opening, note)
                       VALUES (?, ?, 'annual', NULL, ?, ?, ?)
                       ON CONFLICT(name) DO NOTHING""",
                    (row["name"], row["balance"], this_month, row["balance"],
                     "Carried over from the bucket of the same name."),
                )
                new_row = c.execute("SELECT id FROM piggy_banks WHERE name = ?",
                                    (row["name"],)).fetchone()
                if new_row:
                    moved[row["id"]] = new_row["id"]

            for old_id, new_id in moved.items():
                c.execute(
                    """INSERT INTO piggy_draws (bank_id, month, amount, note)
                       SELECT ?, month, amount, note
                         FROM bucket_draws WHERE bucket_id = ?""",
                    (new_id, old_id),
                )

            c.execute("DELETE FROM bucket_draws")
            c.execute("DELETE FROM buckets")

    def _migrate_travel_ownership(self) -> None:
        """Give a travel bank the categories it used to fund by rule.

        Travel and Lodging were bank-funded by a hard-coded rule before banks
        chose what they pay for. A database from then, with a bank named for
        travel, keeps that behaviour: the bank now owns them. Done once — a
        later decision to own nothing must not be undone on the next open.
        """
        if self.setting("bank_categories_migrated"):
            return
        with self.conn() as c:
            owned = c.execute(
                "SELECT 1 FROM piggy_bank_categories LIMIT 1").fetchone()
            bank = c.execute(
                "SELECT id FROM piggy_banks WHERE LOWER(name) LIKE ? "
                "ORDER BY id LIMIT 1", ("%travel%",)).fetchone()
            if not owned and bank:
                for category in ("Travel", "Lodging"):
                    c.execute(
                        "INSERT OR IGNORE INTO piggy_bank_categories "
                        "(category, bank_id) VALUES (?, ?)",
                        (category, bank["id"]))
        self.set_setting("bank_categories_migrated", "1")

    def _forget_mortgage_terms(self) -> None:
        """The Mortgage page is gone; its saved terms with it. The commitment
        it put in the plan stays, as an ordinary line you can change."""
        with self.conn() as c:
            c.execute("DELETE FROM settings WHERE key = 'mortgage'")

    def _retire_trips(self) -> None:
        """Trips are gone (2026-10-14; Sort a date range replaces them). The
        three tables are dropped, and a row a trip moved keeps its category
        as her own choice, so nothing changes on screen. Each statement on
        its own: a table already gone fails, and on Postgres a failed
        statement spoils its transaction."""
        for sql in ("UPDATE transactions SET category_source = 'user' "
                    "WHERE category_source = 'trip'",
                    "DROP TABLE IF EXISTS trip_rows",
                    "DROP TABLE IF EXISTS marked_trips",
                    "DROP INDEX IF EXISTS idx_trip_dates",
                    "DROP TABLE IF EXISTS trips"):
            try:
                with self.conn() as c:
                    c.execute(sql)
            except Exception:                                    # noqa: BLE001
                continue

    def _retire_bulk_edits(self) -> None:
        """Sort a date range is gone (2026-10-14; the selection's batch edit
        does the job). Its tables are dropped, and a row it moved keeps its
        category as her own choice. Each statement on its own, as above."""
        for sql in ("UPDATE transactions SET category_source = 'user' "
                    "WHERE category_source = 'bulk'",
                    "DROP TABLE IF EXISTS bulk_edit_rows",
                    "DROP TABLE IF EXISTS bulk_edits"):
            try:
                with self.conn() as c:
                    c.execute(sql)
            except Exception:                                    # noqa: BLE001
                continue

    def _migrate_saved(self) -> None:
        """Investments became Saved: one bucket for money put away, wherever
        it went. Idempotent — after the first open there is nothing to rename.
        Budgets and budget lines never held it (it was never spending)."""
        with self.conn() as c:
            c.execute("UPDATE transactions SET category = 'Saved' "
                      "WHERE category = 'Investments'")
            c.execute("UPDATE merchant_overrides SET category = 'Saved' "
                      "WHERE category = 'Investments'")

    def _drop_bank_funded_budgets(self) -> None:
        """Remove budget lines for categories a piggy bank pays for.

        A category a bank owns is paid by the bank, so a budget line for it
        would count it twice. `set_bank_categories` clears them as it goes;
        this catches anything written before that — idempotent, and a no-op
        on every open after the first.
        """
        with self.conn() as c:
            c.execute("DELETE FROM budgets WHERE category IN "
                      "(SELECT category FROM piggy_bank_categories)")

    def _migrate_allocation_amounts(self) -> None:
        """Add `piggy_allocations.amount` to a database that predates it.

        Allocation used to be all-or-nothing, so a row written before this
        column meant the bank paid the whole charge — which is what the backfill
        records. Afterwards the column holds however much the bank could cover.

        `ALTER TABLE ... ADD COLUMN` is spelled the same in both dialects but
        neither offers a portable way to ask first: SQLite has no
        `IF NOT EXISTS` for it, and probing the catalogue needs different SQL
        per dialect. So the attempt is made and a failure is read as "already
        there" — in its own transaction, because in Postgres a failed statement
        poisons the one it ran in.
        """
        try:
            with self.conn() as c:
                c.execute("ALTER TABLE piggy_allocations ADD COLUMN amount REAL")
        except Exception:                                        # noqa: BLE001
            return
        with self.conn() as c:
            c.execute(
                """UPDATE piggy_allocations SET amount = (
                       SELECT t.amount FROM transactions t WHERE t.id = txn_id)
                    WHERE amount IS NULL""")

    def _migrate_exclusion_whole_name(self) -> None:
        """Add `exclusion_rules.whole_name`: a rule made from a transaction
        ("Leave out every Bar") matches that merchant's whole name, not any
        name containing the word (decision 9). Tried, and a failure read as
        "already there", as above."""
        try:
            with self.conn() as c:
                c.execute("ALTER TABLE exclusion_rules ADD COLUMN whole_name INTEGER DEFAULT 0")
        except Exception:                                        # noqa: BLE001
            return

    def _migrate_plaid_error_code(self) -> None:
        """Add `plaid_items.error_code`: Plaid's own code for the last error
        (ITEM_LOGIN_REQUIRED, INSTITUTION_DOWN…), which says which connection
        state to show (THL-120). Tried, and a failure read as "already there",
        as above."""
        try:
            with self.conn() as c:
                c.execute("ALTER TABLE plaid_items ADD COLUMN error_code TEXT")
        except Exception:                                        # noqa: BLE001
            return

    def _migrate_plaid_logo(self) -> None:
        """Add `plaid_items.logo`: the bank's logo as a data URI, from
        Plaid's institution details. "" once looked up and none was found."""
        try:
            with self.conn() as c:
                c.execute("ALTER TABLE plaid_items ADD COLUMN logo TEXT")
        except Exception:                                        # noqa: BLE001
            return

    def _migrate_joint_share(self) -> None:
        """Add `joint_accounts.share`: the percent of a joint account that is
        hers (AM-04). Null on accounts marked joint before there was one,
        which keep the older rule — another member's unless she says."""
        try:
            with self.conn() as c:
                c.execute("ALTER TABLE joint_accounts ADD COLUMN share REAL")
        except Exception:                                        # noqa: BLE001
            return

    def _migrate_split_weight(self) -> None:
        """Add `txn_split_people.weight`: the percent or shares a split was
        made with, so Edit split opens in the mode it was saved in, with the
        same numbers (SPLIT-02, S-03e, 2026-11-09). Tried, and a failure read
        as "already there", as above."""
        try:
            with self.conn() as c:
                c.execute("ALTER TABLE txn_split_people ADD COLUMN weight REAL")
        except Exception:                                        # noqa: BLE001
            return

    def _migrate_split_closed(self) -> None:
        """Add `txn_splits.closed_at`: the day she said That's everything on
        a Not sure yet split (SPLIT-C, S-46): the rest stays hers and nobody
        owes. Null while it's open. Tried, and a failure read as "already
        there", as above."""
        try:
            with self.conn() as c:
                c.execute("ALTER TABLE txn_splits ADD COLUMN closed_at TEXT")
        except Exception:                                        # noqa: BLE001
            return

    def _migrate_split_cash_via(self) -> None:
        """Add `txn_split_cash.via`: "app" for a payback through another app
        (PayPal, Wise…), which no deposit ever holds; null is cash in hand
        (SPLIT-11, 2026-11-09). Tried, and a failure read as "already there"."""
        try:
            with self.conn() as c:
                c.execute("ALTER TABLE txn_split_cash ADD COLUMN via TEXT")
        except Exception:                                        # noqa: BLE001
            return

    def _migrate_split_cash_app_origin(self) -> None:
        """Add `txn_split_cash.app`, the app's name she typed (SPLIT-14,
        S-06 v3), and `origin`, the record a partly deposited payment was
        cut from (SPLIT-15), so it is listed and counted as one payment."""
        # `kind` (SPLIT-19, S-11c): null is a payback; "gift" and "returned"
        # are pieces of a payment's extra that pay back nobody.
        for col in ("app TEXT", "origin INTEGER", "kind TEXT"):
            try:
                with self.conn() as c:
                    c.execute(f"ALTER TABLE txn_split_cash ADD COLUMN {col}")
            except Exception:                                    # noqa: BLE001
                continue

    def _migrate_let_go_auto(self) -> None:
        """Add `txn_split_let_go.auto`: 1 when Pearl let a small difference go
        itself (REFRESH-18), so an edit or a refund can take it back; null is
        one she said. Tried, and a failure read as "already there", as above."""
        try:
            with self.conn() as c:
                c.execute("ALTER TABLE txn_split_let_go ADD COLUMN auto INTEGER")
        except Exception:                                        # noqa: BLE001
            return

    def _migrate_joint_people(self) -> None:
        """Who a joint account is shared with (`joint_accounts.people`, a JSON
        list of names), and which of them put money in (`person` on a deposit
        and on a sender rule). Each tried on its own: a column already there
        fails, and on Postgres a failed statement spoils its transaction."""
        for sql in ("ALTER TABLE joint_accounts ADD COLUMN people TEXT",
                    "ALTER TABLE joint_deposits ADD COLUMN person TEXT",
                    "ALTER TABLE joint_deposit_rules ADD COLUMN person TEXT",
                    # Part of an inflow paying a charge back (2026-10-26).
                    "ALTER TABLE txn_paybacks ADD COLUMN amount REAL"):
            try:
                with self.conn() as c:
                    c.execute(sql)
            except Exception:                                    # noqa: BLE001
                continue

    # ── Transactions ─────────────────────────────────────────────────────────
    def add_transactions(self, transactions: list[Transaction]) -> int:
        rows = []
        for t in transactions:
            rows.append((
                t.fingerprint, t.date, t.post_date, t.description, t.merchant,
                t.amount, t.currency, t.account_id, t.account_name, t.category,
                t.category_source, t.source, t.seq,
                json.dumps(t.raw or {}),
            ))
        with self.conn() as c:
            cur = c.executemany(
                """INSERT OR IGNORE INTO transactions
                   (id, date, post_date, description, merchant, amount, currency,
                    account_id, account_name, category, category_source, source, seq, raw)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )
            return cur.rowcount

    def _all_transactions(self) -> list[Transaction]:
        """Every row, each carrying the piggy bank it was allocated to.

        The allocation is joined on here rather than left for callers to look
        up, so that no analysis can forget to ask: a charge charged to a bank
        arrives already marked, and `analytics.counts_as_spending` keeps it out
        of the month's totals without anything else having to know.
        """
        with self.conn() as c:
            rows = c.execute(
                f"""SELECT t.*, {_CHARGE_COLUMNS}
                     FROM transactions t
                     LEFT JOIN {_CHARGES} a ON a.txn_id = t.id
                     LEFT JOIN txn_shares sh ON sh.txn_id = t.id
                     LEFT JOIN txn_invested ivx ON ivx.txn_id = t.id
                     LEFT JOIN {_PAYBACKS} pbx ON pbx.charge_id = t.id
                     LEFT JOIN txn_paybacks rpx ON rpx.inflow_id = t.id
                     LEFT JOIN joint_accounts jax ON jax.account_id = t.account_id
                     LEFT JOIN joint_mine jmx ON jmx.merchant_key = LOWER(t.merchant)
                     LEFT JOIN joint_split_rules jsx ON jsx.account_id = t.account_id
                                                    AND jsx.merchant_key = LOWER(t.merchant)
                     LEFT JOIN joint_deposits jdx ON jdx.txn_id = t.id
                     LEFT JOIN transfer_links tlx ON tlx.txn_id = t.id
                     LEFT JOIN transfer_unpaired upx ON upx.txn_id = t.id
                     LEFT JOIN txn_party ptx ON ptx.txn_id = t.id
                     LEFT JOIN joint_deposit_rules jrx ON jrx.account_id = t.account_id
                                                      AND jrx.sender_key = LOWER(t.merchant)
                     LEFT JOIN txn_exclusions exx ON exx.txn_id = t.id AND exx.kept = 0
                     LEFT JOIN account_settings acs ON acs.account_id = t.account_id
                     LEFT JOIN txn_income_type itx ON itx.txn_id = t.id
                     LEFT JOIN txn_oneoff oox ON oox.txn_id = t.id
                     LEFT JOIN txn_duplicates dpx ON dpx.txn_id = t.id
                     LEFT JOIN txn_joint_parts jpx ON jpx.txn_id = t.id
                     LEFT JOIN txn_splits spx ON spx.txn_id = t.id
                    ORDER BY t.date DESC, t.id""").fetchall()
        out = self._loaded(rows)
        self._split_owed(out)
        return out

    def _split_owed(self, rows: list[Transaction]) -> None:
        """Rule A (TEST-03; THL-291 "the full purchase counts until paid
        back", THL-289; product owner 2026-11-10): on a split with shares,
        what each person still owes counts as hers until they pay it, so
        the Allowance drops by the whole purchase when she splits it and
        rises by each payback as it comes. Their share as split, less what
        people_status credits them with (linked paybacks, cash, another
        app) and less any payback linked here that's credited to no one
        yet, never below nothing; a share let go is already hers. Not sure
        yet has its own rule (`_unsure_shares`). `rows` is the whole ledger,
        which paybacks are found in."""
        splits = self.splits()
        if not splits:
            return
        from .splits import people_status
        payer = None
        for t in rows:
            s = splits.get(t.fingerprint)
            if not s or s.get("mode") == UNSURE or t.amount <= 0 or t.my_share is None:
                continue
            if payer is None:
                payer = self.payback_people()
            # A closed split still counts what's unpaid: closing lets it go.
            mine: dict = {}
            asked: list[Transaction] = []
            status = people_status(t, {**s, "closed_at": None}, rows, payer, mine=mine, left_out=asked)
            owed = sum(max(p["amount"] - p["paid"], 0.0) for p in status)
            # A payback linked here that Pearl can't credit to anyone yet
            # (S-05u, S-35c "Who sent this?", THL-181) is still money back:
            # it comes off now, and saying who sent it only moves it onto
            # them (product owner, 2026-11-16).
            back = sum(x.part_for(t.fingerprint) for x in asked)
            t.split_owed = round(max(owed - back, 0.0), 2)
            # TEST-31: what work reimbursed of her own share comes off at once
            # (decision 5), never more than her share.
            t.split_reimbursed = round(min(mine.get("paid", 0.0), mine.get("amount", 0.0)), 2)

    def all_transactions(self) -> list[Transaction]:
        """Every row (`_all_transactions`), read once per request (2026-11-08).

        A page asked for the whole ledger three times and more, each a trip
        to the database and a few thousand rows made into transactions. Kept
        for the request only, dropped by any write, and handed out as copies,
        so one caller changing a row can't change it for the next.
        """
        try:
            from flask import g, has_request_context
        except ImportError:                                       # pragma: no cover
            return self._all_transactions()
        if not has_request_context():
            return self._all_transactions()
        import copy
        from .memo import remember_across
        cache = g.setdefault("_ledger", {})
        key = (self.path, self.url, self.schema)
        hit = cache.get(key)
        seq = dirty_seq()
        if hit is None or hit[0] != seq:
            # Across requests too, for a ledger at one version (finance/memo.py).
            rows = remember_across(self, ("ledger",), self._all_transactions, rows_only=True,
                                   shared=True)
            hit = (seq, rows)
            cache[key] = hit
        return [copy.copy(t) for t in hit[1]]

    def query_transactions(self, month: str | None = None, category: str | None = None,
                           account_id: str | None = None, search: str | None = None,
                           start: str | None = None, end: str | None = None,
                           limit: int = 200, offset: int = 0
                           ) -> tuple[list[Transaction], int]:
        where, params = [], []
        if month:
            where.append("t.date LIKE ?")
            params.append(f"{month}%")
        if start:
            where.append("t.date >= ?")
            params.append(start)
        if end:
            where.append("t.date <= ?")
            params.append(end)
        if category:
            where.append("t.category = ?")
            params.append(category)
        if account_id:
            where.append("t.account_id = ?")
            params.append(account_id)
        if search:
            where.append("(t.merchant LIKE ? OR t.description LIKE ?)")
            params += [f"%{search}%", f"%{search}%"]
        # SPLIT-19 (S-11c): a cash or app gift counts as income, but it is
        # no bank transaction, so Transactions doesn't list it.
        where.append("COALESCE(t.source, '') != 'split_gift'")

        clause = f"WHERE {' AND '.join(where)}" if where else ""
        with self.conn() as c:
            total = c.execute(
                f"SELECT COUNT(*) AS n FROM transactions t {clause}", params
            ).fetchone()["n"]
            # The column prefix matters: `clause` is written against the bare
            # table, and `date`/`category` are unambiguous only because
            # `_CHARGES` has neither.
            rows = c.execute(
                f"""SELECT t.*, {_CHARGE_COLUMNS}
                      FROM transactions t
                      LEFT JOIN {_CHARGES} a ON a.txn_id = t.id
                      LEFT JOIN txn_shares sh ON sh.txn_id = t.id
                      LEFT JOIN txn_invested ivx ON ivx.txn_id = t.id
                      LEFT JOIN {_PAYBACKS} pbx ON pbx.charge_id = t.id
                      LEFT JOIN txn_paybacks rpx ON rpx.inflow_id = t.id
                      LEFT JOIN joint_accounts jax ON jax.account_id = t.account_id
                      LEFT JOIN joint_mine jmx ON jmx.merchant_key = LOWER(t.merchant)
                      LEFT JOIN joint_split_rules jsx ON jsx.account_id = t.account_id
                                                     AND jsx.merchant_key = LOWER(t.merchant)
                      LEFT JOIN joint_deposits jdx ON jdx.txn_id = t.id
                     LEFT JOIN transfer_links tlx ON tlx.txn_id = t.id
                     LEFT JOIN transfer_unpaired upx ON upx.txn_id = t.id
                      LEFT JOIN txn_party ptx ON ptx.txn_id = t.id
                      LEFT JOIN joint_deposit_rules jrx ON jrx.account_id = t.account_id
                                                       AND jrx.sender_key = LOWER(t.merchant)
                     LEFT JOIN txn_exclusions exx ON exx.txn_id = t.id AND exx.kept = 0
                     LEFT JOIN account_settings acs ON acs.account_id = t.account_id
                     LEFT JOIN txn_income_type itx ON itx.txn_id = t.id
                     LEFT JOIN txn_oneoff oox ON oox.txn_id = t.id
                     LEFT JOIN txn_duplicates dpx ON dpx.txn_id = t.id
                     LEFT JOIN txn_joint_parts jpx ON jpx.txn_id = t.id
                     LEFT JOIN txn_splits spx ON spx.txn_id = t.id
                    {clause}
                    ORDER BY t.date DESC, t.id LIMIT ? OFFSET ?""",
                params + [limit, offset],
            ).fetchall()
        return self._loaded(rows), total

    def set_transaction_category(self, txn_id: str, category: str) -> bool:
        with self.conn() as c:
            cur = c.execute(
                "UPDATE transactions SET category = ?, category_source = 'user' WHERE id = ?",
                (category, txn_id),
            )
            return cur.rowcount > 0

    def get_transaction(self, txn_id: str) -> Transaction | None:
        """One row, carrying its piggy-bank allocation like the other loaders.

        Without the join this returned a transaction that always looked
        unallocated, so re-charging one to the same bank measured the bank's
        balance against a figure its own allocation had already reduced.
        """
        with self.conn() as c:
            row = c.execute(
                f"""SELECT t.*, {_CHARGE_COLUMNS}
                     FROM transactions t
                     LEFT JOIN {_CHARGES} a ON a.txn_id = t.id
                     LEFT JOIN txn_shares sh ON sh.txn_id = t.id
                     LEFT JOIN txn_invested ivx ON ivx.txn_id = t.id
                     LEFT JOIN {_PAYBACKS} pbx ON pbx.charge_id = t.id
                     LEFT JOIN txn_paybacks rpx ON rpx.inflow_id = t.id
                     LEFT JOIN joint_accounts jax ON jax.account_id = t.account_id
                     LEFT JOIN joint_mine jmx ON jmx.merchant_key = LOWER(t.merchant)
                     LEFT JOIN joint_split_rules jsx ON jsx.account_id = t.account_id
                                                    AND jsx.merchant_key = LOWER(t.merchant)
                     LEFT JOIN joint_deposits jdx ON jdx.txn_id = t.id
                     LEFT JOIN transfer_links tlx ON tlx.txn_id = t.id
                     LEFT JOIN transfer_unpaired upx ON upx.txn_id = t.id
                     LEFT JOIN txn_party ptx ON ptx.txn_id = t.id
                     LEFT JOIN joint_deposit_rules jrx ON jrx.account_id = t.account_id
                                                      AND jrx.sender_key = LOWER(t.merchant)
                     LEFT JOIN txn_exclusions exx ON exx.txn_id = t.id AND exx.kept = 0
                     LEFT JOIN account_settings acs ON acs.account_id = t.account_id
                     LEFT JOIN txn_income_type itx ON itx.txn_id = t.id
                     LEFT JOIN txn_oneoff oox ON oox.txn_id = t.id
                     LEFT JOIN txn_duplicates dpx ON dpx.txn_id = t.id
                     LEFT JOIN txn_joint_parts jpx ON jpx.txn_id = t.id
                     LEFT JOIN txn_splits spx ON spx.txn_id = t.id
                    WHERE t.id = ?""", (txn_id,)).fetchone()
        if not row:
            return None
        t = self._loaded([row])[0]
        if t.split_mode and t.split_mode != UNSURE and t.my_share is not None:
            # Rule A: what's still owed needs the paybacks, which are
            # elsewhere in the ledger.
            same = next((x for x in self.all_transactions() if x.fingerprint == t.fingerprint), None)
            t.split_owed = same.split_owed if same else 0.0
            t.split_reimbursed = same.split_reimbursed if same else 0.0
        return t

    def _loaded(self, rows) -> list[Transaction]:
        """Rows as transactions, with each joint charge carrying the part of
        it the other person's deposits that month didn't pay for."""
        # Joint charges are hers, or her set share, until she marks them
        # (2026-10-23): no month ratio from the others' deposits any more.
        dicts = [dict(r) for r in rows]
        # A refund linked to its purchase comes off the purchase (2026-10-24).
        if dicts:
            with self.conn() as c:
                links = c.execute("""SELECT f.inflow_id AS inflow_id, f.charge_id AS charge_id,
                                            r.amount AS amount
                                       FROM txn_refunds f
                                       JOIN transactions r ON r.id = f.inflow_id""").fetchall()
            back: dict[str, float] = {}
            of: dict[str, str] = {}
            for l in links:
                back[l["charge_id"]] = back.get(l["charge_id"], 0.0) - float(l["amount"] or 0.0)
                of[l["inflow_id"]] = l["charge_id"]
            for d in dicts:
                if d.get("id") in back:
                    d["refunded"] = back[d["id"]]
                if d.get("id") in of:
                    d["refund_of"] = of[d["id"]]
            # One payback, several purchases (2026-10-28): each purchase after
            # the first is paid back by its part, and the payback knows them.
            with self.conn() as c:
                more = c.execute("SELECT inflow_id, charge_id, amount FROM txn_payback_more").fetchall()
            if more:
                extra: dict[str, float] = {}
                also: dict[str, dict[str, float]] = {}
                for m in more:
                    extra[m["charge_id"]] = extra.get(m["charge_id"], 0.0) + float(m["amount"])
                    also.setdefault(m["inflow_id"], {})[m["charge_id"]] = float(m["amount"])
                for d in dicts:
                    if d.get("id") in extra:
                        d["paid_back"] = float(d.get("paid_back") or 0.0) + extra[d["id"]]
                    if d.get("id") in also:
                        d["also_repays"] = also[d["id"]]
        out = [Transaction.from_row(d) for d in dicts]
        if any(t.split_mode == UNSURE for t in out):
            self._unsure_shares(out)
        return out

    def _unsure_shares(self, rows: list[Transaction]) -> None:
        """SPLIT-C (2026-11-09): a Not sure yet split has no shares, so what
        it costs her is what she paid less what's come back: every payback
        linked to it and every cash or app payment marked on it. On a joint
        account it's her part less those (JOINT-B, decision 7). Never below
        nothing; a payback can't take more than this (decision 2)."""
        with self.conn() as c:
            cash = c.execute("SELECT x.txn_id AS txn_id, SUM(x.amount) AS total FROM txn_split_cash x "
                             "JOIN txn_splits s ON s.txn_id = x.txn_id AND s.mode = ? "
                             "WHERE x.kind IS NULL GROUP BY x.txn_id", (UNSURE,)).fetchall()
        held = {r["txn_id"]: float(r["total"] or 0.0) for r in cash}
        for t in rows:
            if t.split_mode != UNSURE or t.amount <= 0:
                continue
            base = t.joint_part if t.joint and t.joint_part is not None else t.amount
            back = (t.paid_back or 0.0) + held.get(t.fingerprint, 0.0)
            t.unsure_paid = round(back, 2)
            t.my_share = round(max(base - back, 0.0), 2)

    def delete_transaction(self, txn_id: str) -> bool:
        with self.conn() as c:
            cur = c.execute("DELETE FROM transactions WHERE id = ?", (txn_id,))
            c.execute("DELETE FROM txn_shares WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM joint_deposits WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_party WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_invested WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_paybacks WHERE inflow_id = ? OR charge_id = ?",
                      (txn_id, txn_id))
            c.execute("DELETE FROM txn_payback_more WHERE inflow_id = ? OR charge_id = ?",
                      (txn_id, txn_id))
            c.execute("DELETE FROM txn_exclusions WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_income_type WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_confirmed WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_notes WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_splits WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_split_people WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_split_let_go WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_split_extra WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_joint_parts WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_payback_person WHERE inflow_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_oneoff WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_duplicates WHERE txn_id = ? OR twin_id = ?",
                      (txn_id, txn_id))
            return cur.rowcount > 0

    def set_share(self, txn_id: str, my_share: float | None) -> None:
        """Say how much of a charge was yours; None says all of it again."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_shares WHERE txn_id = ?", (txn_id,))
            # Her own answer now, not one Pearl held (joint_shares_kept).
            c.execute("DELETE FROM joint_shares_kept WHERE txn_id = ?", (txn_id,))
            if my_share is not None:
                c.execute("INSERT INTO txn_shares (txn_id, my_share) VALUES (?, ?)",
                          (txn_id, round(float(my_share), 2)))

    def keep_joint_share(self, txn_id: str, my_share: float) -> None:
        """Hold a joint purchase at what it counts now (a change of how the
        account counts, from today on)."""
        self.set_share(txn_id, my_share)
        with self.conn() as c:
            c.execute("DELETE FROM joint_shares_kept WHERE txn_id = ?", (txn_id,))
            c.execute("INSERT INTO joint_shares_kept (txn_id) VALUES (?)", (txn_id,))

    def kept_joint_shares(self) -> set[str]:
        with self.conn() as c:
            return {r["txn_id"] for r in c.execute("SELECT txn_id FROM joint_shares_kept").fetchall()}

    def set_invested(self, txn_id: str, amount: float | None) -> None:
        """Say how much of a transaction went to investments; None clears it."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_invested WHERE txn_id = ?", (txn_id,))
            if amount is not None:
                c.execute("INSERT INTO txn_invested (txn_id, amount) VALUES (?, ?)",
                          (txn_id, round(float(amount), 2)))

    # ── Exclusions ───────────────────────────────────────────────────────
    def exclude(self, txn_id: str, reason: str, rule_id: int | None = None) -> None:
        """Leave one row out. Your own exclusion replaces whatever a rule did."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_exclusions WHERE txn_id = ?", (txn_id,))
            c.execute("INSERT INTO txn_exclusions (txn_id, reason, rule_id, kept) "
                      "VALUES (?, ?, ?, 0)", (txn_id, reason, rule_id))

    def include(self, txn_id: str) -> bool:
        """Put an excluded row back. It is remembered as kept, so no rule
        takes it again."""
        with self.conn() as c:
            r = c.execute("SELECT rule_id FROM txn_exclusions WHERE txn_id = ? "
                          "AND kept = 0", (txn_id,)).fetchone()
            if r is None:
                return False
            # Kept rather than deleted, either way: a rule that also matches
            # this row must not take it straight back.
            c.execute("UPDATE txn_exclusions SET kept = 1 WHERE txn_id = ?", (txn_id,))
            return True

    @remembered
    def exclusion_rules(self) -> list[dict]:
        with self.conn() as c:
            rules = [dict(r) for r in c.execute(
                "SELECT * FROM exclusion_rules ORDER BY id").fetchall()]
            counts = {r["rule_id"]: int(r["n"]) for r in c.execute(
                "SELECT rule_id, COUNT(*) AS n FROM txn_exclusions "
                "WHERE rule_id IS NOT NULL AND kept = 0 GROUP BY rule_id").fetchall()}
        for r in rules:
            r["matched"] = counts.get(r["id"], 0)
        return rules

    def add_exclusion_rule(self, rule: dict) -> int:
        cols = ("account_id", "keyword", "counterparty", "date_from", "date_to",
                "amount_min", "amount_max", "reason", "whole_name")
        with self.conn() as c:
            c.execute(f"INSERT INTO exclusion_rules ({', '.join(cols)}) "
                      f"VALUES ({', '.join('?' for _ in cols)})",
                      tuple((1 if rule.get(k) else 0) if k == "whole_name" else rule.get(k)
                            for k in cols))
            return int(c.execute("SELECT MAX(id) AS id FROM exclusion_rules")
                       .fetchone()["id"])

    def delete_exclusion_rule(self, rule_id: int) -> bool:
        with self.conn() as c:
            cur = c.execute("DELETE FROM exclusion_rules WHERE id = ?", (int(rule_id),))
            c.execute("DELETE FROM txn_exclusions WHERE rule_id = ?", (int(rule_id),))
            return (cur.rowcount or 0) > 0

    def exclusion_ids(self) -> set[str]:
        """Every row with an entry, excluded or kept: a rule never touches them."""
        with self.conn() as c:
            return {r["txn_id"] for r in
                    c.execute("SELECT txn_id FROM txn_exclusions").fetchall()}

    # ── Income type ──────────────────────────────────────────────────────
    def set_income_type(self, txn_id: str, kind: str | None, source: str = "user") -> None:
        with self.conn() as c:
            c.execute("DELETE FROM txn_income_type WHERE txn_id = ?", (txn_id,))
            if kind:
                c.execute("INSERT INTO txn_income_type (txn_id, kind, source) "
                          "VALUES (?, ?, ?)", (txn_id, kind, source))

    def write_income_types(self, kinds: dict[str, str]) -> int:
        """Guessed types, written over earlier guesses but never over yours."""
        if not kinds:
            return 0
        with self.conn() as c:
            rows = c.execute("SELECT txn_id, kind, source FROM txn_income_type").fetchall()
            mine = {r["txn_id"] for r in rows if r["source"] == "user"}
            # A guess already written stays as it is (2026-11-19): writing
            # it again cost two statements a row and threw away the ledger
            # the request had read.
            same = {r["txn_id"] for r in rows
                    if r["source"] != "user" and kinds.get(r["txn_id"]) == r["kind"]}
            n = 0
            for tid, kind in kinds.items():
                if tid in mine or tid in same:
                    continue
                c.execute("DELETE FROM txn_income_type WHERE txn_id = ?", (tid,))
                c.execute("INSERT INTO txn_income_type (txn_id, kind, source) "
                          "VALUES (?, ?, 'rule')", (tid, kind))
                n += 1
            return n

    # ── Review ───────────────────────────────────────────────────────────
    @remembered
    def dismissed_reviews(self) -> set[str]:
        with self.conn() as c:
            return {r["item_key"] for r in
                    c.execute("SELECT item_key FROM review_dismissed").fetchall()}

    def dismiss_review(self, key: str) -> None:
        with self.conn() as c:
            c.execute("INSERT OR IGNORE INTO review_dismissed (item_key) VALUES (?)",
                      (key,))

    @remembered
    def skipped_reviews(self) -> set[str]:
        with self.conn() as c:
            return {r["item_key"] for r in
                    c.execute("SELECT item_key FROM review_skipped").fetchall()}

    def skip_review(self, key: str, on: bool = True) -> None:
        """Into Skipped, or back to the queue."""
        with self.conn() as c:
            c.execute("DELETE FROM review_skipped WHERE item_key = ?", (key,))
            if on:
                c.execute("INSERT INTO review_skipped (item_key) VALUES (?)", (key,))

    def undismiss_review(self, key: str) -> None:
        """Ask about it again: an Undo of the answer that settled it."""
        with self.conn() as c:
            c.execute("DELETE FROM review_dismissed WHERE item_key = ?", (key,))

    # ── One-offs (THL-71) ────────────────────────────────────────────────
    def one_offs(self) -> dict[str, str]:
        """{txn_id: the day she marked it a one-off}."""
        with self.conn() as c:
            return {r["txn_id"]: r["since"] for r in
                    c.execute("SELECT txn_id, since FROM txn_oneoff").fetchall()}

    def set_one_off(self, txn_id: str, on: bool, since: str | None = None) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM txn_oneoff WHERE txn_id = ?", (txn_id,))
            if on:
                from datetime import date as _date
                c.execute("INSERT INTO txn_oneoff (txn_id, since) VALUES (?, ?)",
                          (txn_id, since or _date.today().isoformat()))

    # ── Possible duplicates (THL-165) ────────────────────────────────────
    def duplicate_ids(self) -> set[str]:
        """Every row in a pair, either side, answered or not."""
        with self.conn() as c:
            rows = c.execute("SELECT txn_id, twin_id FROM txn_duplicates").fetchall()
        return {r["txn_id"] for r in rows} | {r["twin_id"] for r in rows}

    @remembered
    def duplicates(self) -> dict[str, dict]:
        """copy id → {twin, state, found_on}."""
        with self.conn() as c:
            rows = c.execute("SELECT txn_id, twin_id, state, found_on "
                             "FROM txn_duplicates").fetchall()
        return {r["txn_id"]: {"twin": r["twin_id"], "state": r["state"],
                              "found_on": r["found_on"] or ""} for r in rows}

    def add_duplicate(self, txn_id: str, twin_id: str, state: str = "pending") -> None:
        from datetime import date as _date
        with self.conn() as c:
            c.execute("DELETE FROM txn_duplicates WHERE txn_id = ?", (txn_id,))
            c.execute("INSERT INTO txn_duplicates (txn_id, twin_id, state, found_on, "
                      "decided_at) VALUES (?, ?, ?, ?, ?)",
                      (txn_id, twin_id, state, _date.today().isoformat(),
                       None if state == "pending" else _now()))

    def set_duplicate_state(self, txn_id: str, state: str) -> bool:
        with self.conn() as c:
            cur = c.execute("UPDATE txn_duplicates SET state = ?, decided_at = ? "
                            "WHERE txn_id = ?",
                            (state, None if state == "pending" else _now(), txn_id))
            return (cur.rowcount or 0) > 0

    # ── Confirmed categories and notes ──────────────────────────────────
    @remembered
    def confirmed_categories(self) -> dict[str, str]:
        """{txn_id: the category you said was right}."""
        with self.conn() as c:
            return {r["txn_id"]: r["category"] for r in
                    c.execute("SELECT txn_id, category FROM txn_confirmed").fetchall()}

    def confirm_category(self, txn_id: str, category: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM txn_confirmed WHERE txn_id = ?", (txn_id,))
            c.execute("INSERT INTO txn_confirmed (txn_id, category) VALUES (?, ?)",
                      (txn_id, category))

    def unconfirm_category(self, txn_id: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM txn_confirmed WHERE txn_id = ?", (txn_id,))

    @remembered
    def notes(self) -> dict[str, str]:
        with self.conn() as c:
            return {r["txn_id"]: r["note"] for r in
                    c.execute("SELECT txn_id, note FROM txn_notes").fetchall()}

    def set_note(self, txn_id: str, note: str) -> None:
        """Save a note; an empty one removes it."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_notes WHERE txn_id = ?", (txn_id,))
            if note:
                c.execute("INSERT INTO txn_notes (txn_id, note) VALUES (?, ?)",
                          (txn_id, note))

    def link_payback(self, charge_id: str, inflow_id: str, person: str | None = None,
                     amount: float | None = None) -> None:
        """Say this money coming in was a friend paying you back for that
        charge — and, for a split, which of the people it was. An inflow
        repays one charge, so linking it again moves it. `amount` is how
        much of it paid the charge back; None is all of it."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_paybacks WHERE inflow_id = ?", (inflow_id,))
            c.execute("DELETE FROM txn_payback_more WHERE inflow_id = ?", (inflow_id,))
            c.execute("DELETE FROM txn_payback_person WHERE inflow_id = ?", (inflow_id,))
            c.execute("INSERT INTO txn_paybacks (inflow_id, charge_id, amount) VALUES (?, ?, ?)",
                      (inflow_id, charge_id, None if amount is None else round(float(amount), 2)))
            if person:
                c.execute("INSERT INTO txn_payback_person (inflow_id, person) VALUES (?, ?)",
                          (inflow_id, person))

    def unlink_payback(self, inflow_id: str) -> bool:
        with self.conn() as c:
            c.execute("DELETE FROM txn_payback_person WHERE inflow_id = ?", (inflow_id,))
            c.execute("DELETE FROM txn_payback_kind WHERE inflow_id = ?", (inflow_id,))
            c.execute("DELETE FROM txn_payback_more WHERE inflow_id = ?", (inflow_id,))
            cur = c.execute("DELETE FROM txn_paybacks WHERE inflow_id = ?",
                            (inflow_id,))
            return (cur.rowcount or 0) > 0

    def set_payback_more(self, inflow_id: str, parts: list[tuple[str, float]]) -> None:
        """The purchases after the first one a payback covers (2026-10-28),
        each with how much of it went there."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_payback_more WHERE inflow_id = ?", (inflow_id,))
            for charge_id, amount in parts:
                c.execute("INSERT INTO txn_payback_more (inflow_id, charge_id, amount) "
                          "VALUES (?, ?, ?)", (inflow_id, charge_id, round(float(amount), 2)))

    def payback_more(self, inflow_id: str) -> list[tuple[str, float]]:
        with self.conn() as c:
            rows = c.execute("SELECT charge_id, amount FROM txn_payback_more WHERE inflow_id = ? "
                             "ORDER BY charge_id", (inflow_id,)).fetchall()
        return [(r["charge_id"], float(r["amount"])) for r in rows]

    @remembered
    def payback_people(self) -> dict[str, str]:
        """inflow id → the person in a split it came from, where you said."""
        with self.conn() as c:
            rows = c.execute("SELECT inflow_id, person FROM txn_payback_person").fetchall()
        return {r["inflow_id"]: r["person"] for r in rows}

    def set_payback_person(self, inflow_id: str, person: str | None) -> None:
        """Say who sent a payback already linked (SPLIT-22b, S-35c); None
        forgets it. The link and how much went to each purchase stay."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_payback_person WHERE inflow_id = ?", (inflow_id,))
            if person:
                c.execute("INSERT INTO txn_payback_person (inflow_id, person) VALUES (?, ?)",
                          (inflow_id, person))

    # ── What was this? (2026-10-14) ──────────────────────────────────────
    @remembered
    def payback_kinds(self) -> dict[str, str]:
        """inflow id → "reimbursement" where a repayment was one (work,
        insurance) rather than a friend's share."""
        with self.conn() as c:
            rows = c.execute("SELECT inflow_id, kind FROM txn_payback_kind").fetchall()
        return {r["inflow_id"]: r["kind"] for r in rows}

    def set_payback_kind(self, inflow_id: str, kind: str | None) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM txn_payback_kind WHERE inflow_id = ?", (inflow_id,))
            if kind:
                c.execute("INSERT INTO txn_payback_kind (inflow_id, kind) VALUES (?, ?)",
                          (inflow_id, kind))

    @remembered
    def refunds(self) -> dict[str, str]:
        """inflow id → the charge it refunds, where she linked them."""
        with self.conn() as c:
            rows = c.execute("SELECT inflow_id, charge_id FROM txn_refunds").fetchall()
        return {r["inflow_id"]: r["charge_id"] for r in rows}

    def link_refund(self, inflow_id: str, charge_id: str | None) -> None:
        """A refund is of one purchase; None forgets the link."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_refunds WHERE inflow_id = ?", (inflow_id,))
            if charge_id:
                c.execute("INSERT INTO txn_refunds (inflow_id, charge_id) VALUES (?, ?)",
                          (inflow_id, charge_id))

    @remembered
    def saved_to(self) -> dict[str, str]:
        """txn id → the savings or investment account a Saved row went to
        (or, for money in, came out of)."""
        with self.conn() as c:
            rows = c.execute("SELECT txn_id, account_id FROM txn_saved_to").fetchall()
        return {r["txn_id"]: r["account_id"] for r in rows}

    def set_saved_to(self, txn_id: str, account_id: str | None) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM txn_saved_to WHERE txn_id = ?", (txn_id,))
            if account_id:
                c.execute("INSERT INTO txn_saved_to (txn_id, account_id) VALUES (?, ?)",
                          (txn_id, account_id))

    @remembered
    def tags(self) -> dict[str, list[str]]:
        """txn id → her tags on it, in alphabetical order."""
        with self.conn() as c:
            rows = c.execute("SELECT txn_id, tag FROM txn_tags ORDER BY tag").fetchall()
        out: dict[str, list[str]] = {}
        for r in rows:
            out.setdefault(r["txn_id"], []).append(r["tag"])
        return out

    def set_tags(self, txn_id: str, tags: list[str]) -> None:
        """Replace a row's tags."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_tags WHERE txn_id = ?", (txn_id,))
            for tag in dict.fromkeys(tags):
                c.execute("INSERT INTO txn_tags (txn_id, tag) VALUES (?, ?)", (txn_id, tag))

    def tag_rows(self, ids: list[str], add: list[str], remove: list[str]) -> None:
        """Add and take off tags on many rows at once."""
        with self.conn() as c:
            for txn_id in ids:
                for tag in remove:
                    c.execute("DELETE FROM txn_tags WHERE txn_id = ? AND tag = ?", (txn_id, tag))
                for tag in add:
                    c.execute("DELETE FROM txn_tags WHERE txn_id = ? AND tag = ?", (txn_id, tag))
                    c.execute("INSERT INTO txn_tags (txn_id, tag) VALUES (?, ?)", (txn_id, tag))

    def rename_tag(self, tag: str, new: str | None) -> int:
        """Rename a tag everywhere, or (None) take it off every row."""
        with self.conn() as c:
            if new:
                rows = c.execute("SELECT txn_id FROM txn_tags WHERE tag = ?", (tag,)).fetchall()
                c.execute("DELETE FROM txn_tags WHERE tag = ?", (tag,))
                for r in rows:
                    c.execute("DELETE FROM txn_tags WHERE txn_id = ? AND tag = ?", (r["txn_id"], new))
                    c.execute("INSERT INTO txn_tags (txn_id, tag) VALUES (?, ?)", (r["txn_id"], new))
                return len(rows)
            cur = c.execute("DELETE FROM txn_tags WHERE tag = ?", (tag,))
            return max(cur.rowcount or 0, 0)

    # ── Sort a date range (2026-10-15) ───────────────────────────────────
    # ── Challenges (THL-250) ───────────────────────────────────────────────

    def challenges(self) -> list[dict]:
        import json as _json
        with self.conn() as c:
            rows = c.execute("SELECT * FROM challenges ORDER BY id DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["id"] = int(d["id"])
            # Stored as starts_on/ends_on: `end` is reserved in Postgres.
            d["start"] = d.pop("starts_on", None)
            d["end"] = d.pop("ends_on", None)
            d["target"] = round(float(d["target"]), 2)
            d["baseline"] = round(float(d["baseline"]), 2) if d.get("baseline") is not None else None
            try:
                d["result"] = _json.loads(d["result"]) if d.get("result") else None
            except (TypeError, ValueError):
                d["result"] = None
            out.append(d)
        return out

    def challenge(self, cid: int) -> dict | None:
        return next((c for c in self.challenges() if c["id"] == cid), None)

    def add_challenge(self, kind: str, title: str, target: float, start: str, end: str,
                      category: str | None = None, merchant: str | None = None,
                      baseline: float | None = None) -> int:
        with self.conn() as c:
            sql = ("INSERT INTO challenges (kind, title, category, merchant, target, baseline, starts_on, ends_on)"
                   " VALUES (?, ?, ?, ?, ?, ?, ?, ?)")
            args = (kind, title, category, merchant, round(float(target), 2),
                    round(float(baseline), 2) if baseline is not None else None, start, end)
            # Postgres has no lastrowid (see add_fixed_cost).
            if self.is_postgres:
                return int(c.execute(sql + " RETURNING id", args).fetchone()["id"])
            return int(c.execute(sql, args).lastrowid)

    def end_challenge(self, cid: int, status: str, ended_on: str, result: dict | None = None) -> bool:
        import json as _json
        with self.conn() as c:
            cur = c.execute("UPDATE challenges SET status = ?, ended_on = ?, result = ? WHERE id = ?",
                            (status, ended_on, _json.dumps(result) if result is not None else None, cid))
            return cur.rowcount > 0

    def set_challenge_result(self, cid: int, result: dict) -> None:
        import json as _json
        with self.conn() as c:
            c.execute("UPDATE challenges SET result = ? WHERE id = ?", (_json.dumps(result), cid))

    def ranges(self) -> list[dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM sorted_ranges ORDER BY first DESC, id DESC").fetchall()
        return [{"id": int(r["id"]), "name": r["name"], "first": r["first"], "last": r["last"],
                 "category": r["category"],
                 "bank_id": int(r["bank_id"]) if r["bank_id"] is not None else None} for r in rows]

    def add_range(self, name: str, first: str, last: str, category: str,
                  bank_id: int | None = None) -> int:
        with self.conn() as c:
            c.execute("INSERT INTO sorted_ranges (name, first, last, category, bank_id) "
                      "VALUES (?, ?, ?, ?, ?)", (name, first, last, category, bank_id))
            return int(c.execute("SELECT MAX(id) AS id FROM sorted_ranges").fetchone()["id"])

    def update_range(self, rid: int, name: str, first: str, last: str, category: str,
                     bank_id: int | None = None) -> bool:
        with self.conn() as c:
            cur = c.execute("UPDATE sorted_ranges SET name = ?, first = ?, last = ?, category = ?, "
                            "bank_id = ? WHERE id = ?", (name, first, last, category, bank_id, rid))
            return (cur.rowcount or 0) > 0

    def delete_range(self, rid: int) -> bool:
        with self.conn() as c:
            c.execute("DELETE FROM sorted_range_rows WHERE range_id = ?", (rid,))
            cur = c.execute("DELETE FROM sorted_ranges WHERE id = ?", (rid,))
            return (cur.rowcount or 0) > 0

    def range_rows(self, rid: int) -> dict[str, tuple[str, str]]:
        """{txn id: (category, source) before the range sorted it}."""
        with self.conn() as c:
            rows = c.execute("SELECT txn_id, category, source FROM sorted_range_rows "
                             "WHERE range_id = ?", (rid,)).fetchall()
        return {r["txn_id"]: (r["category"], r["source"]) for r in rows}

    def set_range_rows(self, rid: int, rows: dict[str, tuple[str, str]]) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM sorted_range_rows WHERE range_id = ?", (rid,))
            for tid, (cat, src) in rows.items():
                c.execute("INSERT INTO sorted_range_rows (range_id, txn_id, category, source) "
                          "VALUES (?, ?, ?, ?)", (rid, tid, cat, src))

    def ranged_rows(self) -> dict[str, int]:
        """{txn id: range id} for every row a range sorted."""
        with self.conn() as c:
            rows = c.execute("SELECT txn_id, range_id FROM sorted_range_rows").fetchall()
        return {r["txn_id"]: int(r["range_id"]) for r in rows}

    @remembered
    def merchant_names(self) -> dict[str, str]:
        """merchant key (lower-cased) → her name for it."""
        with self.conn() as c:
            rows = c.execute("SELECT merchant_key, name FROM merchant_names").fetchall()
        return {r["merchant_key"]: r["name"] for r in rows}

    def set_merchant_name(self, merchant: str, name: str | None) -> None:
        key = " ".join((merchant or "").lower().split())
        with self.conn() as c:
            c.execute("DELETE FROM merchant_names WHERE merchant_key = ?", (key,))
            if name:
                c.execute("INSERT INTO merchant_names (merchant_key, name) VALUES (?, ?)",
                          (key, name))

    # ── Splits (THL-124) ─────────────────────────────────────────────────
    @remembered
    def splits(self) -> dict[str, dict]:
        """charge id → {mode, watch, people: [{name, amount}]}, each person
        with any cash they paid her (`cash`) and what their part was before
        she let the rest go (`let_go`)."""
        with self.conn() as c:
            heads = c.execute("SELECT txn_id, mode, watch, closed_at FROM txn_splits").fetchall()
            # What she said of an extra (REFRESH-18) comes with its person, so
            # a page reads no more than it did (tests/test_request_budget.py).
            people = c.execute("SELECT p.txn_id, p.pos, p.name, p.amount, p.weight, x.state AS state, "
                               "x.said AS said, x.hers AS hers FROM txn_split_people p "
                               "LEFT JOIN txn_split_extra x ON x.txn_id = p.txn_id AND x.name = p.name "
                               "ORDER BY p.txn_id, p.pos").fetchall()
            every = c.execute("SELECT id, txn_id, name, amount, day, deposit_id, via, app, origin, kind "
                              "FROM txn_split_cash ORDER BY id").fetchall()
            gone = c.execute("SELECT txn_id, name, was, day, auto FROM txn_split_let_go").fetchall()
            not_me = {r["txn_id"] for r in c.execute("SELECT txn_id FROM txn_split_not_me").fetchall()}
        out = {r["txn_id"]: {"mode": r["mode"], "watch": bool(r["watch"]), "people": [],
                             # SPLIT-C (S-46): That's everything, on this day.
                             "closed_at": r["closed_at"] or None,
                             # TEST-18: is she in it ("I had some too")?
                             "me": r["txn_id"] not in not_me}
               for r in heads}
        for r in people:
            if r["txn_id"] in out:
                person = {"name": r["name"], "amount": round(float(r["amount"]), 2)}
                if r["weight"] is not None:
                    person["weight"] = float(r["weight"])
                if r["hers"] is not None:
                    person["extra"] = {"state": r["state"] or None, "said": json.loads(r["said"] or "[]"),
                                       "hers": bool(r["hers"])}
                out[r["txn_id"]]["people"].append(person)
        # SPLIT-19 (S-11c): what the whole payment was, and what of its extra
        # she gave back, so S-05 reads "$60.00, $17.94 given back".
        whole: dict[int, float] = {}
        back: dict[int, float] = {}
        # SPLIT-19 (S-11c, Paying me back): every purchase the payment paid
        # back, its own first, so a list reads "paid back Loblaws and Pizza Nova".
        paid_for: dict[int, list[str]] = {}
        for r in every:
            root = r["origin"] or r["id"]
            whole[root] = round(whole.get(root, 0.0) + float(r["amount"]), 2)
            if r["kind"] == "returned":
                back[root] = round(back.get(root, 0.0) + float(r["amount"]), 2)
            if r["kind"] is None and r["txn_id"] not in paid_for.setdefault(root, []):
                paid_for[root].append(r["txn_id"])
        # A gift or a returned piece of the extra pays back nobody.
        cash = [r for r in every if r["kind"] is None]
        for r in cash:
            for p in (out.get(r["txn_id"]) or {}).get("people", []):
                if p["name"] == r["name"]:
                    root = r["origin"] or r["id"]
                    p.setdefault("cash", []).append(
                        {"id": r["id"], "amount": round(float(r["amount"]), 2), "day": r["day"],
                         "deposit_id": r["deposit_id"], "via": r["via"] or "cash",
                         "app": r["app"], "origin": root,
                         "whole": whole.get(root), "given_back": back.get(root, 0.0),
                         "charges": paid_for.get(root, [])})
        for r in gone:
            for p in (out.get(r["txn_id"]) or {}).get("people", []):
                if p["name"] == r["name"]:
                    p["let_go"] = {"was": round(float(r["was"]), 2), "day": r["day"],
                                   **({"auto": True} if r["auto"] else {})}
        return out

    # Cash in hand and Let the rest go (THL-291).
    def add_split_cash(self, txn_id: str, name: str, amount: float, day: str,
                       via: str | None = None, app: str | None = None,
                       origin: int | None = None, kind: str | None = None) -> int:
        """Cash in hand, or `via="app"` for another app (SPLIT-11), named
        `app` when she said which (SPLIT-14). `origin` is the payment a
        partly deposited piece was cut from (SPLIT-15), or whose extra this
        piece is (SPLIT-19); `kind` "gift" or "returned" for an extra that
        pays back nobody."""
        app = (" ".join(str(app).split())[:30] or None) if via == "app" and app else None
        with self.conn() as c:
            sql = ("INSERT INTO txn_split_cash (txn_id, name, amount, day, via, app, origin, kind) "
                   "VALUES (?,?,?,?,?,?,?,?)")
            args = (txn_id, name, round(amount, 2), day, via if via == "app" else None, app, origin,
                    kind if kind in ("gift", "returned") else None)
            # Postgres has no lastrowid (see add_fixed_cost).
            if self.is_postgres:
                return int(c.execute(sql + " RETURNING id", args).fetchone()["id"])
            return int(c.execute(sql, args).lastrowid)

    def split_apps(self, limit: int = 4) -> list[str]:
        """S-06 v3 "Used before": the app names she has typed, newest
        first, one per name whatever its case (SPLIT-14)."""
        with self.conn() as c:
            rows = c.execute("SELECT app FROM txn_split_cash WHERE app IS NOT NULL AND app != '' "
                             "ORDER BY day DESC, id DESC").fetchall()
        out: list[str] = []
        for r in rows:
            if r["app"].casefold() not in {a.casefold() for a in out}:
                out.append(r["app"])
            if len(out) >= limit:
                break
        return out

    def rejoin_split_cash(self) -> None:
        """SPLIT-15: pieces of one cash payment that no deposit holds any
        more join back into one record, the first of them."""
        with self.conn() as c:
            rows = c.execute("SELECT id, amount, txn_id, name, kind, COALESCE(origin, id) AS root "
                             "FROM txn_split_cash WHERE deposit_id IS NULL ORDER BY id").fetchall()
            groups: dict[tuple, list] = {}
            for r in rows:
                # SPLIT-19: the pieces of one payment's extra pay back other
                # shares, or nobody; only pieces of the same record rejoin.
                groups.setdefault((r["root"], r["txn_id"], r["name"], r["kind"]), []).append(r)
            for pieces in groups.values():
                if len(pieces) < 2:
                    continue
                keep, rest = pieces[0], pieces[1:]
                total = round(sum(float(p["amount"]) for p in pieces), 2)
                c.execute("UPDATE txn_split_cash SET amount = ? WHERE id = ?", (total, keep["id"]))
                for p in rest:
                    c.execute("DELETE FROM txn_split_cash WHERE id = ?", (p["id"],))

    def set_split_cash_amount(self, cash_id: int, amount: float) -> None:
        """Cash partly deposited (S-13 v2): what this record still holds."""
        with self.conn() as c:
            c.execute("UPDATE txn_split_cash SET amount = ? WHERE id = ?", (round(amount, 2), cash_id))

    def remove_split_cash(self, cash_id: int) -> bool:
        with self.conn() as c:
            return (c.execute("DELETE FROM txn_split_cash WHERE id = ?", (cash_id,)).rowcount or 0) > 0

    def restore_split_cash(self, roots: list[int], rows: list[dict]) -> None:
        """Undo (SPLIT-25): every record of these payments exactly as it was,
        ids and the deposit holding each included (None for one a deposit's
        parts will hold again when they're put back)."""
        with self.conn() as c:
            for root in roots:
                c.execute("DELETE FROM txn_split_cash WHERE COALESCE(origin, id) = ?", (int(root),))
            for r in rows:
                # Postgres has no INSERT OR REPLACE (finance/db.py).
                c.execute("DELETE FROM txn_split_cash WHERE id = ?", (int(r["id"]),))
                c.execute("INSERT INTO txn_split_cash (id, txn_id, name, amount, day, deposit_id, "
                          "via, app, origin, kind) VALUES (?,?,?,?,?,?,?,?,?,?)",
                          (int(r["id"]), r["txn_id"], r["name"], round(float(r["amount"]), 2), r["day"],
                           r.get("deposit_id") or None, r.get("via"), r.get("app"), r.get("origin"), r.get("kind")))

    def split_cash(self) -> list[dict]:
        """Every cash payback: {id, txn_id, name, amount, day, deposit_id, via}."""
        with self.conn() as c:
            return [dict(r) for r in c.execute("SELECT * FROM txn_split_cash ORDER BY id").fetchall()]

    def set_cash_deposit(self, cash_ids: list[int], deposit_id: str | None) -> None:
        with self.conn() as c:
            for i in cash_ids:
                c.execute("UPDATE txn_split_cash SET deposit_id = ? WHERE id = ?", (deposit_id, i))

    def clear_cash_deposit(self, deposit_id: str) -> None:
        with self.conn() as c:
            c.execute("UPDATE txn_split_cash SET deposit_id = NULL WHERE deposit_id = ?", (deposit_id,))

    def set_let_go(self, txn_id: str, name: str, was: float, day: str, auto: bool = False) -> None:
        """`auto` (REFRESH-18): a small difference Pearl settled by itself."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_split_let_go WHERE txn_id = ? AND name = ?", (txn_id, name))
            c.execute("INSERT INTO txn_split_let_go (txn_id, name, was, day, auto) VALUES (?,?,?,?,?)",
                      (txn_id, name, round(was, 2), day, 1 if auto else None))

    def clear_let_go(self, txn_id: str, name: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM txn_split_let_go WHERE txn_id = ? AND name = ?", (txn_id, name))

    def set_split_extra(self, txn_id: str, name: str, row: dict | None) -> None:
        """What someone paid over their share (REFRESH-18): {state, said,
        hers}, or None for nothing said about it."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_split_extra WHERE txn_id = ? AND name = ?", (txn_id, name))
            if row and (row.get("state") or row.get("said") or row.get("hers")):
                c.execute("INSERT INTO txn_split_extra (txn_id, name, state, said, hers) VALUES (?,?,?,?,?)",
                          (txn_id, name, row.get("state") or None, json.dumps(row.get("said") or []),
                           1 if row.get("hers") else 0))

    # Deposits split into parts (THL-291).
    def parts(self) -> dict[str, list[dict]]:
        """deposit id → its parts in order: {pos, part_id, kind, amount, detail}."""
        with self.conn() as c:
            rows = c.execute("SELECT * FROM txn_parts ORDER BY txn_id, pos").fetchall()
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(r["txn_id"], []).append(
                {"pos": r["pos"], "part_id": r["part_id"], "kind": r["kind"],
                 "amount": round(float(r["amount"]), 2), "detail": json.loads(r["detail"] or "{}")})
        return out

    def set_parts(self, txn_id: str, parts: list[dict]) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM txn_parts WHERE txn_id = ?", (txn_id,))
            for pos, p in enumerate(parts):
                c.execute("INSERT INTO txn_parts (txn_id, pos, part_id, kind, amount, detail) "
                          "VALUES (?,?,?,?,?,?)",
                          (txn_id, pos, p["part_id"], p["kind"], p["amount"],
                           json.dumps(p.get("detail") or {})))

    def clear_parts(self, txn_id: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM txn_parts WHERE txn_id = ?", (txn_id,))

    def set_split(self, txn_id: str, mode: str, people: list[dict], watch: bool,
                  closed_at: str | None = None, me: bool | None = None) -> None:
        """A split as given. Saving one opens it again unless `closed_at`
        says it's closed (SPLIT-C, S-46: Undo puts a closed one back).
        `me` (TEST-18): whether she's in it; None keeps what it was."""
        with self.conn() as c:
            if me is not None:
                c.execute("DELETE FROM txn_split_not_me WHERE txn_id = ?", (txn_id,))
                if not me:
                    c.execute("INSERT INTO txn_split_not_me (txn_id) VALUES (?)", (txn_id,))
            c.execute("DELETE FROM txn_split_people WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_splits WHERE txn_id = ?", (txn_id,))
            c.execute("INSERT INTO txn_splits (txn_id, mode, watch, closed_at) VALUES (?, ?, ?, ?)",
                      (txn_id, mode, 1 if watch else 0, closed_at or None))
            for pos, p in enumerate(people):
                # The percent or shares it was made with (SPLIT-02), when it was.
                weight = p.get(mode) if mode in ("percent", "shares") else None
                if weight is None and mode in ("percent", "shares"):
                    weight = p.get("weight")
                c.execute("INSERT INTO txn_split_people (txn_id, pos, name, amount, weight) "
                          "VALUES (?, ?, ?, ?, ?)", (txn_id, pos, p["name"], p["amount"],
                                                     None if weight is None else float(weight)))

    def set_split_closed(self, txn_id: str, day: str | None) -> None:
        """SPLIT-C (S-46): That's everything on `day`, or open again (None)."""
        with self.conn() as c:
            c.execute("UPDATE txn_splits SET closed_at = ? WHERE txn_id = ?", (day or None, txn_id))

    def joint_parts(self) -> dict[str, float]:
        """JOINT-B: {charge id: her part} for split joint purchases whose part
        was her own answer (Whose was it?, or a share held at what it was)."""
        with self.conn() as c:
            rows = c.execute("SELECT txn_id, part FROM txn_joint_parts").fetchall()
        return {r["txn_id"]: round(float(r["part"]), 2) for r in rows}

    def set_joint_part(self, txn_id: str, part: float | None) -> None:
        """JOINT-B: keep her part of a split joint purchase (None: the account's)."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_joint_parts WHERE txn_id = ?", (txn_id,))
            if part is not None:
                c.execute("INSERT INTO txn_joint_parts (txn_id, part) VALUES (?, ?)",
                          (txn_id, round(float(part), 2)))

    def clear_split(self, txn_id: str) -> bool:
        with self.conn() as c:
            c.execute("DELETE FROM txn_split_people WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_split_not_me WHERE txn_id = ?", (txn_id,))
            c.execute("DELETE FROM txn_split_extra WHERE txn_id = ?", (txn_id,))
            cur = c.execute("DELETE FROM txn_splits WHERE txn_id = ?", (txn_id,))
            return (cur.rowcount or 0) > 0

    def paybacks_for(self, charge_id: str) -> list[str]:
        """The inflows linked to a charge, as ids."""
        with self.conn() as c:
            rows = c.execute("SELECT inflow_id FROM txn_paybacks WHERE charge_id = ? "
                             "UNION SELECT inflow_id FROM txn_payback_more WHERE charge_id = ?",
                             (charge_id, charge_id)).fetchall()
        return [r["inflow_id"] for r in rows]

    def set_categories(self, changes: dict[str, tuple[str, str]]) -> int:
        """Write (category, source) for many rows at once, never over a
        category you set yourself."""
        updated = 0
        with self.conn() as c:
            for txn_id, (category, source) in changes.items():
                cur = c.execute(
                    """UPDATE transactions SET category = ?, category_source = ?
                       WHERE id = ? AND category_source != 'user'""",
                    (category, source, txn_id))
                updated += max(cur.rowcount or 0, 0)
        return updated

    @remembered
    def accounts(self) -> list[dict]:
        with self.conn() as c:
            rows = c.execute(
                # account_name and currency are aggregated rather than
                # grouped on: SQLite would happily return a bare column here and
                # pick a row at random, but Postgres rejects it outright, and
                # adding them to GROUP BY would split one card into several rows
                # if a name were ever re-exported differently. One row per card
                # is what this is for.
                """SELECT account_id,
                          MAX(account_name) AS account_name,
                          MAX(currency)     AS currency,
                          MAX(source)       AS source,
                          COUNT(*) AS transactions,
                          MIN(date) AS first_date, MAX(date) AS last_date,
                          -- "Spend" has to mean the same thing here as it
                          -- does everywhere else, or the Accounts table and
                          -- the Overview disagree about the same card. A
                          -- card payment and a loyalty credit are positive
                          -- on some statements and are not spending.
                          SUM(CASE WHEN amount > 0
                                    AND category NOT IN ('Income', 'Transfers')
                                   THEN amount ELSE 0 END) AS total_spend,
                          SUM(CASE WHEN amount < 0 THEN -amount ELSE 0 END)
                              AS total_inflows
                   FROM transactions
                   GROUP BY account_id
                   ORDER BY total_spend DESC"""
            ).fetchall()
        return [dict(r) for r in rows]

    def account_kinds(self) -> dict[str, dict]:
        """The Plaid account type behind each account, where one is known.

        Read off the rows because that is where it was recorded — Plaid gives
        the type alongside a sync's transactions, not with them, so once the
        sync is over the ledger is the only copy.
        """
        out: dict[str, dict] = {}
        with self.conn() as c:
            rows = c.execute(
                "SELECT account_id, raw FROM transactions "
                "WHERE source = 'plaid' AND raw IS NOT NULL"
            ).fetchall()
        for row in rows:
            if row["account_id"] in out:
                continue
            try:
                raw = json.loads(row["raw"] or "{}")
            except (ValueError, TypeError):
                continue
            kind = raw.get("account_type")
            if kind:
                out[row["account_id"]] = {
                    "type": kind, "subtype": raw.get("account_subtype", "")}
        return out

    def forget_rows(self, ids: set[str], import_suffix: str = "") -> int:
        """Delete these exact rows, and the import records named with the
        suffix. Used to take out a copy of something that should never have
        been loaded here."""
        if not ids:
            return 0
        removed = 0
        ids = list(ids)
        with self.conn() as c:
            for i in range(0, len(ids), 500):
                chunk = ids[i:i + 500]
                marks = ",".join("?" * len(chunk))
                cur = c.execute(f"DELETE FROM transactions WHERE id IN ({marks})", chunk)
                removed += max(cur.rowcount or 0, 0)
                for table in _ROW_TABLES:
                    c.execute(f"DELETE FROM {table} WHERE txn_id IN ({marks})", chunk)
                c.execute(f"DELETE FROM txn_payback_person WHERE inflow_id IN ({marks})", chunk)
                c.execute(f"DELETE FROM txn_payback_kind WHERE inflow_id IN ({marks})", chunk)
                c.execute(f"DELETE FROM txn_paybacks WHERE inflow_id IN ({marks})", chunk)
                c.execute(f"DELETE FROM txn_paybacks WHERE charge_id IN ({marks})", chunk)
                c.execute(f"DELETE FROM txn_payback_more WHERE inflow_id IN ({marks})", chunk)
                c.execute(f"DELETE FROM txn_payback_more WHERE charge_id IN ({marks})", chunk)
                c.execute(f"DELETE FROM txn_refunds WHERE inflow_id IN ({marks})", chunk)
                c.execute(f"DELETE FROM txn_refunds WHERE charge_id IN ({marks})", chunk)
            if import_suffix:
                c.execute("DELETE FROM imports WHERE filename LIKE ?",
                          (f"%{import_suffix}",))
        return removed

    def clear_transactions(self, account_id: str | None = None) -> int:
        # Import history goes with the transactions it describes; left behind,
        # it lists files whose data no longer exists.
        with self.conn() as c:
            if account_id:
                cur = c.execute("DELETE FROM transactions WHERE account_id = ?", (account_id,))
                c.execute("DELETE FROM imports WHERE account_id = ?", (account_id,))
            else:
                cur = c.execute("DELETE FROM transactions")
                c.execute("DELETE FROM imports")
            return cur.rowcount

    # ── Starting over ────────────────────────────────────────────────────────
    # ── Which accounts to sync ───────────────────────────────────────────

    @remembered
    def account_sync_rules(self) -> dict[str, dict]:
        """Every account this app has seen from a bank, keyed by account id."""
        with self.conn() as c:
            rows = c.execute(
                "SELECT s.account_id, s.account_name, s.item_id, s.enabled, s.decided_by,"
                "       s.account_type, s.account_subtype, acs.nickname"
                "  FROM account_sync s"
                "  LEFT JOIN account_settings acs ON acs.account_id = s.account_id"
                " ORDER BY s.account_name"
            ).fetchall()
        return {r["account_id"]: {
            "account_id": r["account_id"],
            "account_name": r["account_name"] or r["account_id"],
            "item_id": r["item_id"] or "",
            "enabled": bool(r["enabled"]),
            "decided_by": r["decided_by"],
            "account_type": r["account_type"] or "",
            "account_subtype": r["account_subtype"] or "",
            # Her name for it, to show; `account_name` stays the bank's.
            "label": r["nickname"] or r["account_name"] or r["account_id"],
        } for r in rows}

    def note_account(self, account_id: str, *, name: str = "", item_id: str = "",
                     enabled: bool = True, account_type: str = "",
                     subtype: str = "") -> None:
        """Record the default for an account not decided on before.

        Does nothing to an account already present, whoever decided it: a
        default must never overwrite a choice, and re-deriving one that has not
        changed would only churn the timestamp.
        """
        with self.conn() as c:
            existing = c.execute(
                "SELECT account_id FROM account_sync WHERE account_id = ?",
                (account_id,)).fetchone()
            if existing:
                # Names and types still improve as Plaid resolves them.
                c.execute(
                    "UPDATE account_sync"
                    "   SET account_name = COALESCE(NULLIF(?, ''), account_name),"
                    "       item_id = COALESCE(NULLIF(?, ''), item_id),"
                    "       account_type = COALESCE(NULLIF(?, ''), account_type),"
                    "       account_subtype = COALESCE(NULLIF(?, ''), account_subtype)"
                    " WHERE account_id = ?",
                    (name, item_id, account_type, subtype, account_id))
                return
            c.execute(
                "INSERT INTO account_sync (account_id, account_name, item_id,"
                "                          enabled, decided_by, account_type,"
                "                          account_subtype)"
                " VALUES (?, ?, ?, ?, 'auto', ?, ?)",
                (account_id, name, item_id, 1 if enabled else 0,
                 account_type, subtype))

    def set_account_sync(self, account_id: str, enabled: bool, *,
                         name: str = "", item_id: str = "") -> None:
        """Record a decision the person made, which no default may revise."""
        with self.conn() as c:
            cur = c.execute(
                "UPDATE account_sync"
                "   SET enabled = ?, decided_by = 'user',"
                "       updated_at = CURRENT_TIMESTAMP"
                " WHERE account_id = ?",
                (1 if enabled else 0, account_id))
            if not cur.rowcount or cur.rowcount <= 0:
                c.execute(
                    "INSERT INTO account_sync (account_id, account_name,"
                    "                          item_id, enabled, decided_by)"
                    " VALUES (?, ?, ?, ?, 'user')",
                    (account_id, name, item_id, 1 if enabled else 0))

    def enable_auto_cash_accounts(self) -> set[str]:
        """Switch on chequing and savings accounts that only the old
        cards-only default had switched off. Returns their items' ids."""
        with self.conn() as c:
            rows = c.execute(
                "SELECT account_id, item_id FROM account_sync"
                " WHERE enabled = 0 AND decided_by = 'auto'"
                "   AND lower(account_type) = 'depository'").fetchall()
            for r in rows:
                c.execute("UPDATE account_sync SET enabled = 1,"
                          " updated_at = CURRENT_TIMESTAMP WHERE account_id = ?",
                          (r["account_id"],))
        return {r["item_id"] for r in rows if r["item_id"]}

    def accounts_not_synced(self) -> set[str]:
        with self.conn() as c:
            rows = c.execute(
                "SELECT account_id FROM account_sync WHERE enabled = 0").fetchall()
        return {r["account_id"] for r in rows}

    def rekey_rows(self, mapping: dict[str, str]) -> None:
        """Move what she said about rows to the ids they will have next: a
        reconnected bank brings the same purchases back under new account
        ids, so new fingerprints (`plaid_link._replace_superseded`)."""
        pairs = [(old, new) for old, new in mapping.items() if old != new]
        if not pairs:
            return
        # Where the new id already has an answer (both copies of a row were
        # in the ledger, and she answered the newer one), the newer stays.
        with self.conn() as c:
            for old, new in pairs:
                for table in _ROW_TABLES:
                    if c.execute(f"SELECT 1 FROM {table} WHERE txn_id = ?", (new,)).fetchone():
                        c.execute(f"DELETE FROM {table} WHERE txn_id = ?", (old,))
                    else:
                        c.execute(f"UPDATE {table} SET txn_id = ? WHERE txn_id = ?", (new, old))
                c.execute("UPDATE txn_duplicates SET twin_id = ? WHERE twin_id = ?", (new, old))
                for table, col in (("txn_paybacks", "inflow_id"), ("txn_payback_person", "inflow_id")):
                    if c.execute(f"SELECT 1 FROM {table} WHERE {col} = ?", (new,)).fetchone():
                        c.execute(f"DELETE FROM {table} WHERE {col} = ?", (old,))
                    else:
                        c.execute(f"UPDATE {table} SET {col} = ? WHERE {col} = ?", (new, old))
                c.execute("UPDATE txn_paybacks SET charge_id = ? WHERE charge_id = ?", (new, old))
                # A linked refund and the kind of payback move too (gap 23).
                for table in ("txn_refunds", "txn_payback_kind"):
                    if c.execute(f"SELECT 1 FROM {table} WHERE inflow_id = ?", (new,)).fetchone():
                        c.execute(f"DELETE FROM {table} WHERE inflow_id = ?", (old,))
                    else:
                        c.execute(f"UPDATE {table} SET inflow_id = ? WHERE inflow_id = ?", (new, old))
                c.execute("UPDATE txn_refunds SET charge_id = ? WHERE charge_id = ?", (new, old))
                for col in ("inflow_id", "charge_id"):
                    other = "charge_id" if col == "inflow_id" else "inflow_id"
                    c.execute(f"DELETE FROM txn_payback_more WHERE {col} = ? AND {other} IN "
                              f"(SELECT {other} FROM txn_payback_more WHERE {col} = ?)", (old, new))
                    c.execute(f"UPDATE txn_payback_more SET {col} = ? WHERE {col} = ?", (new, old))
            # A "same purchase?" question between the two copies is answered
            # by the merge itself: both sides are now one row. Left in, it
            # would ask whether a row is a copy of itself, and hide it.
            c.execute("DELETE FROM txn_duplicates WHERE txn_id = twin_id")

    def forget_accounts(self, account_ids: list[str]) -> None:
        """Drop what is known about these accounts themselves, for ones a
        reconnected bank has replaced."""
        with self.conn() as c:
            for aid in account_ids:
                for table in ("account_sync", "account_balance", "account_balance_days",
                              "account_settings", "joint_accounts"):
                    c.execute(f"DELETE FROM {table} WHERE account_id = ?", (aid,))

    def forget_account_rules(self, item_id: str) -> int:
        """Drop the rules for one bank, for when the bank itself is removed."""
        with self.conn() as c:
            for table in ("account_balance", "account_balance_days"):
                c.execute(f"DELETE FROM {table} WHERE account_id IN "
                          "(SELECT account_id FROM account_sync WHERE item_id = ?)",
                          (item_id,))
            cur = c.execute("DELETE FROM account_sync WHERE item_id = ?", (item_id,))
            return cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

    def reset(self, keep_banks: bool = True) -> dict:
        """Empty the ledger and everything derived from it.

        Deliberately explicit about what it touches rather than dropping the
        schema: a reset that quietly took your password with it, or left a
        stale Plaid cursor pointing past transactions that no longer exist,
        would be worse than no reset at all.

        `keep_banks` keeps the connections but rewinds their cursors, so the
        next sync re-fetches the full history into the empty ledger instead of
        resuming from where it left off and importing nothing.
        """
        removed = {}
        tables = [
            ("transactions", "transactions"),
            ("imports", "import history"),
            ("merchant_overrides", "merchant overrides"),
            ("budgets", "budgets"),
            ("piggy_allocations", "piggy-bank allocations"),
            ("piggy_optouts", "charges kept out of piggy banks"),
            ("piggy_draws", "piggy-bank draws"),
            ("txn_shares", "your shares of split charges"),
            ("txn_invested", "amounts marked as invested"),
            ("txn_paybacks", "money friends paid back"),
            ("txn_payback_more", "money friends paid back"),
            ("txn_payback_person", "who paid you back"),
            ("txn_splits", "split charges"),
            ("txn_split_people", "people in split charges"),
            ("txn_split_cash", "cash you were paid back"),
            ("txn_split_let_go", "shares you let go"),
            ("txn_split_extra", "what you said about extra payments"),
            ("txn_split_not_me", "splits you weren't in"),
            ("txn_parts", "deposits split into parts"),
            ("transfer_destinations", "where transfers go"),
            ("joint_accounts", "joint accounts"),
            ("joint_mine", "names always yours on a joint account"),
            ("joint_split_rules", "names always split on a joint account"),
            ("recurring_transfers", "recurring transfers"),
            ("pay_rules", "regular pay rules"),
            ("joint_shares_kept", "joint purchases held at an earlier share"),
            ("joint_deposits", "who put money into a joint account"),
            ("joint_deposit_rules", "senders into a joint account"),
            ("txn_joint_paybacks", "joint money that paid you back"),
            ("txn_party", "names on e-Transfers"),
            ("transfer_links", "transfers you linked as one"),
            ("transfer_unpaired", "transfer legs you took apart"),
            ("dismissed_insights", "dismissed findings"),
            ("txn_exclusions", "excluded transactions"),
            ("exclusion_rules", "exclusion rules"),
            ("txn_income_type", "income types"),
            ("review_dismissed", "settled review items"),
            ("review_skipped", "skipped review items"),
            ("txn_confirmed", "confirmed categories"),
            ("txn_notes", "notes on transactions"),
            ("txn_oneoff", "one-offs"),
            ("txn_duplicates", "possible duplicates"),
            ("manual_accounts", "accounts added by hand"),
        ]
        with self.conn() as c:
            for table, label in tables:
                cur = c.execute(f"DELETE FROM {table}")
                removed[label] = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0

            if keep_banks:
                # The cursor is Plaid's position in the change feed. Left
                # alone against an empty ledger, the next sync would report
                # "nothing new" and the cards would stay empty forever.
                c.execute("UPDATE plaid_items SET cursor = NULL, "
                          "last_synced = NULL, last_error = NULL, error_code = NULL")
            else:
                cur = c.execute("DELETE FROM plaid_items")
                removed["bank connections"] = max(cur.rowcount, 0)
                # The account decisions belong to those connections. Keeping
                # them would leave a relink inheriting choices about accounts
                # nobody can see any more.
                c.execute("DELETE FROM account_sync")
                c.execute("DELETE FROM account_settings")
                c.execute("DELETE FROM account_balance")
                c.execute("DELETE FROM account_balance_days")

            # Settings hold the spending plan and take-home pay, which are
            # yours rather than imported. The seed flag is the exception: it
            # records that this emptiness was deliberate.
            c.execute("DELETE FROM settings WHERE key IN "
                      "('monthly_amount', 'monthly_income', 'trips', 'trip_skipped', 'trip_ended')")
            c.execute(
                """INSERT INTO settings (key, value) VALUES ('seeded', 'done')
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""")
        return removed

    # Start over (Profile › Your data): what it clears besides the rows.
    START_OVER_TABLES = (
        ("transactions", "transactions"),
        ("imports", "import history"),
        *((tbl, "answers about transactions") for tbl in _ROW_TABLES),
        ("txn_paybacks", "money friends paid back"),
        ("txn_payback_more", "money friends paid back"),
        ("txn_payback_person", "who paid you back"),
        ("txn_payback_kind", "reimbursements"),
        ("txn_refunds", "refunds"),
        ("joint_shares_kept", "answers about transactions"),
        ("sorted_ranges", "answers about transactions"),
        ("dismissed_insights", "dismissed findings"),
        ("review_dismissed", "settled review items"),
        ("review_skipped", "skipped review items"),
        ("worth_a_look_state", "dismissed findings"),
        # Signals (finance/signals): what Pearl noticed and her answers, by
        # rows that come back with the same ids, as `pattern_sort_log` below.
        ("detections", "answers about transactions"),
        ("detection_outcomes", "answers about transactions"),
        # Rules.
        ("merchant_overrides", "rules"),
        ("transfer_destinations", "rules"),
        ("exclusion_rules", "rules"),
        ("joint_mine", "rules"),
        ("joint_split_rules", "rules"),
        ("recurring_transfers", "rules"),
        ("pay_rules", "rules"),
        ("joint_deposit_rules", "rules"),
        # Budgets.
        ("budgets", "budgets"),
        # Everything else she set up (2026-10-28: "reset everything in the
        # account including rules, categories, and merchants").
        ("merchant_names", "your names for merchants"),
        ("category_groups", "categories"),
        ("fixed_costs", "income and bills"),
        ("joint_accounts", "account setup"),
        ("manual_accounts", "account setup"),
        ("piggy_banks", "goals"),
        ("piggy_draws", "goals"),
        ("piggy_bank_categories", "goals"),
        ("buckets", "goals"),
        ("bucket_draws", "goals"),
        ("challenges", "goals"),
    )
    START_OVER_SETTINGS = (
        # Income and bills.
        "income_bills", "home_income", "home_rent", "monthly_income", "income_overrides",
        "carryover", "carry_from",
        # Budgets and plan.
        "category_budgets", "monthly_amount", "savings_target", "savings_rate",
        "rec_dismissed", "subscription_choices", "budget_focus", "your_plan",
        # Categories: always Fixed or Variable, and the ones kept out of pickers.
        "category_kinds", "hidden_categories",
        # Debts, the Anchor, and Quick sort's place.
        "debt_details", "coastfire", "anchor_accounts", "anchor_earned_on", "anchor_started",
        "anchor_unusual", "quick_sort_offered", "quick_sort_batch", "quick_sort_shown_on",
        # A cache: the next sync matches transfers afresh.
        "transfer_destinations",
        # Trips (finance/trips.py): her trips, the dates she skipped and what
        # Undo puts back. Their tags go with the rows; kept, these would hide
        # every past trip from Pearl's asks once the history comes back.
        "trips", "trip_skipped", "trip_ended",
        # Pearl sorts for you (finance/pattern_sort.py): what it sorted, her
        # Yes/Stop/Skip on each pattern, the rows she undid. Keyed by rows
        # that come back with the same ids, so kept they'd reattach. The
        # switch stays; its baseline is taken again once the history is in.
        "pattern_sort_log", "pattern_sort_state", "pattern_sort_never",
        # The table's rows go too (detections, above).
        "pattern_sort_in_table",
        # Smart (finance/smart_sort.py, THL-309): its guesses and the rows it
        # held back, by row id. The setting itself (Smart on) stays.
        "smart_sort_guesses", "smart_sort_held",
        # "Waiting to be paid back" on a charge (marks.py), by charge id.
        "reimbursement_waited",
    )

    def start_over(self) -> dict:
        """Clear the transactions and her organizing, and download them again.

        Gone (2026-10-28, everything she set up): every row and every answer
        about one, her rules, categories (Fixed or Variable, hidden, groups),
        her names for merchants, income and bills, budgets, account setup
        (nicknames, joint accounts, accounts added by hand, debt details),
        goals and the Anchor. Kept: the bank connections (rewound, so the next
        sync brings the whole history back) with which accounts sync and the
        copies she hid, and everything about signing in and privacy. Unlike
        `reset`, which empties the ledger for a demo or a test.
        """
        removed: dict[str, int] = {}
        with self.conn() as c:
            for table, label in self.START_OVER_TABLES:
                cur = c.execute(f"DELETE FROM {table}")
                removed[label] = removed.get(label, 0) + max(cur.rowcount or 0, 0)
            marks = ",".join("?" * len(self.START_OVER_SETTINGS))
            c.execute(f"DELETE FROM settings WHERE key IN ({marks})",
                      self.START_OVER_SETTINGS)
            # Account setup goes too: nicknames, and counted back on. A copy
            # she hid stays hidden: it's the same bank account twice, and
            # showing it again would count everything twice.
            c.execute("DELETE FROM account_settings WHERE removed = 0")
            c.execute("UPDATE account_settings SET counted = 1, nickname = NULL")
            c.execute("UPDATE plaid_items SET cursor = NULL, "
                      "last_synced = NULL, last_error = NULL, error_code = NULL")
            # Empty on purpose: the seeder must not refill it.
            c.execute("""INSERT INTO settings (key, value) VALUES ('seeded', 'done')
                         ON CONFLICT(key) DO UPDATE SET value = excluded.value""")
            # Every bank's history is on its way again (plaid_history_ready).
            from datetime import date as _date
            marked = _date.today().isoformat()
            items = {r["item_id"]: marked for r in c.execute("SELECT item_id FROM plaid_items").fetchall()}
            c.execute("""INSERT INTO settings (key, value) VALUES (?, ?)
                         ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                      (self.HISTORY_PENDING_KEY, json.dumps(items, sort_keys=True)))
        from . import pattern_sort
        pattern_sort.after_start_over(self)
        return removed

    def seed_suppressed(self) -> bool:
        """Whether an empty ledger is empty on purpose.

        Without this the committed ledger would reload on the next cold start
        and undo the reset — the seeder only checks whether the store is
        empty, and after a reset it very much is.
        """
        return self.setting("seeded", "") == "done"

    # ── Merchant overrides ───────────────────────────────────────────────────
    @remembered
    def overrides(self) -> dict[str, str]:
        with self.conn() as c:
            rows = c.execute("SELECT merchant_key, category FROM merchant_overrides").fetchall()
        return {r["merchant_key"]: r["category"] for r in rows}

    def set_override(self, merchant: str, category: str, move_rows: bool = True) -> int:
        """Save the rule for a merchant and, unless `move_rows` is off, file
        its rows there. A row she set by hand or confirmed is hers: a rule
        never moves it. Quick sort's Yes passes move_rows=False and moves only
        the rows printed on the card."""
        from .categorize import is_generic_transfer_name
        if is_generic_transfer_name(merchant):
            return 0                    # a name every transfer shares is no rule (2026-10-23)
        key = merchant.strip().lower()
        with self.conn() as c:
            c.execute(
                """INSERT INTO merchant_overrides (merchant_key, category) VALUES (?, ?)
                   ON CONFLICT(merchant_key) DO UPDATE SET category = excluded.category""",
                (key, category),
            )
            # The same merchant under its stable Plaid id, so a differently
            # spelled row ("UBER *EATS PENDING") is caught too.
            entities = set()
            for r in c.execute("SELECT raw FROM transactions WHERE LOWER(merchant) = ?",
                               (key,)).fetchall():
                try:
                    eid = (json.loads(r["raw"] or "{}") or {}).get("merchant_entity_id")
                except (TypeError, ValueError):
                    eid = None
                if eid:
                    entities.add(eid)
            for eid in entities:
                c.execute(
                    """INSERT INTO merchant_overrides (merchant_key, category) VALUES (?, ?)
                       ON CONFLICT(merchant_key) DO UPDATE SET category = excluded.category""",
                    (f"entity:{eid}", category))
                if move_rows:
                    c.execute(
                        """UPDATE transactions SET category = ?, category_source = 'merchant_override'
                           WHERE raw LIKE ? AND category_source NOT IN ('user', 'range')
                             AND id NOT IN (SELECT txn_id FROM txn_confirmed)""",
                        (category, f'%"merchant_entity_id": "{eid}"%'))
            if not move_rows:
                return 1
            cur = c.execute(
                """UPDATE transactions SET category = ?, category_source = 'merchant_override'
                   WHERE LOWER(merchant) = ? AND category_source NOT IN ('user', 'range')
                     AND id NOT IN (SELECT txn_id FROM txn_confirmed)""",
                (category, key),
            )
            count = cur.rowcount
        # A rule is for its merchant's name only (2026-10-24), not names that
        # start the same. Money into a joint account from outside is hers to
        # answer, not a rule's (2026-10-23): the update above is put right.
        from .categorize import apply_categories, merchant_key
        txns = self.all_transactions()
        family = [t for t in txns if merchant_key(t.merchant) == key and t.joint and t.amount < 0
                  and not t.joint_from and t.category_source == "merchant_override"]
        before = {t.fingerprint: (t.category, t.category_source) for t in family}
        apply_categories(family, self.overrides())
        changed = {t.fingerprint: (t.category, t.category_source) for t in family
                   if (t.category, t.category_source) != before[t.fingerprint]}
        if changed:
            self.write_categories(changed)
        # Money that moved between her own accounts stays a transfer whatever
        # its name (2026-11-25): the match takes back what the rule shouldn't have.
        from .transfers import apply_transfer_matches
        moved = {t.fingerprint for t in txns if t.category_source == "merchant_override"
                 and (t.merchant or "").strip().lower() == key}
        apply_transfer_matches(self)
        back = sum(1 for t in self.all_transactions()
                   if t.fingerprint in moved and t.category_source != "merchant_override")
        return max(count + len(changed) - back, 0)

    def restore_override(self, key: str, category: str | None) -> None:
        """Put one rule back as it was — by its stored key, rows untouched.
        For Undo, which restores the rows itself."""
        with self.conn() as c:
            c.execute("DELETE FROM merchant_overrides WHERE merchant_key = ?", (key,))
            if category:
                c.execute("INSERT INTO merchant_overrides (merchant_key, category) "
                          "VALUES (?, ?)", (key, category))

    def clear_override(self, merchant: str) -> None:
        key = merchant.strip().lower()
        with self.conn() as c:
            c.execute("DELETE FROM merchant_overrides WHERE merchant_key = ?", (key,))
            for r in c.execute("SELECT raw FROM transactions WHERE LOWER(merchant) = ?",
                               (key,)).fetchall():
                try:
                    eid = (json.loads(r["raw"] or "{}") or {}).get("merchant_entity_id")
                except (TypeError, ValueError):
                    eid = None
                if eid:
                    c.execute("DELETE FROM merchant_overrides WHERE merchant_key = ?",
                              (f"entity:{eid}",))

    # ── Budgets ──────────────────────────────────────────────────────────────
    def budgets(self) -> dict[str, float]:
        with self.conn() as c:
            rows = c.execute("SELECT category, monthly FROM budgets").fetchall()
        return {r["category"]: r["monthly"] for r in rows}

    def category_groups(self) -> dict[str, str]:
        """Category -> the budget line it is folded into. Absent = its own.
        Read-only since Profile › Categories went (C1); see finance/groups.py."""
        with self.conn() as c:
            rows = c.execute(
                "SELECT category, parent FROM category_groups").fetchall()
        return {r["category"]: r["parent"] for r in rows}

    def set_budget(self, category: str, monthly: float) -> None:
        with self.conn() as c:
            if monthly is None or monthly <= 0:
                c.execute("DELETE FROM budgets WHERE category = ?", (category,))
            else:
                c.execute(
                    """INSERT INTO budgets (category, monthly) VALUES (?, ?)
                       ON CONFLICT(category) DO UPDATE SET monthly = excluded.monthly""",
                    (category, float(monthly)),
                )

    # ── Import log ───────────────────────────────────────────────────────────
    def log_import(self, filename: str, result, imported: int, duplicates: int) -> None:
        with self.conn() as c:
            c.execute(
                """INSERT INTO imports
                   (filename, format_key, format_label, account_id, account_name,
                    imported, duplicates, skipped)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (filename, result.format_key, result.format_label, result.account_id,
                 result.account_name, imported, duplicates, result.skipped_rows),
            )

    def imports_by_account(self) -> dict[str, dict]:
        """The latest import of each account: the file it came from and the
        format it was read as."""
        with self.conn() as c:
            rows = c.execute(
                "SELECT account_id, filename, format_label FROM imports "
                "ORDER BY id").fetchall()
        return {r["account_id"]: {"filename": r["filename"] or "",
                                  "format_label": r["format_label"] or ""}
                for r in rows if r["account_id"]}

    # ── Settings ─────────────────────────────────────────────────────────────
    # ── Fixed monthly commitments ────────────────────────────────────────

    def fixed_costs(self) -> list:
        from .money_plan import FixedCost
        with self.conn() as c:
            rows = c.execute(
                "SELECT id, name, amount, category FROM fixed_costs"
                " ORDER BY amount DESC").fetchall()
        return [FixedCost(id=r["id"], name=r["name"], amount=float(r["amount"]),
                          category=r["category"] or "Other") for r in rows]

    def add_fixed_cost(self, name: str, amount: float,
                       category: str = "Other") -> int:
        sql = "INSERT INTO fixed_costs (name, amount, category) VALUES (?, ?, ?)"
        args = (name.strip(), float(amount), category)
        with self.conn() as c:
            # Postgres has no lastrowid, and RETURNING needs SQLite 3.35 or
            # newer — this stays a local-first app — so the two are split.
            if self.is_postgres:
                return c.execute(sql + " RETURNING id", args).fetchone()["id"]
            return c.execute(sql, args).lastrowid

    def update_fixed_cost(self, cost_id: int, name: str, amount: float,
                          category: str = "Other") -> bool:
        with self.conn() as c:
            cur = c.execute(
                "UPDATE fixed_costs SET name = ?, amount = ?, category = ?"
                " WHERE id = ?", (name, float(amount), category, cost_id))
            return bool(cur.rowcount and cur.rowcount > 0)

    def delete_fixed_cost(self, cost_id: int) -> bool:
        with self.conn() as c:
            cur = c.execute("DELETE FROM fixed_costs WHERE id = ?", (cost_id,))
            return bool(cur.rowcount and cur.rowcount > 0)

    # ── CoastFIRE ─────────────────────────────────────────────────────────
    # What you typed into the retirement calculator. It changes nothing else.

    def coastfire(self) -> dict | None:
        raw = self.setting("coastfire")
        if not raw:
            return None
        try:
            return json.loads(raw)
        except (TypeError, ValueError):
            return None

    def save_coastfire(self, inputs: dict) -> None:
        self.set_setting("coastfire", json.dumps(inputs))

    def clear_coastfire(self) -> bool:
        with self.conn() as c:
            cur = c.execute("DELETE FROM settings WHERE key = 'coastfire'")
            return bool(cur.rowcount and cur.rowcount > 0)

    def setting(self, key: str, default=None):
        """One setting. Within a request the table is read once and kept
        until something is written (2026-11-19): Home read twenty-odd keys,
        one statement each."""
        settings = self._settings()
        if settings is not None:
            return settings.get(key, default)
        with self.conn() as c:
            row = c.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def _settings(self) -> dict | None:
        try:
            from flask import g, has_request_context
        except ImportError:                                       # pragma: no cover
            return None
        if not has_request_context():
            return None
        cache = g.setdefault("_settings", {})
        key = (self.path, self.url, self.schema)
        seq = settings_seq()
        hit = cache.get(key)
        if hit is None or hit[0] != seq:
            with self.conn() as c:
                rows = c.execute("SELECT key, value FROM settings").fetchall()
            hit = (seq, {r["key"]: r["value"] for r in rows})
            cache[key] = hit
        return hit[1]

    def set_setting(self, key: str, value) -> None:
        with self.conn() as c:
            c.execute(
                """INSERT INTO settings (key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (key, str(value)),
            )

    def float_setting(self, key: str, default: float = 0.0) -> float:
        try:
            return float(self.setting(key, default))
        except (TypeError, ValueError):
            return default

    # ── Piggy banks ──────────────────────────────────────────────────────────
    # The arithmetic lives in finance/piggy.py; this only stores the decisions.

    @remembered
    def piggy_banks(self) -> list:
        from .piggy import Bank
        with self.conn() as c:
            rows = c.execute(
                "SELECT id, name, target, cadence, target_date, start_month, "
                "opening, note FROM piggy_banks ORDER BY name").fetchall()
        return [Bank(id=r["id"], name=r["name"], target=r["target"],
                     cadence=r["cadence"], target_date=r["target_date"],
                     start_month=r["start_month"], opening=r["opening"],
                     note=r["note"] or "") for r in rows]

    def piggy_bank(self, bank_id: int):
        return next((b for b in self.piggy_banks() if b.id == bank_id), None)

    def add_piggy_bank(self, name: str, target: float, cadence: str,
                       target_date: str | None, start_month: str,
                       opening: float = 0.0, note: str = "") -> int:
        with self.conn() as c:
            c.execute(
                """INSERT INTO piggy_banks
                       (name, target, cadence, target_date, start_month, opening, note)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (name.strip(), float(target), cadence, target_date,
                 start_month, float(opening), note.strip()),
            )
            row = c.execute("SELECT id FROM piggy_banks WHERE name = ?",
                            (name.strip(),)).fetchone()
            return row["id"]

    def update_piggy_bank(self, bank_id: int, name: str, target: float,
                          cadence: str, target_date: str | None,
                          opening: float = 0.0, note: str = "") -> bool:
        """Change a bank's terms, keeping the month it started.

        The start month is deliberately not editable here: it is what the
        accrued balance is measured from, and letting it move would rewrite
        how much the bank is supposed to hold today.
        """
        with self.conn() as c:
            cur = c.execute(
                """UPDATE piggy_banks
                      SET name = ?, target = ?, cadence = ?, target_date = ?,
                          opening = ?, note = ?
                    WHERE id = ?""",
                (name.strip(), float(target), cadence, target_date,
                 float(opening), note.strip(), bank_id),
            )
            return cur.rowcount > 0

    def delete_piggy_bank(self, bank_id: int) -> bool:
        """Remove a bank, releasing whatever was charged to it.

        The allocations go with it, which puts that spending back into the
        months it happened in. That is the honest outcome — the money was
        always spent — but it does change past months, so the UI says so
        before asking.
        """
        with self.conn() as c:
            c.execute("DELETE FROM piggy_allocations WHERE bank_id = ?", (bank_id,))
            c.execute("DELETE FROM piggy_draws WHERE bank_id = ?", (bank_id,))
            c.execute("DELETE FROM piggy_bank_categories WHERE bank_id = ?",
                      (bank_id,))
            cur = c.execute("DELETE FROM piggy_banks WHERE id = ?", (bank_id,))
            return cur.rowcount > 0

    # ── Allocations: spending charged to a bank rather than to its month ──────

    def allocations(self) -> dict[str, int]:
        """Transaction id → bank id, for every charge a bank pays — allocated
        by hand or paid automatically because the bank owns its category."""
        with self.conn() as c:
            rows = c.execute(f"SELECT txn_id, bank_id FROM {_CHARGES} a").fetchall()
        return {r["txn_id"]: r["bank_id"] for r in rows}

    def allocate(self, txn_id: str, bank_id: int, amount: float) -> None:
        """Charge `amount` of this transaction to a bank.

        `amount` is never more than the charge itself. Charging it by hand
        also withdraws an earlier "count as everyday" — the latest decision
        about a charge is the one that stands.
        """
        with self.conn() as c:
            c.execute(
                """INSERT INTO piggy_allocations (txn_id, bank_id, amount)
                   VALUES (?, ?, ?)
                   ON CONFLICT(txn_id) DO UPDATE SET bank_id = excluded.bank_id,
                                                     amount = excluded.amount""",
                (txn_id, bank_id, round(float(amount), 2)),
            )
            c.execute("DELETE FROM piggy_optouts WHERE txn_id = ?", (txn_id,))

    def unallocate(self, txn_id: str) -> bool:
        """Put a charge back in the month it fell in.

        Removing the allocation is not enough for a charge in a category a
        bank owns: the bank would pick it straight back up. So that case is
        recorded as an opt-out — "count this one as everyday".
        """
        with self.conn() as c:
            cur = c.execute("DELETE FROM piggy_allocations WHERE txn_id = ?", (txn_id,))
            removed = cur.rowcount > 0
            still = c.execute(f"SELECT 1 FROM {_CHARGES} a WHERE a.txn_id = ?",
                              (txn_id,)).fetchone()
            if still:
                c.execute("INSERT OR IGNORE INTO piggy_optouts (txn_id) VALUES (?)",
                          (txn_id,))
                removed = True
            return removed

    # ── What each bank pays for ───────────────────────────────────────────────

    def bank_categories(self) -> dict[int, list[str]]:
        """Bank id → the categories it pays for, alphabetically."""
        with self.conn() as c:
            rows = c.execute(
                """SELECT bc.category AS category, bc.bank_id AS bank_id
                     FROM piggy_bank_categories bc
                     JOIN piggy_banks b ON b.id = bc.bank_id
                    ORDER BY bc.category""").fetchall()
        out: dict[int, list[str]] = {}
        for r in rows:
            out.setdefault(r["bank_id"], []).append(r["category"])
        return out

    def bank_funded_categories(self) -> set[str]:
        """Every category some bank pays for — out of the budget split and the
        weekly number, because the bank pays for it instead."""
        return {c for cats in self.bank_categories().values() for c in cats}

    def set_bank_categories(self, bank_id: int, categories) -> None:
        """Make `categories` exactly what this bank pays for.

        A budget line for a category the bank now owns is removed, since the
        bank pays for it; the caller has already checked that no other bank
        owns any of them.
        """
        wanted = sorted({c.strip() for c in categories if c and c.strip()})
        with self.conn() as c:
            c.execute("DELETE FROM piggy_bank_categories WHERE bank_id = ?",
                      (bank_id,))
            for category in wanted:
                c.execute(
                    "INSERT INTO piggy_bank_categories (category, bank_id) "
                    "VALUES (?, ?)", (category, bank_id))
                c.execute("DELETE FROM budgets WHERE category = ?", (category,))

    def bank_charges_by_month(self) -> dict[int, dict[str, float]]:
        """Bank id → month → what came out of it that month.

        The per-month breakdown rather than a total, because a bank's
        contribution now depends on *when* it was spent: a trip charged in
        January is repaid over the months since, and one charged yesterday is
        not. See `piggy.status`.
        """
        out: dict[int, dict[str, float]] = {}
        with self.conn() as c:
            rows = c.execute(
                f"""SELECT a.bank_id AS bank_id,
                          SUBSTR(t.date, 1, 7) AS month,
                          COALESCE(SUM(a.charged), 0) AS total
                     FROM {_CHARGES} a
                     JOIN transactions t ON t.id = a.txn_id
                    GROUP BY a.bank_id, SUBSTR(t.date, 1, 7)""").fetchall()
            for r in rows:
                out.setdefault(r["bank_id"], {})[r["month"]] = round(r["total"], 2)

            drawn = c.execute(
                "SELECT bank_id, month, COALESCE(SUM(amount), 0) AS total "
                "FROM piggy_draws GROUP BY bank_id, month").fetchall()
            for r in drawn:
                months = out.setdefault(r["bank_id"], {})
                months[r["month"]] = round(months.get(r["month"], 0.0)
                                           + r["total"], 2)
        return out

    def charged_to_banks(self) -> dict[int, float]:
        """Bank id → everything taken out of it: allocated charges and draws.

        Joined against transactions rather than summing a stored total, so a
        charge that was deleted, refunded or recategorised stops counting
        without anything having to remember to adjust a balance.
        """
        totals: dict[int, float] = {}
        with self.conn() as c:
            rows = c.execute(
                f"""SELECT a.bank_id AS bank_id,
                          COALESCE(SUM(a.charged), 0) AS total
                     FROM {_CHARGES} a
                    GROUP BY a.bank_id""").fetchall()
            for r in rows:
                totals[r["bank_id"]] = round(r["total"], 2)

            drawn = c.execute(
                "SELECT bank_id, COALESCE(SUM(amount), 0) AS total "
                "FROM piggy_draws GROUP BY bank_id").fetchall()
            for r in drawn:
                totals[r["bank_id"]] = round(
                    totals.get(r["bank_id"], 0.0) + r["total"], 2)
        return totals

    def allocated_in(self, month: str) -> float:
        """What this month's spending charged to banks comes to."""
        with self.conn() as c:
            row = c.execute(
                f"""SELECT COALESCE(SUM(a.charged), 0) AS total
                     FROM {_CHARGES} a
                     JOIN transactions t ON t.id = a.txn_id
                    WHERE t.date LIKE ?""", (f"{month}-%",)).fetchone()
        return round(row["total"], 2)

    def delete_draw(self, draw_id: int) -> bool:
        """Undo a draw: the bank gets the money back, the month loses it."""
        with self.conn() as c:
            cur = c.execute("DELETE FROM piggy_draws WHERE id = ?", (draw_id,))
            return (cur.rowcount or 0) > 0

    def covered_in(self, month: str) -> float:
        with self.conn() as c:
            row = c.execute(
                "SELECT COALESCE(SUM(amount), 0) AS total FROM piggy_draws WHERE month = ?",
                (month,),
            ).fetchone()
        return round(row["total"], 2)

    def add_draw(self, bank_id: int, month: str, amount: float, note: str = "") -> int:
        """Record money moving between a bank and a month.

        Positive is the bank lending the month money; negative is the month
        putting money into the bank ("Add money" on a treasure chest), which
        that month's budget gives up.
        """
        with self.conn() as c:
            sql = "INSERT INTO piggy_draws (bank_id, month, amount, note) VALUES (?, ?, ?, ?)"
            args = (bank_id, month, round(float(amount), 2), note)
            # Postgres has no lastrowid (see add_fixed_cost).
            if self.is_postgres:
                return int(c.execute(sql + " RETURNING id", args).fetchone()["id"])
            return int(c.execute(sql, args).lastrowid)

    def draws(self, month: str | None = None) -> list[dict]:
        sql = ("SELECT d.id, d.bank_id, d.month, d.amount, d.note, d.created_at, b.name "
               "FROM piggy_draws d JOIN piggy_banks b ON b.id = d.bank_id")
        params = []
        if month:
            sql += " WHERE d.month = ?"
            params.append(month)
        sql += " ORDER BY d.id DESC"
        with self.conn() as c:
            return [dict(r) for r in c.execute(sql, params).fetchall()]

    # ── Dismissed insights ───────────────────────────────────────────────────
    # ── Plaid items ──────────────────────────────────────────────────────────
    # The access token is encrypted on the way in and decrypted on the way out,
    # so it exists in plaintext only inside a request that is about to use it.

    def plaid_items(self) -> list[dict]:
        """Linked institutions, without their tokens.

        Everything the UI needs to show a connection and nothing that could
        authenticate as one, so this is safe to serialise straight to JSON.
        """
        with self.conn() as c:
            rows = c.execute(
                """SELECT item_id, institution, cursor, last_synced, last_error,
                          error_code, created_at, logo
                   FROM plaid_items ORDER BY created_at"""
            ).fetchall()
        return [{**dict(r), "synced_before": bool(r["cursor"])} for r in rows]

    def plaid_token(self, item_id: str) -> str | None:
        from . import secrets_box
        with self.conn() as c:
            row = c.execute(
                "SELECT access_token FROM plaid_items WHERE item_id = ?", (item_id,)
            ).fetchone()
        return secrets_box.decrypt(row["access_token"]) if row else None

    def add_plaid_item(self, item_id: str, access_token: str,
                       institution: str = "") -> None:
        from . import secrets_box
        token = secrets_box.encrypt(access_token)
        with self.conn() as c:
            c.execute(
                """INSERT INTO plaid_items (item_id, access_token, institution)
                   VALUES (?,?,?)
                   ON CONFLICT(item_id) DO UPDATE SET
                       access_token = excluded.access_token,
                       institution  = excluded.institution""",
                (item_id, token, institution),
            )

    # ── Transfer destinations ────────────────────────────────────────────
    @remembered
    def destinations(self) -> dict[str, str]:
        with self.conn() as c:
            rows = c.execute("SELECT key, category FROM transfer_destinations").fetchall()
        return {r["key"]: r["category"] for r in rows}

    @remembered
    def destination_labels(self) -> dict[str, str]:
        with self.conn() as c:
            rows = c.execute("SELECT key, label FROM transfer_destinations").fetchall()
        return {r["key"]: r["label"] or "" for r in rows}

    def set_destination(self, key: str, category: str, label: str = "") -> None:
        with self.conn() as c:
            c.execute(
                """INSERT INTO transfer_destinations (key, label, category) VALUES (?, ?, ?)
                   ON CONFLICT(key) DO UPDATE SET category = excluded.category,
                                                  label = excluded.label""",
                (key, label, category))

    def clear_destination(self, key: str) -> bool:
        with self.conn() as c:
            cur = c.execute("DELETE FROM transfer_destinations WHERE key = ?", (key,))
            return (cur.rowcount or 0) > 0

    # ── Balances ─────────────────────────────────────────────────────────
    def set_balance(self, account_id: str, current, available, limit,
                    currency: str, day: str) -> None:
        def num(x):
            return None if x is None else round(float(x), 2)
        cur, avail, lim = num(current), num(available), num(limit)
        with self.conn() as c:
            c.execute(
                """INSERT INTO account_balance
                       (account_id, current, available, credit_limit, currency, as_of)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(account_id) DO UPDATE SET
                       current = excluded.current, available = excluded.available,
                       credit_limit = excluded.credit_limit,
                       currency = excluded.currency, as_of = excluded.as_of""",
                (account_id, cur, avail, lim, currency or "", day))
            if cur is not None:
                c.execute(
                    """INSERT INTO account_balance_days (account_id, day, current)
                       VALUES (?, ?, ?)
                       ON CONFLICT(account_id, day) DO UPDATE SET current = excluded.current""",
                    (account_id, day, cur))

    def balances(self) -> dict[str, dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM account_balance").fetchall()
        return {r["account_id"]: {"current": r["current"], "available": r["available"],
                                  "limit": r["credit_limit"], "currency": r["currency"],
                                  "as_of": r["as_of"]} for r in rows}

    def first_balances(self) -> dict[str, dict]:
        """Each account's first reading: what it held when Pearl first synced
        it. A card's is its before-Pearl balance (THL-9 D3)."""
        with self.conn() as c:
            rows = c.execute(
                """SELECT d.account_id, d.day, d.current FROM account_balance_days d
                    WHERE d.current IS NOT NULL AND d.day = (
                          SELECT MIN(day) FROM account_balance_days
                           WHERE account_id = d.account_id AND current IS NOT NULL)"""
            ).fetchall()
        return {r["account_id"]: {"day": r["day"], "current": r["current"]} for r in rows}

    # ── Joint accounts ───────────────────────────────────────────────────
    @remembered
    def joint_accounts(self) -> dict[str, str]:
        with self.conn() as c:
            rows = c.execute("SELECT account_id, label FROM joint_accounts").fetchall()
        return {r["account_id"]: r["label"] for r in rows}

    def set_joint(self, account_id: str, label: str | None) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM joint_accounts WHERE account_id = ?", (account_id,))
            if label:
                c.execute("INSERT INTO joint_accounts (account_id, label) VALUES (?, ?)",
                          (account_id, label))

    def joint_people(self) -> dict[str, list[str]]:
        """{account_id: the people she shares it with}, for joint accounts."""
        with self.conn() as c:
            rows = c.execute("SELECT account_id, people FROM joint_accounts").fetchall()
        return {r["account_id"]: _people(r["people"]) for r in rows}

    def set_joint_people(self, account_id: str, people: list[str]) -> None:
        """Who a joint account is shared with. Marks it joint if it wasn't
        (no set share: the money in decides, finance/joint.py); its label
        becomes their names."""
        label = _people_label(people) or "Joint"
        with self.conn() as c:
            cur = c.execute("UPDATE joint_accounts SET people = ?, label = ? WHERE account_id = ?",
                            (json.dumps(people), label, account_id))
            if not cur.rowcount or cur.rowcount <= 0:
                c.execute("INSERT INTO joint_accounts (account_id, label, people) VALUES (?, ?, ?)",
                          (account_id, label, json.dumps(people)))

    def joint_shares(self) -> dict[str, float | None]:
        """Her share of each joint account, in percent; None where unset."""
        with self.conn() as c:
            rows = c.execute("SELECT account_id, share FROM joint_accounts").fetchall()
        return {r["account_id"]: (None if r["share"] is None else float(r["share"]))
                for r in rows}

    def set_joint_share(self, account_id: str, share: float | None,
                        label: str = "Joint") -> None:
        """Mark an account joint with her share in percent (AM-04), or not
        joint at all with None. Keeps the label it already had."""
        with self.conn() as c:
            if share is None:
                c.execute("DELETE FROM joint_accounts WHERE account_id = ?", (account_id,))
                return
            cur = c.execute("UPDATE joint_accounts SET share = ? WHERE account_id = ?",
                            (float(share), account_id))
            if not cur.rowcount or cur.rowcount <= 0:
                c.execute("INSERT INTO joint_accounts (account_id, label, share) "
                          "VALUES (?, ?, ?)", (account_id, label, float(share)))

    def clear_joint_share(self, account_id: str, label: str = "Joint") -> None:
        """Joint, with the share worked out from deposits (AM-08): no fixed
        share, the account still joint."""
        with self.conn() as c:
            cur = c.execute("UPDATE joint_accounts SET share = NULL WHERE account_id = ?",
                            (account_id,))
            if not cur.rowcount or cur.rowcount <= 0:
                c.execute("INSERT INTO joint_accounts (account_id, label) VALUES (?, ?)",
                          (account_id, label))

    # ── How each account counts (AM-02 to AM-07) ─────────────────────────
    @remembered
    def account_settings(self) -> dict[str, dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM account_settings").fetchall()
        return {r["account_id"]: {"counted": bool(r["counted"]),
                                  "nickname": r["nickname"] or "",
                                  "removed": bool(r["removed"])} for r in rows}

    def account_nicknames(self) -> dict[str, str]:
        """{account_id: her name for it}, for the accounts she named."""
        return {aid: s["nickname"] for aid, s in self.account_settings().items()
                if s["nickname"]}

    def set_account_setting(self, account_id: str, **fields) -> None:
        """Change `counted`, `nickname` or `removed` for one account."""
        allowed = {"counted", "nickname", "removed"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        if not fields:
            return
        values = {k: (int(bool(v)) if k != "nickname" else (v or None))
                  for k, v in fields.items()}
        with self.conn() as c:
            exists = c.execute("SELECT 1 FROM account_settings WHERE account_id = ?",
                               (account_id,)).fetchone()
            if not exists:
                c.execute("INSERT INTO account_settings (account_id) VALUES (?)",
                          (account_id,))
            sets = ", ".join(f"{k} = ?" for k in values)
            c.execute(f"UPDATE account_settings SET {sets} WHERE account_id = ?",
                      (*values.values(), account_id))

    @remembered
    def not_counted(self) -> set[str]:
        """Accounts whose rows and balance stay out of her budget."""
        with self.conn() as c:
            rows = c.execute("SELECT account_id FROM account_settings "
                             "WHERE counted = 0").fetchall()
        return {r["account_id"] for r in rows}

    # ── Balances added by hand (AM-05, AM-06) ────────────────────────────
    MANUAL_KINDS = ("chequing", "savings", "investment", "credit")

    @remembered
    def manual_accounts(self) -> list[dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM manual_accounts ORDER BY id").fetchall()
        return [{"id": int(r["id"]), "account_id": f"hand:{int(r['id'])}",
                 "name": r["name"], "kind": r["kind"],
                 "balance": round(float(r["balance"]), 2),
                 "updated_on": r["updated_on"], "counted": bool(r["counted"]),
                 # The last four digits, so transfers naming it are Saved.
                 "last4": (dict(r).get("last4") or "")}
                for r in rows]

    def manual_account(self, account_id: str) -> dict | None:
        return next((a for a in self.manual_accounts() if a["account_id"] == account_id),
                    None)

    def add_manual_account(self, name: str, kind: str, balance: float,
                           updated_on: str, last4: str = "") -> str:
        with self.conn() as c:
            c.execute("INSERT INTO manual_accounts (name, kind, balance, updated_on, last4) "
                      "VALUES (?, ?, ?, ?, ?)", (name, kind, round(float(balance), 2),
                                                 updated_on, last4 or None))
            new = c.execute("SELECT MAX(id) AS id FROM manual_accounts").fetchone()["id"]
        return f"hand:{int(new)}"

    def update_manual_account(self, account_id: str, **fields) -> bool:
        allowed = {"name", "balance", "updated_on", "counted", "kind", "last4"}
        fields = {k: v for k, v in fields.items() if k in allowed}
        try:
            mid = int(str(account_id).split(":", 1)[1])
        except (IndexError, ValueError):
            return False
        if not fields:
            return self.manual_account(account_id) is not None
        if "counted" in fields:
            fields["counted"] = int(bool(fields["counted"]))
        sets = ", ".join(f"{k} = ?" for k in fields)
        with self.conn() as c:
            cur = c.execute(f"UPDATE manual_accounts SET {sets} WHERE id = ?",
                            (*fields.values(), mid))
            return (cur.rowcount or 0) > 0

    def delete_manual_account(self, account_id: str) -> bool:
        try:
            mid = int(str(account_id).split(":", 1)[1])
        except (IndexError, ValueError):
            return False
        with self.conn() as c:
            cur = c.execute("DELETE FROM manual_accounts WHERE id = ?", (mid,))
            return (cur.rowcount or 0) > 0

    # ── Saved sorting rules (S-03) ───────────────────────────────────────
    def delete_override(self, key: str) -> bool:
        """Forget one merchant rule without touching the rows it sorted: they
        are kept as sorted by her, so nothing already sorted changes."""
        key = key.strip().lower()
        with self.conn() as c:
            found = c.execute("SELECT 1 FROM merchant_overrides WHERE merchant_key = ?",
                              (key,)).fetchone()
            if not found:
                return False
            c.execute("UPDATE transactions SET category_source = 'user' "
                      "WHERE LOWER(merchant) = ? AND category_source = 'merchant_override'",
                      (key,))
        rows_raw = []
        with self.conn() as c:
            rows_raw = c.execute("SELECT raw FROM transactions WHERE LOWER(merchant) = ?",
                                 (key,)).fetchall()
            c.execute("DELETE FROM merchant_overrides WHERE merchant_key = ?", (key,))
            for r in rows_raw:
                try:
                    eid = (json.loads(r["raw"] or "{}") or {}).get("merchant_entity_id")
                except (TypeError, ValueError):
                    eid = None
                if eid:
                    c.execute("DELETE FROM merchant_overrides WHERE merchant_key = ?",
                              (f"entity:{eid}",))
                    c.execute("UPDATE transactions SET category_source = 'user' "
                              "WHERE raw LIKE ? AND category_source = 'merchant_override'",
                              (f'%"merchant_entity_id": "{eid}"%',))
        return True

    def joint_paybacks(self) -> dict[str, dict]:
        """Paybacks 2: {joint money out id: {inflow, person, was}} for money
        out of a joint account that was the other owner paying her back."""
        with self.conn() as c:
            rows = c.execute("SELECT txn_id, inflow_id, person, was FROM txn_joint_paybacks").fetchall()
        return {r["txn_id"]: {"inflow": r["inflow_id"], "person": r["person"],
                              "was": None if r["was"] is None else float(r["was"])} for r in rows}

    def set_joint_payback(self, txn_id: str, was: dict | None) -> None:
        """Paybacks 2: note (or with None, forget) that joint money out
        `txn_id` paid her back: {inflow, person, was}."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_joint_paybacks WHERE txn_id = ?", (txn_id,))
            if was:
                c.execute("INSERT INTO txn_joint_paybacks (txn_id, inflow_id, person, was) VALUES (?, ?, ?, ?)",
                          (txn_id, str(was["inflow"]), str(was["person"]),
                           None if was.get("was") is None else float(was["was"])))

    def set_joint_deposit(self, txn_id: str, who: str | None,
                          person: str | None = None) -> None:
        """Who put this money into a joint account: "me", "them" (and which
        of the people she shares it with, `person`), or None to ask again."""
        with self.conn() as c:
            c.execute("DELETE FROM joint_deposits WHERE txn_id = ?", (txn_id,))
            if who:
                c.execute("INSERT INTO joint_deposits (txn_id, who, person) VALUES (?, ?, ?)",
                          (txn_id, who, person or None))

    @remembered
    def transfer_links(self) -> dict[str, str]:
        """txn id → link id, for the rows she linked as one movement of money
        (2026-11-22). A link is two rows or more."""
        with self.conn() as c:
            rows = c.execute("SELECT txn_id, link_id FROM transfer_links").fetchall()
        return {r["txn_id"]: r["link_id"] for r in rows}

    def link_transfers(self, ids: list[str]) -> str | None:
        """Make `ids` one link, taking each out of any link it was in first;
        a link left with one row is dropped. Returns the new link's id."""
        import uuid
        ids = list(dict.fromkeys(ids))
        with self.conn() as c:
            self._unlink_rows(c, ids)
            if len(ids) < 2:
                return None
            link_id = uuid.uuid4().hex[:12]
            c.executemany("INSERT INTO transfer_links (txn_id, link_id) VALUES (?, ?)",
                          [(i, link_id) for i in ids])
        return link_id

    def unlink_transfer(self, txn_id: str) -> None:
        """Take one row out of its link."""
        with self.conn() as c:
            self._unlink_rows(c, [txn_id])

    @staticmethod
    def _unlink_rows(c, ids: list[str]) -> None:
        for i in ids:
            c.execute("DELETE FROM transfer_links WHERE txn_id = ?", (i,))
        # A link needs two rows.
        c.execute("""DELETE FROM transfer_links WHERE link_id IN (
                         SELECT link_id FROM transfer_links GROUP BY link_id HAVING COUNT(*) < 2)""")

    def set_unpaired(self, txn_id: str, on: bool) -> None:
        """A leg she took apart from its transfer line (2026-11-22), or not."""
        with self.conn() as c:
            c.execute("DELETE FROM transfer_unpaired WHERE txn_id = ?", (txn_id,))
            if on:
                c.execute("INSERT INTO transfer_unpaired (txn_id) VALUES (?)", (txn_id,))

    def restore_transfer_links(self, was: dict[str, str | None]) -> None:
        """Undo: each row back in the link it was in, or in none."""
        with self.conn() as c:
            for tid, link_id in was.items():
                c.execute("DELETE FROM transfer_links WHERE txn_id = ?", (tid,))
                if link_id:
                    c.execute("INSERT INTO transfer_links (txn_id, link_id) VALUES (?, ?)", (tid, link_id))

    def set_party(self, txn_id: str, name: str | None) -> None:
        """Who an e-Transfer was from or to, or None for the bank's name."""
        with self.conn() as c:
            c.execute("DELETE FROM txn_party WHERE txn_id = ?", (txn_id,))
            if name:
                c.execute("INSERT INTO txn_party (txn_id, name) VALUES (?, ?)", (txn_id, name))

    def set_joint_deposit_rule(self, account_id: str, sender: str, who: str | None,
                               person: str | None = None) -> None:
        """Every deposit from this sender into this joint account."""
        key = (sender or "").strip().lower()
        if not key:
            return
        with self.conn() as c:
            c.execute("DELETE FROM joint_deposit_rules WHERE account_id = ? AND sender_key = ?",
                      (account_id, key))
            if who:
                c.execute("INSERT INTO joint_deposit_rules (account_id, sender_key, who, person) "
                          "VALUES (?, ?, ?, ?)", (account_id, key, who, person or None))

    # ── Regular pay rules (2026-10-28) ─────────────────────────────────────
    @remembered
    def pay_rules(self) -> dict[str, str]:
        """{payer key: the payer's name}."""
        with self.conn() as c:
            rows = c.execute("SELECT payer_key, name FROM pay_rules ORDER BY name").fetchall()
        return {r["payer_key"]: r["name"] for r in rows}

    def set_pay_rule(self, key: str, name: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM pay_rules WHERE payer_key = ?", (key,))
            c.execute("INSERT INTO pay_rules (payer_key, name) VALUES (?, ?)", (key, name[:80]))

    def delete_pay_rule(self, key: str) -> bool:
        with self.conn() as c:
            cur = c.execute("DELETE FROM pay_rules WHERE payer_key = ?", (key,))
            return (cur.rowcount or 0) > 0

    @remembered
    def recurring_transfers(self) -> list[dict]:
        with self.conn() as c:
            rows = c.execute("SELECT * FROM recurring_transfers ORDER BY amount DESC").fetchall()
        return [dict(r) for r in rows]

    def set_recurring_transfer(self, rule: dict) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM recurring_transfers WHERE id = ?", (rule["id"],))
            c.execute("INSERT INTO recurring_transfers (id, account_id, amount, cadence, anchor, "
                      "dest_key, label, category) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                      (rule["id"], rule["account_id"], round(float(rule["amount"]), 2),
                       rule["cadence"], rule["anchor"], rule.get("dest_key"),
                       rule.get("label") or "", rule["category"]))

    def delete_recurring_transfer(self, rule_id: str) -> bool:
        with self.conn() as c:
            cur = c.execute("DELETE FROM recurring_transfers WHERE id = ?", (rule_id,))
            return (cur.rowcount or 0) > 0

    def set_joint_mine(self, merchant: str, on: bool) -> None:
        key = merchant.strip().lower()
        with self.conn() as c:
            c.execute("DELETE FROM joint_mine WHERE merchant_key = ?", (key,))
            if on:
                c.execute("INSERT INTO joint_mine (merchant_key) VALUES (?)", (key,))
                # Always all hers ends always splitting it.
                c.execute("DELETE FROM joint_split_rules WHERE merchant_key = ?", (key,))

    def set_joint_split(self, account_id: str, merchant: str, pct: float | None) -> None:
        """Split every charge from this name on this joint account, `pct` of
        each hers; None stops. Splitting it ends "always all mine"."""
        key = (merchant or "").strip().lower()
        if not key:
            return
        with self.conn() as c:
            c.execute("DELETE FROM joint_split_rules WHERE account_id = ? AND merchant_key = ?",
                      (account_id, key))
            if pct is not None:
                c.execute("INSERT INTO joint_split_rules (account_id, merchant_key, pct) "
                          "VALUES (?, ?, ?)", (account_id, key, round(float(pct), 4)))
                c.execute("DELETE FROM joint_mine WHERE merchant_key = ?", (key,))

    def write_categories(self, changes: dict[str, tuple[str, str]]) -> None:
        """Write (category, source) for these rows, your own choices included —
        for undoing one, which is the only time that is right."""
        with self.conn() as c:
            for txn_id, (category, source) in changes.items():
                c.execute("UPDATE transactions SET category = ?, category_source = ? "
                          "WHERE id = ?", (category, source, txn_id))

    def row_ids_for_accounts(self, account_ids: list[str]) -> set[str]:
        if not account_ids:
            return set()
        marks = ",".join("?" * len(account_ids))
        with self.conn() as c:
            rows = c.execute(f"SELECT id FROM transactions WHERE account_id IN ({marks})",
                             list(account_ids)).fetchall()
        return {r["id"] for r in rows}

    def merge_plaid_details(self, details: dict[str, dict]) -> int:
        """Fill in Plaid fields on rows already stored (2026-10-22), keyed by
        Plaid's transaction id: only the keys given, only when Plaid has a
        value, and nothing else on the row — not its category, amount or
        anything she decided. Returns how many rows gained something."""
        if not details:
            return 0
        changed = 0
        with self.conn() as c:
            rows = c.execute("SELECT id, raw FROM transactions WHERE source = 'plaid'").fetchall()
            for r in rows:
                raw = json.loads(r["raw"] or "{}") or {}
                extra = details.get(raw.get("plaid_id") or "")
                if not extra:
                    continue
                merged = {**raw, **{k: v for k, v in extra.items() if v}}
                if merged != raw:
                    c.execute("UPDATE transactions SET raw = ? WHERE id = ?",
                              (json.dumps(merged), r["id"]))
                    changed += 1
        return changed

    def has_plaid_rows(self) -> bool:
        with self.conn() as c:
            return c.execute("SELECT 1 FROM transactions WHERE source = 'plaid' "
                             "LIMIT 1").fetchone() is not None

    def reconcile_plaid(self, returned: dict[str, tuple[set[str], str]]) -> int:
        """After a full sync, drop stored Plaid rows Plaid no longer has.

        `returned` is, per account, every transaction id the full sync
        delivered and the earliest date among them. A stored row on that
        account, dated within that range, whose id was not delivered no longer
        exists at the bank — in practice a pending charge that posted while the
        sync was being started over, which never reports the removal. Rows
        before the range are older than what Plaid sends and are kept.
        """
        if not returned:
            return 0
        stale: set[str] = set()
        with self.conn() as c:
            for account_id, (ids, earliest) in returned.items():
                rows = c.execute(
                    "SELECT id, date, raw FROM transactions "
                    "WHERE account_id = ? AND source = 'plaid' AND date >= ?",
                    (account_id, earliest)).fetchall()
                for r in rows:
                    try:
                        pid = (json.loads(r["raw"] or "{}") or {}).get("plaid_id")
                    except (ValueError, TypeError):
                        continue
                    if pid and pid not in ids:
                        stale.add(r["id"])
        return self.forget_rows(stale)

    def rewind_plaid_cursor(self, item_id: str) -> None:
        """Make the next sync fetch this bank's whole history again.

        For an account switched back on: its rows were dropped while it was
        off, and the cursor moved past them, so without this they would never
        arrive. Rows already stored are skipped on the way in.
        """
        with self.conn() as c:
            c.execute("UPDATE plaid_items SET cursor = NULL WHERE item_id = ?",
                      (item_id,))

    def set_plaid_cursor(self, item_id: str, cursor: str) -> None:
        with self.conn() as c:
            c.execute(
                """UPDATE plaid_items
                   SET cursor = ?, last_synced = ?, last_error = NULL, error_code = NULL
                   WHERE item_id = ?""",
                (cursor, _now(), item_id),
            )

    # ── A bank's whole history, in yet? (2026-11-19) ─────────────────────
    # After Start over or a new link, Plaid's first pulls can be a recent
    # slice: a new connection gets about the last month first and the rest
    # later, and one sync takes at most so many pages. Until every bank has
    # sent its whole history, what reads "new" against history (trips, a new
    # subscription, the pattern baseline) waits, for HISTORY_WAIT_DAYS at
    # most from when the bank was marked: a bank whose history Plaid never
    # reports as complete doesn't hold them back for good.
    # {item_id: day marked}; no key, nothing waiting.
    HISTORY_PENDING_KEY = "plaid_history_pending"
    HISTORY_WAIT_DAYS = 7

    def _history_marks(self) -> dict[str, str]:
        try:
            raw = json.loads(self.setting(self.HISTORY_PENDING_KEY) or "{}")
        except (TypeError, ValueError):
            return {}
        if not isinstance(raw, dict):
            return {}
        linked = {i["item_id"] for i in self.plaid_items()}
        return {k: str(v) for k, v in raw.items() if k in linked}

    def plaid_history_pending(self, today: str | None = None) -> list[str]:
        """Banks whose history is still coming in, marked in the last
        HISTORY_WAIT_DAYS."""
        from datetime import date as _date, timedelta as _td
        day = _date.fromisoformat(today) if today else _date.today()
        oldest = (day - _td(days=self.HISTORY_WAIT_DAYS)).isoformat()
        return sorted(k for k, v in self._history_marks().items() if v[:10] > oldest)

    def plaid_history_ready(self, today: str | None = None) -> bool:
        return not self.plaid_history_pending(today)

    def set_plaid_history_pending(self, item_id: str, pending: bool, today: str | None = None) -> None:
        from datetime import date as _date
        was = self._history_marks()
        now = dict(was)
        if pending:
            now[item_id] = today or _date.today().isoformat()
        else:
            now.pop(item_id, None)
        if now != was:
            self.set_setting(self.HISTORY_PENDING_KEY, json.dumps(now, sort_keys=True))

    def set_plaid_logo(self, item_id: str, logo: str) -> None:
        with self.conn() as c:
            c.execute("UPDATE plaid_items SET logo = ? WHERE item_id = ?", (logo or "", item_id))

    def set_plaid_error(self, item_id: str, message: str, code: str = "") -> None:
        with self.conn() as c:
            c.execute("UPDATE plaid_items SET last_error = ?, error_code = ? WHERE item_id = ?",
                      (message[:500], (code or "")[:64] or None, item_id))

    def delete_plaid_item(self, item_id: str) -> bool:
        with self.conn() as c:
            cur = c.execute("DELETE FROM plaid_items WHERE item_id = ?", (item_id,))
            return cur.rowcount > 0

    PENDING_KEY = "pending_answers"

    def keep_answers_for(self, posted: dict[str, str]) -> None:
        """A pending row is about to be replaced by its posted twin: remember
        which, by Plaid's ids ({posted plaid id: pending plaid id}), so what
        she said about the pending row moves to the posted one once it has
        arrived (gap 22). Matched only on Plaid's own ids."""
        if not posted:
            return
        keep = {}
        with self.conn() as c:
            for new_pid, old_pid in posted.items():
                row = c.execute("SELECT id FROM transactions WHERE raw LIKE ?",
                                (f'%"plaid_id": "{old_pid}"%',)).fetchone()
                if row:
                    keep[new_pid] = row["id"]
        if keep:
            waiting = json.loads(self.setting(self.PENDING_KEY) or "{}")
            waiting.update(keep)
            self.set_setting(self.PENDING_KEY, json.dumps(waiting))

    def move_pending_answers(self) -> int:
        """Answers waiting for a posted row that has now arrived move onto it."""
        waiting = json.loads(self.setting(self.PENDING_KEY) or "{}")
        if not waiting:
            return 0
        mapping, still = {}, {}
        with self.conn() as c:
            for new_pid, old_id in waiting.items():
                row = c.execute("SELECT id FROM transactions WHERE raw LIKE ?",
                                (f'%"plaid_id": "{new_pid}"%',)).fetchone()
                if row:
                    mapping[old_id] = row["id"]
                else:
                    still[new_pid] = old_id
        self.rekey_rows(mapping)
        self.set_setting(self.PENDING_KEY, json.dumps(still) if still else "")
        return len(mapping)

    def delete_transactions_from(self, plaid_ids: list[str]) -> int:
        """Remove rows Plaid has told us no longer exist.

        A pending charge that posts comes back as a removal plus an addition,
        so without this the ledger would keep the pending copy forever and
        count the purchase twice.
        """
        if not plaid_ids:
            return 0
        removed = 0
        with self.conn() as c:
            for pid in plaid_ids:
                cur = c.execute(
                    "DELETE FROM transactions WHERE raw LIKE ?",
                    (f'%"plaid_id": "{pid}"%',),
                )
                removed += cur.rowcount
        return removed

    def dismissed(self) -> set[str]:
        with self.conn() as c:
            rows = c.execute("SELECT insight_id FROM dismissed_insights").fetchall()
        return {r["insight_id"] for r in rows}

    def dismiss(self, insight_id: str) -> None:
        with self.conn() as c:
            c.execute("INSERT OR IGNORE INTO dismissed_insights (insight_id) VALUES (?)",
                      (insight_id,))

    def undismiss(self, insight_id: str) -> None:
        with self.conn() as c:
            c.execute("DELETE FROM dismissed_insights WHERE insight_id = ?", (insight_id,))

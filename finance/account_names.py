"""Short account names: the one place they are made (Your accounts v2,
AS-01 v2 1415:87857, note 1415:88764; THL-120, THL-300; THL-312, Pearl
redesign › G5-AccountsSignIn, G5-Reconnect, G5-SetupShort).

Her nickname if she set one. Otherwise the bank plus the product, without
"Account", "Card", "®" or "*": "American Express Cobalt® Card" at American
Express is "Amex Cobalt". "••last4" is added only when two accounts at the
same bank would otherwise read the same (THL-312).

Any bank is tidied, not only the ones Pearl knows (THL-312): " (Canada)"
and whatever follows " - " go, so "Wealthsimple (Canada) - StarConnect Plus"
is "Wealthsimple" and "American Express (Canada)" is "Amex". A product
loses a bank-ish word at its start too: "iTRADE-Cash" at Scotia iTRADE is
"Cash". Plaid's own institution name is never shown as it comes.

Each account in the overview carries three fields from here:

- `short_name`: what a row shows ("Amex Cobalt", "TD Cash Back Visa ••1203").
- `short_bank`: the bank on its own ("Scotia iTRADE"), which AS-01 groups the
  accounts it leaves out of the budget by ("Scotia iTRADE · 3 accounts").
- `short_product`: the name without the bank ("Group RRSP"), listed under
  that grouped row.
"""

from __future__ import annotations

import re

# A bank's everyday name, for the long names banks and Plaid use.
_BANKS = {
    "american express": "Amex",
    "scotiabank": "Scotia",
    "the bank of nova scotia": "Scotia",
    "bank of nova scotia": "Scotia",
    "td canada trust": "TD",
    "td bank": "TD",
    "the toronto-dominion bank": "TD",
    "royal bank of canada": "RBC",
    "rbc royal bank": "RBC",
    "bank of montreal": "BMO",
    "canadian imperial bank of commerce": "CIBC",
}

# " (Canada)", " (CA)": a country after the name says nothing here.
_PARENS = re.compile(r"\s*\([^)]*\)")
# "Wealthsimple - StarConnect Plus": the part after a spaced dash is the
# connection's or the product's, not the bank's.
_DASH_TAIL = re.compile(r"\s+[-–—]\s+.*$")
# Words a bank's name shares with plenty of products: never stripped from one.
_GENERIC = {"bank", "the", "of", "canada", "trust", "financial", "credit", "union", "and", "group"}

_DROP_WORDS = re.compile(r"\b(?:accounts?|(?<!credit )cards?)\b", re.I)
_DROP_MARKS = re.compile(r"[®™*]")
_SPACES = re.compile(r"\s+")
# "Credit Card" says what it is: it stays, as "Credit card" (G5-SetupShort),
# rather than becoming "Credit".
_CREDIT_CARD = re.compile(r"\bcredit\s+cards?\b", re.I)


def _tidy(text: str) -> str:
    text = _DROP_MARKS.sub("", text or "")
    text = _CREDIT_CARD.sub("Credit card", text)
    text = _DROP_WORDS.sub("", text)
    return _SPACES.sub(" ", text).strip(" -–—·,")


def _clean_bank(institution: str) -> str:
    """The institution without " (Canada)" or " - <anything>"."""
    name = _PARENS.sub("", institution or "")
    name = _DASH_TAIL.sub("", name)
    return _SPACES.sub(" ", name).strip(" -–—·,")


def short_bank(institution: str) -> str:
    """"American Express (Canada)" → "Amex"; "Wealthsimple (Canada) -
    StarConnect Plus" → "Wealthsimple"; "Scotiabank iTRADE" → "Scotia
    iTRADE". A bank it doesn't know keeps its tidied name."""
    name = _clean_bank(institution)
    if not name:
        # Nothing left once tidied: what came in, spaces tidied.
        return _SPACES.sub(" ", (institution or "")).strip()
    if name.lower() in _BANKS:
        return _BANKS[name.lower()]
    # A known bank's long name leading a longer one ("Scotiabank iTRADE").
    for long, short in sorted(_BANKS.items(), key=lambda kv: -len(kv[0])):
        if re.match(rf"{re.escape(long)}\b", name, re.I) and len(name) > len(long):
            return f"{short}{name[len(long):]}"
    return name


def _strip_lead(product: str, lead: str) -> str | None:
    """The product without `lead` at its start (whole words), or None."""
    if lead and re.match(rf"{re.escape(lead)}\b", product, re.I):
        return product[len(lead):].strip(" -–—·,")
    return None


def split_name(product_name: str, institution: str = "") -> tuple[str, str]:
    """(bank, product): the bank's short name and what's left of the
    product once the bank and the extra words are gone."""
    product = _tidy(product_name)
    bank = short_bank(institution)
    if bank:
        for lead in (institution.strip(), _clean_bank(institution), bank):
            rest = _strip_lead(product, lead)
            if rest is not None:
                return bank, _strip_bank_word(rest, bank)
        # A long bank name at the start of a product from another
        # institution's name ("Scotiabank Momentum" at "Scotia").
        for long, short in _BANKS.items():
            rest = _strip_lead(product, long)
            if rest is not None and short == bank:
                return bank, _strip_bank_word(rest, bank)
        return bank, _strip_bank_word(product, bank)
    # A statement or a balance added by hand: no bank but the name's own.
    for long, short in _BANKS.items():
        rest = _strip_lead(product, long)
        if rest is not None:
            return short, rest
    return "", product


def _strip_bank_word(product: str, bank: str) -> str:
    """"iTRADE-Cash" at "Scotia iTRADE" → "Cash": a word of the bank's name
    at the product's start goes, when something is left (THL-312)."""
    for word in bank.split():
        if len(word) < 2 or word.lower() in _GENERIC:
            continue
        rest = _strip_lead(product, word)
        if rest:
            return rest
    return product


def short_name(product_name: str, institution: str = "", nickname: str = "") -> str:
    if (nickname or "").strip():
        return nickname.strip()
    bank, product = split_name(product_name, institution)
    return " ".join(p for p in (bank, product) if p) or (product_name or "").strip() or "Account"


def add_short_names(rows: list[dict]) -> list[dict]:
    """Set `short_name`, `short_bank` and `short_product` on each account
    row (`bank_name` is its name without the mask, `institution`, `nickname`,
    `mask`), adding "••last4" where two would read the same."""
    for r in rows:
        nickname = (r.get("nickname") or "").strip()
        bank, product = split_name(r.get("bank_name") or r.get("name") or "", r.get("institution") or "")
        r["short_bank"] = bank
        r["short_name"] = nickname or short_name(r.get("bank_name") or r.get("name") or "",
                                                 r.get("institution") or "")
        r["short_product"] = nickname or product or r["short_name"]
    # THL-312: digits only where two at the same bank would read the same.
    def same(r: dict) -> tuple[str, str]:
        return (r["short_bank"].lower(), r["short_name"].lower())

    seen: dict[tuple[str, str], int] = {}
    for r in rows:
        seen[same(r)] = seen.get(same(r), 0) + 1
    for r in rows:
        mask = (r.get("mask") or "").strip()
        # Her nickname is hers: it never gets digits added.
        if seen[same(r)] > 1 and mask and not (r.get("nickname") or "").strip():
            r["short_name"] = f"{r['short_name']} ••{mask}"
            r["short_product"] = f"{r['short_product']} ••{mask}"
    return rows

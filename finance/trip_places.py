"""Where a row was spent (trips@4, product owner, 2026-11-29).

Her bank never gives Plaid a city, so trips@3 (geography from Plaid's
`location` only) found none of her trips. `place_of(row)` tries, in order:

1. Plaid's city, region and country.
2. The card descriptor: Canadian and US descriptors end with `CITY PROV` or
   `CITY ST` ("TIM HORTONS #4512 MONTREAL QC"), some with a country
   ("LONDON GBR"). Only the province, state and country code lists are
   known; no city names, no merchants. The city is only taken where
   something marks where the shop's name ends (a store number, a column
   gap, a `*` processor prefix, the merchant's own name, a change of case,
   or a city already seen ending other descriptors). No match is no place,
   never a guess.
3. A billing currency that isn't her home one: abroad (the country, where
   the currency belongs to one).
4. A foreign amount written into the text ("USD 25.00 @ 1.3845",
   "FOREIGN AMT 25.00 USD", "EUR 18,40", "€18.40", "US$25.00"), where her
   bank bills in her home currency but prints what was charged abroad.
   Only an ISO code or a clear symbol next to an amount counts; never CAD
   or her home currency, never a bare "$" (trips@4, 2026-11-29).

To teach it a new descriptor shape, add a pattern to PATTERNS.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Callable, NamedTuple

PROVINCES = {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT", "PQ"}
STATES = {
    "AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS",
    "KY", "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY",
    "NC", "ND", "OH", "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV",
    "WI", "WY", "DC", "PR"}
# "CA" ends Californian descriptors and some Canadian ones ("TORONTO CA"):
# its country is left unknown, so the city alone decides.
UNSURE_COUNTRY = {"CA"}
# alpha-3 and alpha-2 (where no province or state has it) → (alpha-2, name).
COUNTRIES = {
    "CAN": ("CA", "Canada"), "USA": ("US", "the US"), "US": ("US", "the US"),
    "GBR": ("GB", "the UK"), "GB": ("GB", "the UK"), "UK": ("GB", "the UK"),
    "FRA": ("FR", "France"), "FR": ("FR", "France"), "DEU": ("DE", "Germany"),
    "ITA": ("IT", "Italy"), "IT": ("IT", "Italy"), "ESP": ("ES", "Spain"), "ES": ("ES", "Spain"),
    "PRT": ("PT", "Portugal"), "PT": ("PT", "Portugal"), "NLD": ("NL", "the Netherlands"),
    "BEL": ("BE", "Belgium"), "BE": ("BE", "Belgium"), "CHE": ("CH", "Switzerland"),
    "CH": ("CH", "Switzerland"), "AUT": ("AT", "Austria"), "AT": ("AT", "Austria"),
    "IRL": ("IE", "Ireland"), "IE": ("IE", "Ireland"), "GRC": ("GR", "Greece"), "GR": ("GR", "Greece"),
    "DNK": ("DK", "Denmark"), "DK": ("DK", "Denmark"), "SWE": ("SE", "Sweden"), "SE": ("SE", "Sweden"),
    "NOR": ("NO", "Norway"), "NO": ("NO", "Norway"), "FIN": ("FI", "Finland"), "FI": ("FI", "Finland"),
    "ISL": ("IS", "Iceland"), "POL": ("PL", "Poland"), "PL": ("PL", "Poland"),
    "CZE": ("CZ", "Czechia"), "CZ": ("CZ", "Czechia"), "HUN": ("HU", "Hungary"), "HU": ("HU", "Hungary"),
    "HRV": ("HR", "Croatia"), "HR": ("HR", "Croatia"), "TUR": ("TR", "Türkiye"), "TR": ("TR", "Türkiye"),
    "MEX": ("MX", "Mexico"), "MX": ("MX", "Mexico"), "CUB": ("CU", "Cuba"), "CU": ("CU", "Cuba"),
    "DOM": ("DO", "the Dominican Republic"), "JAM": ("JM", "Jamaica"), "JM": ("JM", "Jamaica"),
    "CRI": ("CR", "Costa Rica"), "CR": ("CR", "Costa Rica"), "COL": ("CO", "Colombia"),
    "PER": ("PE", "Peru"), "BRA": ("BR", "Brazil"), "BR": ("BR", "Brazil"),
    "ARG": ("AR", "Argentina"), "CHL": ("CL", "Chile"), "CL": ("CL", "Chile"),
    "JPN": ("JP", "Japan"), "JP": ("JP", "Japan"), "KOR": ("KR", "South Korea"), "KR": ("KR", "South Korea"),
    "CHN": ("CN", "China"), "CN": ("CN", "China"), "HKG": ("HK", "Hong Kong"), "HK": ("HK", "Hong Kong"),
    "TWN": ("TW", "Taiwan"), "TW": ("TW", "Taiwan"), "SGP": ("SG", "Singapore"), "SG": ("SG", "Singapore"),
    "THA": ("TH", "Thailand"), "TH": ("TH", "Thailand"), "VNM": ("VN", "Vietnam"), "VN": ("VN", "Vietnam"),
    "IDN": ("ID", "Indonesia"), "PHL": ("PH", "the Philippines"), "PH": ("PH", "the Philippines"),
    "IND": ("IN", "India"), "ARE": ("AE", "the UAE"), "AE": ("AE", "the UAE"),
    "ISR": ("IL", "Israel"), "EGY": ("EG", "Egypt"), "EG": ("EG", "Egypt"),
    "MAR": ("MA", "Morocco"), "ZAF": ("ZA", "South Africa"), "ZA": ("ZA", "South Africa"),
    "AUS": ("AU", "Australia"), "AU": ("AU", "Australia"), "NZL": ("NZ", "New Zealand"),
    "NZ": ("NZ", "New Zealand"),
}
# A currency that belongs to one country names it; any other is "abroad".
CURRENCY_COUNTRY = {
    "USD": "US", "GBP": "GB", "JPY": "JP", "MXN": "MX", "CHF": "CH", "AUD": "AU", "NZD": "NZ",
    "CAD": "CA", "SEK": "SE", "NOK": "NO", "DKK": "DK", "ISK": "IS", "PLN": "PL", "CZK": "CZ",
    "HUF": "HU", "TRY": "TR", "BRL": "BR", "CLP": "CL", "COP": "CO", "PEN": "PE", "ARS": "AR",
    "KRW": "KR", "CNY": "CN", "HKD": "HK", "TWD": "TW", "SGD": "SG", "THB": "TH", "VND": "VN",
    "IDR": "ID", "PHP": "PH", "INR": "IN", "AED": "AE", "ILS": "IL", "EGP": "EG", "MAD": "MA",
    "ZAR": "ZA", "JMD": "JM", "CRC": "CR", "DOP": "DO",
}
# Codes a foreign amount may carry: every currency above and the euro, never
# the Canadian dollar (an amount in CAD is her own, or says nothing).
FOREIGN_CODES = (set(CURRENCY_COUNTRY) | {"EUR"}) - {"CAD"}
# Clear symbols only: "$" and "C$" are hers, "¥" is the yen.
SYMBOLS = {"US$": "USD", "U.S.$": "USD", "€": "EUR", "£": "GBP", "¥": "JPY", "A$": "AUD", "AU$": "AUD",
           "NZ$": "NZD", "HK$": "HKD", "S$": "SGD", "MX$": "MXN", "R$": "BRL", "₹": "INR", "₩": "KRW",
           "฿": "THB"}
COUNTRY_NAME = {a2: name for a2, name in COUNTRIES.values()}
_PROVINCE_COUNTRY = {**{c: "CA" for c in PROVINCES}, **{s: "US" for s in STATES}}

# Words a shop's name has and a city's never does.
NOT_A_CITY = {"INC", "LTD", "LLC", "CORP", "CO", "STORE", "STORES", "SHOP", "ONLINE", "MKTP",
              "MARKETPLACE", "PAYMENT", "PAYMENTS", "BILL", "BILLING", "SUBSCRIPTION", "RECURRING",
              "PURCHASE", "POS", "DEBIT", "CREDIT", "FEE", "FEES", "INTERAC", "TRANSFER", "REFUND",
              "WWW", "HTTP", "HTTPS", "APP", "APPS"}
# A street before the city ("1234 MAIN ST TORONTO ON"): the city is after it.
STREET = {"ST", "STREET", "AVE", "AVENUE", "RD", "ROAD", "BLVD", "DR", "DRIVE", "HWY", "WAY", "CRES",
          "LANE", "LN", "PKWY", "PL", "SQ", "CTR", "CENTRE", "MALL", "PLAZA"}
CITY_WORDS = 4                      # "SAINT JEAN SUR RICHELIEU" at most

SEP = " | "
_PHONE = re.compile(r"(?:\+?1[-. ]?)?\(?\b\d{3}\)?[-. ]\d{3}[-. ]\d{4}\b|\b\d{10,11}\b")
_URL = re.compile(r"\S*(?:https?://|www\.|\.(?:com|ca|net|org|io|co|us)\b)\S*", re.I)
_PREFIX = re.compile(r"^\s*[A-Za-z0-9]{1,8}\s?\*\s?")       # "SQ *", "TST* ", "SP * "
_STORE_NO = re.compile(r"#\s?[A-Za-z0-9-]+|\b[A-Za-z]{0,2}\d[\w-]*")
_GAP = re.compile(r"\s{2,}")
_WORD = re.compile(r"^[^\W\d_][^\W\d_.'’-]*(?:[.'’-][^\W\d_]*)*\.?$")


class Place(NamedTuple):
    city: str           # to show: "Montréal", "Montreal", "the US", "Abroad"
    key: str            # to compare: "montreal", "country:US", "abroad"
    region: str         # "QC", "" if not known
    country: str        # "CA", "" if not known
    source: str         # "plaid", "descriptor", "currency", "foreign_amount"


# Abroad, but never her home: a foreign billing currency or a foreign amount.
ABROAD_SOURCES = frozenset({"currency", "foreign_amount"})


def city_key(city: str) -> str:
    """One city however it's spelled: case, accents, dots and dashes,
    St/Ste for Saint/Sainte."""
    s = unicodedata.normalize("NFKD", city)
    s = "".join(c for c in s if not unicodedata.combining(c)).casefold()
    s = re.sub(r"[.'’]", "", s)
    s = re.sub(r"[-_/]", " ", s)
    words = {"st": "saint", "ste": "sainte", "mt": "mount"}
    return " ".join(words.get(w, w) for w in s.split())


def _tidy_city(words: str) -> str:
    return " ".join(w if any(c.islower() for c in w) else w.capitalize() for w in words.split())


def _cleaned(text: str) -> str:
    """Separators where the shop's name may end; phone and URL tails,
    processor prefixes and store numbers out."""
    text = " ".join(str(text or "").replace("\t", "  ").split(" "))      # keep column gaps
    text = _PREFIX.sub("", text)                    # the shop's name starts after it
    text = _URL.sub(SEP, text)
    text = _PHONE.sub(SEP, text)
    text = _STORE_NO.sub(SEP, text)
    text = _GAP.sub(SEP, text.strip())
    text = re.sub(r"\s*\|\s*(?:\|\s*)*", SEP, text).strip().rstrip(" |")
    return re.sub(r"\s*\|\s*([A-Z]{2,3})$", r" \1", text)     # "MONTREAL | QC": one place


def _code(token: str) -> tuple[str, str] | None:
    """(region, country) for a trailing code: a province or state first."""
    if token in _PROVINCE_COUNTRY:
        return token, ("" if token in UNSURE_COUNTRY else _PROVINCE_COUNTRY[token])
    if token in COUNTRIES:
        return "", COUNTRIES[token][0]
    return None


def _after_street(words: str) -> str:
    ws = words.split()
    cut = max((i for i, w in enumerate(ws) if i > 0 and w.upper().strip(".") in STREET), default=-1)
    return " ".join(ws[cut + 1:])


def _valid_city(words: str) -> bool:
    ws = words.split()
    return (0 < len(ws) <= CITY_WORDS and len(words.replace(" ", "")) >= 2
            and all(_WORD.match(w) for w in ws)
            and not any(w.upper().strip(".") in NOT_A_CITY for w in ws))


# ── Patterns: (name, regex on the cleaned text). Each yields `city` and
# `code`; tried in order, the first valid one wins. Add new shapes here.
PATTERNS: list[tuple[str, re.Pattern]] = [
    # "TIM HORTONS | MONTREAL QC", "SHAKE SHACK | NEW YORK NY", "X | LONDON GBR"
    ("after a separator", re.compile(r"\|\s*(?P<city>[^|]+?)\s+(?P<code>[A-Z]{2,3})$")),
    # "CAFE OLIMPICO Montreal QC": a capitalised city after a shop in capitals.
    ("change of case", re.compile(
        r"^(?:\|\s*)?[A-Z0-9&'’.,\- ]*[A-Z]{2,}[A-Z0-9&'’.,\- ]*\s"
        r"(?P<city>(?:[A-ZÀ-Ý][a-zà-ÿ'’.\-]+\s?){1,4}?)\s(?P<code>[A-Z]{2,3})$")),
]


def _strip_country_tail(text: str) -> tuple[str, str]:
    """"MONTREAL QC CAN" → ("MONTREAL QC", "CA"); a lone country stays."""
    m = re.search(r"\s(?P<prov>[A-Z]{2})\s+(?P<c>CAN|USA|CA|US)$", text)
    if m and m.group("prov") in _PROVINCE_COUNTRY:
        return text[:m.start("c")].rstrip(), COUNTRIES[m.group("c")][0]
    return text, ""


def parse_descriptor(text: str, merchants=(), known: Callable[[str], bool] | None = None
                     ) -> Place | None:
    """The place at the end of a card descriptor, or None."""
    if not text:
        return None
    cleaned, tail_country = _strip_country_tail(_cleaned(text))
    m = re.search(r"\s(?P<code>[A-Z]{2,3})$", cleaned)
    if not m or _code(m.group("code")) is None:
        return None
    region, country = _code(m.group("code"))
    country = tail_country or country
    city = ""
    for _, pat in PATTERNS:
        hit = pat.search(cleaned)
        if hit and _valid_city(_after_street(hit.group("city"))):
            city = _after_street(hit.group("city"))
            break
    body = cleaned[:m.start()].strip()
    last = body.rsplit("|", 1)[-1].strip()
    for merchant in ([] if city else merchants):
        # The merchant's own name ends where the city starts.
        mk, lk = city_key(merchant), city_key(last)
        if mk and lk.startswith(mk + " ") and len(mk.split()) < len(last.split()):
            rest = " ".join(last.split()[len(mk.split()):])
            if _valid_city(rest) and city_key(rest) == lk[len(mk) + 1:]:
                city = rest
                break
    if not city and known:
        # A city already seen ending other descriptors.
        words = last.split()
        for n in range(min(CITY_WORDS, len(words) - 1), 0, -1):
            tail = " ".join(words[-n:])
            if _valid_city(tail) and known(city_key(tail)):
                city = tail
                break
    if not city:
        return None
    if not region and not country:
        return None
    return Place(_tidy_city(city), city_key(city), region, country, "descriptor")


_AMT = r"\d{1,3}(?:[,. ]\d{3})*[.,]\d{2}|\d+[.,]\d{2}"       # "25.00", "18,40", "1,234.56"
_SYM = "|".join(re.escape(k) for k in sorted(SYMBOLS, key=len, reverse=True))
FOREIGN_AMOUNT: list[re.Pattern] = [
    # "USD 25.00", "EUR 18,40", "USD 25.00 @ 1.3845"
    re.compile(rf"(?<![A-Za-z])(?P<code>[A-Z]{{3}})\s?(?P<amt>{_AMT})(?![\d])"),
    # "25.00 USD", "FOREIGN AMT 25.00 USD"
    re.compile(rf"(?<![\d.,])(?P<amt>{_AMT})\s?(?P<code>[A-Z]{{3}})(?![A-Za-z])"),
    # "€18.40", "US$25.00", "£7"
    re.compile(rf"(?<![A-Za-z])(?P<sym>{_SYM})\s?(?P<amt>{_AMT}|\d+)(?![\d])"),
    # "18,40 €"
    re.compile(rf"(?<![\d.,])(?P<amt>{_AMT}|\d+)\s?(?P<sym>[€£¥₹₩฿])"),
]


def foreign_amount(text: str, home_currency: str = "") -> tuple[str, str] | None:
    """("USD", "25.00") for a foreign amount written in the text, or None.
    Never CAD, never her home currency, never an amount of zero."""
    home = (home_currency or "").upper()
    for pat in FOREIGN_AMOUNT:
        for m in pat.finditer(text or ""):
            code = m.groupdict().get("code") or SYMBOLS.get(m.groupdict().get("sym") or "", "")
            if code not in FOREIGN_CODES or code == home:
                continue
            if not any(c in "123456789" for c in m.group("amt")):
                continue
            return code, m.group("amt")
    return None


def _abroad(cur: str, source: str) -> Place:
    a2 = CURRENCY_COUNTRY.get(cur, "")
    if a2:
        return Place(COUNTRY_NAME.get(a2, a2), f"country:{a2}", "", a2, source)
    return Place("Abroad", "abroad", "", "", source)


def _texts(t) -> list[str]:
    raw = t.raw or {}
    return [x for x in (raw.get("original_description"), raw.get("plaid_name"), t.description) if x]


def _merchants(t) -> list[str]:
    """The shop's own name, where Pearl or Plaid has one apart from the
    descriptor (Plaid's description is its merchant name)."""
    return [m for m in dict.fromkeys((t.merchant or "", t.description or "")) if m]


def place_of(t, home_currency: str = "", known: Callable[[str], bool] | None = None) -> Place | None:
    """Where this row was spent, or None (trips@4): Plaid's location, then
    the descriptor, then a foreign billing currency, then a foreign amount
    written in the text."""
    raw = t.raw or {}
    city = " ".join(str(raw.get("city") or "").split())
    if city:
        region = str(raw.get("region") or "").strip().upper()
        country = str(raw.get("country") or "").strip().upper() or (
            "" if region in UNSURE_COUNTRY else _PROVINCE_COUNTRY.get(region, ""))
        return Place(city, city_key(city), region, country, "plaid")
    for text in _texts(t):
        p = parse_descriptor(text, [m for m in _merchants(t) if city_key(m) != city_key(text)], known)
        if p:
            return p
    cur = (t.currency or raw.get("iso_currency_code") or raw.get("currency") or "").strip().upper()
    if home_currency and cur and cur != home_currency.upper():
        return _abroad(cur, "currency")
    for text in _texts(t):
        got = foreign_amount(text, home_currency or cur)
        if got:
            return _abroad(got[0], "foreign_amount")
    return None

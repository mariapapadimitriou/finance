"""Detectors can't get worse (THL-310): precision per detector@version on
the demo ledger and the labelled fixtures, held to today's numbers.

The floors are what each detector scored on 2026-11-27. A new version may
score differently; give it its own floor here. Free and offline: no model
is called (the plan's paid evals run on demand, not here).
"""

import pytest

from signals_replay import replay, table

# detector@version: precision on 2026-11-27 (tp / labelled).
FLOORS = {
    "income.cadence@1": 1.00,         # 3 / 3 (THL-309: + fixtures/pay_semimonthly.json)
    "income_bills.pay@1": 1.00,       # 3 / 3
    "income_bills.rent@1": 1.00,      # 1 / 1
    "recurring@1": 1.00,              # 16 / 16 (the demo's subscriptions and bills)
    "recurring_transfers@1": 1.00,    # 1 / 1
    "duplicates@1": 1.00,             # 1 / 1
    # @1 paired a friend's e-Transfer in with another's out for the same
    # amount (2 / 4 with fixtures/pairs_to_ask.json). @2 (THL-309): an
    # e-Transfer naming someone else never pairs as her own money.
    "transfers.pairs@2": 1.00,        # 2 / 2
    # AI Phase 4, part 1 (THL-309), on 2026-11-28.
    "transfers.pair_ask@1": 1.00,     # 2 / 2 (fixtures/pairs_to_ask.json)
    "recurring.price_rise@1": 1.00,   # 1 / 1 (fixtures/price_rise.json)
    "recurring.forgotten@1": 1.00,    # 1 / 1 (fixtures/subscriptions_forgotten.json)
    # @1 asked about a trip she never went on (2026-11-28): 2 / 7 with the
    # five fixtures/trips_*.json. @2 asked about none of them, but still
    # asked "were you away October 23–25" when she was home (2 / 4 with
    # fixtures/trips_travel_purchase_at_home.json and
    # trips_flight_two_months_ahead.json, whose flight it left out). @3
    # (2026-11-29): geography only, bookings join afterwards.
    # @4 (2026-11-29): her bank never gives a city, so @3 found none of
    # her trips. @3 on today's set: 3 / 3, missing the three trips_descriptor_*
    # and trips_currency_abroad ones; @4: 6 / 6, nothing asked in
    # trips_descriptor_home_only or trips_online_head_office_descriptors.
    # Still @4 with foreign amounts read from the text ("USD 25.00 @ 1.3845"):
    # the same answers on every earlier fixture, plus trips_foreign_amount_usd.
    "trips@4": 1.00,                  # 7 / 7 (fixtures/past_trips.json + trips_*.json)
    # A pattern at a shop that sells everything (fixtures/her_answers.json):
    # her Yes is what keeps it from sorting (AI detects, she confirms).
    "pattern_sort.category@1": 0.50,  # 1 / 2
}


@pytest.fixture(scope="module")
def scores(tmp_path_factory):
    found = replay(str(tmp_path_factory.mktemp("signals_eval")))
    print("\n" + table(found))
    return found


@pytest.mark.parametrize("tag", sorted(FLOORS))
def test_precision_holds(scores, tag):
    name, version = tag.split("@")
    s = scores[name]
    assert s.version == version, f"{name} is at @{s.version}: give the new version its own floor"
    assert s.precision is not None, f"{tag} has nothing labelled any more"
    assert s.precision >= FLOORS[tag], f"{tag}: {s.precision} < {FLOORS[tag]}\n{table(scores)}"


def test_every_labelled_detector_has_a_floor(scores):
    """A labelled case for a detector without a floor would gate nothing."""
    labelled = {f"{n}@{s.version}" for n, s in scores.items() if s.labelled}
    assert labelled <= set(FLOORS), sorted(labelled - set(FLOORS))

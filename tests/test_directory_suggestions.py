"""Suggesting Cartograph's directory entry beside each employer and bank name.

Cartograph sends the part of its employer and bank directory that concerns
the case. The engine keeps the printed name as read and puts a
`directory_suggestion` {entry_id, name, confidence} beside it; Cartograph
links on an exact match and asks staff about anything else. A guess
between two entries that fit equally is no suggestion.
"""

from app.services.cartograph.directory import (
    account_last4, normalise_directory, suggest, suggest_directory_entries,
)


def _entry(entry_id, kind, name, aliases=(), franchise=False):
    return {"entry_id": entry_id, "type": kind, "name": name, "aliases": list(aliases),
            "usual_pay_frequency": None, "franchise": franchise, "layouts": []}


DIRECTORY = {
    "scope": "matching", "cap": 40, "total_entries": 350,
    "entries": [
        _entry(222, "bank", "US Bank"),
        _entry(3, "bank", "Bank of America", aliases=["BOA"]),
        _entry(42, "bank", "Chase Bank", aliases=["Chase"]),
        _entry(4, "bank", "Direct Express Bank"),
        _entry(246, "bank", "Direct Credit Union"),
        _entry(9, "bank", "Huntington National Bank"),
        _entry(563, "bank", "Rogue Federal Credit Union"),
        _entry(77, "bank", "Oregon Community Credit Union"),
        _entry(138, "bank", "MetaBank (Pathward)"),
        _entry(162, "bank", "Pathward (Metabank)"),
        _entry(80, "bank", "Life Insurance"),
        _entry(81, "bank", "Lincoln Heritage Life Insurance"),
        _entry(430, "employer", "Social Security Administration"),
        _entry(628, "employer", "Trader Joe’s"),
        _entry(700, "employer", "McDonald's", franchise=True),
        _entry(701, "employer", "Dunkin", franchise=True),
    ],
}
ENTRIES = normalise_directory(DIRECTORY)


def _s(name, kind="bank"):
    return suggest(name, ENTRIES, kind)[0]


def test_the_name_or_an_alias_as_printed_is_an_exact_match_whatever_the_case_and_punctuation():
    assert _s("US Bank") == {"entry_id": 222, "name": "US Bank", "confidence": "exact"}
    assert _s("U.S. Bank")["confidence"] == "exact" and _s("U.S. Bank")["entry_id"] == 222
    assert _s("u s bank")["entry_id"] == 222
    assert _s("BOA") == {"entry_id": 3, "name": "Bank of America", "confidence": "exact"}
    assert _s("Chase")["entry_id"] == 42 and _s("Chase")["confidence"] == "exact"
    assert _s("Trader Joe's", "employer") == {"entry_id": 628, "name": "Trader Joe’s", "confidence": "exact"}


def test_words_naming_a_kind_of_institution_are_set_aside_for_a_high_match():
    """J-CASC-11454 read "DIRECT EXPRESS" for the entry "Direct Express Bank";
    J-HDC-11520 read "Huntington" for "Huntington National Bank"."""
    assert _s("DIRECT EXPRESS") == {"entry_id": 4, "name": "Direct Express Bank", "confidence": "high"}
    assert _s("Huntington") == {"entry_id": 9, "name": "Huntington National Bank", "confidence": "high"}
    assert _s("Lincoln Heritage Life Insurance Company")["entry_id"] == 81
    assert _s("Lincoln Heritage Life Insurance Company")["confidence"] == "high"


def test_one_name_within_the_other_or_its_initials_is_a_low_match_for_staff_to_confirm():
    """J-CASC-11420 read "Rogue Credit Union", "OCCU" and "Oregon Community
    Credit Union" on one packet. The branch after a bank's name is the
    example Cartograph gave: suggested, never linked without a prompt."""
    assert _s("Rogue Credit Union") == {"entry_id": 563, "name": "Rogue Federal Credit Union", "confidence": "low"}
    assert _s("OCCU") == {"entry_id": 77, "name": "Oregon Community Credit Union", "confidence": "low"}
    assert _s("Chase Bank New Haven") == {"entry_id": 42, "name": "Chase Bank", "confidence": "low"}
    assert _s("SSA", "employer")["entry_id"] == 430 and _s("SSA", "employer")["confidence"] == "low"


def test_a_franchise_is_matched_on_its_brand_name_with_the_location_after_it():
    assert _s("McDonald's #4421 Hartford", "employer") == {"entry_id": 700, "name": "McDonald's", "confidence": "high"}
    assert _s("Dunkin Donuts Store 1182", "employer")["entry_id"] == 701
    # The brand's name is still only a low match when something else is printed first.
    assert _s("Old McDonald's Farm Supply", "employer")["confidence"] == "low"


def test_two_entries_that_fit_equally_are_no_suggestion():
    """"Pathward" fits "MetaBank (Pathward)" and "Pathward (Metabank)" the
    same; a guess would link the wrong one half the time."""
    suggestion, tied = suggest("Pathward", ENTRIES, "bank")
    assert suggestion is None and {e["entry_id"] for e in tied} == {138, 162}
    # A clear best among several fits is suggested: "Direct Express" over "Direct Credit Union".
    assert _s("Direct Express")["entry_id"] == 4


def test_a_name_of_the_other_kind_a_generic_word_or_nothing_matches_no_entry():
    assert _s("Social Security Administration", "bank") is None
    assert _s("Social Security Administration", "employer")["confidence"] == "exact"
    assert _s("Bank") is None and _s("Checking Account") is None and _s("Verification of Deposits") is None
    assert _s("") is None and _s(None) is None
    # The engine's own "(declared)" suffix is not part of the printed name.
    assert _s("Social Security Administration (declared)", "employer")["confidence"] == "exact"


def test_the_payload_rows_carry_a_suggestion_beside_the_name_as_read():
    payload = {
        "income_records": [{"source_name": "Social Security Administration"}, {"source_name": "Oia"}],
        "asset_records": [{"institution_name": "U.S. Bank"}, {"institution_name": "Pathward"}],
    }
    warnings: list[str] = []
    suggest_directory_entries(payload, DIRECTORY, warnings)
    assert payload["income_records"][0]["directory_suggestion"] == {"entry_id": 430, "name": "Social Security Administration", "confidence": "exact"}
    assert payload["income_records"][1]["directory_suggestion"] is None
    assert payload["asset_records"][0]["institution_name"] == "U.S. Bank"
    assert payload["asset_records"][0]["directory_suggestion"]["entry_id"] == 222
    assert payload["asset_records"][1]["directory_suggestion"] is None
    assert len(warnings) == 1 and "Pathward" in warnings[0] and "2 directory entries" in warnings[0]


def test_without_a_directory_the_rows_are_as_before_and_an_odd_block_breaks_nothing():
    payload = {"income_records": [{"source_name": "US Bank"}], "asset_records": [{"institution_name": "US Bank"}]}
    suggest_directory_entries(payload, None, [])
    assert "directory_suggestion" not in payload["income_records"][0]
    assert "directory_suggestion" not in payload["asset_records"][0]

    odd = {"scope": "all", "entries": [None, "US Bank", {"entry_id": 1}, {"entry_id": 2, "type": "vendor", "name": "X"},
                                       {"entry_id": 3, "type": "bank", "name": "US Bank", "aliases": "USB", "franchise": None}]}
    suggest_directory_entries(payload, odd, [])
    assert payload["asset_records"][0]["directory_suggestion"] == {"entry_id": 3, "name": "US Bank", "confidence": "exact"}
    assert payload["income_records"][0]["directory_suggestion"] is None
    suggest_directory_entries(payload, {"entries": "nope"}, [])
    suggest_directory_entries(payload, [], [])
    assert payload["asset_records"][0]["directory_suggestion"] is None


def test_account_last4_sends_four_digits_or_nothing():
    assert account_last4("xxxx8553") == "8553"
    assert account_last4("1234568553") == "8553"
    assert account_last4("**** **** 12-34") == "1234"
    assert account_last4("123") is None and account_last4(None) is None and account_last4("") is None
    assert account_last4("ending in 7") is None

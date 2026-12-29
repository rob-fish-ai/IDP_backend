"""A large packet is classified in parts.

J-BEAC-12838 arrived with four versions of one move-in packet and two
screenshots: 427 pages. The classifier sent every page in one call and
asked for a label per page, so the reply grew with the packet, overran
8000 output tokens and then 16000, on both attempts, and the case failed.
Pages now go in parts of CLASSIFY_PART_PAGES; each part after the first
is told how the previous part ended so a document that straddles the cut
is joined back into one group. A packet within one part is one call, as
before.
"""

import pytest

from app.core.config import Settings
from app.core.exceptions import ClassificationUnavailableError
from app.services import two_pass_classifier as tpc


def _pages(n, skip=()):
    return [{"page": i, "snippet": f"snippet of page {i}", "text": f"text {i}",
             "skip": i in skip, "flags": []} for i in range(1, n + 1)]


def _settings():
    return Settings(anthropic_api_key="test", llm_classify_model="test-model")


def _pages_in(prompt):
    return [int(w.split()[1].rstrip(":")) for w in prompt.split("\n") if w.startswith("PAGE ")]


def test_a_packet_within_one_part_is_one_call_with_no_context(monkeypatch):
    calls = []
    monkeypatch.setattr(tpc, "call_llm_json", lambda sp, up, st, **kw: (calls.append((up, kw)), {"groups": [
        {"pages": list(range(1, 101)), "document_type": "HUD Model Lease", "fit": "exact"}]})[1])
    groups = tpc._llm_classify_and_group(_pages(100), _settings())
    assert len(calls) == 1
    prompt, kw = calls[0]
    assert prompt.startswith("Classify and group these 100 pages")
    assert "part 1 of" not in prompt and "continues_previous" not in prompt
    assert kw["max_tokens"] == 15000            # 150 a page, within the band
    assert len(groups) == 1


def test_the_budget_has_a_floor_and_a_ceiling():
    assert tpc._out_budget(10) == 6000
    assert tpc._out_budget(100) == 15000
    assert tpc._out_budget(120) == 16000
    assert tpc._out_budget(427) == 16000


def test_a_large_packet_goes_in_parts_each_told_how_the_last_one_ended(monkeypatch):
    calls = []

    def fake(sp, up, st, **kw):
        calls.append(up)
        pages = _pages_in(up)
        k = len(calls)
        if k == 1:
            # the last document runs on past the cut
            return {"groups": [
                {"pages": pages[:50], "document_type": "HUD Model Lease", "fit": "exact"},
                {"pages": pages[50:], "document_type": "HUD 50059", "person_name": None,
                 "observed_title": "Owner's Certification", "fit": "exact"}]}
        if k == 2:
            return {"groups": [
                {"pages": pages[:3], "document_type": "HUD 50059", "fit": "exact", "continues_previous": True},
                {"pages": pages[3:], "document_type": "Pay Stub", "person_name": "Ana Ruiz", "fit": "exact"}]}
        return {"groups": [
            # same type but a new form: not joined
            {"pages": pages, "document_type": "Pay Stub", "person_name": "Ana Ruiz", "fit": "exact"}]}

    monkeypatch.setattr(tpc, "call_llm_json", fake)
    n = tpc.CLASSIFY_PART_PAGES * 2 + 40
    groups = tpc._llm_classify_and_group(_pages(n), _settings())

    assert len(calls) == 3
    assert _pages_in(calls[0]) == list(range(1, 121))
    assert _pages_in(calls[1]) == list(range(121, 241))
    assert _pages_in(calls[2]) == list(range(241, n + 1))
    # Each later part carries the context line and the tail of the previous part.
    assert "part 2 of 3" in calls[1] and "'HUD 50059'" in calls[1] and "Owner's Certification" in calls[1]
    assert "pages 51-120" in calls[1] and "snippet of page 120" in calls[1]
    assert "part 3 of 3" in calls[2] and "'Pay Stub'" in calls[2]

    # The 50059 straddling the first cut is one group; the two pay stubs stay two.
    assert [g["document_type"] for g in groups] == ["HUD Model Lease", "HUD 50059", "Pay Stub", "Pay Stub"]
    assert groups[1]["pages"] == list(range(51, 124))
    assert groups[2]["pages"] == list(range(124, 241))
    assert not any("continues_previous" in g for g in groups)
    # Every page is in exactly one group.
    covered = [p for g in groups for p in g["pages"]]
    assert sorted(covered) == list(range(1, n + 1)) and len(covered) == n


def test_a_continuation_claim_with_a_different_type_is_not_joined():
    groups = [{"pages": [1, 2], "document_type": "HUD Model Lease"}]
    joined = tpc._join_parts(groups, [{"pages": [3], "document_type": "Pay Stub", "continues_previous": True}])
    assert joined == 0 and len(groups) == 2 and "continues_previous" not in groups[1]


def test_pages_without_text_do_not_count_toward_a_part(monkeypatch):
    calls = []
    monkeypatch.setattr(tpc, "call_llm_json", lambda sp, up, st, **kw: (calls.append(up), {"groups": [
        {"pages": _pages_in(up), "document_type": "HUD Model Lease", "fit": "exact"}]})[1])
    n = tpc.CLASSIFY_PART_PAGES + 10
    skip = set(range(1, 21))                    # twenty blank pages at the front
    tpc._llm_classify_and_group(_pages(n, skip=skip), _settings())
    assert len(calls) == 1 and len(_pages_in(calls[0])) == n - 20


def test_a_failed_part_fails_the_classification(monkeypatch):
    calls = []

    def fake(sp, up, st, **kw):
        calls.append(up)
        if len(calls) == 2:
            raise RuntimeError("boom")
        return {"groups": [{"pages": _pages_in(up), "document_type": "HUD Model Lease", "fit": "exact"}]}

    monkeypatch.setattr(tpc, "call_llm_json", fake)
    with pytest.raises(ClassificationUnavailableError):
        tpc._llm_classify_and_group(_pages(tpc.CLASSIFY_PART_PAGES * 2), _settings())

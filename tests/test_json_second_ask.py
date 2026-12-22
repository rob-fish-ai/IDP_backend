"""The second ask after a reply that was not JSON.

On J-BEAC-12798 a Verification of Income page was an unfilled template.
The model, with nothing to put in the JSON, explained that in prose; the
engine asked once more with the identical prompt, got the identical
prose, and the case failed extraction. The second ask now quotes the
reply back and states the blank-form rule, so a model that was being
helpful answers with the empty object. A model that answers in prose
twice still fails the call: a page that could not be read is never
passed off as a page with nothing on it.
"""

from types import SimpleNamespace

import pytest

from app.core.config import Settings
from app.services import llm_service
from app.services.llm_service import LLMInvalidJSON, call_llm_json, call_llm_vision_json

PROSE = ("This Verification of Income form is a blank template with bracketed "
         "placeholders such as [Name], [Amount] and [Date]. It contains no real "
         "income data to extract.")
EMPTY = '{"sourceIncome": {"payStub": [], "verificationIncome": []}}'


def _settings():
    return Settings(anthropic_api_key="test", llm_max_tokens=8000)


def test_the_second_ask_quotes_the_prose_back_and_states_the_blank_form_rule(monkeypatch):
    prompts: list[str] = []

    def fake_call_llm(system_prompt, user_prompt, settings, **kw):
        prompts.append(user_prompt)
        return PROSE if len(prompts) == 1 else EMPTY

    monkeypatch.setattr(llm_service, "call_llm", fake_call_llm)
    out = call_llm_json("Return ONLY valid JSON", "Pages 15-16: ...", _settings(), label="Income")
    assert out == {"sourceIncome": {"payStub": [], "verificationIncome": []}}
    assert len(prompts) == 2
    first, second = prompts
    assert second.startswith(first)                     # the original ask is intact
    assert "was not the JSON object" in second
    assert "blank template with bracketed placeholders" in second   # the reply, quoted back
    assert "every list empty and every field null" in second
    assert "[Name], [Amount]" in second


def test_the_excerpt_is_bounded_and_whitespace_collapsed():
    long_reply = "word " * 500 + "\n\n\n   tail"
    prompt = llm_service._with_json_reminder("ask", long_reply)
    excerpt = prompt.split("It began:\n\n", 1)[1].split("\n\nReply with", 1)[0]
    assert len(excerpt) <= llm_service._REPLY_EXCERPT_CHARS
    assert "\n" not in excerpt and "  " not in excerpt
    assert "(empty)" in llm_service._with_json_reminder("ask", "   ")


def test_prose_twice_still_fails_the_call(monkeypatch):
    calls = []
    monkeypatch.setattr(llm_service, "call_llm", lambda *a, **k: (calls.append(1), PROSE)[1])
    with pytest.raises(LLMInvalidJSON):
        call_llm_json("Return ONLY valid JSON", "Pages 15-16", _settings(), label="Income")
    assert len(calls) == 2


def test_a_good_first_reply_is_asked_once(monkeypatch):
    calls = []
    monkeypatch.setattr(llm_service, "call_llm", lambda *a, **k: (calls.append(1), EMPTY)[1])
    call_llm_json("sys", "user", _settings())
    assert len(calls) == 1


def _message(text, stop_reason="end_turn"):
    return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)],
                           stop_reason=stop_reason, model="test")


def test_the_vision_call_rebuilds_its_content_with_the_reminder(monkeypatch, tmp_path):
    img = tmp_path / "p15.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n")
    seen: list[list[dict]] = []

    def fake_complete(label, system_prompt, content, settings, **kw):
        seen.append(content)
        return _message(PROSE if len(seen) == 1 else '{"assetInformation": []}')

    monkeypatch.setattr(llm_service, "_complete", fake_complete)
    out = call_llm_vision_json("sys", "Read the statement", [str(img)], _settings())
    assert out == {"assetInformation": []}
    assert len(seen) == 2
    # Both asks carry the image; the second carries the reminder after the original text.
    for content in seen:
        assert content[0]["type"] == "image"
    assert seen[0][-1]["text"] == "Read the statement"
    assert seen[1][-1]["text"].startswith("Read the statement")
    assert "was not the JSON object" in seen[1][-1]["text"]


def test_the_prompts_state_the_blank_form_rule_up_front():
    from app.services.extractor import ASSET_SYSTEM_PROMPT, INCOME_SYSTEM_PROMPT
    assert "never filled in" in INCOME_SYSTEM_PROMPT and "Return both lists empty" in INCOME_SYSTEM_PROMPT
    assert "never filled in" in ASSET_SYSTEM_PROMPT and "Return an empty list" in ASSET_SYSTEM_PROMPT

"""Viewer tool-event budget: a JSON result that overflows the 64 KiB event cap keeps its
structure — keys, statuses, answers — and shortens its longest strings instead of losing
every field to the generic truncation wrapper (a big clarify batch used to fall back to a
generic tool row and drop the answer and its options)."""
import json

from gateway.session_tool_events import MAX_TOOL_EVENT_CHARS, _shrink_text, bounded_result


def test_small_result_is_untouched():
    text = '{"responses": [{"status": "answered"}]}'
    assert bounded_result(text, False) == text


def test_non_json_over_budget_still_uses_the_truncation_wrapper():
    out = json.loads(bounded_result("x" * (MAX_TOOL_EVENT_CHARS + 1), False))
    assert out == {"output": "x" * (MAX_TOOL_EVENT_CHARS // 2), "truncated": True}


def test_shrink_keeps_a_trailing_recommendation_label():
    shrunk = _shrink_text("x" * 1000 + " (Recommended)")
    assert shrunk.endswith("… (Recommended)") and len(shrunk) < 1000
    assert _shrink_text("y" * 1000 + " (recommended)").endswith("… (recommended)")


def _large_clarify_result():
    from tools.clarify_tool import clarify_tool
    questions = [
        {"question": "Q1?", "choices": ["a" * 6000, "b" * 6000, "c" * 6000]},
        {"question": "Q2?", "choices": ["d" * 6000, "e" * 6000, "f" * 6000]},
    ]
    return clarify_tool(questions, callback=lambda qs: {"answers": {"q0": "a"}, "outcome": "timed_out"})


def test_large_clarify_result_keeps_its_structure_within_the_budget():
    result = _large_clarify_result()
    assert len(result) > MAX_TOOL_EVENT_CHARS
    bounded = bounded_result(result, False)
    assert len(bounded) <= MAX_TOOL_EVENT_CHARS

    event = json.loads(bounded)
    assert event["truncated"] is True and event["outcome"] == "timed_out"
    responses = event["responses"]
    assert [row["status"] for row in responses] == ["answered", "unanswered"]
    assert responses[0]["user_response"] == "a"
    shown = responses[1]["choices_shown"]
    assert len(shown) == 3 and all(shown)
    assert shown[0].endswith(" (Recommended)") and "…" in shown[0]


def test_clarify_tool_complete_event_keeps_responses():
    from gateway.run_turn_progress import _tool_complete_payload
    payload = _tool_complete_payload("call-1", "clarify", {"questions": []}, _large_clarify_result())
    assert len(payload["result"]) <= MAX_TOOL_EVENT_CHARS
    event = json.loads(payload["result"])
    assert event["truncated"] is True
    assert event["responses"][1]["status"] == "unanswered"
    assert event["responses"][1]["choices_shown"][0].endswith(" (Recommended)")

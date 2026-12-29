"""Viewer tool-event budget: a clarify result over the 64 KiB event cap keeps its
structure — dropping the duplicate raw ``choices_offered`` echo first and shortening
only the longest display options — instead of losing every field to the wrapper."""
import json

from gateway.session_tool_events import MAX_TOOL_EVENT_CHARS, _shrink_text, bounded_result


def test_small_result_is_untouched():
    text = '{"responses": [{"status": "answered"}]}'
    assert bounded_result(text, False, tool_name="clarify") == text


def test_non_json_over_budget_still_uses_the_truncation_wrapper():
    out = json.loads(bounded_result("x" * (MAX_TOOL_EVENT_CHARS + 1), False))
    assert out == {"output": "x" * (MAX_TOOL_EVENT_CHARS // 2), "truncated": True}


def test_other_tools_keep_the_truncation_wrapper():
    text = json.dumps({"a": "x" * (MAX_TOOL_EVENT_CHARS + 1)})
    out = json.loads(bounded_result(text, False, tool_name="web_extract"))
    assert set(out) == {"output", "truncated"} and out["truncated"] is True


def test_shrink_keeps_a_trailing_recommendation_label_in_any_spelling():
    shrunk = _shrink_text("x" * 1000 + " (Recommended)")
    assert shrunk.endswith("… (Recommended)") and len(shrunk) < 1000
    assert _shrink_text("y" * 1000 + " (recommended)").endswith("… (recommended)")
    assert _shrink_text("Ship(recommended)").endswith("(recommended)")


def _large_clarify_result():
    from tools.clarify_tool import clarify_tool
    questions = [
        {"question": "Q1?", "choices": ["a" * 6000, "b" * 6000, "c" * 6000]},
        {"question": "Q2?", "choices": ["d" * 6000, "e" * 6000, "f" * 6000]},
    ]
    return clarify_tool(questions, callback=lambda qs: {"answers": {"q0": "a"}, "outcome": "timed_out"})


def _maximal_batch(answer, outcome):
    from tools.clarify_tool import clarify_tool
    batch = [{"question": f"Q{i}?", "choices": ["x" * 8000, "y" * 8000, "z" * 8000, "w" * 8000]} for i in range(5)]
    return clarify_tool(batch, callback=lambda qs: {"answers": {"q0": answer} if answer else {}, "outcome": outcome})


def test_oversized_clarify_result_drops_the_raw_echo_and_keeps_options_whole():
    result = _large_clarify_result()
    assert len(result) > MAX_TOOL_EVENT_CHARS
    bounded = bounded_result(result, False, tool_name="clarify")
    assert len(bounded) <= MAX_TOOL_EVENT_CHARS

    event = json.loads(bounded)
    assert "truncated" not in event and event["outcome"] == "timed_out"
    responses = event["responses"]
    assert [row["status"] for row in responses] == ["answered", "unanswered"]
    assert responses[0]["user_response"] == "a"
    assert all("choices_offered" not in row for row in responses)
    shown = responses[1]["choices_shown"]
    assert len(shown) == 3 and shown[0].endswith(" (Recommended)") and "…" not in shown[0]


def test_big_submitted_batch_keeps_the_answer_whole_and_shortens_options_only():
    answer = "a" * 7800
    result = _maximal_batch(answer, "submitted")
    assert len(result) > MAX_TOOL_EVENT_CHARS
    bounded = bounded_result(result, False, tool_name="clarify")
    assert len(bounded) <= MAX_TOOL_EVENT_CHARS

    event = json.loads(bounded)
    assert event["truncated"] is True
    assert event["responses"][0]["user_response"] == answer
    assert event["responses"][0]["choices_shown"][0].endswith(" (Recommended)")
    assert any("…" in choice for row in event["responses"] for choice in row["choices_shown"])


def test_cancelled_batch_keeps_responses_within_the_budget():
    bounded = bounded_result(_maximal_batch(None, "cancelled"), False, tool_name="clarify")
    assert len(bounded) <= MAX_TOOL_EVENT_CHARS
    event = json.loads(bounded)
    assert event["outcome"] == "cancelled" and len(event["responses"]) == 5


def test_no_space_label_survives_shrinking_through_the_completion_path():
    from gateway.run_turn_progress import _tool_complete_payload
    from tools.clarify_tool import clarify_tool
    choice = "x" * 7900 + "(recommended)"
    batch = [{"question": f"Q{i}?", "choices": [choice, "y" * 7000]} for i in range(5)]
    result = clarify_tool(batch, callback=lambda qs: {"answers": {}, "outcome": "timed_out"})
    payload = _tool_complete_payload("call-1", "clarify", {"questions": []}, result)
    event = json.loads(payload["result"])
    assert event["truncated"] is True
    assert all(row["choices_shown"][0].endswith("(recommended)") for row in event["responses"])


def test_display_options_are_left_whole_when_dropping_the_raw_echo_fits():
    from tools.clarify_tool import clarify_tool
    emoji = "😀" * 100
    batch = [{"question": f"Q{i}?", "choices": [emoji, "b" * 5000, "c" * 5000, "d" * 5000]} for i in range(3)]
    result = clarify_tool(batch, callback=lambda qs: {"answers": {}, "outcome": "timed_out"})
    assert len(result) > MAX_TOOL_EVENT_CHARS
    bounded = bounded_result(result, False, tool_name="clarify")
    event = json.loads(bounded)
    assert "truncated" not in event
    assert all("choices_offered" not in row for row in event["responses"])
    assert event["responses"][0]["choices_shown"][0] == emoji + " (Recommended)"
    assert all(len(choice) <= 5002 for row in event["responses"] for choice in row["choices_shown"])


def test_clarify_tool_complete_event_keeps_responses():
    from gateway.run_turn_progress import _tool_complete_payload
    payload = _tool_complete_payload("call-1", "clarify", {"questions": []}, _large_clarify_result())
    assert len(payload["result"]) <= MAX_TOOL_EVENT_CHARS
    event = json.loads(payload["result"])
    assert event["responses"][1]["status"] == "unanswered"
    assert event["responses"][1]["choices_shown"][0].endswith(" (Recommended)")

"""Viewer tool-event budget and clarify result size: the clarify result carries one copy of
its options (the display copy the card showed), and an oversized clarify event trims only
the longest display options instead of losing every field to the generic wrapper."""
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


def _clarify(questions, callback):
    from tools.clarify_tool import clarify_tool
    return clarify_tool(questions, callback=callback)


def _maximal_batch(answer, outcome=None):
    batch = [{"question": f"Q{i}?", "choices": ["x" * 8000, "y" * 8000, "z" * 8000, "w" * 8000]} for i in range(5)]
    return _clarify(batch, lambda qs: {"answers": {"q0": answer} if answer else {}, "outcome": outcome}
                    if outcome else {"answers": {"q0": answer}, "outcome": "submitted"})


def test_result_carries_the_display_copy_once():
    result = json.loads(_clarify([{"question": "Pick", "choices": ["password: hunter2hunter2", "Keep it"]}],
                                 lambda qs: {"answers": {}, "outcome": "timed_out"}))
    assert result["choices_display"] is True
    row = result["responses"][0]
    assert "choices_shown" not in row
    assert row["choices_offered"] == ["password: *** (Recommended)", "Keep it"]


def test_big_submitted_batch_stays_under_the_persistence_threshold():
    from tools.tool_result_storage import maybe_persist_tool_result
    batch = [{"question": f"Q{i}?", "choices": ["x" * 7000, "y" * 7000, "z" * 7000, "w" * 7000]} for i in range(2)]
    result = _clarify(batch, lambda qs: {"answers": {"q0": "x" * 7000}, "outcome": "submitted"})
    assert len(result) < 100_000
    assert maybe_persist_tool_result(content=result, tool_name="clarify", tool_use_id="call-1") == result


def test_big_submitted_batch_keeps_the_answer_whole_and_shortens_options_only():
    answer = "a" * 7800
    result = _maximal_batch(answer)
    assert len(result) > MAX_TOOL_EVENT_CHARS
    bounded = bounded_result(result, False, tool_name="clarify")
    assert len(bounded) <= MAX_TOOL_EVENT_CHARS

    event = json.loads(bounded)
    assert event["truncated"] is True
    assert event["responses"][0]["user_response"] == answer
    assert event["responses"][0]["choices_offered"][0].endswith(" (Recommended)")
    assert any("…" in choice for row in event["responses"] for choice in row["choices_offered"])


def test_emoji_answer_is_kept_whole_when_the_event_is_trimmed():
    emoji = "😀" * 6000
    batch = [{"question": f"Q{i}?", "choices": ["x" * 3000, "y" * 3000, "z" * 3000, "w" * 3000]} for i in range(5)]
    result = _clarify(batch, lambda qs: {"answers": {"q0": emoji}, "outcome": "submitted"})
    assert len(result) > MAX_TOOL_EVENT_CHARS
    bounded = bounded_result(result, False, tool_name="clarify")
    assert len(bounded) <= MAX_TOOL_EVENT_CHARS
    event = json.loads(bounded)
    assert event["responses"][0]["user_response"] == emoji


def test_cancelled_batch_keeps_responses_within_the_budget():
    bounded = bounded_result(_maximal_batch(None, "cancelled"), False, tool_name="clarify")
    assert len(bounded) <= MAX_TOOL_EVENT_CHARS
    event = json.loads(bounded)
    assert event["outcome"] == "cancelled" and len(event["responses"]) == 5


def test_no_space_label_survives_shrinking_through_the_completion_path():
    from gateway.run_turn_progress import _tool_complete_payload
    choice = "x" * 7900 + "(recommended)"
    batch = [{"question": f"Q{i}?", "choices": [choice, "y" * 7000]} for i in range(5)]
    result = _clarify(batch, lambda qs: {"answers": {}, "outcome": "timed_out"})
    payload = _tool_complete_payload("call-1", "clarify", {"questions": []}, result)
    event = json.loads(payload["result"])
    assert event["truncated"] is True
    assert all(row["choices_offered"][0].endswith("(recommended)") for row in event["responses"])


def test_clarify_tool_complete_event_keeps_responses():
    from gateway.run_turn_progress import _tool_complete_payload
    payload = _tool_complete_payload("call-1", "clarify", {"questions": []}, _maximal_batch("a"))
    assert len(payload["result"]) <= MAX_TOOL_EVENT_CHARS
    event = json.loads(payload["result"])
    assert event["responses"][1]["status"] == "unanswered"
    assert event["responses"][1]["choices_offered"][0].endswith(" (Recommended)")

"""Viewer tool-event budget and clarify history size: the canonical result keeps the raw
echo plus the display copy; a viewer event drops the raw echo and shortens only the longest
display options; clarify gets a spill threshold that fits its schema-valid output."""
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


def test_rows_keep_the_raw_echo_and_the_display_copy():
    answered = json.loads(_clarify([{"question": "Pick", "choices": ["Rebase", "Merge"]}],
                                   lambda qs: {"answers": {"q0": "Rebase"}, "outcome": "submitted"}))
    row = answered["responses"][0]
    assert row["choices_offered"] == ["Rebase", "Merge"]
    assert row["choices_shown"] == ["Rebase (Recommended)", "Merge"]
    assert row["question"] == row["question_shown"] == "Pick"

    timed_out = json.loads(_clarify([{"question": "Pick", "choices": ["password: hunter2hunter2", "Keep it"]}],
                                    lambda qs: {"answers": {}, "outcome": "timed_out"}))
    row = timed_out["responses"][0]
    assert row["choices_offered"] == ["password: hunter2hunter2", "Keep it"]
    assert row["choices_shown"] == ["password: *** (Recommended)", "Keep it"]
    assert row["question_shown"] == "Pick"
    assert row["presented"] is True


def test_presented_marks_rows_a_sequential_callback_never_asked():
    result = json.loads(_clarify(
        [{"question": "Q0?", "choices": ["a", "b"]}, {"question": "Q1?", "choices": ["c", "d"]}],
        lambda qs: {"answers": {}, "outcome": "timed_out", "presented": ["q0"]}))
    assert [row["presented"] for row in result["responses"]] == [True, False]


def test_clarify_spill_threshold_fits_its_schema():
    from tools.clarify_tool import MAX_CHOICES, MAX_QUESTIONS, MAX_CHOICE_CHARS, MAX_RESULT_CHARS
    from tools.registry import registry
    assert registry.get_max_result_size("clarify") == MAX_RESULT_CHARS
    assert MAX_RESULT_CHARS >= MAX_QUESTIONS * MAX_CHOICES * MAX_CHOICE_CHARS * 2


def test_big_submitted_batch_stays_structured_past_the_generic_threshold():
    from tools.tool_result_storage import maybe_persist_tool_result
    batch = [{"question": f"Q{i}?", "choices": ["x" * 8000, "y" * 8000, "z" * 8000, "w" * 8000]} for i in range(2)]
    result = _clarify(batch, lambda qs: {"answers": {"q0": "x" * 8000}, "outcome": "submitted"})
    assert 50_000 < len(result) < 400_000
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
    assert "choices_offered" not in event["responses"][0] and "question" not in event["responses"][0]
    assert event["responses"][1]["choices_shown"][0].endswith(" (Recommended)")
    assert any("…" in choice for row in event["responses"] for choice in row.get("choices_shown", []))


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
    assert all(row["choices_shown"][0].endswith("(recommended)") for row in event["responses"])


def test_clarify_tool_complete_event_keeps_responses():
    from gateway.run_turn_progress import _tool_complete_payload
    payload = _tool_complete_payload("call-1", "clarify", {"questions": []}, _maximal_batch("a"))
    assert len(payload["result"]) <= MAX_TOOL_EVENT_CHARS
    event = json.loads(payload["result"])
    assert event["responses"][1]["status"] == "unanswered"
    assert event["responses"][1]["choices_shown"][0].endswith(" (Recommended)")


def test_maximal_timeout_batch_stays_under_the_turn_budget():
    from tools.budget_config import DEFAULT_BUDGET
    from tools.tool_result_storage import enforce_turn_budget
    batch = [{"question": f"Q{i}?", "choices": ["x" * 8000, "y" * 8000, "z" * 8000, "w" * 8000]} for i in range(5)]
    result = _clarify(batch, lambda qs: {"answers": {}, "outcome": "timed_out"})
    assert len(result) < 400_000
    batch_msgs = [{"role": "tool", "content": result, "tool_call_id": "c1", "tool_name": "clarify"}]
    assert enforce_turn_budget(batch_msgs) is batch_msgs  # live message may become a spill stub

    from agent.session_persistence import _budget_rewritten_rows
    stub = dict(batch_msgs[0], content='{"output": "stub", "truncated": true}')
    other = {"role": "tool", "tool_name": "terminal", "content": "small", "_db_persisted": True}
    assert _budget_rewritten_rows([stub, other], [result, "before"]) == [(other, "before")]


def test_mixed_batch_of_long_answers_keeps_its_responses_structured():
    from gateway.session_tool_events import MAX_TOOL_EVENT_CHARS
    batch = [{"question": f"Q{i}?", "choices": ["yes", "no"]} for i in range(5)]
    answers = {f"q{i}": "a" * 16384 for i in range(4)}
    result = _clarify(batch, lambda qs: {"answers": answers, "outcome": "timed_out"})
    bounded = bounded_result(result, False, tool_name="clarify")
    assert len(bounded) <= MAX_TOOL_EVENT_CHARS
    event = json.loads(bounded)
    assert event["truncated"] is True and len(event["responses"]) == 5
    assert event["responses"][0]["user_response"].startswith("a")
    assert event["responses"][4]["status"] == "unanswered"
    assert event["responses"][4]["choices_shown"][0].endswith(" (Recommended)")

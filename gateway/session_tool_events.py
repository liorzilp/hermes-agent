"""Viewer payload limits; the full tool input/output stays in canonical history."""
import json

MAX_TOOL_EVENT_CHARS = 64 * 1024
_RECOMMENDED = "(Recommended)"


def _shrink_text(value):
    """Halve a long option for display, marking the cut with an ellipsis; a trailing
    recommendation label is kept, any spelling and spacing included, whenever the cut
    leaves room for it."""
    start = len(value) - len(_RECOMMENDED)
    label = ""
    if value.lower().endswith(_RECOMMENDED.lower()):
        label = value[start - 1:] if start > 0 and value[start - 1] == " " else value[start:]
    body = value[: len(value) - len(label)] if label else value
    keep = len(body) // 2
    shrunk = (body[:keep].rstrip() if keep else body[:1]) + "…" + label
    if len(shrunk) >= len(value):
        shrunk = "…" + label
    if len(shrunk) >= len(value):
        shrunk = "…"
    return shrunk


def _shrinkable(option):
    """True while an option still has text beyond its recommendation label to halve."""
    label = _RECOMMENDED.lower()
    body = option[:-len(label)].rstrip() if option.lower().endswith(label) else option
    return len(body.strip("… ")) > 1


def _clarify_event(text, limit):
    """Clarify result for a viewer event. The card reads the display copy, so the raw echoes
    (``choices_offered``, ``question`` when a display copy exists) are dropped first; if it
    still exceeds the viewer budget, only the longest display options are shortened (answers
    and questions stay whole) and the result is marked ``truncated``."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    responses = data.get("responses") if isinstance(data, dict) else None
    if not isinstance(responses, list):
        return None
    rows = [row for row in responses if isinstance(row, dict)]
    for row in rows:
        if row.pop("choices_shown_same", False) and isinstance(row.get("choices_offered"), list):
            offered = [str(choice) for choice in row["choices_offered"]]
            if len(offered) >= 2 and not offered[0].lower().endswith(_RECOMMENDED.lower()):
                offered[0] = f"{offered[0]} {_RECOMMENDED}"
            row["choices_shown"] = offered
        row.pop("choices_offered", None)
        if "question_shown" in row:
            row.pop("question", None)
    encoded = json.dumps(data, ensure_ascii=False, default=str)
    if len(encoded) <= limit:
        return encoded
    data["truncated"] = True
    while True:
        encoded = json.dumps(data, ensure_ascii=False, default=str)
        if len(encoded) <= limit:
            return encoded
        options = [(row["choices_shown"], index, value)
                   for row in rows if isinstance(row.get("choices_shown"), list)
                   for index, value in enumerate(row["choices_shown"]) if isinstance(value, str)]
        answers = [(row, "user_response", answer)
                   for row in rows if isinstance((answer := row.get("user_response")), str) and len(answer) > 1]
        slots = [slot for slot in options if _shrinkable(slot[2])] or answers
        if not slots:
            return None
        holder, key, value = max(slots, key=lambda slot: len(slot[2]))
        if len(value) <= 1:
            return None
        shrunk = _shrink_text(value)
        if shrunk == value:
            return None
        holder[key] = shrunk


def bounded_args(args):
    encoded = json.dumps(args, ensure_ascii=True, default=str)
    if len(encoded) <= MAX_TOOL_EVENT_CHARS:
        return args
    # Retain ordinary scalar paths/commands for editor locations even when a content field is large.
    result = {}
    remaining = MAX_TOOL_EVENT_CHARS // 2
    for key, value in args.items():
        if remaining <= 0 or len(result) >= 64:
            break
        name = str(key)[:256]
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=True, default=str)
        text = text[:min(4096, remaining)]
        result[name] = text
        remaining -= len(json.dumps([name, text], ensure_ascii=True))
    return result


def bounded_result(result, is_error, tool_name=None):
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=True, default=str)
    if len(text) <= MAX_TOOL_EVENT_CHARS:
        return text
    if tool_name == "clarify":
        structured = _clarify_event(text, MAX_TOOL_EVENT_CHARS)
        if structured is not None:
            return structured
    # ACP reads errors from the result as well as the event flag; keep valid JSON after truncation.
    return json.dumps({'error' if is_error else 'output': text[:MAX_TOOL_EVENT_CHARS // 2], 'truncated': True})

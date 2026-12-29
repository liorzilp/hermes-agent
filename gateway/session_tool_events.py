"""Viewer payload limits; the full tool input/output stays in canonical history."""
import json

MAX_TOOL_EVENT_CHARS = 64 * 1024
_RECOMMENDED_SUFFIX = " (Recommended)"


def _shrink_text(value):
    """Halve a long string for display, marking the cut with an ellipsis and keeping
    a trailing recommendation label (a clarify option's label names its meaning)."""
    suffix = value[-len(_RECOMMENDED_SUFFIX):]
    label = suffix if suffix.lower() == _RECOMMENDED_SUFFIX.lower() else ""
    body = value[: len(value) - len(label)] if label else value
    keep = len(body) // 2
    shrunk = (body[:keep].rstrip() if keep else body[:1]) + "…" + label
    if len(shrunk) >= len(value):
        shrunk = "…" + label
    if len(shrunk) >= len(value):
        shrunk = "…"
    return shrunk


def _string_slots(node, out):
    if isinstance(node, dict):
        for key, value in node.items():
            if isinstance(value, str):
                out.append((node, key, value))
            else:
                _string_slots(value, out)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            if isinstance(value, str):
                out.append((node, index, value))
            else:
                _string_slots(value, out)


def _bounded_json(text, limit):
    """Keep a JSON result's structure — keys, statuses, answers — and shorten its
    longest strings until it fits, marking the cut with ``truncated: true``."""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, (dict, list)):
        return None
    if isinstance(data, dict):
        data["truncated"] = True
    while True:
        encoded = json.dumps(data, ensure_ascii=True, default=str)
        if len(encoded) <= limit:
            return encoded
        slots = []
        _string_slots(data, slots)
        if not slots:
            return None
        container, key, value = max(slots, key=lambda slot: len(slot[2]))
        if len(value) <= 1:
            return None
        shrunk = _shrink_text(value)
        if shrunk == value:
            return None
        container[key] = shrunk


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


def bounded_result(result, is_error):
    text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=True, default=str)
    if len(text) <= MAX_TOOL_EVENT_CHARS:
        return text
    structured = _bounded_json(text, MAX_TOOL_EVENT_CHARS)
    if structured is not None:
        return structured
    # ACP reads errors from the result as well as the event flag; keep valid JSON after truncation.
    return json.dumps({'error' if is_error else 'output': text[:MAX_TOOL_EVENT_CHARS // 2], 'truncated': True})

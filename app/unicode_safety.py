"""Unicode boundary sanitation for malformed UTF-16 surrogate code points."""
from __future__ import annotations

import re
from typing import Any

_SURROGATE = re.compile(r"[\ud800-\udbff][\udc00-\udfff]|[\ud800-\udfff]")


def sanitize_text(value: str) -> str:
    """Repair lone UTF-16 surrogates while preserving valid pairs and all other text."""
    if not isinstance(value, str) or not any(0xD800 <= ord(ch) <= 0xDFFF for ch in value):
        return value

    def replace(match: re.Match[str]) -> str:
        token = match.group(0)
        if len(token) == 2:
            high, low = ord(token[0]), ord(token[1])
            if 0xD800 <= high <= 0xDBFF and 0xDC00 <= low <= 0xDFFF:
                return chr(0x10000 + ((high - 0xD800) << 10) + (low - 0xDC00))
        return "\ufffd"

    return _SURROGATE.sub(replace, value)


def sanitize_text_tree(value: Any, _seen: set[int] | None = None) -> Any:
    """Sanitize nested strings/containers and mutable message-like objects in place."""
    if isinstance(value, str):
        return sanitize_text(value)
    if value is None or isinstance(value, (bytes, bytearray, int, float, bool, complex)):
        return value
    seen = _seen if _seen is not None else set()
    ident = id(value)
    if ident in seen:
        return value
    seen.add(ident)

    if isinstance(value, dict):
        repaired = [(sanitize_text_tree(k, seen), sanitize_text_tree(v, seen)) for k, v in list(value.items())]
        value.clear()
        value.update(repaired)
        return value
    if isinstance(value, list):
        for index, item in enumerate(value):
            value[index] = sanitize_text_tree(item, seen)
        return value
    if isinstance(value, tuple):
        return tuple(sanitize_text_tree(item, seen) for item in value)
    if isinstance(value, set):
        repaired = {sanitize_text_tree(item, seen) for item in value}
        value.clear()
        value.update(repaired)
        return value

    # Pydantic Message/ToolCall/ToolResult and SimpleNamespace-like objects.
    fields = getattr(value, "__dict__", None)
    if isinstance(fields, dict):
        for name, item in list(fields.items()):
            try:
                repaired = sanitize_text_tree(item, seen)
                if repaired is not item:
                    setattr(value, name, repaired)
            except Exception:
                try:
                    fields[name] = repaired
                except Exception:
                    pass
    return value


def sanitize_messages(messages: Any) -> Any:
    return sanitize_text_tree(messages)

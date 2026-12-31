"""Small streaming detector for degenerate repeated model output."""
from __future__ import annotations
import re
from dataclasses import dataclass
from typing import Optional

@dataclass(frozen=True)
class LoopDetection:
    detected: bool
    channel: str
    repeated_len: int = 0
    repeats: int = 0
    sample: str = ""

class StreamingLoopGuard:
    """Detect exact repeated long blocks in a bounded rolling stream window."""
    def __init__(self, window_chars: int = 6000):
        self.window_chars = max(1200, int(window_chars))
        self._buffers = {"reasoning": "", "content": ""}
        self._scanned = {"reasoning": 0, "content": 0}
        self._total = {"reasoning": 0, "content": 0}
        self._result: Optional[LoopDetection] = None

    @staticmethod
    def _normalize(value: str) -> str:
        return re.sub(r"\s+", " ", str(value or ""))

    def _feed(self, channel: str, chunk: str) -> LoopDetection:
        if self._result:
            return self._result
        incoming = str(chunk or "")
        if not incoming:
            return LoopDetection(False, channel)
        self._total[channel] += len(incoming)
        buf = self._normalize(self._buffers[channel] + incoming)
        if len(buf) > self.window_chars:
            buf = buf[-self.window_chars:]
        self._buffers[channel] = buf
        # A bounded rolling window is enough; scanning every 32 chars repeatedly
        # compares the same 6 KB buffer and creates avoidable CPU load on long streams.
        if self._total[channel] - self._scanned[channel] < 256 or len(buf) < 360:
            return LoopDetection(False, channel)
        self._scanned[channel] = self._total[channel]
        limit = min(1800, len(buf) // 3)
        minimum = 120 if channel == "reasoning" else 180
        for size in range(limit, minimum - 1, -1):
            a = buf[-size:]
            if buf[-2 * size:-size] != a or buf[-3 * size:-2 * size] != a:
                continue
            if channel == "content":
                tail = buf[-3 * size:]
                if chr(96) * 3 in tail or re.search(r"(?m)^\s*\|.*\|", tail):
                    continue
                if re.search(r"(?m)^\s*(?:<[/!?a-zA-Z][^>]*>|[{[]|[.#@][\w-]+\s*[{])", tail):
                    continue
                if tail.count("{") > 3 or tail.count("<") > 6:
                    continue
            self._result = LoopDetection(True, channel, size, 3, a[:180].strip())
            return self._result
        return LoopDetection(False, channel)

    def feed_reasoning(self, chunk: str) -> LoopDetection:
        return self._feed("reasoning", chunk)

    def feed_content(self, chunk: str) -> LoopDetection:
        return self._feed("content", chunk)

    @property
    def detection(self) -> Optional[LoopDetection]:
        return self._result


class LoopRecoveryBudget:
    """Allows one and only one automatic recovery attempt per model turn."""
    def __init__(self):
        self.attempted = False

    def claim(self) -> bool:
        if self.attempted:
            return False
        self.attempted = True
        return True


def build_recovery_settings(settings, thinking_level: str, model: str, provider: str, max_tokens: int):
    """Return a temporary settings copy; never mutate the session's base settings."""
    from dataclasses import replace, is_dataclass
    temperature = float(getattr(settings, "temperature", 0.7) or 0.7)
    temporary_temperature = 0.6 if temperature < 0.5 else temperature
    extra = dict(getattr(settings, "extra_body", None) or {})
    lower = {"high": "medium", "medium": "low"}.get(str(thinking_level or "").lower())
    if lower:
        try:
            from app.reasoning_config import resolve_thinking
            extra = resolve_thinking(lower, model, provider, max_tokens=max_tokens, base_url=str(getattr(settings, "base_url", "") or ""))
        except Exception:
            # Unsupported provider/model: keep the original valid reasoning config.
            extra = dict(getattr(settings, "extra_body", None) or {})
    updates = {"temperature": temporary_temperature, "extra_body": extra}
    if callable(getattr(settings, "model_copy", None)):
        return settings.model_copy(update=updates)
    if is_dataclass(settings):
        return replace(settings, **updates)
    clone = __import__("copy").copy(settings)
    for key, value in updates.items():
        setattr(clone, key, value)
    return clone

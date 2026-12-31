"""Minimal LLM client interface and stream helpers.

Adapted in part from nanoMuse (GNU GPL-3.0-or-later); see NOTICE for attribution.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Callable
from typing import Any

from app.core.schema import LLMResponse, Message

DeltaCallback = Callable[[str], None]

_THINK_RE = re.compile(r"<think>(.*?)</think>", re.DOTALL)

_NO_TOOLS_RE = re.compile(
    r"(does not|doesn'?t|is not|isn'?t|are not|aren'?t|not) support(ed)?\b[^.]{0,40}\b(tool|function)"
    r"|\b(tool|function)[^.]{0,40}\b(not supported|unsupported|not available)"
    r"|enable-auto-tool-choice",
    re.IGNORECASE,
)


class ToolsUnsupported(Exception):
    """Raised when an endpoint rejects the ``tools`` field."""


def says_no_tools(message: str) -> bool:
    return bool(_NO_TOOLS_RE.search(message or ""))


class BaseLLM(ABC):
    name: str = "base"
    supports_native_tools: bool = True
    vision_available: bool | None = None

    @abstractmethod
    async def ask(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        tool_choice: str = "auto",
        on_delta: DeltaCallback | None = None,
        on_reasoning_delta: DeltaCallback | None = None,
        max_tokens: int | None = None,
    ) -> LLMResponse:
        """Send a conversation and return one assistant turn."""

    async def close(self) -> None:
        return None


def split_think(content: str | None) -> tuple[str | None, str | None]:
    """Extract ``<think>...</think>`` blocks from non-streamed content."""
    if not content:
        return content, None
    reasoning_parts = _THINK_RE.findall(content)
    if not reasoning_parts:
        if "<think>" in content:
            head, _, tail = content.partition("<think>")
            return head.strip() or None, tail.strip() or None
        return content, None
    visible = _THINK_RE.sub("", content).strip()
    return visible or None, "\n".join(p.strip() for p in reasoning_parts) or None


class ThinkStreamFilter:
    """Streams visible text while diverting ``<think>...</think>`` tags to reasoning."""

    OPEN = "<think>"
    CLOSE = "</think>"

    def __init__(self) -> None:
        self.in_think = False
        self._buf = ""
        self._reasoning: list[str] = []

    @staticmethod
    def _partial_suffix(text: str, tag: str) -> int:
        for k in range(len(tag) - 1, 0, -1):
            if text.endswith(tag[:k]):
                return k
        return 0

    def feed(self, text: str) -> str:
        self._buf += text
        out: list[str] = []
        while self._buf:
            tag = self.CLOSE if self.in_think else self.OPEN
            idx = self._buf.find(tag)
            if idx == -1:
                keep = self._partial_suffix(self._buf, tag)
                chunk, self._buf = (
                    self._buf[: len(self._buf) - keep],
                    self._buf[len(self._buf) - keep :],
                )
                if self.in_think:
                    self._reasoning.append(chunk)
                else:
                    out.append(chunk)
                break
            chunk, self._buf = self._buf[:idx], self._buf[idx + len(tag) :]
            if self.in_think:
                self._reasoning.append(chunk)
            else:
                out.append(chunk)
            self.in_think = not self.in_think
        return "".join(out)

    def flush(self) -> str:
        rest, self._buf = self._buf, ""
        if self.in_think:
            self._reasoning.append(rest)
            return ""
        return rest

    @property
    def reasoning(self) -> str | None:
        text = "".join(self._reasoning).strip()
        return text or None


__all__ = [
    "BaseLLM",
    "DeltaCallback",
    "ThinkStreamFilter",
    "ToolsUnsupported",
    "says_no_tools",
    "split_think",
]

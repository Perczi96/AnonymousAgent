"""Factory returning Nemo's built-in OpenAI-compatible LLM client."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.core.config import LLMSettings
from app.core.llm.openai_chat import OpenAIChatLLM


def create_llm(settings: LLMSettings, data_dir: Path | None = None, **kwargs: Any) -> OpenAIChatLLM:
    _ = data_dir
    return OpenAIChatLLM(settings, transport=kwargs.get("transport"))


__all__ = ["create_llm"]

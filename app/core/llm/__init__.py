"""Built-in OpenAI-compatible LLM client package."""

from app.core.llm.base import (
    BaseLLM,
    DeltaCallback,
    ThinkStreamFilter,
    ToolsUnsupported,
    says_no_tools,
    split_think,
)
from app.core.llm.factory import create_llm
from app.core.llm.openai_chat import (
    EmptyCompletion,
    OpenAIChatLLM,
    PartialStreamError,
    ProviderHTTPError,
)

__all__ = [
    "BaseLLM",
    "DeltaCallback",
    "EmptyCompletion",
    "OpenAIChatLLM",
    "PartialStreamError",
    "ProviderHTTPError",
    "ThinkStreamFilter",
    "ToolsUnsupported",
    "create_llm",
    "says_no_tools",
    "split_think",
]

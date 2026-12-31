"""Minimal settings models for Nemo core runtime.

Adapted in part from nanoMuse (GNU GPL-3.0-or-later); see NOTICE for attribution.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class LLMSettings(BaseModel):
    provider: str = "openai"
    model: str = "deepseek-flash"
    base_url: str | None = "https://api.deepseek.com"
    api_key: str = ""
    max_tokens: int = 4096
    temperature: float = 0.3
    timeout: float = 180.0
    max_retries: int = 5
    stream: bool = True
    tool_mode: Literal["auto", "native", "prompt"] = "auto"
    vision: Literal["auto", "on", "off"] = "auto"
    pass_reasoning: bool = False
    image_model: str = ""
    video_model: str = ""
    video_base_url: str = ""
    proxy: str = ""
    extra_headers: dict[str, str] = Field(default_factory=dict)
    extra_body: dict[str, Any] = Field(default_factory=dict)

    @field_validator("provider")
    @classmethod
    def _normalize_provider(cls, v: str) -> str:
        value = str(v or "openai").strip()
        return value or "openai"

    @field_validator("base_url")
    @classmethod
    def _strip_slash(cls, v: str | None) -> str | None:
        return v.rstrip("/") if v else v

    @property
    def protocol(self) -> str:
        return "openai"

    @property
    def endpoint(self) -> str | None:
        return self.base_url


class SearchSettings(BaseModel):
    provider: Literal[
        "duckduckgo", "brave", "tavily", "serply", "you", "parallel", "keenable", "searxng"
    ] = "duckduckgo"
    api_key: str = ""
    base_url: str = ""
    fallback: bool = True


class SentinelRule(BaseModel):
    tool: str = "*"
    match: dict[str, str] = Field(default_factory=dict)
    action: Literal["allow", "ask", "deny"] = "ask"
    reason: str = ""


class SentinelSettings(BaseModel):
    mode: Literal["ask", "strict", "auto"] = "ask"
    always_ask_tools: list[str] = Field(default_factory=lambda: ["send_email", "shell"])
    always_allow_tools: list[str] = Field(default_factory=list)
    deny_tools: list[str] = Field(default_factory=list)
    egress_allowlist: list[str] = Field(
        default_factory=lambda: [
            "duckduckgo.com",
            "*.duckduckgo.com",
            "wikipedia.org",
            "*.wikipedia.org",
            "github.com",
            "*.github.com",
            "*.githubusercontent.com",
            "pypi.org",
            "*.pypi.org",
        ]
    )
    rules: list[SentinelRule] = Field(default_factory=list)
    audit_file: Path | None = None
    taint_tracking: bool = True


__all__ = ["LLMSettings", "SearchSettings", "SentinelRule", "SentinelSettings"]

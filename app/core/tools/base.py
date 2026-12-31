"""Tool base classes, argument helpers and collection container.

Adapted in part from nanoMuse (GNU GPL-3.0-or-later); see NOTICE for attribution.
"""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.core.schema import STEP_KEY, RiskLevel, ToolResult

logger = logging.getLogger(__name__)


class CallAssessment(BaseModel):
    """Per-call risk assessment handed to Sentinel."""

    risk: RiskLevel = RiskLevel.SAFE
    reads_private_data: bool = False
    egress: bool = False
    egress_target: str | None = None
    egress_configured: bool = False
    target: str | None = None
    summary: str = ""
    warnings: list[str] = Field(default_factory=list)


# Kept byte-identical to preserve KV-cache stability across tool schemas.
STEP_PARAM: dict[str, Any] = {
    "type": "string",
    "description": (
        "What this step does, for the person watching: a few words in their language, "
        "e.g. '打开携程网站' or 'Check the login page'. Shown under your avatar while the "
        "tool runs. Always fill it in."
    ),
}


def with_step(parameters: dict[str, Any]) -> dict[str, Any]:
    props = parameters.get("properties")
    if not isinstance(props, dict) or STEP_KEY in props:
        return parameters
    return {**parameters, "properties": {**props, STEP_KEY: STEP_PARAM}}


def short_json(args: dict[str, Any], limit: int = 200) -> str:
    text = json.dumps(args, ensure_ascii=False, default=str)
    return text if len(text) <= limit else text[: limit - 3] + "..."


def number_arg(value: Any, default: float, low: float, high: float) -> float:
    if value is None or isinstance(value, bool):
        n = float(default)
    elif isinstance(value, (int, float)):
        n = float(value)
    else:
        try:
            n = float(str(value).strip())
        except ValueError:
            n = float(default)
    if n != n:
        n = float(default)
    return max(low, min(n, high))


def int_arg(value: Any, default: int, low: int, high: int) -> int:
    return int(number_arg(value, default, low, high))


class BaseTool(ABC, BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True)

    name: str
    description: str
    parameters: dict[str, Any] = Field(default_factory=lambda: {"type": "object", "properties": {}})

    risk: RiskLevel = RiskLevel.SAFE
    reads_private_data: bool = False
    egress: bool = False
    accepts_secrets: bool = False

    async def __call__(self, **kwargs: Any) -> ToolResult:
        return await self.execute(**kwargs)

    @abstractmethod
    async def execute(self, **kwargs: Any) -> ToolResult:
        """Execute the tool and return a ``ToolResult``."""

    def to_param(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": with_step(self.parameters),
            },
        }

    def assess(self, args: dict[str, Any]) -> CallAssessment:
        return CallAssessment(
            risk=self.risk,
            reads_private_data=self.reads_private_data,
            egress=self.egress,
            summary=f"{self.name}({short_json(args)})",
        )

    async def cleanup(self) -> None:
        return None


async def safe_execute(tool: BaseTool, args: dict[str, Any] | None = None) -> ToolResult:
    args = args or {}
    if "__raw__" in args:
        raw = str(args["__raw__"])
        hint = (
            " The JSON stops mid-way, so the arguments were probably cut off in transit: "
            "call the tool again with less content at a time (write the file in parts with "
            "`append`, or generate it with python_execute)."
            if len(raw) > 1000
            else ""
        )
        return ToolResult.fail(
            f"arguments for {tool.name} were not valid JSON ({len(raw)} chars): "
            f"...{raw[-120:]}{hint}"
        )
    try:
        result = await tool.execute(**args)
    except TypeError as exc:
        tb = exc.__traceback__
        if tb is not None and tb.tb_next is None:
            return ToolResult.fail(f"bad arguments for {tool.name}: {exc}")
        logger.exception("tool %s crashed", tool.name)
        return ToolResult.fail(f"TypeError: {exc}")
    except Exception as exc:
        logger.exception("tool %s crashed", tool.name)
        return ToolResult.fail(f"{type(exc).__name__}: {exc}")
    if not isinstance(result, ToolResult):
        result = ToolResult(output=str(result))
    return result


class ToolCollection:
    """Ordered, name-addressable collection of tools."""

    def __init__(self, *tools: BaseTool):
        self.tools: list[BaseTool] = []
        self.tool_map: dict[str, BaseTool] = {}
        self.add(*tools)

    def add(self, *tools: BaseTool) -> ToolCollection:
        for tool in tools:
            if tool.name in self.tool_map:
                logger.warning("tool '%s' already registered; replacing", tool.name)
                self.tools = [t for t in self.tools if t.name != tool.name]
            self.tools.append(tool)
            self.tool_map[tool.name] = tool
        return self

    def remove(self, name: str) -> None:
        self.tool_map.pop(name, None)
        self.tools = [t for t in self.tools if t.name != name]

    def get(self, name: str) -> BaseTool | None:
        return self.tool_map.get(name)

    def to_params(self) -> list[dict[str, Any]]:
        return [t.to_param() for t in self.tools]

    async def execute(self, name: str, args: dict[str, Any] | None = None) -> ToolResult:
        tool = self.get(name)
        if tool is None:
            return ToolResult.fail(f"unknown tool: {name}")
        return await safe_execute(tool, args)

    async def cleanup(self) -> None:
        for tool in self.tools:
            try:
                await tool.cleanup()
            except Exception as exc:
                logger.warning("cleanup of %s failed: %s", tool.name, exc)

    def __iter__(self):
        return iter(self.tools)

    def __len__(self) -> int:
        return len(self.tools)

    def __contains__(self, name: object) -> bool:
        return name in self.tool_map


__all__ = [
    "STEP_PARAM",
    "BaseTool",
    "CallAssessment",
    "ToolCollection",
    "int_arg",
    "number_arg",
    "safe_execute",
    "short_json",
    "with_step",
]

"""Tool definitions: one pydantic model per tool is the single source of truth.

The same model produces the JSON Schema we show the LLM (Tool.spec) and
validates the arguments the LLM sends back (done in agent.execute_tool_call).
So the schema can never drift from the validation.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, is_dataclass
from datetime import date, datetime
from typing import Any

from pydantic import BaseModel

from scout.llm.base import ToolSpec


class ToolError(Exception):
    """An expected failure the model should see and can recover from (e.g. unknown id).

    The message is sent to the model as an error result, so write it for the
    model: say what went wrong and what to do instead.
    """


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    # Receives an instance of args_model; returns anything serialize_result handles.
    fn: Callable[[Any], object]

    def spec(self) -> ToolSpec:
        return ToolSpec(
            name=self.name,
            description=self.description,
            input_schema=self.args_model.model_json_schema(),
        )


class ToolRegistry:
    def __init__(self, tools: Iterable[Tool]) -> None:
        self._tools: dict[str, Tool] = {}
        for tool in tools:
            if tool.name in self._tools:
                raise ValueError(f"Duplicate tool name: {tool.name}")
            self._tools[tool.name] = tool

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> list[str]:
        return list(self._tools)

    def specs(self) -> list[ToolSpec]:
        # Stable order matters later for prompt caching: same tools, same bytes.
        return [tool.spec() for tool in self._tools.values()]


def shorten(text: str, limit: int) -> str:
    """Cut at a word boundary and mark the cut. Given half a word, the model guesses the rest."""
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(None, 1)[0] + " …"


def serialize_result(value: object) -> str:
    """Turn a tool's return value into the string the model receives (compact JSON)."""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, default=_json_default, separators=(",", ":"))


def _json_default(value: object) -> object:
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json", exclude_none=True)
    if is_dataclass(value) and not isinstance(value, type):
        return asdict(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"Cannot serialize {type(value).__name__}")

"""Tools the agent can call."""

from __future__ import annotations

from pathlib import Path

from scout.data.repository import JobRepository

from .cv import make_cv_tool
from .jobs import make_job_tools
from .registry import Tool, ToolError, ToolRegistry

__all__ = ["Tool", "ToolError", "ToolRegistry", "build_registry"]


def build_registry(repo: JobRepository, cv_path: Path) -> ToolRegistry:
    return ToolRegistry([*make_job_tools(repo), make_cv_tool(repo, cv_path)])

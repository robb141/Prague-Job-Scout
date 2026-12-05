"""Tools the agent can call."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from scout.data.repository import JobRepository

from .cv import make_cv_tool
from .jobs import make_job_tools
from .registry import Tool, ToolError, ToolRegistry

if TYPE_CHECKING:
    from scout.rag.retriever import Retriever

__all__ = ["Tool", "ToolError", "ToolRegistry", "build_registry"]


def build_registry(repo: JobRepository, cv_path: Path, retriever: Retriever | None = None) -> ToolRegistry:
    """semantic_search is registered only when a retriever (vector DB + embeddings) is available."""
    tools = [*make_job_tools(repo), make_cv_tool(repo, cv_path)]
    if retriever is not None:
        from .semantic import make_semantic_tool

        tools.insert(0, make_semantic_tool(retriever))
    return ToolRegistry(tools)

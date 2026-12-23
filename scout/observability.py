"""Structured logs and lightweight traces, standard library only.

One question = one trace. Each model call, tool call, embedding request and
vector search is a span with its duration, and model calls also carry tokens
and cost. Spans are logged as they end, through the "scout.trace" logger:

    SCOUT_LOG_FORMAT=json  one JSON object per line (for a log pipeline)
    SCOUT_LOG_FORMAT=text  readable lines (default)
    SCOUT_LOG_LEVEL=INFO   show spans (default WARNING: only problems)

Attribute names follow the OpenTelemetry GenAI semantic conventions
(gen_ai.*), so moving to a real OpenTelemetry exporter later means replacing
this module, not renaming fields in dashboards. The Anthropic SDK can also emit
its own OpenTelemetry spans; see docs/LEARNINGS.md, Phase 4.

Privacy: spans hold metadata only (names, sizes, durations, tokens). Prompts,
tool results and the CV are never logged. Tool arguments (search terms) are
logged only with SCOUT_LOG_CONTENT=true.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import secrets
import sys
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

trace_logger = logging.getLogger("scout.trace")

_RESERVED = set(vars(logging.makeLogRecord({}))) | {"message", "asctime"}


@dataclass
class Span:
    name: str
    trace_id: str
    span_id: str
    parent_id: str | None
    attributes: dict[str, Any] = field(default_factory=dict)
    start: float = field(default_factory=time.perf_counter)
    duration_ms: float = 0.0
    status: str = "ok"  # ok | error

    def set(self, **attributes: Any) -> None:
        """Add attributes; dotted OpenTelemetry names can be passed via **{"gen_ai.x": 1}."""
        self.attributes.update(attributes)


@dataclass
class Trace:
    trace_id: str
    spans: list[Span] = field(default_factory=list)  # finished spans, in end order


_current_trace: contextvars.ContextVar[Trace | None] = contextvars.ContextVar("scout_trace", default=None)
_current_span: contextvars.ContextVar[Span | None] = contextvars.ContextVar("scout_span", default=None)


def _new_id(nbytes: int) -> str:
    return secrets.token_hex(nbytes)


@contextmanager
def start_trace() -> Iterator[Trace]:
    """A new trace for one question. Spans opened inside it belong to it."""
    current = Trace(_new_id(16))
    token = _current_trace.set(current)
    try:
        yield current
    finally:
        _current_trace.reset(token)


@contextmanager
def span(name: str, **attributes: Any) -> Iterator[Span]:
    """Time a block. Outside a trace, a throwaway trace is created so nothing is lost."""
    current_trace = _current_trace.get()
    if current_trace is None:
        with start_trace(), span(name, **attributes) as inner:
            yield inner
        return
    parent = _current_span.get()
    current = Span(name, current_trace.trace_id, _new_id(8), parent.span_id if parent else None, dict(attributes))
    token = _current_span.set(current)
    try:
        yield current
    except BaseException as exc:
        current.status = "error"
        current.set(**{"error.type": type(exc).__name__})
        raise
    finally:
        _current_span.reset(token)
        current.duration_ms = round((time.perf_counter() - current.start) * 1000, 1)
        current_trace.spans.append(current)
        trace_logger.info(
            "%s %.0f ms",
            name,
            current.duration_ms,
            extra={
                "event": "span",
                "trace_id": current.trace_id,
                "span_id": current.span_id,
                "parent_id": current.parent_id,
                "span": name,
                "duration_ms": current.duration_ms,
                "status": current.status,
                **{f"attr:{key}": value for key, value in current.attributes.items()},
            },
        )


def log_content() -> bool:
    return os.environ.get("SCOUT_LOG_CONTENT", "").lower() in {"1", "true", "yes"}


def redact_url(url: str) -> str:
    """postgresql://scout:secret@db:5432/scout -> postgresql://scout:***@db:5432/scout"""
    parts = urlsplit(url)
    if parts.password is None:
        return url
    netloc = parts.netloc.replace(f":{parts.password}@", ":***@", 1)
    return urlunsplit(parts._replace(netloc=netloc))


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        attributes: dict[str, Any] = {}
        for key, value in vars(record).items():
            if key.startswith("attr:"):
                attributes[key[5:]] = value
            elif key not in _RESERVED:
                data[key] = value
        if attributes:
            data["attributes"] = attributes
        if record.exc_info:
            data["exception"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False, default=str)


class TextFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        text = f"{record.levelname} {record.name}: {record.getMessage()}"
        attributes = {key[5:]: value for key, value in vars(record).items() if key.startswith("attr:")}
        if attributes:
            text += "  " + " ".join(f"{key}={value}" for key, value in attributes.items())
        if record.exc_info:
            text += "\n" + self.formatException(record.exc_info)
        return text


def configure_logging(env: Mapping[str, str] = os.environ, stream: Any = None) -> None:
    """Log to stderr (stdout is for answers), in the format and level the environment asks for."""
    handler = logging.StreamHandler(stream or sys.stderr)
    handler.setFormatter(JsonFormatter() if env.get("SCOUT_LOG_FORMAT", "text") == "json" else TextFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(env.get("SCOUT_LOG_LEVEL", "WARNING").upper())
    # Third-party request logs would duplicate our spans (and httpx logs full URLs).
    for noisy in ("httpx", "httpx2", "httpcore", "anthropic", "openai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def waterfall(trace: Trace) -> str:
    """A readable summary of a finished trace, children indented under parents, in start order."""
    children: dict[str | None, list[Span]] = {}
    for item in sorted(trace.spans, key=lambda s: s.start):
        children.setdefault(item.parent_id, []).append(item)
    origin = min((s.start for s in trace.spans), default=0.0)
    lines: list[str] = []

    def walk(parent: str | None, depth: int) -> None:
        for item in children.get(parent, []):
            offset = (item.start - origin) * 1000
            extra = []
            attrs = item.attributes
            if "gen_ai.usage.output_tokens" in attrs:
                extra.append(f"{attrs['gen_ai.usage.input_tokens']} in / {attrs['gen_ai.usage.output_tokens']} out")
            elif "gen_ai.usage.input_tokens" in attrs:
                extra.append(f"{attrs['gen_ai.usage.input_tokens']} tokens")
            if attrs.get("scout.cost_usd") is not None:
                extra.append(f"${attrs['scout.cost_usd']:.4f}")
            if item.status != "ok":
                extra.append(item.status.upper())
            lines.append(
                f"{offset:7.0f} ms {item.duration_ms:7.0f} ms  {'  ' * depth}{item.name}"
                + (f"  ({', '.join(extra)})" if extra else "")
            )
            walk(item.span_id, depth + 1)

    walk(None, 0)
    return f"trace {trace.trace_id}\n  start   duration\n" + "\n".join(lines)

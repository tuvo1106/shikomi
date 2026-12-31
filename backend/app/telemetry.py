"""The only importer of the ozymandias SDK (`ozy`): metrics, traces and JSON logs.

Inert until `OZY_AGENT_HOST` is set. Never put an id, an email or a raw path in a metric tag: each
value is a new series. See DESIGN.md §2.1.
"""
import asyncio
import functools
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import contextmanager
from typing import Any

import ozy
from ozy import statsd
from ozy.integrations.arq import traced
from ozy.integrations.asgi import TraceMiddleware
from ozy.integrations.logging import JSONFormatter

from app.config import get_settings

__all__ = ["TraceMiddleware", "count", "enabled", "gauge", "init_telemetry", "job", "observe", "span"]

# Not `httpx`: the breached-password lookup has a prefix of the password's hash in its URL.
TRACE_INTEGRATIONS = ["sqlalchemy", "redis", "arq", "logging"]


def init_telemetry(service: str) -> None:
    """Enable the SDK for this process if an agent host is set, tagging everything as `service`."""
    settings = get_settings()
    ozy.init(service=service, env=settings.ozy_env, version=settings.ozy_version,
             agent_host=settings.ozy_agent_host or "",
             trace_sample_rate=settings.ozy_trace_sample_rate,
             integrations=TRACE_INTEGRATIONS)
    if settings.ozy_agent_host:
        _install_json_logging(service)


# uvicorn and arq configure their own handlers, so the root logger alone would miss them.
_JSON_LOGGERS = ("", "uvicorn", "uvicorn.error", "uvicorn.access", "arq", "arq.worker")


def _install_json_logging(service: str) -> None:
    """Make every log line one JSON object, with the active `trace_id`."""
    formatter = JSONFormatter(service=service)
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.StreamHandler())  # else our warnings go out as bare text
    for name in _JSON_LOGGERS:
        for handler in logging.getLogger(name).handlers:
            handler.setFormatter(formatter)


def enabled() -> bool:
    """True when metrics are actually being sent (an agent host is configured)."""
    return statsd.enabled


def _tags(tags: dict[str, Any]) -> list[str]:
    return [f"{k}:{v}" for k, v in tags.items() if v is not None]


def count(name: str, value: int = 1, **tags: Any) -> None:
    """Add `value` to counter `name`. Tags that are `None` are dropped."""
    statsd.increment(name, value, tags=_tags(tags))


def gauge(name: str, value: float, **tags: Any) -> None:
    """Set gauge `name` to `value`."""
    statsd.gauge(name, value, tags=_tags(tags))


@contextmanager
def observe(prefix: str, **tags: Any):
    """Time a block and record `<prefix>.duration` (ms, distribution) and `<prefix>.count`.

    Yields an object whose `outcome` the caller may set. Otherwise it is `"ok"`, `"error"` if the
    block raises, or `"cancelled"`, which is how arq ends a job at its timeout.
    """
    obs = _Observation()
    started = time.perf_counter()
    try:
        yield obs
    except BaseException as exc:
        if obs.outcome is None:
            obs.outcome = "cancelled" if isinstance(exc, asyncio.CancelledError) else "error"
        raise
    finally:
        all_tags = _tags({**tags, "outcome": obs.outcome or "ok"})
        statsd.distribution(f"{prefix}.duration", (time.perf_counter() - started) * 1000.0,
                            tags=all_tags)
        statsd.increment(f"{prefix}.count", tags=all_tags)


@contextmanager
def span(name: str, *, resource: str | None = None, **tags: Any):
    """Time a block as a child span of the active trace, if there is one.

    `resource` is what the service page groups by, so it must be a bounded value (a language).
    Ids belong in `tags`.
    """
    with ozy.tracer.trace(name, resource=resource, type="worker",
                          tags={k: str(v) for k, v in tags.items() if v is not None}) as sp:
        yield sp


class _Observation:
    outcome: str | None = None


def job(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
    """Wrap an arq job function so each run records `arq.job.duration` / `arq.job.count`.

    Every job must be registered through this: it also strips the trace context that the API adds
    to a job's kwargs (see AGENTS.md on deploy order).
    """
    @functools.wraps(fn)
    async def wrapper(ctx, *args, **kwargs):
        with observe("arq.job", function=fn.__name__):
            return await fn(ctx, *args, **kwargs)

    return traced(wrapper)

"""Structured logging with trace correlation.

Every log line is a JSON object carrying ``timestamp``, ``level``, ``event``, ``service``,
``env``, and — when a span is active — ``trace_id`` and ``span_id``, so a log line in Loki can be
pivoted to a trace in Tempo. Secrets are redacted by a processor rather than by remembering not to
log them.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import MutableMapping
from typing import Any, Final

import structlog
from structlog.typing import EventDict, WrappedLogger

from tideline.common.config import get_settings

#: Keys whose values are replaced with ``***`` wherever they appear in a log event.
REDACT_KEYS: Final[frozenset[str]] = frozenset(
    {
        "password",
        "secret",
        "token",
        "api_key",
        "apikey",
        "client_secret",
        "authorization",
        "cookie",
        "set-cookie",
        "private_key",
        "signing_key",
        "master_key",
        "data_key",
        "sasl_password",
        "connection_string",
        "access_token",
        "refresh_token",
        "id_token",
    }
)

REDACTED: Final[str] = "***"

_configured = False


def _redact(_logger: WrappedLogger, _name: str, event_dict: EventDict) -> EventDict:
    """Replace the value of any sensitive key, at any depth."""

    def scrub(value: Any) -> Any:
        if isinstance(value, MutableMapping):
            return {
                key: (REDACTED if key.lower() in REDACT_KEYS else scrub(item))
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [scrub(item) for item in value]
        return value

    for key in list(event_dict):
        if key.lower() in REDACT_KEYS:
            event_dict[key] = REDACTED
        else:
            event_dict[key] = scrub(event_dict[key])
    return event_dict


def _add_trace_context(_logger: WrappedLogger, _name: str, event_dict: EventDict) -> EventDict:
    """Attach the active OpenTelemetry trace and span ids when tracing is on."""
    try:
        from opentelemetry import trace
    except ImportError:  # pragma: no cover - otel extra not installed
        return event_dict

    span = trace.get_current_span()
    context = span.get_span_context()
    if context.is_valid:
        event_dict["trace_id"] = format(context.trace_id, "032x")
        event_dict["span_id"] = format(context.span_id, "016x")
    return event_dict


def configure_logging(*, force: bool = False) -> None:
    """Configure structlog and the standard library root logger.

    Idempotent: calling it twice is a no-op unless *force* is True. Libraries that log through
    :mod:`logging` are routed into the same renderer, so output stays machine-readable.
    """
    global _configured
    if _configured and not force:
        return

    settings = get_settings()
    level = getattr(logging, settings.log_level)

    shared_processors: list[structlog.typing.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        # Not `structlog.stdlib.add_logger_name`: it reads `.name` off the underlying logger, and
        # this configuration prints through a PrintLogger, which has none. `get_logger` binds the
        # module name itself, so every line still carries one.
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="timestamp"),
        structlog.processors.StackInfoRenderer(),
        _add_trace_context,
        _redact,
    ]

    renderer: structlog.typing.Processor
    if settings.log_json:
        shared_processors.append(structlog.processors.format_exc_info)
        renderer = structlog.processors.JSONRenderer(sort_keys=True)
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=False)

    structlog.configure(
        processors=[*shared_processors, renderer],
        wrapper_class=structlog.make_filtering_bound_logger(level),
        logger_factory=structlog.PrintLoggerFactory(file=sys.stderr),
        cache_logger_on_first_use=True,
    )

    logging.basicConfig(format="%(message)s", stream=sys.stderr, level=level, force=True)
    for noisy in ("urllib3", "botocore", "s3transfer", "asyncio", "httpx", "httpcore"):
        logging.getLogger(noisy).setLevel(max(level, logging.WARNING))

    _configured = True


def get_logger(name: str, **initial: Any) -> structlog.stdlib.BoundLogger:
    """Return a bound logger carrying the service identity and any initial context.

    Args:
        name: usually ``__name__``.
        **initial: context bound to every line from this logger.
    """
    configure_logging()
    settings = get_settings()
    logger: structlog.stdlib.BoundLogger = structlog.get_logger(name).bind(
        logger=name,
        service=settings.service_name,
        env=settings.env,
        **initial,
    )
    return logger


def bind_context(**values: Any) -> None:
    """Bind values into the context of every subsequent log line in this task.

    Used at request and micro-batch boundaries to attach ``tenant_id``, ``request_id``,
    ``batch_id`` or ``run_id`` without threading them through every call.
    """
    structlog.contextvars.bind_contextvars(**values)


def clear_context() -> None:
    """Clear the task-local log context. Call at the end of a request or batch."""
    structlog.contextvars.clear_contextvars()

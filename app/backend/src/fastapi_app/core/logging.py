"""
Centralized configuration for the application's structured logging.

This module provides the setup_logging function and request ID middleware
for consistent, structured logging across the application using structlog.

The setup_logging function defined here will be imported and called in main.py during app startup.
This approach keeps the main application entry point clean and separates logging concerns.
"""

import logging
import re
import sys
import uuid
from contextvars import ContextVar
from pathlib import Path
from typing import Any, Dict

import httpx
import structlog
from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from .config import Settings

# Context variable for storing request ID across async contexts
request_id_contextvar: ContextVar[str] = ContextVar("request_id", default="")


# A Discord webhook token is a credential. It appears in the request path, and in the
# "{id}/{token}" form that is encrypted for storage. Either can also arrive percent-encoded,
# any number of times: a URL pasted into a search box is logged as part of a query string.
_SLASH = r"(?:/|%(?:25)*2[Ff])"
_WEBHOOK_TOKEN_PATTERNS = (
    re.compile(rf"(webhooks{_SLASH}\d+{_SLASH})[\w%.~-]+"),
    re.compile(rf"(?<!\d)(\d{{17,20}}{_SLASH})[A-Za-z0-9_%-]{{32,}}"),
)

# uvicorn attaches its own handlers to these and stops propagation, so records logged
# through them never reach the root logger's handlers.
_UVICORN_LOGGER_NAMES = ("uvicorn", "uvicorn.error", "uvicorn.access")


class RedactingFormatter(logging.Formatter):
    """Removes Discord webhook tokens from the text another formatter produced.

    It works on the final string rather than on the record, so tracebacks and
    already-serialised JSON are covered as well as messages.
    """

    def __init__(self, inner: logging.Formatter) -> None:
        super().__init__()
        self.inner = inner

    def format(self, record: logging.LogRecord) -> str:
        rendered = self.inner.format(record)
        for pattern in _WEBHOOK_TOKEN_PATTERNS:
            rendered = pattern.sub(r"\1[redacted]", rendered)
        return rendered


def _is_discord_host(host: str) -> bool:
    return host in ("discord.com", "discordapp.com") or host.endswith(
        (".discord.com", ".discordapp.com")
    )


class DiscordRequestFilter(logging.Filter):
    """Drops httpx's per-request INFO line when the request went to Discord.

    httpx logs the full URL, and in a webhook URL the path is the secret.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args if isinstance(record.args, tuple) else ()
        return not any(isinstance(arg, httpx.URL) and _is_discord_host(arg.host) for arg in args)


def install_discord_request_filter() -> None:
    """Attach the filter to the httpx logger; safe to call repeatedly."""
    httpx_logger = logging.getLogger("httpx")
    if not any(isinstance(f, DiscordRequestFilter) for f in httpx_logger.filters):
        httpx_logger.addFilter(DiscordRequestFilter())


def _redact_uvicorn_handlers() -> None:
    for name in _UVICORN_LOGGER_NAMES:
        for handler in logging.getLogger(name).handlers:
            if not isinstance(handler.formatter, RedactingFormatter):
                handler.setFormatter(RedactingFormatter(handler.formatter or logging.Formatter()))


class RequestIDMiddleware(BaseHTTPMiddleware):
    """
    Middleware that generates a unique request_id for each incoming request
    and binds it to the structlog context using contextvars.
    """

    async def dispatch(self, request: Request, call_next) -> Response:
        # Generate a unique request ID
        request_id = str(uuid.uuid4())

        # Set the request ID in the context variable
        request_id_contextvar.set(request_id)

        # Bind the request ID to structlog context
        structlog.contextvars.clear_contextvars()
        structlog.contextvars.bind_contextvars(request_id=request_id)

        # Process the request
        response = await call_next(request)

        return response


def setup_logging(settings: Settings) -> None:
    """
    Configure structured logging for the application.

    Args:
        settings: Application settings containing LOG_LEVEL configuration
    """
    # Configure structlog
    structlog.configure(
        processors=[
            # Add contextvars (like request_id) to log records
            structlog.contextvars.merge_contextvars,
            # Add log level to each log record
            structlog.stdlib.add_log_level,
            # Add logger name to each log record
            structlog.stdlib.add_logger_name,
            # Add ISO timestamp
            structlog.processors.TimeStamper(fmt="iso"),
            # Add stack info for exceptions
            structlog.processors.StackInfoRenderer(),
            # Format exception info
            structlog.processors.format_exc_info,
            # Render as JSON
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=True,
    )

    # Configure root logger to use structlog
    root_logger = logging.getLogger()

    # Close and clear any existing handlers so reconfiguration does not leak
    # file descriptors (FileHandler holds an open file until closed).
    for existing_handler in root_logger.handlers[:]:
        existing_handler.close()
    root_logger.handlers.clear()

    # Add new handler
    handler = logging.StreamHandler(sys.stdout)
    formatter = RedactingFormatter(logging.Formatter("%(message)s"))
    handler.setFormatter(formatter)
    root_logger.addHandler(handler)

    # Optional file sink for log shipping (Alloy tails this file into Loki).
    if settings.LOG_FILE:
        log_path = Path(settings.LOG_FILE)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_path, encoding="utf-8")
        file_handler.setFormatter(formatter)
        root_logger.addHandler(file_handler)

    # Set log level from settings
    log_level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)
    root_logger.setLevel(log_level)

    # Prevent duplicate log messages
    root_logger.propagate = False

    _redact_uvicorn_handlers()


def get_logger(name: str) -> structlog.stdlib.BoundLogger:
    """
    Get a structured logger instance.

    Args:
        name: Name of the logger (typically __name__)

    Returns:
        Configured structlog logger instance
    """
    return structlog.get_logger(name)


def log_key_event(
    logger: structlog.stdlib.BoundLogger,
    event: str,
    success: bool,
    duration_ms: float,
    error_message: str = None,
    **kwargs: Any
) -> None:
    """
    Log a key business event with standardized schema.

    Args:
        logger: The structlog logger instance
        event: Short, descriptive name for the event
        success: Whether the operation succeeded
        duration_ms: Time taken for the operation in milliseconds
        error_message: Error message if success is False
        **kwargs: Additional context-specific fields
    """
    log_data: Dict[str, Any] = {
        "event_name": event,  # Renamed to avoid conflict with structlog's event parameter
        "success": success,
        "duration_ms": duration_ms,
        **kwargs
    }

    if error_message:
        log_data["error_message"] = error_message

    if success:
        logger.info("Key event completed", **log_data)
    else:
        logger.error("Key event failed", **log_data)

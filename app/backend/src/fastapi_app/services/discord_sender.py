# ABOUTME: Posts one message to a Discord webhook and reports what happened as a plain outcome.
# ABOUTME: Never raises, never follows a redirect, never reads the body, and never logs the URL.
import asyncio
import math
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Optional

import httpx

from ..core.discord_webhook_url import WebhookCredential
from ..core.logging import get_logger, install_discord_request_filter

logger = get_logger(__name__)

# httpx logs every request URL at INFO. Installed on import, so that no caller can send
# before it is in place.
install_discord_request_filter()

SEND_DEADLINE_SECONDS = 5
_DEFAULT_RETRY_AFTER_SECONDS = 60.0
_MIN_RETRY_AFTER_SECONDS = 1.0
_MAX_RETRY_AFTER_SECONDS = 86_400.0
# A limit that covers every webhook stops all delivery, and any user can provoke that answer with
# a test post. Alerts are given up after 24 hours, so a day-long wait would lose every one of them.
_MAX_GLOBAL_RETRY_AFTER_SECONDS = 3_600.0


class SendOutcome(StrEnum):
    DELIVERED = "delivered"
    RATE_LIMITED = "rate_limited"
    GONE = "gone"
    UNAUTHORIZED = "unauthorized"
    REJECTED = "rejected"
    BLOCKED = "blocked"
    UNAVAILABLE = "unavailable"
    # The stored webhook could not be read, so no request was made.
    UNDECRYPTABLE = "undecryptable"


@dataclass(frozen=True)
class SendResult:
    outcome: SendOutcome
    retry_after: Optional[float] = (
        None  # seconds; finite, 1..86400, or 1..3600 if global
    )
    is_global: bool = False  # a rate limit that covers every webhook we send to


class DiscordSender:
    """Owns its HTTP client. The app's shared client is unsuitable: its user agent carries a
    contact address, and it is configured for ESI."""

    def __init__(
        self, origin: str, transport: Optional[httpx.AsyncBaseTransport] = None
    ):
        self._client = httpx.AsyncClient(
            headers={"User-Agent": f"DiscordBot ({origin}, 1.0)"},
            follow_redirects=False,
            trust_env=False,
            timeout=SEND_DEADLINE_SECONDS,
            transport=transport,
        )

    async def __aenter__(self) -> "DiscordSender":
        return self

    async def __aexit__(self, *_exc_info: object) -> None:
        await self._client.aclose()

    async def send(
        self, credential: WebhookCredential, payload: dict[str, Any]
    ) -> SendResult:
        try:
            # httpx's own timeout restarts with every read, so a server that trickles bytes
            # would never trip it. This deadline covers the whole exchange.
            async with asyncio.timeout(SEND_DEADLINE_SECONDS):
                async with self._client.stream(
                    "POST", credential.execute_url(), json=payload
                ) as response:
                    return _classify(response.status_code, response.headers)
        # httpx exceptions carry the URL, so none may escape or be logged.
        except Exception as exc:
            logger.warning("discord_send_failed", error_type=type(exc).__name__)
            return SendResult(SendOutcome.UNAVAILABLE)


_OUTCOME_BY_STATUS = {
    401: SendOutcome.UNAUTHORIZED,
    403: SendOutcome.BLOCKED,
    404: SendOutcome.GONE,
}


def _classify(status: int, headers: httpx.Headers) -> SendResult:
    if 200 <= status < 300:
        return SendResult(
            SendOutcome.DELIVERED, retry_after=_exhausted_allowance_wait(headers)
        )
    if status == 429:
        is_global = _is_global_limit(headers)
        longest = (
            _MAX_GLOBAL_RETRY_AFTER_SECONDS if is_global else _MAX_RETRY_AFTER_SECONDS
        )
        return SendResult(
            SendOutcome.RATE_LIMITED,
            retry_after=min(_bounded_seconds(headers.get("Retry-After")), longest),
            is_global=is_global,
        )
    if status in _OUTCOME_BY_STATUS:
        return SendResult(_OUTCOME_BY_STATUS[status])
    if 300 <= status < 500:
        return SendResult(SendOutcome.REJECTED)
    return SendResult(SendOutcome.UNAVAILABLE)


def _exhausted_allowance_wait(headers: httpx.Headers) -> Optional[float]:
    reset_after = headers.get("X-RateLimit-Reset-After")
    if headers.get("X-RateLimit-Remaining") != "0" or reset_after is None:
        return None
    return _bounded_seconds(reset_after)


def _is_global_limit(headers: httpx.Headers) -> bool:
    # A 429 without a scope did not come from Discord's per-webhook limiter; the likely source
    # is a block on our address, which concerns every webhook.
    scope = headers.get("X-RateLimit-Scope")
    return (
        scope is None
        or scope == "global"
        or headers.get("X-RateLimit-Global") == "true"
    )


def _bounded_seconds(raw: Optional[str]) -> float:
    try:
        seconds = float(raw or "")
    except ValueError:
        return _DEFAULT_RETRY_AFTER_SECONDS
    if not math.isfinite(seconds):
        return _DEFAULT_RETRY_AFTER_SECONDS
    return min(max(seconds, _MIN_RETRY_AFTER_SECONDS), _MAX_RETRY_AFTER_SECONDS)

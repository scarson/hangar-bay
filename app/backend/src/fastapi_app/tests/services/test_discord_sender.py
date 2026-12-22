# ABOUTME: Tests for the Discord sender: outcome classification, and the controls that keep it safe.
# ABOUTME: Redirects, deadlines, body handling and log leaks run through real httpx against local sockets.
import asyncio
import io
import logging
import ssl
import time

import httpx
import pytest
import structlog

import fastapi_app.services.discord_sender as sender_module
from fastapi_app.core.config import settings
from fastapi_app.core.discord_webhook_url import WebhookCredential
from fastapi_app.core.logging import DiscordRequestFilter, RedactingFormatter
from fastapi_app.services.discord_sender import DiscordSender, SendOutcome, SendResult
from fastapi_app.tests.discord_fakes import FAKE_TOKEN, FAKE_WEBHOOK_ID
from fastapi_app.tests.local_http import RerouteDiscordTransport, local_server, respond

pytestmark = pytest.mark.asyncio

ORIGIN = "https://hangar.example"
CREDENTIAL = WebhookCredential(FAKE_WEBHOOK_ID, FAKE_TOKEN)
PAYLOAD = {"content": "hello"}


async def _send(transport: httpx.AsyncBaseTransport) -> SendResult:
    async with DiscordSender(ORIGIN, transport=transport) as sender:
        # Bounded so that a missing deadline fails the test instead of hanging the suite.
        return await asyncio.wait_for(sender.send(CREDENTIAL, PAYLOAD), 8)


async def _send_answered_with(status: int, headers: dict | None = None) -> SendResult:
    return await _send(httpx.MockTransport(lambda _: httpx.Response(status, headers=headers)))


# ---------- outcomes ----------

@pytest.mark.parametrize(
    "status, outcome",
    [
        (200, SendOutcome.DELIVERED),
        (204, SendOutcome.DELIVERED),
        (301, SendOutcome.REJECTED),
        (302, SendOutcome.REJECTED),
        (304, SendOutcome.REJECTED),
        (400, SendOutcome.REJECTED),
        (401, SendOutcome.UNAUTHORIZED),
        (403, SendOutcome.BLOCKED),
        (404, SendOutcome.GONE),
        (413, SendOutcome.REJECTED),
        (429, SendOutcome.RATE_LIMITED),
        (500, SendOutcome.UNAVAILABLE),
        (503, SendOutcome.UNAVAILABLE),
        (599, SendOutcome.UNAVAILABLE),
    ],
)
async def test_each_status_has_one_outcome(status, outcome):
    assert (await _send_answered_with(status)).outcome is outcome


@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("refused"),
        httpx.ReadTimeout("slow"),
        httpx.RemoteProtocolError("garbage"),
        ssl.SSLCertVerificationError("bad certificate"),
        RuntimeError("anything else"),
    ],
    ids=lambda e: type(e).__name__,
)
async def test_every_failure_becomes_unavailable_and_is_not_raised(error):
    def fail(_request):
        raise error

    assert await _send(httpx.MockTransport(fail)) == SendResult(SendOutcome.UNAVAILABLE)


@pytest.mark.parametrize(
    "header, seconds",
    [
        ("65", 65.0),
        ("0.5", 1.0),
        ("-1", 1.0),
        ("nan", 60.0),
        ("inf", 60.0),
        ("1e99", 86400.0),
        ("Wed, 21 Oct 2026 07:28:00 GMT", 60.0),
        ("", 60.0),
        (None, 60.0),
    ],
)
async def test_retry_after_is_finite_and_clamped(header, seconds):
    headers = {"X-RateLimit-Scope": "user"} | ({} if header is None else {"Retry-After": header})
    assert (await _send_answered_with(429, headers)).retry_after == seconds


@pytest.mark.parametrize("scope", [{}, {"X-RateLimit-Scope": "global"}])
async def test_a_wait_that_applies_to_every_webhook_is_at_most_an_hour(scope):
    """One answer, which any user can provoke with a test post, must not stop delivery for a day."""
    result = await _send_answered_with(429, scope | {"Retry-After": "86400"})
    assert (result.is_global, result.retry_after) == (True, 3600)
    result = await _send_answered_with(429, scope | {"Retry-After": "90"})
    assert result.retry_after == 90


@pytest.mark.parametrize(
    "headers, is_global",
    [
        ({"X-RateLimit-Scope": "user"}, False),
        ({"X-RateLimit-Scope": "shared"}, False),
        ({"X-RateLimit-Scope": "global"}, True),
        ({"X-RateLimit-Scope": "user", "X-RateLimit-Global": "true"}, True),
        ({}, True),
    ],
)
async def test_a_429_is_global_when_discord_says_so_or_does_not_say(headers, is_global):
    assert (await _send_answered_with(429, headers)).is_global is is_global


@pytest.mark.parametrize(
    "headers, retry_after",
    [
        ({"X-RateLimit-Remaining": "0", "X-RateLimit-Reset-After": "90.5"}, 90.5),
        ({"X-RateLimit-Remaining": "0"}, None),
        ({"X-RateLimit-Remaining": "3", "X-RateLimit-Reset-After": "90.5"}, None),
        ({}, None),
    ],
)
async def test_an_exhausted_allowance_on_success_delays_the_next_send(headers, retry_after):
    assert await _send_answered_with(200, headers) == SendResult(
        SendOutcome.DELIVERED, retry_after=retry_after
    )


# ---------- what is sent ----------

async def test_the_request_goes_to_discord_with_its_own_user_agent():
    seen = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200)

    await _send(httpx.MockTransport(record))
    [request] = seen
    assert request.method == "POST"
    assert str(request.url) == CREDENTIAL.execute_url()
    assert request.headers["user-agent"] == f"DiscordBot ({ORIGIN}, 1.0)"
    assert settings.ESI_USER_AGENT not in str(request.headers)
    assert request.read() == b'{"content":"hello"}'


async def test_the_production_client_verifies_tls_and_ignores_proxy_variables(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:1")
    async with DiscordSender(ORIGIN) as sender:
        client = sender._client
        context = client._transport._pool._ssl_context
        assert context.verify_mode == ssl.CERT_REQUIRED and context.check_hostname
        assert client._mounts == {}


# ---------- controls, against real httpx ----------

async def test_a_redirect_is_not_followed():
    async with local_server(respond("200 OK")) as internal:
        redirect = respond("302 Found", f"Location: {internal.origin}/secret")
        async with local_server(redirect) as discord:
            result = await _send(RerouteDiscordTransport(discord))
            assert len(discord.requests) == 1
        assert internal.requests == []
    assert result.outcome is SendOutcome.REJECTED


async def test_a_drip_feeding_server_is_cut_off_by_one_overall_deadline(monkeypatch):
    """Each byte arrives well inside httpx's per-read timeout, so only a deadline around the
    whole request can end this."""
    assert sender_module.SEND_DEADLINE_SECONDS == 5
    monkeypatch.setattr(sender_module, "SEND_DEADLINE_SECONDS", 0.4)

    async def drip(_reader, writer):
        for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"a" * 1000:
            writer.write(bytes([byte]))
            await writer.drain()
            await asyncio.sleep(0.05)

    async with local_server(drip) as server:
        started = time.monotonic()
        result = await _send(RerouteDiscordTransport(server))
    assert result == SendResult(SendOutcome.UNAVAILABLE)
    assert 0.4 <= time.monotonic() - started < 3


async def test_the_response_body_is_not_read():
    total = 50 * 1024 * 1024
    sent = 0

    async def flood(_reader, writer):
        nonlocal sent
        writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {total}\r\n\r\n".encode())
        while sent < total:
            writer.write(b"x" * 65536)
            await writer.drain()
            sent += 65536

    async with local_server(flood) as server:
        result = await _send(RerouteDiscordTransport(server))
    assert result.outcome is SendOutcome.DELIVERED
    assert sent < total / 2    # only what fits in socket buffers


async def test_cancellation_is_not_swallowed():
    async def never_answer(_reader, _writer):
        await asyncio.sleep(60)

    async with local_server(never_answer) as server:
        async with DiscordSender(ORIGIN, transport=RerouteDiscordTransport(server)) as sender:
            task = asyncio.create_task(sender.send(CREDENTIAL, PAYLOAD))
            while not server.requests:
                await asyncio.sleep(0.01)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


# ---------- the token never reaches a log ----------

@pytest.fixture
def debug_logs():
    """Every record at DEBUG, rendered once by an ordinary formatter and once by ours."""
    plain, redacted = io.StringIO(), io.StringIO()
    handlers = [logging.StreamHandler(plain), logging.StreamHandler(redacted)]
    handlers[1].setFormatter(RedactingFormatter(logging.Formatter()))
    root = logging.getLogger()
    saved_level, saved_structlog = root.level, structlog.get_config()
    structlog.configure(
        logger_factory=structlog.stdlib.LoggerFactory(), cache_logger_on_first_use=False
    )
    root.setLevel(logging.DEBUG)
    for handler in handlers:
        root.addHandler(handler)
    yield plain, redacted
    for handler in handlers:
        root.removeHandler(handler)
    root.setLevel(saved_level)
    structlog.configure(**saved_structlog)


async def _run_every_kind_of_send(monkeypatch) -> list[SendResult]:
    monkeypatch.setattr(sender_module, "SEND_DEADLINE_SECONDS", 0.3)

    async def never_answer(_reader, _writer):
        await asyncio.sleep(60)

    results = []
    for handler in (respond("200 OK"), respond("500 Oops"), never_answer):
        async with local_server(handler) as server:
            results.append(await _send(RerouteDiscordTransport(server)))
    results.append(await _send(RerouteDiscordTransport(None)))    # connection refused
    return results


async def test_no_log_line_or_result_contains_the_token(debug_logs, monkeypatch):
    plain, _ = debug_logs
    results = await _run_every_kind_of_send(monkeypatch)
    assert [r.outcome for r in results] == [
        SendOutcome.DELIVERED,
        SendOutcome.UNAVAILABLE,
        SendOutcome.UNAVAILABLE,
        SendOutcome.UNAVAILABLE,
    ]
    assert "send_request_headers" in plain.getvalue()    # guard: DEBUG really is being captured
    assert "TimeoutError" in plain.getvalue() and "ConnectError" in plain.getvalue()
    # Not even in the unredacted rendering: nothing is logged that would need redacting.
    assert FAKE_TOKEN not in plain.getvalue()
    assert FAKE_TOKEN not in repr(results)


async def test_without_the_httpx_filter_only_the_formatter_hides_the_token(
    debug_logs, monkeypatch
):
    """Shows that each layer works alone, and that the test above is able to fail."""
    httpx_logger = logging.getLogger("httpx")
    monkeypatch.setattr(
        httpx_logger, "filters",
        [f for f in httpx_logger.filters if not isinstance(f, DiscordRequestFilter)],
    )
    plain, redacted = debug_logs
    await _run_every_kind_of_send(monkeypatch)
    assert FAKE_TOKEN in plain.getvalue()
    assert "[redacted]" in redacted.getvalue()
    assert FAKE_TOKEN not in redacted.getvalue()


async def test_a_token_echoed_back_in_a_response_header_is_redacted(debug_logs):
    """httpcore logs response headers at DEBUG, and a redirect can repeat the request path."""
    plain, redacted = debug_logs
    echo = respond("302 Found", f"Location: {CREDENTIAL.execute_url()}")
    async with local_server(echo) as server:
        await _send(RerouteDiscordTransport(server))
    assert FAKE_TOKEN in plain.getvalue()    # guard
    assert FAKE_TOKEN not in redacted.getvalue()

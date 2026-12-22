# ABOUTME: Tests for core/logging.py — the LOG_FILE sink, and redaction of Discord webhook tokens.
# ABOUTME: Redaction is checked on rendered output of every handler, including uvicorn's own.
import copy
import io
import json
import logging
import logging.config
from urllib.parse import quote

import httpx
import pytest
import structlog
from uvicorn.config import LOGGING_CONFIG

from fastapi_app.core.config import Settings
from fastapi_app.core.logging import (
    RedactingFormatter,
    install_discord_request_filter,
    setup_logging,
)
from fastapi_app.tests.discord_fakes import FAKE_TOKEN, FAKE_WEBHOOK_ID, webhook_url
from fastapi_app.tests.local_http import local_server, respond


def _make_settings(**overrides):
    return Settings(
        ESI_USER_AGENT="pytest",
        DATABASE_URL="postgresql+asyncpg://unused:unused@localhost/unused",
        CACHE_URL="redis://localhost:6379/0",
        _env_file=None,
        **overrides,
    )


@pytest.fixture
def restore_logging():
    """setup_logging mutates process-global state; snapshot and restore ALL of it.

    The suite normally runs on structlog's DEFAULT config — conftest never calls
    setup_logging (it only runs inside main.py's lifespan, which ASGITransport
    bypasses; see testing-pitfalls TEST-10). test_observability.py depends on
    that default (its human-readable log parser). So this fixture must restore
    BOTH the root logger's handlers/level AND structlog's exact prior config,
    or every test collected after this file runs under a leaked JSON config.
    """
    root = logging.getLogger()
    saved_handlers = root.handlers[:]
    saved_level = root.level
    saved_structlog_config = structlog.get_config()
    yield
    for h in root.handlers:
        if h not in saved_handlers:
            h.close()
    root.handlers[:] = saved_handlers
    root.setLevel(saved_level)
    structlog.configure(**saved_structlog_config)


def test_log_file_defaults_to_disabled(restore_logging, tmp_path, monkeypatch):
    monkeypatch.delenv("LOG_FILE", raising=False)  # _env_file=None still reads OS env
    monkeypatch.chdir(tmp_path)  # any accidental relative file would land here
    setup_logging(_make_settings())
    root = logging.getLogger()
    assert len(root.handlers) == 1
    assert not isinstance(root.handlers[0], logging.FileHandler)
    assert list(tmp_path.iterdir()) == []


def test_log_file_writes_json_lines(restore_logging, tmp_path, monkeypatch):
    monkeypatch.delenv("LOG_FILE", raising=False)
    log_path = tmp_path / "nested" / "backend.jsonl"
    setup_logging(_make_settings(LOG_FILE=str(log_path)))

    structlog.get_logger("test.sink").info("file_sink_smoke", marker="abc123")

    assert log_path.exists()  # parent dir auto-created
    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    # Only structlog lines are JSON; a stray stdlib record (none expected here,
    # but possible from imported libraries) must not turn the test into a
    # JSONDecodeError instead of an assertion failure.
    payloads = [json.loads(line) for line in lines if line.startswith("{")]
    matching = [p for p in payloads if p.get("event") == "file_sink_smoke"]
    assert len(matching) == 1
    assert matching[0]["marker"] == "abc123"
    assert matching[0]["level"] == "info"


def test_repeated_setup_closes_replaced_handlers(
    restore_logging, tmp_path, monkeypatch
):
    monkeypatch.delenv("LOG_FILE", raising=False)
    settings = _make_settings(LOG_FILE=str(tmp_path / "backend.jsonl"))
    setup_logging(settings)
    first_handlers = logging.getLogger().handlers[:]
    first_file_handler = next(
        h for h in first_handlers if isinstance(h, logging.FileHandler)
    )

    setup_logging(settings)

    root = logging.getLogger()
    assert len(root.handlers) == 2  # no growth across reconfiguration
    assert first_file_handler not in root.handlers
    # A closed FileHandler has no open stream; emitting on it would reopen,
    # so check the underlying stream was closed by setup_logging.
    assert first_file_handler.stream is None or first_file_handler.stream.closed


def test_log_file_and_stdout_both_attached(restore_logging, tmp_path, monkeypatch):
    monkeypatch.delenv("LOG_FILE", raising=False)
    setup_logging(_make_settings(LOG_FILE=str(tmp_path / "backend.jsonl")))
    root = logging.getLogger()
    kinds = [type(h) for h in root.handlers]
    assert kinds.count(logging.FileHandler) == 1
    # StreamHandler is FileHandler's base class; count exact stdout handler separately
    assert sum(1 for h in root.handlers if type(h) is logging.StreamHandler) == 1


# ---------- webhook tokens never reach a log line ----------

_UVICORN_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


@pytest.fixture
def apply_uvicorn_logging(restore_logging):
    """Applies uvicorn's own logging config, as `uvicorn` does before importing the app.

    Called from the test body: pytest swaps the captured streams between setup and call, and
    these handlers keep whichever stream is current when they are created.
    """
    loggers = [logging.getLogger(name) for name in _UVICORN_LOGGERS]
    saved = [(lg, lg.handlers[:], lg.level, lg.propagate) for lg in loggers]
    yield lambda: logging.config.dictConfig(copy.deepcopy(LOGGING_CONFIG))
    for lg, handlers, level, propagate in saved:
        lg.handlers[:] = handlers
        lg.setLevel(level)
        lg.propagate = propagate


@pytest.fixture
def unfiltered_httpx():
    """The httpx logger without the Discord filter, whichever modules have been imported."""
    httpx_logger = logging.getLogger("httpx")
    saved = httpx_logger.filters[:]
    httpx_logger.filters.clear()
    yield httpx_logger
    httpx_logger.filters[:] = saved


@pytest.fixture
def attach_plain_handler(restore_logging):
    """Adds an ordinary, unredacted root handler: proves the secret was there to redact."""
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)

    def attach() -> io.StringIO:
        logging.getLogger().addHandler(handler)
        return stream

    yield attach
    logging.getLogger().removeHandler(handler)


@pytest.mark.asyncio
async def test_a_real_httpx_request_line_is_redacted(
    unfiltered_httpx, attach_plain_handler, capsys, monkeypatch
):
    monkeypatch.delenv("LOG_FILE", raising=False)
    setup_logging(_make_settings())
    plain = attach_plain_handler()
    async with local_server(respond("204 No Content")) as server:
        async with httpx.AsyncClient(trust_env=False) as client:
            await client.post(webhook_url(host="x").replace("https://x", server.origin))

    assert FAKE_TOKEN in plain.getvalue()    # guard: httpx really does log it
    out = capsys.readouterr().out
    assert f"/webhooks/{FAKE_WEBHOOK_ID}/[redacted]" in out
    assert FAKE_TOKEN not in out


def _raise_with_token():
    request = httpx.Request("POST", webhook_url())
    httpx.Response(500, request=request).raise_for_status()


@pytest.mark.parametrize("through", ["stdlib", "structlog"])
def test_a_traceback_is_redacted_on_stdout_and_in_the_log_file(
    attach_plain_handler, capsys, tmp_path, monkeypatch, through
):
    monkeypatch.delenv("LOG_FILE", raising=False)
    log_path = tmp_path / "backend.jsonl"
    setup_logging(_make_settings(LOG_FILE=str(log_path)))
    plain = attach_plain_handler()
    try:
        _raise_with_token()
    except httpx.HTTPStatusError as exc:
        if through == "stdlib":
            logging.getLogger("test.redaction").error("failed: %s", exc, exc_info=True)
        else:
            structlog.get_logger("test.redaction").error("failed", error=str(exc), exc_info=exc)

    assert plain.getvalue().count(FAKE_TOKEN) >= 2    # guard: in the message and the traceback
    for rendered in (capsys.readouterr().out, log_path.read_text(encoding="utf-8")):
        assert "Traceback" in rendered and "[redacted]" in rendered
        assert FAKE_TOKEN not in rendered


@pytest.mark.parametrize("logger_name", ["uvicorn", "uvicorn.error"])
def test_a_traceback_through_uvicorns_own_handlers_is_redacted(
    apply_uvicorn_logging, capsys, monkeypatch, logger_name
):
    """These handlers never reach the root logger, and the catch-all exception handler uses them."""
    monkeypatch.delenv("LOG_FILE", raising=False)
    apply_uvicorn_logging()
    setup_logging(_make_settings())
    try:
        _raise_with_token()
    except httpx.HTTPStatusError as exc:
        logging.getLogger(logger_name).error("failed: %s", exc, exc_info=True)

    captured = capsys.readouterr()
    assert "Traceback" in captured.err and "[redacted]" in captured.err
    assert FAKE_TOKEN not in captured.err + captured.out


def test_uvicorn_access_lines_are_redacted_and_keep_their_format(
    apply_uvicorn_logging, capsys, monkeypatch
):
    monkeypatch.delenv("LOG_FILE", raising=False)
    apply_uvicorn_logging()
    setup_logging(_make_settings())
    path = webhook_url(host="x").removeprefix("https://x")
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", path, "1.1", 404
    )
    out = capsys.readouterr().out
    assert "127.0.0.1:1" in out and "404 Not Found" in out
    assert FAKE_TOKEN not in out


@pytest.mark.parametrize("times_encoded", [1, 2, 3])
@pytest.mark.parametrize("lower_case", [False, True])
def test_an_encoded_webhook_url_in_a_query_string_is_redacted(
    apply_uvicorn_logging, capsys, monkeypatch, times_encoded, lower_case
):
    """For example, a webhook URL pasted into the contract search box by mistake."""
    monkeypatch.delenv("LOG_FILE", raising=False)
    apply_uvicorn_logging()
    setup_logging(_make_settings())
    encoded = webhook_url()
    for _ in range(times_encoded):
        encoded = quote(encoded, safe="")
    if lower_case:
        encoded = encoded.replace("%2F", "%2f").replace("%252F", "%252f")
    path = f"/contracts/?search={encoded}&page=2"
    logging.getLogger("uvicorn.access").info(
        '%s - "%s %s HTTP/%s" %d', "127.0.0.1:1", "GET", path, "1.1", 200
    )
    structlog.get_logger("test.redaction").info("request", query=path)
    out = capsys.readouterr().out
    assert FAKE_TOKEN not in out
    assert out.count("[redacted]&page=2") == 2    # the rest of the line survives


@pytest.mark.parametrize("separator", ["%2F", "%2f", "%252F"])
def test_the_stored_form_is_redacted_when_encoded(separator):
    formatter = RedactingFormatter(logging.Formatter("%(message)s"))
    record = logging.makeLogRecord({"msg": f"q={FAKE_WEBHOOK_ID}{separator}{FAKE_TOKEN}"})
    assert formatter.format(record) == f"q={FAKE_WEBHOOK_ID}{separator}[redacted]"


def test_the_stored_form_of_a_credential_is_redacted_too():
    formatter = RedactingFormatter(logging.Formatter("%(message)s"))
    record = logging.makeLogRecord({"msg": f"value='{FAKE_WEBHOOK_ID}/{FAKE_TOKEN}'"})
    assert formatter.format(record) == f"value='{FAKE_WEBHOOK_ID}/[redacted]'"


def test_ordinary_lines_pass_through_unchanged(restore_logging, capsys, monkeypatch):
    monkeypatch.delenv("LOG_FILE", raising=False)
    setup_logging(_make_settings())
    lines = [
        'HTTP Request: GET https://esi.evetech.net/contracts/public/items/210000001/?page=1 "200 OK"',
        "/me/discord-webhook/test 2026/12/22",
        '"GET /contracts/?search=Orca%2FCharon&page=1 HTTP/1.1" 200',
    ]
    for line in lines:
        logging.getLogger("test.redaction").info(line)
    assert capsys.readouterr().out.splitlines() == lines


def test_repeated_setup_wraps_each_formatter_once(apply_uvicorn_logging, monkeypatch):
    monkeypatch.delenv("LOG_FILE", raising=False)
    apply_uvicorn_logging()
    setup_logging(_make_settings())
    setup_logging(_make_settings())
    uvicorn_handlers = [h for name in _UVICORN_LOGGERS for h in logging.getLogger(name).handlers]
    assert len(uvicorn_handlers) == 2    # "uvicorn" and "uvicorn.access"
    for handler in [*uvicorn_handlers, logging.getLogger().handlers[0]]:
        assert isinstance(handler.formatter, RedactingFormatter)
        assert not isinstance(handler.formatter.inner, RedactingFormatter)


# ---------- httpx request lines for Discord are dropped entirely ----------

async def _request_lines(caplog, url: str) -> list[str]:
    transport = httpx.MockTransport(lambda request: httpx.Response(204))
    with caplog.at_level("INFO", logger="httpx"):
        async with httpx.AsyncClient(transport=transport) as client:
            await client.post(url)
    return [r.getMessage() for r in caplog.records if r.name == "httpx"]


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["discord.com", "ptb.discord.com", "discordapp.com"])
async def test_discord_request_lines_are_dropped(unfiltered_httpx, caplog, host):
    url = webhook_url(host=host)
    assert any(FAKE_TOKEN in line for line in await _request_lines(caplog, url))    # guard
    caplog.clear()

    install_discord_request_filter()
    assert await _request_lines(caplog, url) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("host", ["esi.evetech.net", "notdiscord.com", "discord.com.evil.test"])
async def test_request_lines_for_other_hosts_still_appear(unfiltered_httpx, caplog, host):
    install_discord_request_filter()
    lines = await _request_lines(caplog, f"https://{host}/status/")
    assert len(lines) == 1 and f"https://{host}/status/" in lines[0]


def test_installing_the_filter_twice_adds_it_once(unfiltered_httpx):
    install_discord_request_filter()
    install_discord_request_filter()
    assert len(unfiltered_httpx.filters) == 1

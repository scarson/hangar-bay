# ABOUTME: Tests for the Discord webhook URL rule: which inputs are accepted, and what is built from them.
# ABOUTME: The request URL must always point at discord.com, whatever was pasted; no error may repeat the input.
import httpx
import pytest

from fastapi_app.core.discord_webhook_url import (
    InvalidWebhookUrl,
    WebhookCredential,
    parse_stored_credential,
    parse_webhook_url,
)
from fastapi_app.tests.discord_fakes import FAKE_TOKEN, FAKE_WEBHOOK_ID, webhook_url

GENERIC = "That isn't a Discord webhook URL."
QUERY = "Remove everything from the ? onwards. Threads aren't supported."

ACCEPTED = [
    webhook_url(host=host, api=api, suffix=suffix)
    for host in ("discord.com", "ptb.discord.com", "canary.discord.com", "discordapp.com")
    for api in ("/api", "/api/v10", "/api/v9")
    for suffix in ("", "/")
] + [
    "  " + webhook_url() + "\r\n",
    webhook_url(webhook_id="1" * 17, token="a" * 32),
    webhook_url(webhook_id="1" * 20, token="a" * 200),
]

ARABIC_DIGITS = "\u0661" * 18

REFUSED = {
    "empty": "",
    "blank": "   ",
    "http": webhook_url(scheme="http"),
    "no scheme": webhook_url()[len("https://"):],
    "suffix host": webhook_url(host="discord.com.evil.com"),
    "prefix host": webhook_url(host="evildiscord.com"),
    "dot is not a wildcard": webhook_url(host="discordXcom"),
    "path on another host": webhook_url(host="evil.com/discord.com"),
    "userinfo host": webhook_url(host="discord.com@evil.com"),
    "userinfo": webhook_url(host="user:pw@discord.com"),
    "default port": webhook_url(host="discord.com:443"),
    "other port": webhook_url(host="discord.com:8080"),
    "dot segments": webhook_url(api="/api/../api"),
    "trailing dot segments": webhook_url(suffix="/../../x"),
    "encoded slash": webhook_url(token=FAKE_TOKEN + "%2f"),
    "slack": webhook_url(suffix="/slack"),
    "github": webhook_url(suffix="/github"),
    "fragment": webhook_url(suffix="#fragment"),
    "backslash": webhook_url().replace("/", "\\"),
    "backslash host": webhook_url(host="evil.com\\discord.com"),
    "uppercase host": webhook_url(host="DISCORD.COM"),
    "unicode digits": webhook_url(webhook_id=ARABIC_DIGITS),
    "unicode api version": webhook_url(api="/api/v\u0661"),
    "unicode token": webhook_url(token=FAKE_TOKEN + "\u00e9"),
    "unicode whitespace": webhook_url() + "\u00a0",
    "inner newline": webhook_url(token=FAKE_TOKEN[:20] + "\n" + FAKE_TOKEN[20:]),
    "inner nul": webhook_url(token=FAKE_TOKEN + "\x00"),
    "trailing nul": webhook_url() + "\x00",
    "ipv4": webhook_url(host="127.0.0.1"),
    "ipv6": webhook_url(host="[::1]"),
    "metadata address": webhook_url(host="169.254.169.254"),
    "short id": webhook_url(webhook_id="1" * 16),
    "long id": webhook_url(webhook_id="1" * 21),
    "short token": webhook_url(token="a" * 31),
    "long token": webhook_url(token="a" * 201),
    "other subdomain": webhook_url(host="evil.discord.com"),
    "two urls": webhook_url() + " " + webhook_url(),
    "query on another host": webhook_url(host="evil.com", suffix="?thread_id=1"),
}


@pytest.mark.parametrize("raw", ACCEPTED)
def test_accepted_urls_always_build_a_discord_com_request_url(raw):
    credential = parse_webhook_url(raw)
    built = httpx.URL(credential.execute_url())

    assert built.scheme == "https"
    assert built.host == "discord.com"
    assert built.port is None
    assert built.userinfo == b""
    assert built.fragment == ""
    assert built.path == f"/api/v10/webhooks/{credential.webhook_id}/{credential.token}"
    assert dict(built.params) == {"wait": "true"}


def test_the_id_and_token_are_the_ones_pasted():
    credential = parse_webhook_url(webhook_url(host="ptb.discord.com"))
    assert (credential.webhook_id, credential.token) == (FAKE_WEBHOOK_ID, FAKE_TOKEN)


@pytest.mark.parametrize("raw", REFUSED.values(), ids=REFUSED.keys())
def test_hostile_and_malformed_urls_are_refused_without_repeating_them(raw):
    with pytest.raises(InvalidWebhookUrl) as refused:
        parse_webhook_url(raw)
    assert refused.value.detail == GENERIC
    assert str(refused.value) == GENERIC
    assert FAKE_TOKEN not in repr(refused.value)


@pytest.mark.parametrize("suffix", ["?thread_id=1", "?wait=true", "/?thread_id=1", "?"])
def test_a_query_string_on_a_webhook_url_gets_its_own_message(suffix):
    with pytest.raises(InvalidWebhookUrl) as refused:
        parse_webhook_url(webhook_url(suffix=suffix))
    assert refused.value.detail == QUERY
    assert FAKE_TOKEN not in repr(refused.value)


def test_input_over_512_characters_is_refused_before_matching():
    padded = webhook_url(suffix="?" + "a" * 600)
    with pytest.raises(InvalidWebhookUrl) as refused:
        parse_webhook_url(padded)
    # Over the limit the pattern never runs, so the query-string message is not reached.
    assert refused.value.detail == GENERIC

    base = webhook_url(suffix="?")
    with pytest.raises(InvalidWebhookUrl) as at_limit:
        parse_webhook_url(base + "a" * (512 - len(base)))
    assert at_limit.value.detail == QUERY


def test_the_token_is_absent_from_every_rendering_of_a_credential():
    credential = parse_webhook_url(webhook_url())
    for rendered in (repr(credential), str(credential), f"{credential}", f"{[credential]}"):
        assert FAKE_TOKEN not in rendered


def test_a_stored_credential_round_trips():
    credential = WebhookCredential(FAKE_WEBHOOK_ID, FAKE_TOKEN)
    assert credential.serialize() == f"{FAKE_WEBHOOK_ID}/{FAKE_TOKEN}"
    assert parse_stored_credential(credential.serialize()) == credential


@pytest.mark.parametrize(
    "stored",
    [
        "eyJhbGciOiJSUzI1NiJ9." + "a" * 80 + "." + "b" * 80,   # an ESI access token
        "c" * 80,                                               # an opaque refresh token
        "",
        f"{FAKE_WEBHOOK_ID}/{FAKE_TOKEN}\n",
        f"{FAKE_WEBHOOK_ID}/{FAKE_TOKEN}/../../users/@me",
        f"{FAKE_WEBHOOK_ID}/{FAKE_TOKEN}?thread_id=1",
        f"@evil.com/{FAKE_TOKEN}",
        webhook_url(),
    ],
)
def test_a_tampered_stored_value_is_refused(stored):
    with pytest.raises(InvalidWebhookUrl) as refused:
        parse_stored_credential(stored)
    assert FAKE_TOKEN not in str(refused.value)

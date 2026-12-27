# ABOUTME: Turns a pasted Discord webhook URL into an id and a token, and builds the request URL from them.
# ABOUTME: The pasted text is never used as a URL: scheme, host and path come from a constant.
import re
from dataclasses import dataclass, field

_EXECUTE_BASE = "https://discord.com/api/v10/webhooks/"
_MAX_INPUT_LENGTH = 512
_ASCII_WHITESPACE = " \t\r\n\f\v"

# Discord documents neither length nor alphabet of the token, so the bounds are generous.
_CREDENTIAL = r"([0-9]{17,20})/([A-Za-z0-9_-]{32,200})"
_STORED_PATTERN = re.compile(_CREDENTIAL)
_URL_PATTERN = re.compile(
    r"https://(?:ptb\.|canary\.)?(?:discord|discordapp)\.com/api/(?:v[0-9]{1,2}/)?webhooks/"
    + _CREDENTIAL
    + r"/?"
)

_NOT_A_WEBHOOK = "That isn't a Discord webhook URL."
_HAS_QUERY = "Remove everything from the ? onwards. Threads aren't supported."


class InvalidWebhookUrl(ValueError):
    """The text is not a Discord webhook. `detail` is safe to show: it never contains the input."""

    def __init__(self, detail: str = _NOT_A_WEBHOOK):
        self.detail = detail
        super().__init__(detail)


@dataclass(frozen=True)
class WebhookCredential:
    """Whoever holds the token can post to the channel, so it stays out of the repr."""

    webhook_id: str
    token: str = field(repr=False)

    def serialize(self) -> str:
        """The form that is encrypted and stored."""
        return f"{self.webhook_id}/{self.token}"

    def execute_url(self) -> str:
        # wait=true makes Discord report a message it failed to save.
        return f"{_EXECUTE_BASE}{self.webhook_id}/{self.token}?wait=true"


def parse_webhook_url(raw: str) -> WebhookCredential:
    """Accept a whole string that is a Discord webhook URL; refuse, never repair, anything else."""
    text = raw.strip(_ASCII_WHITESPACE)
    if len(text) > _MAX_INPUT_LENGTH:
        raise InvalidWebhookUrl()
    # fullmatch, not `$`: `$` also matches before a trailing newline.
    match = _URL_PATTERN.fullmatch(text)
    if match is None:
        before_query, query_mark, _ = text.partition("?")
        if query_mark and _URL_PATTERN.fullmatch(before_query):
            raise InvalidWebhookUrl(_HAS_QUERY)
        raise InvalidWebhookUrl()
    return WebhookCredential(webhook_id=match[1], token=match[2])


def parse_stored_credential(raw: str) -> WebhookCredential:
    """Check a decrypted value before it is used, so no other column's ciphertext becomes a target."""
    match = _STORED_PATTERN.fullmatch(raw)
    if match is None:
        raise InvalidWebhookUrl()
    return WebhookCredential(webhook_id=match[1], token=match[2])

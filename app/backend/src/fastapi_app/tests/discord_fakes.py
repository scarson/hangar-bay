# ABOUTME: Obviously fake Discord webhook ids, tokens and URLs shared by the Discord delivery tests.
# ABOUTME: URLs are assembled from parts, so no file in the repo contains a webhook-shaped literal.

FAKE_WEBHOOK_ID = "100000000000000001"
FAKE_TOKEN = "FAKE-token-not-a-real-secret_" + "x" * 39
OTHER_WEBHOOK_ID = "200000000000000002"
OTHER_TOKEN = "OTHER-fake-token-not-a-secret_" + "y" * 38


def webhook_url(
    webhook_id: str = FAKE_WEBHOOK_ID,
    token: str = FAKE_TOKEN,
    *,
    scheme: str = "https",
    host: str = "discord.com",
    api: str = "/api",
    suffix: str = "",
) -> str:
    return f"{scheme}://{host}{api}/webhooks/{webhook_id}/{token}{suffix}"

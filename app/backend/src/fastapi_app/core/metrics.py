# ABOUTME: Process-global Prometheus instruments that are not per-request (the
# ABOUTME: instrumentator owns HTTP metrics; this module owns job/ingestion gauges).
from prometheus_client import Counter, Gauge

last_ingest_success_timestamp = Gauge(
    "hangar_bay_last_ingest_success_timestamp",
    "Unix time of the last aggregation run that committed data (success or partial).",
)

# Contracts ingestion declined to persist. A skip is silent data loss — a real listing
# the site will not show — so it needs a signal that does not require reading logs, and
# one an alert can be hung on. Labelled by reason from the start: a label set cannot be
# widened later without breaking every recorded series.
contracts_skipped_total = Counter(
    "hangar_bay_ingest_contracts_skipped_total",
    "Contracts dropped during ingestion rather than persisted, by reason.",
    ["reason"],
)

# Discord delivery. No label may identify a user or a webhook.
discord_posts_total = Counter(
    "hangar_bay_discord_posts_total",
    "Messages posted to Discord webhooks, by kind (alert or test) and outcome.",
    ["kind", "outcome"],
)
discord_notifications_total = Counter(
    "hangar_bay_discord_notifications_total",
    "Queued notifications that reached a final Discord state.",
    ["state"],
)
discord_webhooks_disabled_total = Counter(
    "hangar_bay_discord_webhooks_disabled_total",
    "Webhooks disabled because of what Discord answered, by reason.",
    ["reason"],
)
discord_oldest_pending_age_seconds = Gauge(
    "hangar_bay_discord_oldest_pending_age_seconds",
    "Age of the oldest sendable notification left waiting by the last delivery run.",
)
discord_paused = Gauge(
    "hangar_bay_discord_paused",
    "1 while all posting to Discord is paused, else 0.",
)
discord_last_tick_timestamp = Gauge(
    "hangar_bay_discord_last_tick_timestamp",
    "Unix time of the last delivery run, including runs with the feature off.",
)

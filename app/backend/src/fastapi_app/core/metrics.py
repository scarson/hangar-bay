# ABOUTME: Process-global Prometheus instruments that are not per-request (the
# ABOUTME: instrumentator owns HTTP metrics; this module owns job/ingestion gauges).
from prometheus_client import Counter, Gauge, Histogram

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

# Seconds, spanning a near-empty run to one longer than the hourly schedule. Shared so
# a stage can be read against the run that contained it.
_INGEST_DURATION_BUCKETS = (1, 5, 15, 30, 60, 120, 300, 600, 1200, 2400, 3600, 5400)

ingest_run_duration_seconds = Histogram(
    "hangar_bay_ingest_run_duration_seconds",
    "Ingestion run time from lock acquired to outcome known, by job and outcome.",
    ["job", "outcome"],
    buckets=_INGEST_DURATION_BUCKETS,
)

ingest_stage_duration_seconds = Histogram(
    "hangar_bay_ingest_stage_duration_seconds",
    "Time spent in each stage of an ingestion run, including stages that raised.",
    ["stage"],
    buckets=_INGEST_DURATION_BUCKETS,
)

# Counted per HTTP attempt rather than per call, because ESI charges its error budget
# for every attempt, retries included.
esi_requests_total = Counter(
    "hangar_bay_esi_requests_total",
    "HTTP attempts sent to ESI, by route family, caller and outcome.",
    ["route", "caller", "outcome"],
)

# The budget is unknown until ESI has reported one, and a gauge's own starting value of 0
# would read as a budget that is spent.
esi_error_budget_remaining = Gauge(
    "hangar_bay_esi_error_budget_remaining",
    "Errors ESI will still accept, by the lowest figure it gave in the latest error window.",
)
esi_error_budget_remaining.set(float("nan"))

esi_governor_wait_seconds_total = Counter(
    "hangar_bay_esi_governor_wait_seconds_total",
    "Time ESI requests were held back to stay within its rate limits, by lane.",
    ["lane"],
)

ingest_items_fetched_total = Counter(
    "hangar_bay_ingest_items_fetched_total",
    "Item rows returned by complete item fetches, before persistence.",
)

# A failed item fetch never fails the run, so a fault that breaks every one of them (a
# response header ESI stops sending, say) still records a success. This counter is what
# shows it. Each result exists from startup because increase() cannot see the first jump
# of a series that appears already holding a value.
ITEM_FETCH_RESULTS = ("complete", "empty", "gone", "failed")
ingest_contract_item_fetches_total = Counter(
    "hangar_bay_ingest_contract_item_fetches_total",
    "Contracts whose items were requested, by result.",
    ["result"],
)
for _result in ITEM_FETCH_RESULTS:
    ingest_contract_item_fetches_total.labels(_result)

ingest_queue_depth = Gauge(
    "hangar_bay_ingest_queue_depth",
    "Live item-bearing contracts not enriched at the current version, by state.",
    ["state"],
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

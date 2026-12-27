<!-- ABOUTME: Implementation plan for Discord webhook delivery of watchlist alerts, split into reviewable test-first tasks. -->
<!-- ABOUTME: Backend lands before UI; everything ships behind DISCORD_DELIVERY_ENABLED, which defaults to false. -->

# Discord Alert Delivery Implementation Plan

**Goal:** Post a user's new watchlist matches to a Discord channel through a webhook they supply.

**Spec:** [`2026-12-22-discord-alert-delivery-design.md`](../specs/2026-12-22-discord-alert-delivery-design.md). It is authoritative for behaviour; section numbers below (§) refer to it. This plan covers files, interfaces, tests and order only.

**Status:** Tasks 1–12 are merged into `dev` (backend `f7c797d`, [PR #220](https://github.com/scarson/hangar-bay/pull/220); settings card `6896e3a`, [PR #224](https://github.com/scarson/hangar-bay/pull/224)) on the defaults in the spec's decision table (§2). Sam handed over the merges on 2026-12-27 without reviewing the spec, so those defaults are still open to change. Nothing is posted until Task 13 turns `DISCORD_DELIVERY_ENABLED` on.

| Task | Status |
|---|---|
| 1. Parse webhook URLs | Done |
| 2. Keep webhook tokens out of logs | Done |
| 3. Schema | Done |
| 4. Send safely | Done |
| 5. Build the message | Done |
| 6. Webhook API | Done |
| 7. Queue new matches, drop webhooks on transfer | Done |
| 8. Delivery run | Done |
| 9. Schedule and measure | Done |
| 10. Settings card | Done |
| 11. End-to-end specs | Done |
| 12. Documentation | Done |
| 13. Rollout (Sam) | Not started |

An independent security review of Tasks 1–9 led to fixes, all on the same branch. The task descriptions below include them; the reasons are in the spec's reasoning record (§12).

## Ground rules

- **Merge classification for every PR: `Review — schema, secrets, SSRF`.** No agent merges these.
- Test first: write the listed tests, watch them fail for the stated reason, then implement. Mutation-verify the ones marked **(M)**: break the code, confirm red, restore.
- No test contacts Discord. Use `httpx_mock`, or a local socket server where real httpx behaviour is the point.
- Read first: SQLA-2 (partial-index conflict clause), SQLA-4 (bind values in errors), DEPLOY-3 (no durable state in Valkey), DEPLOY-5 (one migration), TEST-12, TEST-21 and TEST-25 in `docs/pitfalls/`.
- No new dependencies are needed.
- Backend paths are relative to `app/backend/src/fastapi_app/`; frontend paths to `app/frontend/web/`.

## Pull requests

| PR | Tasks | State when merged |
|---|---|---|
| 1. Foundations | 1–5 | Nothing calls the new code. The log redaction is live |
| 2. API and delivery | 6–9 | Works end to end, behind the flag |
| 3. UI | 10–11 | Card hidden until the flag is on |
| 4. Docs and rollout | 12–13 | Sam turns the flag on |

---

## Task 1: Parse webhook URLs

**Files:** create `core/discord_webhook_url.py`, `tests/core/test_discord_webhook_url.py`

```python
@dataclass(frozen=True)
class WebhookCredential:
    webhook_id: str
    token: str = field(repr=False)
    def serialize(self) -> str: ...        # "{id}/{token}", the encrypted form
    def execute_url(self) -> str: ...      # constant base + id + token + "?wait=true"

class InvalidWebhookUrl(ValueError): ...   # .detail is safe to show; never contains the input

def parse_webhook_url(raw: str) -> WebhookCredential: ...          # the rule in §5
def parse_stored_credential(raw: str) -> WebhookCredential: ...    # same id and token rules
```

**Tests first**
- Accepts all four hosts, with and without `/v10` and a trailing slash; every one builds a `discord.com` URL.
- Refuses each of: `http://`, `discord.com.evil.com`, `evil.com/discord.com`, `discord.com@evil.com`, `user:pw@`, `:443`, `:8080`, `/../`, `%2f`, `/slack` and `/github` suffixes, `#fragment`, backslashes, uppercase host, Unicode digits, an inner newline or NUL, 513 characters, an IP address.
- `?thread_id=1` gets the thread message; everything else gets the generic one.
- For every accepted input, `httpx.URL(execute_url())` has host `discord.com`, port `None`, and empty userinfo and fragment.
- Neither `repr(credential)` nor `str(InvalidWebhookUrl)` contains the token.
- `parse_stored_credential` refuses a plausible ESI token.

**Commit:** `feat(api): parse discord webhook urls into an id and token`

## Task 2: Keep webhook tokens out of logs

**Files:** modify `core/logging.py`, `tests/core/test_logging.py`

- `RedactingFormatter(logging.Formatter)`: wraps another formatter and runs on its **final rendered string**, so tracebacks are covered; replaces the token after `/webhooks/{digits}/`, and in a bare `{id}/{token}`, with `[redacted]`. `setup_logging` applies it to its own handlers **and to the existing handlers on `uvicorn` and `uvicorn.access`**, which never reach the root logger.
- `DiscordRequestFilter(logging.Filter)`: drops records from the `httpx` logger whose URL host is Discord's. `install_discord_request_filter()` is idempotent; Task 4's sender module calls it at import, so it does not depend on `setup_logging` having run.

**Tests first**
- **(M)** A real httpx POST to a local server at INFO produces a line containing the token without the formatter, and `[redacted]` with it.
- A logged exception whose message holds a webhook URL is redacted in the traceback, on stdout and in the `LOG_FILE` sink.
- **(M)** The same exception logged through `uvicorn.error`, with uvicorn's `LOGGING_CONFIG` applied first, is redacted too.
- Calling `setup_logging` twice does not wrap a formatter twice.
- **(M)** A percent-encoded webhook URL in an access line's query string is redacted, encoded once, twice or three times, and the rest of the line survives.
- ESI request lines still appear unchanged.

**Commit:** `feat(api): redact webhook tokens from every log line`

## Task 3: Schema

**Files:** modify `models/account.py`, `models/__init__.py`, `tests/models/test_account_models.py`, `tests/test_migrations.py`; create `alembic/versions/<rev>_discord_alert_delivery.py`

Columns, checks and the partial index are in §6. This is the feature's **only** migration. Run `alembic heads` first and use the single head as `down_revision`; other branches may have moved it. Start with `SET lock_timeout = '30s'`, as the existing migrations do.

**Tests first**
- `test_migrated_schema_matches_model_metadata` passes.
- Upgrade leaves existing notifications with `discord_state` null and `discord_attempts` 0.
- Deleting a user deletes the webhook; a second webhook for one user fails; unknown states fail their CHECK.
- Upgrade, downgrade, upgrade succeeds. Restore the shared fixture afterwards (TEST-23).
- The CHECK tests also run against the **migrated** database: Alembic's metadata comparison ignores CHECK constraints, so the equivalence test cannot see a missing one.

**Commit:** `feat(api): add discord webhook storage and delivery state`

## Task 4: Send safely

**Files:** create `services/discord_sender.py`, `tests/services/test_discord_sender.py`

```python
class SendOutcome(StrEnum):
    delivered; rate_limited; gone; unauthorized; rejected; blocked; unavailable

@dataclass(frozen=True)
class SendResult:
    outcome: SendOutcome
    retry_after: float | None = None    # finite, clamped to 1..86400, or 1..3600 if global
    is_global: bool = False

class DiscordSender:                    # async context manager; owns its own client
    async def send(self, credential: WebhookCredential, payload: dict) -> SendResult: ...
```

The client sets `follow_redirects=False`, `trust_env=False` and `User-Agent: DiscordBot ({FRONTEND_ORIGIN}, 1.0)`. Use `client.stream(...)`, read the status and headers, and close without reading the body, all inside `asyncio.timeout(5)`. `send` never raises except for cancellation, and never logs or returns an exception.

**Tests first**
- One case per row of the outcome table in §7.
- **(M)** A 302 to a second local server: that server receives no request.
- **(M)** A server sending one byte a second ends as `unavailable` in about 5 s.
- A 50 MB body is not read.
- `Retry-After` of `65`, `0.5`, `-1`, `nan`, `inf`, `1e99`, a date, or missing.
- **(M)** A wait that covers every webhook is at most an hour, whether delivery or a test post received it.
- 429 with `X-RateLimit-Global`, with scope `user`, `shared` and `global`, and with no scope header.
- `X-RateLimit-Remaining: 0` with `Reset-After` on a 200 sets `retry_after`.
- The outgoing user agent is not `ESI_USER_AGENT`.
- **(M)** The leak test in §11, at DEBUG, through real httpx.

**Commit:** `feat(api): add a discord sender that cannot be redirected or stalled`

## Task 5: Build the message

**Files:** create `services/discord_message.py`, `tests/services/test_discord_message.py`

```python
@dataclass(frozen=True)
class ContractAlert:
    contract_id: int; contract_type: str; type_ids: tuple[int, ...]; type_names: tuple[str, ...]
    price: Decimal | None; buyout: Decimal | None; location: str | None
    date_issued: datetime; date_expired: datetime
    requests_items: bool                   # the contract also asks for items in return

def build_alert_message(shown: Sequence[ContractAlert], total: int, origin: str) -> dict: ...
def build_test_message() -> dict: ...
def escape_discord_text(raw: str, limit: int) -> str: ...
```

Pure functions, no I/O. Content rules are in §8.

**Tests first**
- Exact payloads for an item exchange, an auction with and without a buyout, and an unknown price.
- **(M)** When the contract requests items, no amount stands alone: "1 ISK plus requested items", on the bid and the buyout alike.
- Ten worst-case alerts (every field at its limit, every character needing an escape) stay under 6000 characters.
- `@everyone`, `<@123>`, `[x](http://evil)`, bidirectional overrides and zero-width characters are neutralised; escaping never ends on a lone backslash.
- Every payload has `allowed_mentions == {"parse": []}`.
- Embed URLs are unique; "1 match" is singular; the overflow line appears only when `total > len(shown)`.

**Commit:** `feat(api): build discord embeds for watchlist matches`

---

## Task 6: Webhook API

**Files:** create `services/discord_webhook_service.py`, `api/discord_webhook.py`, `tests/api/test_discord_webhook.py`; modify `schemas/account.py`, `core/config.py`, `main.py`, `tests/fake_redis.py` (add `incr`); regenerate `openapi.json` and `schema.d.ts`

- Settings: `DISCORD_DELIVERY_ENABLED: bool = False`, `DISCORD_DELIVERY_INTERVAL_SECONDS: int = 60`.
- `DiscordPause` in `services/discord_pause.py`: in-memory pause state, one instance on `app.state`, shared with Task 8.
- The request model is `url: SecretStr`, so its repr hides the value.
- `SecretBodyRoute(APIRoute)`: re-raises `RequestValidationError` with only `type`, `loc` and `msg` kept from each error. Used as `route_class` on this router only.
- Order inside `PUT`: flag, cipher, URL, encrypt, pause, rate limit, commit, send, lock the user row and recheck its owner hash, upsert, commit. Upsert on `user_id`, clearing the lease, failures and disabled fields.

**Tests first** (through the HTTP client, per TEST-1)
- Each route returns 401 without a session. One user's calls never affect another's webhook.
- **(M)** No response from any route or error path contains the token. Include a wrong field name, a wrong type and malformed JSON.
- The stored column does not contain the token, and decrypts to it.
- Each status in §6's table; after a failed `PUT`, the previous webhook still works.
- The sixth test post in ten minutes is refused without contacting Discord, and deleting the webhook does not reset the count.
- `POST /test` on a disabled webhook re-enables it; a 404 on `/test` disables an active one, unless the webhook was replaced while the test was in progress.
- A character transfer that commits while a `PUT` is sending leaves no webhook behind.
- **(M)** A webhook whose `owner_hash` no longer matches the user's is invisible to `GET`, and is deleted by `/test` and by the delivery job, never used.
- **(M)** No database connection is checked out while the send is in progress.
- `DELETE` twice returns 204 both times and drops pending rows. `GET` and `DELETE` work with the flag off or without a working cipher, and `available` is then false; `PUT` and `/test` return 503.

**Commits:** `feat(api): add discord webhook settings endpoints`, then `chore(web): regenerate api client for discord webhook endpoints`

## Task 7: Queue new matches, and drop webhooks on character transfer

**Files:** modify `services/watchlist_matcher.py`, `services/auth_service.py`, and their tests

- `_match_and_notify`: left-join the user's active webhook and set `discord_state` to `pending` or null in the insert payload. The `ON CONFLICT DO NOTHING` clause stays as it is.
- Extract the "outstanding contract" conditions, currently written out in both `_match_and_notify` and `_prune`, into one function. Task 8 uses it to choose which rows can be sent.
- `upsert_user`: before the upsert and in the same transaction, lock the user row (`FOR NO KEY UPDATE`, so the matcher's foreign-key checks do not wait), then delete the webhook and drop pending rows if the stored `owner_hash` differs (Decision 1).

**Tests first**
- An active webhook gives `pending`; none, or a disabled one, gives null.
- **(M)** 500 existing notifications, then a new webhook, then a matcher run: all 500 stay null.
- The chunk-boundary test (TEST-11) still passes with the extra column. Recheck the parameter count in the `NOTIFICATION_INSERT_CHUNK` comment.
- Login with a new owner hash removes the webhook; the same hash keeps it; a first login works.

**Commits:** `refactor(api): share the outstanding-contract predicate`, `feat(api): queue new watchlist matches for discord`, `fix(auth): drop the discord webhook when a character changes owner`

If Sam rejects Decision 1, skip the last commit and its tests.

## Task 8: Delivery run

**Files:** create `services/discord_delivery.py`, `tests/services/test_discord_delivery.py`

```python
class DiscordDeliveryService:
    def __init__(self, settings, pause: DiscordPause, sender_factory=DiscordSender, now_fn=None): ...
    async def run_delivery(self) -> None: ...            # one tick; never raises
    async def _drop_undeliverable(self, db) -> int: ...
    async def _claim_next(self, db) -> Claim | None: ...
    async def _record(self, db, claim: Claim, result: SendResult) -> None: ...
```

Behaviour is in §7. Check for any pending row first, so an idle tick costs one indexed query and never evaluates the listing watermark. A credential that fails to decrypt is recorded as `undecryptable` without calling the sender. Claim at most 2,000 rows at a time, read one more to learn whether others were left out, and never split a contract. When `lease_token` no longer matches, `_record` marks rows on success and ignores every other outcome.

**Tests first**
- One case per outcome row: states, `next_attempt_at`, `last_failure`, disabled fields.
- A webhook served in one tick is due again in the next one 60 s later, and a one-second `Retry-After` does not get it claimed twice in one tick.
- Two timeouts and then one refusal do not disable a webhook; three refusals do.
- **(M)** A refusal drops only the alerts the message showed. When every webhook is refused, none is disabled and delivery pauses, with one attempt after each pause.
- **(M)** Each crash point in §7, by raising at that point and running a second tick. Exactly the two marked cases send twice, and none loses an alert.
- **(M)** The webhook is replaced while a send is in progress and the old URL returns 404: the new webhook stays active and the rows stay pending. If the old URL succeeds instead, the rows are `delivered`.
- Two concurrent claims take different webhooks. Use two real connections, because the savepoint fixture cannot show this.
- **(M)** Every path that changes several notifications locks them from the lowest id up, and recording a success while the user marks all as read does not deadlock. A deadlock while recording is retried once without another POST.
- 27 contracts: one POST, 10 embeds, 10 `delivered`, 17 `summarized`, nothing next tick.
- **(M)** A claim is capped, and a message that leaves alerts out says "2000+", not "2000".
- Two watched hulls in one contract: one embed naming both, and both rows `delivered`.
- **(M)** A contract with an item where `is_included` is false is posted with "plus requested items"; one with only included items is not.
- A contract that is unlisted while pending is not sent. It is sent if it returns, and dropped after 24 hours or at expiry if not. A webhook with only such rows is never claimed.
- Six hours of timeouts disable nothing. Rows are dropped after attempt 12.
- Pause: three different failing webhooks trigger it; one webhook failing three times does not; a global 429 triggers it at once.
- A tick stops claiming once its 45 s budget is spent.

**Commit:** `feat(api): deliver queued watchlist matches to discord`

## Task 9: Schedule and measure

**Files:** modify `core/scheduler.py`, `services/scheduled_jobs.py`, `core/metrics.py`, `main.py`; create `tests/services/test_scheduled_jobs_discord.py`

Register `deliver_discord_alerts` with `max_instances=1` and a first run at 180 s, after the matcher's first run at 120 s. The job is always registered and returns at once when the flag is off. Metrics and log events are in §10.

**Tests first**
- Registration arguments; the wrapper swallows exceptions; with the flag off there are no queries and no sends, the tick timestamp still advances, and the other gauges read 0.
- Each outcome increments the right counter; no metric has a user or webhook label.
- The oldest-pending gauge still updates while delivery is paused.
- `/ready` is unaffected by failing deliveries.
- One test from matcher to `httpx_mock` through the real job function.

**Commit:** `feat(api): run discord delivery on a schedule with metrics`

---

## Task 10: Settings card

**Files:** create `src/features/notifications/hooks/useDiscordWebhook.ts`, `src/features/notifications/components/DiscordWebhookCard.tsx`, and tests including `DiscordWebhookCard.a11y.test.tsx`; modify `NotificationsPage.tsx`, `src/lib/api/client.ts`

```ts
useDiscordWebhook()        // key: ['notifications', 'discordWebhook', characterId]
useSaveDiscordWebhook()    // mutate(readUrl): takes a function, because variables stay in the mutation cache
useTestDiscordWebhook()
useRemoveDiscordWebhook()
```

Pass the backend `detail` to `raiseApiError` so its message can be shown. States and accessibility rules are in §9.

**Tests first**
- Each state in §9's table.
- A save sends the URL once, clears the field, and leaves the URL in neither the DOM nor the query or mutation cache.
- A failed save keeps the field, shows the server's message through `aria-describedby`, and moves focus back.
- Buttons are disabled during a request.
- A failed refetch after a successful load keeps the card visible (TEST-29).

**Commits:** `feat(web): add discord webhook hooks`, `feat(web): add discord settings card to notifications`

## Task 11: End-to-end specs

**Files:** modify `e2e/helpers/api.ts`, `e2e/fixtures/account.ts`, `e2e/notifications.spec.ts`

Add `interceptDiscordWebhook`. **Every existing spec that opens `/notifications` needs it**, or the card's request leaks out of the fixture lane (the TEST-9 trap). Cover connect, refused URL, re-enable and remove, on desktop and mobile, using role and label selectors only.

**Commit:** `test(e2e): cover connecting and removing a discord webhook`

---

## Task 12: Documentation

**Files:** `design/features/F007-Alerts-Notifications.md`, `design/specifications/security-spec.md`, `DESIGN.md`, `docs/pitfalls/implementation-pitfalls.md`, `app/backend/.env.example`, `render.yaml`, `app/backend/observability/dashboards/hangar-bay-backend.json`

- F007: add Discord delivery as a story, linking to the spec.
- Pitfalls: (a) httpx logs full request URLs at INFO, so a secret in a URL leaks by default; (b) our 422 responses echo the request body.
- `.env.example`: the two settings, and a note on the key-rotation comment that dropping a key also breaks saved webhooks.
- `render.yaml`: `DISCORD_DELIVERY_ENABLED` with `sync: false`, so the dashboard holds the value and a blueprint sync cannot undo an emergency switch-off. Unset means off; an empty value stops the service from starting.
- Dashboard: outcomes, oldest pending age, paused.

**Commit:** `docs: document discord alert delivery and its operating rules`

## Task 13: Rollout (Sam)

1. Deploy with the flag off. Confirm the migration ran and ingestion is healthy.
2. Create a webhook in a throwaway channel. Add `DISCORD_DELIVERY_ENABLED=true` to the API service by hand (Render ignores new `sync: false` keys on an existing blueprint), then connect the webhook from the UI. Check the embed on desktop and on a phone.
3. Search the production logs, ignoring case, for `webhooks/` and for its percent-encoded form `webhooks%2F`. Do not search for `/api/webhooks/`: we send to `/api/v10/webhooks/`. Any Discord URL found must show `[redacted]`.
4. Delete the webhook in Discord and press **Send test**: the card should show it as disabled. If the logged outcome is not `gone`, correct §3 of the spec.
5. Watch the oldest-pending gauge for a day before telling the corp.

To roll back, turn the flag off. The schema can stay.

## Final checks for each PR

```bash
# from app/backend
.venv/bin/pytest -q && .venv/bin/flake8 .
.venv/bin/alembic -c src/alembic.ini heads      # exactly one line
# from app/frontend/web
npm run test && npx eslint . && npx tsc -b && npm run e2e -- --trace off
```

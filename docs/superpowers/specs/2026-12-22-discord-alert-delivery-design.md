<!-- ABOUTME: Design for delivering watchlist alerts to a user's Discord channel through an incoming webhook. -->
<!-- ABOUTME: Covers threat model, URL rule, schema, delivery state machine, failure policy, embeds, UI and the decisions Sam owns. -->

# Discord alert delivery: design

**Date:** 2026-12-22
**Status:** Built and merged into `dev` on the defaults in §2, switched off. Sam has not reviewed those defaults; settle them before turning the feature on.
**Plan:** [`2026-12-22-discord-alert-delivery.md`](../plans/2026-12-22-discord-alert-delivery.md) (tasks, files, tests, commit names)

**Builds on, and does not restate:**

- [ESI ingestion and alerting clean-sheet design](../../audits/m5-recon/ingestion-clean-sheet-design.md), sections "Stage 4 — Delivery" and "Delivery security": the security constraints there are non-negotiable and this design adopts all of them.
- [F006 watchlists](../../../design/features/F006-Watchlists.md) and [F007 alerts](../../../design/features/F007-Alerts-Notifications.md): the feature specs this extends. F007 lists email and push as future work and does not mention Discord.
- [Security spec](../../../design/specifications/security-spec.md) §1.2 (encryption at rest) and [accessibility spec](../../../design/specifications/accessibility-spec.md) §3.3 (form errors).

## 1. What the user gets

A signed-in user pastes a Discord webhook URL on the Notifications page. Hangar Bay posts a test message; if Discord accepts it, the webhook is saved. From then on, new watchlist matches are posted to that channel, normally within about a minute of the matcher finding them. The in-app list keeps working and stays the complete record.

This closes the "matched → delivered" hop only. The matcher still runs every 15 minutes (`WATCHLIST_MATCH_INTERVAL_SECONDS`), so end-to-end latency is still dominated by ingestion and matching.

## 2. Decisions for Sam

Each default is what the plan builds unless you say otherwise, and each can be reversed later.

| # | Question | Recommendation and default | Why | To reverse |
|---|---|---|---|---|
| 1 | When a character is sold (owner hash changes), does the webhook follow the character? | **No: delete it in the login transaction** | The M2 rule is "Hangar Bay data follows the character". Applied here, the new owner's watchlist alerts would go to the previous owner's channel. This is an exception to an approved rule | Remove one statement from `upsert_user`, and the owner-hash checks (§6) |
| 2 | Show the contract title in the embed? | **No** | Titles are free text written by strangers; showing them lets anyone put scam text in a corp's channel by listing a cheap hull | Add one sanitised field |
| 3 | Can a webhook be saved while Discord is down? | **No: saving needs a successful test message** | Every saved webhook is then known to have worked once | Save as unverified on timeout |
| 4 | How much can one webhook receive? | **One message a minute, showing up to 10 contracts, plus a count of the rest** | One message means one commit, and a burst cannot flood the channel | Raise the per-tick message count |
| 5 | What auto-disables a webhook? | **404, 401, or three 400-type refusals in a row. Never timeouts, 5xx, 429 or 403** | An outage must not switch everyone off | Edit the outcome table (§7) |
| 6 | When do we give up on an alert? | **After 12 attempts (about 3.5 hours of failures) or 24 hours, whichever is first** | The deal has usually gone; the alert stays in the app | Change two constants |
| 7 | Also try delivery immediately after the matcher runs? | **Not yet: a 60 s tick only** | Saves at most a minute of a 15-minute cycle. Matches the clean-sheet order: retry tick first, chaining later | Call the same pass after matching, with its 10 s budget |
| 8 | More than one webhook per user? | **One** | Nobody has asked for more | Drop the unique constraint and add a list UI |
| 9 | Support forum channels and threads? | **No** | They need a `thread_id` or `thread_name`, which the pasted URL does not carry | Store an optional thread id |
| 10 | Accept `ptb.`, `canary.` and `discordapp.com` URLs? | **Yes on input; always send to `discord.com`** | Discord's PTB and Canary clients reportedly copy those hosts (third-party reports only). The [second clean-sheet review](../../audits/m5-recon/clean-sheet-review-fable-r2.md) already allows the first two | Shorten one pattern |
| 11 | Launch state? | **`DISCORD_DELIVERY_ENABLED=false`** until you turn it on | It is also the kill switch | Change the environment variable |

## 3. Facts about Discord

From the official docs unless marked. Fetched 2026-12-22.

| Fact | Source |
|---|---|
| Execute is `POST /webhooks/{id}/{token}`; the example URL is `https://discord.com/api/webhooks/{id}/{token}`. v10 is the newest available API version, and clients should put the version in the path | [Webhook resource](https://docs.discord.com/developers/resources/webhook), [OAuth2 webhook example](https://docs.discord.com/developers/topics/oauth2#webhooks), [Reference](https://docs.discord.com/developers/reference#api-versioning) |
| With `wait=false` (the default), "a message that is not saved does not return an error". With `wait=true` Discord confirms and returns the message | [Execute webhook](https://docs.discord.com/developers/resources/webhook#execute-webhook) |
| 10 embeds per message; title 256, field name 256, field value 1024 characters; **6000 in total across all embeds**. Over any limit is a 400 | [Embed limits](https://docs.discord.com/developers/resources/message#embed-object-embed-limits) |
| **"Embeds are deduplicated by URL"**: only the first embed with a given URL is shown | same |
| Webhook messages ping mentioned users by default; `allowed_mentions: {"parse": []}` suppresses all pings | [Allowed mentions](https://docs.discord.com/developers/resources/message#allowed-mentions-object) |
| Limits are per webhook and must not be hard-coded. Read `X-RateLimit-Remaining`, `X-RateLimit-Reset-After`, and on 429 `Retry-After`, `X-RateLimit-Global`, `X-RateLimit-Scope`. The 429 body repeats `retry_after` and `global` | [Rate limits](https://docs.discord.com/developers/topics/rate-limits) |
| Unauthenticated requests share a 50-per-second limit **per IP address**. 10,000 responses of 401, 403 or 429 in 10 minutes gets the IP temporarily blocked | same |
| "If a webhook returns a **404** status you should not attempt to use it again"; repeated attempts lead to a temporary restriction | same |
| JSON codes 10015 "Unknown webhook", 50027 "Invalid webhook token provided", 220001 (forum channel needs a thread) | [Status codes](https://docs.discord.com/developers/topics/opcodes-and-status-codes) |
| Requests without a valid `User-Agent`, `DiscordBot ($url, $version)`, may be blocked | [User agent](https://docs.discord.com/developers/reference#user-agent) |
| *Observed, one unauthenticated GET per host for webhook id 1:* `discord.com`, `ptb.`, `canary.` and `discordapp.com` each returned 404 / 10015 directly, with no redirect and the same bucket id | local probe, 2026-12-22 |

**Not established:** the docs list code 50027 without its HTTP status, so "bad token means 401" is an inference. The token's length and alphabet are undocumented (the two doc examples are 68 and 100 characters). The 404 restriction threshold is unpublished.

## 4. Threat model

The webhook URL is both a **credential** (anyone holding it can post to the channel) and an **address our server connects to**.

| Threat | Control |
|---|---|
| **SSRF: pasted URL aims at a private host** | The pasted URL is never used as a URL. A strict pattern (§5) extracts an id and a token; the request URL is built from the constant `https://discord.com/api/v10/webhooks/`. Host, port and scheme are not user input |
| **Userinfo, port, path, encoding tricks** (`discord.com@evil`, `:8080`, `/../`, `%2f`, trailing newline, Unicode digits) | Whole-string match on an ASCII pattern; anything else is refused, not repaired |
| **DNS rebinding** | The hostname is constant and not attacker-controlled. A poisoned resolver still fails TLS verification, which stays on. No IP pinning: Discord's addresses change |
| **Redirect to an internal host** | `follow_redirects=False` set explicitly; any 3xx is a failure |
| **Tampered database row** | The decrypted value is matched against the same id/token pattern before every send, so another column's ciphertext cannot become a target |
| **Slow or huge response** | One 5 s deadline around the whole request (httpx's own timeout is per read, so a drip-feed would pass it). The body is never read. Only the status and rate-limit headers are used |
| **Token in logs** | **Live today:** httpx logs every request URL at INFO, our production level; confirmed locally. Two layers: a filter that drops httpx's Discord lines, and a formatter that redacts the token after `/webhooks/{id}/`, and in the bare stored form `{id}/{token}`, from every rendered line, tracebacks included. Both forms are also recognised with percent-encoded slashes, however many times they were encoded: a webhook URL pasted into the contract search box is logged as a query string. It must also wrap uvicorn's own handlers: they bypass the root logger, and our catch-all exception handler logs through them |
| **Token in exceptions** | `HTTPStatusError` puts the URL in its message; `Request` does in its repr. The sender never calls `raise_for_status`, catches everything, and returns an outcome with no exception attached |
| **Token in API responses** | No response model has the URL. **Also live:** our 422 handler echoes the request body, so a mistyped field name returns the pasted URL; confirmed locally. The webhook routes keep only `type`, `loc` and `msg` of each validation error |
| **Token in the browser** | Input is cleared on success and never prefilled; the URL is not put in a query key, the mutation cache, React state, storage or route |
| **Our contact email reaching Discord** | `ESI_USER_AGENT` contains one and the shared HTTP client sends it. Discord gets its own client and user agent |
| **Mention, link and markdown injection** | `allowed_mentions: {"parse": []}` on every message, no contract title (Decision 2), and hull and location names are escaped (§8) |
| **Test endpoint used to check stolen tokens or burn our IP reputation** | 5 test posts per user per 10 minutes and 60 across all users, saves and tests combined, counted before the request. A user over their own limit does not use up the shared one. About a dozen accounts could use up the shared allowance; that blocks new saves for a while, never deliveries |
| **Relaying to a leaked webhook** | The holder can already post there directly. We add at most one fixed-format message a minute, and its footer says how to stop it |
| **Reading someone else's webhook** | Every query is scoped to the session's user; no route takes a webhook id |
| **CSRF** | Session cookie is `SameSite=Lax`; all mutations are PUT, POST or DELETE |

**Residual risk.** A database dump plus `TOKEN_CIPHER_KEYS` exposes every webhook, as it does ESI tokens. Separately, a previous character owner's session survives a transfer today, because `get_current_user` compares only the character id. They could add a new webhook until it expires (30 days at most). That is an existing auth gap, reported with this spec and not fixed by it. Third, if a log handler itself fails (a full disk, a closed stream), Python prints the raw record to stderr, past the formatter. A token would be in that record only if the httpx filter had also stopped working.

## 5. The URL rule

Trim ASCII whitespace from both ends. Refuse anything over 512 characters. Then the **entire** string must match, ASCII-only and case-sensitive:

```
https://(ptb\.|canary\.)?(discord|discordapp)\.com/api/(v[0-9]{1,2}/)?webhooks/([0-9]{17,20})/([A-Za-z0-9_-]{32,200})/?
```

Use `re.fullmatch`, not `$`, which allows a trailing newline. The id and token groups are kept; everything else is discarded. The length bounds are generous because Discord does not document them.

A query string is refused with its own message ("Remove everything from the ? onwards. Threads aren't supported."). Every other mismatch gets "That isn't a Discord webhook URL." Messages never repeat the input.

## 6. Data model and API

One Alembic migration, off the single current head (`a7c44d19e582` today; recheck when starting, per DEPLOY-5, the rule that parallel migrations break the deploy).

**New table `discord_webhooks`:** at most one row per user.

| Column | Notes |
|---|---|
| `id`, `created_at`, `updated_at` | |
| `user_id` | FK `users.id`, `ON DELETE CASCADE`, unique |
| `credential_ciphertext` text | `{id}/{token}` through `token_cipher.encrypt_token` |
| `owner_hash` varchar(255) | `users.owner_hash` at the time of saving. Never logged or returned |
| `id_hint` varchar(4) | Last four digits of the webhook id, which is not secret, so a user can tell webhooks apart |
| `status` varchar(16) | `active` or `disabled` (CHECK) |
| `disabled_reason`, `disabled_at` | `gone`, `unauthorized` or `rejected`; null while active |
| `consecutive_failures` int | drives backoff, and counts refusals in a row: it restarts at 1 when failures change between `rejected` and any other kind |
| `last_failure` varchar(16) | outcome name from §7; null after a success |
| `next_attempt_at` | the per-webhook limiter; in Postgres because Valkey may evict it (DEPLOY-3) |
| `lease_token` uuid, `lease_expires_at` | claim held during a send |
| `last_delivered_at` | |

**Added to `notifications`** (the queue):

| Column | Notes |
|---|---|
| `discord_state` varchar(16), nullable | null = never queued; else `pending`, `delivered`, `summarized` or `dropped` (CHECK) |
| `discord_attempts` int, default 0 | claims that included this row |
| `discord_delivered_at` | |

Plus a partial index on `(user_id) WHERE discord_state = 'pending'`. The new columns are nullable or have constant defaults, so existing rows are not rewritten and the previous release can run against the new schema. Downgrading deletes saved webhooks.

**Existing notifications cannot flood a new webhook.** A row becomes `pending` only when the matcher inserts it, and only if that user has an active webhook at that moment. The migration leaves old rows null, and nothing ever turns null into `pending`. The same rule covers re-enabling: matches made while a webhook was disabled stay in the app only.

### API

All routes are under `/me/discord-webhook`, need a session, and return the same shape:

```
{ available, state: "not_configured" | "active" | "disabled", id_hint, disabled_reason,
  failing, last_delivered_at, created_at }
```

`available` is false when the feature flag is off, or when `TOKEN_CIPHER_KEYS` is missing or malformed: every save would fail then, so the page must not offer the form. Reading and removing still work. `failing` is true when the last attempt failed. **There is no URL, token or full id in any response.**

| Route | Behaviour |
|---|---|
| `GET` | Always 200, including when nothing is configured |
| `PUT` `{url}` | Validate, count against the limit, send a test message, then encrypt and upsert as active |
| `POST /test` | Send a test message to the saved webhook. Success also re-enables a disabled one. 404 if none is saved |
| `DELETE` | Remove the row and drop its pending alerts. 204, and idempotent |

Failures leave the saved webhook unchanged, with one exception: a 401 or 404 on `/test` disables it, as it would during delivery. `/test` applies its result only if the stored ciphertext is still the one it tested, so a late reply about a replaced webhook changes nothing.

`PUT` encrypts before it sends, so a broken key fails the request without posting a message that says "connected". When saving, it locks the user row and checks that the owner hash is still the one it started with. Login locks the same row before deleting the webhook (Decision 1). Without both locks, a save by the previous owner that overlaps the new owner's login could be written after the deletion and survive it.

| Status | When |
|---|---|
| 400 | URL refused; Discord does not recognise the webhook (404, 401); Discord refused the message (other 4xx) |
| 429 | Our own test-message limit |
| 502 | Discord timed out, errored, blocked or rate limited us. "Nothing was saved." |
| 503 | `PUT` and `/test` only: feature off, cipher not configured, delivery currently paused (§7), or (`/test`) the stored value cannot be decrypted. `GET` and `DELETE` always work |

**A webhook works only for the owner who saved it.** Login deletes the webhook when a character changes owner, but only from the release that adds that step. A rollback can go to a release that has the migration but not the step (DEPLOY-7, the rule that a rollback target must contain every applied migration). That release handles the login, updates `users.owner_hash` and leaves the webhook in place; after the next upgrade the new owner's alerts would go to the old owner's channel. So each webhook stores the owner hash it was saved under, and one that no longer matches is treated as login treats it. The delivery job deletes it and drops its queue before claiming anything, and a claim requires a match. `/test` deletes it and answers 404. `GET` reports `not_configured`, so the new owner does not see the old webhook's hint.

The handler commits before calling Discord, so a slow reply does not hold one of the ten database connections.

## 7. Delivery

A scheduled job runs every 60 s (`DISCORD_DELIVERY_INTERVAL_SECONDS`, `max_instances=1`). It is separate from the matcher and ingestion, so a Discord outage cannot delay either. Each tick has a 45 s budget and handles webhooks one at a time, longest-waiting first. A webhook is due when its `next_attempt_at` is no later than the start of the tick, so no webhook is claimed twice in one tick.

**Tidy up.** Delete webhooks saved by a previous owner (§6). Mark `pending` rows `dropped` if the webhook is missing or disabled, the user turned alerts off, attempts have reached 12, the row is over 24 hours old, or the contract has expired.

**Skip, but keep, alerts for contracts that are not currently listed.** The matcher's "still listed" check can be wrong for one ingestion cycle, when a contract briefly falls out of an ESI page. Such a row is not sent; it is sent if the contract reappears and dropped at 24 hours if not. A webhook is due only when it has at least one row that can be sent.

**Then, for each due webhook:**

1. **Claim (transaction 1).** Lock one due webhook with `FOR UPDATE SKIP LOCKED`, give it a 60 s lease, read its sendable rows, add 1 to their attempts, commit.
2. **Send.** No transaction or connection is held.
3. **Record (transaction 2).** If the lease token still matches, apply the outcome below to the rows and the webhook. If it does not, the user has replaced or removed the webhook meanwhile: a success still marks its rows, and any other outcome is ignored. A late 404 for the old URL therefore neither disables the new one nor drops alerts it should receive.

```
null ─(never queued)
pending ─► delivered     shown in an embed Discord accepted
        ─► summarized    counted in "and N more"
        ─► dropped       no longer worth sending; still in the app
```

**Lock order.** Locks are taken in one order everywhere: user, then webhook, then notifications by ascending id. Every statement that changes several notifications locks them first through `services/notification_locks.py`; that includes "mark all read" and the matcher's pruning, which have nothing to do with Discord but touch the same rows. A plain `UPDATE` locks rows in whatever order the query plan reads them, so two of them can deadlock, and losing transaction 2 that way means sending the message twice. As a second line of defence, transaction 2 is tried once more after a deadlock. That repeats only the database work, never the send.

### Where it can crash

| Crash point | Result |
|---|---|
| Before transaction 1 commits | Nothing happened; retried next tick |
| After the claim, before the POST | Lease expires after 60 s; sent then |
| After Discord accepts, before transaction 2 commits | **Sent twice** |
| Timeout after Discord accepted | **Sent twice** |

Duplicates are the accepted cost: delivery is at-least-once, as the clean-sheet design requires. No crash point loses an alert. If transaction 2 failed every time, the attempt limit would cap the repeats at 12.

### Outcomes

| Outcome | Trigger | Alerts | Webhook |
|---|---|---|---|
| `delivered` | 2xx | `delivered` or `summarized` | Failures reset; next send at the next tick, or later if the headers ask |
| `rate_limited` | 429 | stay pending | Wait for `Retry-After` or the backoff, whichever is longer; never disabled. If the limit is global, or the reply has no `X-RateLimit-Scope`, pause **all** delivery for that long, at most 1 h |
| `gone`, `unauthorized` | 404, 401 | dropped | Disabled at once |
| `rejected` | 3xx, any other 4xx | the ones the message showed (at most ten contracts) are dropped; the rest stay pending | Backoff; disabled after three in a row, unless the refusals look like our fault (below) |
| `blocked` | 403 | stay pending | Backoff; never disabled |
| `unavailable` | 5xx, timeout, connection or TLS error | stay pending | Backoff; never disabled |
| `undecryptable` | stored value fails to decrypt or match | stay pending | Backoff; never disabled, because the usual cause is a missing key on our side. Logged as an error |

- **Backoff** is 1, 2, 4, 8, 16, then 30 minutes. It applies to every failure, 429 included: with `Retry-After` alone, a run of one-second waits would use up the 12 attempts in minutes instead of 3.5 hours.
- **Our own waits are measured from the start of the tick, less 5 s.** Measured from the end of the send, a 60 s wait always ends just after the next tick, so every webhook would be served every second tick. `Retry-After` is measured from the reply and never shortened.
- **Retry-After** must be a finite number and is clamped to between 1 s and 24 h; anything else counts as 60 s. **A limit that covers every webhook is clamped to 1 h.** Any user can provoke one with a test post, and alerts are given up after 24 hours, so a day-long pause would lose everyone's. If the limit still holds after an hour, the next send learns that and pauses again.
- **Pausing.** If three *different* webhooks in a row end in `blocked` or `unavailable`, all delivery pauses for 5 minutes. Requiring three different ones stops one broken webhook from pausing everyone. The pause is held in memory, so a restart clears it. Saves and tests respect the pause and can start one through a global 429, but their other failures do not count towards the three: users must not be able to pause everyone's delivery.
- **Refusals that are our fault.** A refusal is about the message, and every webhook gets messages from the same code. So once a second *different* webhook is refused with no alert message accepted in between, refusals stop counting towards disabling, and at the third different webhook all delivery pauses for 5 minutes. Without this, one bad payload would have disconnected every user after three refusals each. The list of refused webhooks is kept across pauses and cleared only by an accepted alert message: each pause is then followed by a single attempt, which costs at most ten alerts instead of ten per webhook. At most one webhook, the first to be refused, can collect strikes during such a fault, and only while no other has been refused. An accepted *test* message proves nothing, because it is a different, fixed message. The limit of the rule: a fault that affects only some messages, with accepted ones in between, still counts as the webhook's own.
- **Disabling keeps the ciphertext**, so "Re-enable" needs no new paste.

## 8. The message

`content` is what a phone notification shows: `3 new watchlist matches`. When there are more than 10 contracts it adds `Showing the 10 newest. All 27: <{FRONTEND_ORIGIN}/notifications>`; the angle brackets stop Discord unfurling the link. One claim reads at most 2,000 alerts and never splits a contract. If more were waiting, both numbers get a plus sign (`2000+ new watchlist matches`, `All 2000+:`), and the rest follow in the next message.

**One embed per contract, not per notification.** A contract holding two watched hulls creates two notifications with one URL, and Discord would silently hide the second embed. Newest `date_issued` first, contract id as the tiebreak.

| Part | Content |
|---|---|
| Title | Watched hull names, comma-separated, at most 200 characters |
| URL | `{FRONTEND_ORIGIN}/contracts/{contract_id}` |
| Price | "Contract price", or for auctions "Starting bid" plus "Buyout" if set. "Unknown" when ESI sent none. It names the contract because a contract can include other items. **If the contract also asks for items in return** (any item with `is_included = false`), every amount says so: "1 ISK plus requested items". Real contracts pair a token price with requested PLEX (one Orca was listed at 1 ISK plus 494 PLEX), so the ISK figure alone would mislead. Read from the contract's items when the message is built |
| Location | Station name, at most 120 characters, or "Unknown location" |
| Expires | `<t:{unix}:R>`, which Discord renders live in the reader's timezone. A written "3 hours left" would freeze when posted |
| Thumbnail | Hull image from `images.evetech.net`, as the site uses |
| Footer | "Sent by Hangar Bay. To stop, delete this webhook in Discord." |

**Escaping** for hull and location names: remove control, zero-width and bidirectional characters; backslash-escape Markdown characters and `<`, `@`, `#`; break `://`. These names come from CCP today, so this is defence in depth. Truncate before escaping, then cap again without splitting an escape pair.

**Budget:** a worst-case embed must stay under 600 characters, so ten always fit in 6000. A test pins this.

The test message is one fixed embed with no user data: "Hangar Bay is connected. New watchlist matches will appear here."

## 9. Settings UI

There is no account page. Alert settings live on the Notifications page, so a "Discord" card goes under the existing "Watchlist alerts" checkbox.

| State | Shows |
|---|---|
| `available` is false | Nothing, unless a webhook exists: then "Discord delivery is paused" and **Remove** |
| Not configured | Labelled URL field, one line on where to find it in Discord, **Save and send test** |
| Active | "Sending to webhook …5344", last delivery time, **Send test**, **Replace**, **Remove** |
| Active, failing | The same, plus "Delivery is failing right now. We'll keep trying." (the fault may be ours) |
| Disabled | The reason in plain words, **Re-enable**, **Replace**, **Remove** |
| Alerts checkbox off | A note that nothing is sent while watchlist alerts are off |

- The field is masked, because EVE players stream their screens. It is a text field masked with `-webkit-text-security: disc`, because browsers offer to save what a password field holds; where `CSS.supports` says the browser cannot do that, it is `type="password"`. `autocomplete="off"` also keeps a text field's value out of the session a browser saves to disk. Accepted cost: assistive technology gets the real characters, not bullets, so a screen reader may read them aloud.
- Errors use `aria-describedby`, and focus returns to the field. `aria-invalid` is set only when the save was refused with a 400: an outage or our own limit does not make the URL wrong. Success goes to the page's polite live region. Remove uses the existing two-step confirm button.
- Buttons are disabled while a request is running; a save can take 5 s.

## 10. Operating it

**Metrics**, with no user or webhook labels: `hangar_bay_discord_posts_total{kind,outcome}`, `hangar_bay_discord_notifications_total{state}`, `hangar_bay_discord_webhooks_disabled_total{reason}`, and gauges `hangar_bay_discord_oldest_pending_age_seconds`, `hangar_bay_discord_paused` and `hangar_bay_discord_last_tick_timestamp`.

**Logs:** one `discord_delivery_run` event per tick with counts by outcome, and one `discord_webhook_disabled` event with the internal row id and reason. Never the ciphertext, Discord's id, message content or character name. `/ready` does not depend on Discord. The pending-age gauge counts only alerts that can be sent. With the flag off, the job still updates the tick timestamp and zeroes the other gauges, so "off" does not look like "stopped".

| Symptom | Meaning | Action |
|---|---|---|
| Oldest pending over 15 min, outcomes `unavailable` | Discord outage | None. Delivery resumes by itself with one digest per webhook, up to 30 min after Discord recovers. To hurry it: `UPDATE discord_webhooks SET next_attempt_at = now() WHERE status = 'active'` |
| Any `blocked`, or a pause caused by a global limit | Discord is refusing our IP or user agent | Turn the flag off, then investigate |
| Jump in `gone` or `unauthorized` | Discord returned false 404s or 401s | Flag off; when it recovers, run the statement below |
| `rejected` from several webhooks, delivery paused again and again | Discord refuses the messages we build | Turn the flag off and fix the payload. Each attempt costs up to ten alerts. If webhooks were disabled before the pause began, run the statement below |
| Any `undecryptable` | An old key was removed from `TOKEN_CIPHER_KEYS` | Put the key back; delivery recovers by itself |
| Last tick timestamp not moving | Scheduler stopped | Restart the service |

The flag is read from the environment, so changing it on Render takes a restart. Bulk re-enable, with the incident window filled in:

```sql
UPDATE discord_webhooks
SET status = 'active', disabled_reason = NULL, disabled_at = NULL,
    consecutive_failures = 0, last_failure = NULL, next_attempt_at = now()
WHERE disabled_reason IN ('gone', 'unauthorized', 'rejected')
  AND disabled_at BETWEEN '<start>' AND '<end>';
```

**Capacity.** Sends are sequential. At an assumed 0.3 s each, a tick covers about 150 webhooks; at the full 5 s timeout, nine. Past that, webhooks wait longer but none is starved. Revisit when active webhooks pass 100.

## 11. What the tests must prove

The plan names the tests per task. These matter most:

- **URL rule:** a hostile corpus is refused, and for any accepted input the built URL's host is exactly `discord.com` with no port, userinfo or fragment.
- **No leak:** with root logging at DEBUG, run a success, a redirect, a timeout and a connection error through real httpx. The token appears in no log line, traceback or outcome. Repeat with each layer removed to show the test can fail (TEST-12, mutation-verify).
- **422 bodies** never contain the URL for a wrong field name, wrong type or malformed JSON.
- **Deadline:** a server that sends one byte a second is cut off at 5 s.
- **No flood:** 500 existing notifications plus a new webhook send nothing.
- **Brief delisting:** a contract missing from one ingestion cycle is still delivered when it returns.
- **Crash points:** each row of the crash table, run against real Postgres.
- **Stale reply:** a 404 for the old URL does not disable its replacement or drop pending alerts.
- **Embed dedup:** two watched hulls in one contract give one embed naming both.
- **Outage:** timeouts for hours disable nothing.

No test contacts Discord. Before turning the flag on, Sam or an agent does one manual check with a throwaway channel (last task in the plan).

## 12. Reasoning record

### Considered and ruled out

- **Validate the pasted URL and then request it.** Correct only while our parser and httpx's agree on every input. Rebuilding from a constant removes the question.
- **`deliver_after_id` watermark for old notifications.** Ids are allocated before commit, so a matcher run in progress can land on either side. Marking rows at insert has no such window.
- **Valkey lock, as the matcher uses.** Eviction would allow double sends, and rate-limit state must not live there (DEPLOY-3). The Postgres lease covers both.
- **Reading the 429 body for `retry_after`.** The constraint forbids interpreting bodies, and the header carries the same value.
- **Retrying a rejected batch one embed at a time.** It isolates a bad embed, at the cost of a second sending mode. Dropping ten alerts that remain in the app is simpler; a rejection is our bug and shows up in metrics.
- **Capping auto-disables per tick**, to slow a mass-disable incident. The kill switch and bulk statement cover it with less code.
- **Setting httpx's log level to WARNING.** It would also remove the ESI request lines that operators use.

### Caught while drafting

- One 403 paused all delivery, so a single broken webhook could have stopped everyone. It now takes three different webhooks.
- `undecryptable` disabled webhooks, so one bad key rotation would have disabled every user at once.
- The test-post counter was a database column. A failed save rolls back its transaction, which would have reset the count, so it lives in Valkey.

### Review rounds on the written drafts

**Round 1: an attacker with an account.** Changed:

- The log redaction covered only the root logger's handlers. Checked by running uvicorn's logging config with ours: the `uvicorn` handlers kept their own formatter.
- The request body model held the URL as a plain string, so any repr of it would print the token. It is now a `SecretStr`.
- The shared test-post allowance can be exhausted by several accounts. Accepted and now stated in §4.

**Round 2: on call during a Discord outage.** Changed:

- The tidy-up permanently dropped alerts for contracts that were only briefly unlisted. The matcher recovers from that on its next run; the queue would not have.
- Nothing limited an alert's age while the flag was off or delivery was paused, because attempts do not grow then. Added the 24-hour limit.
- With the flag off, the tick timestamp would have frozen and read as a dead scheduler.
- "Resumes by itself" hid a wait of up to 30 minutes, and there was no way to shorten it.
- The failing message blamed Discord even when our own key was missing.

**Final reread.** Changed: a late 404 for a replaced URL would have dropped alerts the new webhook should get; removing a webhook was refused while the flag was off; and the flag was a literal in `render.yaml`, so a blueprint sync could have undone an emergency switch-off.

**Reread against the code, before implementation.** Changed:

- Waits were measured from the end of a send, which halved the delivery rate.
- A short `Retry-After` allowed one webhook to be claimed repeatedly in a tick, so its alerts could be dropped at 12 attempts within seconds.
- `consecutive_failures` alone could not tell "three refusals in a row" from two timeouts and one refusal.
- A save overlapping the new owner's login could outlive the deletion that login performs.
- `/test` had no guard against replacement while its request was in progress; delivery had one.
- `PUT` encrypted after sending, so a bad key would have announced a connection that was never saved.
- `/test` had no defined answer for a stored value that cannot be decrypted.
- Failures of user-triggered tests could have counted towards the global pause.

**Independent security review of the backend, after implementation.** Changed:

- One 429 with a day-long `Retry-After`, which any user could provoke with a test post, stopped all delivery until the queued alerts had expired. A pause of everything now ends after an hour at most.
- "Mark all read" and the recording of a delivery locked the same rows in different orders and could deadlock. All such paths now share one lock order.
- A refusal dropped the whole claim, although this document said ten alerts, and a fault in our own payload would have disconnected every user. Considered and ruled out: comparing payloads or counting refusals per tick, because a set of refused webhooks next to the existing set of failing ones was enough.
- The log redaction missed percent-encoded URLs.
- After a rollback, a character sale could leave the previous owner's webhook in use. Webhooks now carry the owner hash they were saved under.
- The message presented the size of a full claim as the total. Considered and ruled out: a separate count, which costs a query over the whole queue to make a number exact that nobody acts on.
- `available` was true without a working cipher key.
- Nine controls could be removed without a test failing. Each now has a test that was seen to fail with the control removed.

### Still uncertain

- Whether a bad token really returns 401. If it returns 404, the behaviour is the same.
- Discord's POST limit per webhook. The probe saw 5 per second on GET, which says nothing about POST. One message a minute should be far below it.
- Whether false 404s happen during Discord incidents. The design assumes they can.
- Whether 12 attempts is right. There is no data on how long these contracts stay available.

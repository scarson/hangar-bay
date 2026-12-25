<!-- ABOUTME: Splits the remaining ingestion redesign (metrics, sweep integrity, deadlines, rate-limit governor, job split, Expires scheduling) into independently shippable PRs. -->
<!-- ABOUTME: Each slice carries its interfaces, tests to write first, rollback and merge class; owner decisions are collected in one table. -->

# Ingestion governor and job topology: implementation plan ("Plan B")

**Goal:** a new contract reaches the site, and any alert it matches, soon after ESI publishes it. No single run, outage or rate limit can stall ingestion or hide live contracts.

**Design source:** [ingestion clean-sheet design](../../audits/m5-recon/ingestion-clean-sheet-design.md) (rationale, failure taxonomy, target topology). This plan covers its migration steps 4, 5 and 6; step 8 (concurrency) is a named follow-on. It wins over this plan on intent; this plan wins on current code facts. Deliberate departures are listed in [Considered and ruled out](#considered-and-ruled-out).

**Code baseline:** `dev` at `bd96099`. Paths below are relative to `app/backend/src/fastapi_app/` unless they start with `docs/`, `app/` or `tools/`.

## Execution Status

**Plan review:** two author rounds and one independent round done ([Review record](#review-record)). The independent round changed Slices 1 to 6 and added decisions 8 and 9.
**Overall:** 0/8 PRs shipped.

| Slice | PR scope | Merge class | Status | SHA / PR |
|---|---|---|---|---|
| 1 | Ingestion metrics | Routine | 🚧 in review, code complete on `claude/ingestion-metrics` (stacked on the item-fetch branch) | [PR #218](https://github.com/scarson/hangar-bay/pull/218) |
| 2 | Complete, consistent region sweeps | Review (data integrity) | 🚧 in review, code complete on `claude/consistent-region-sweeps` (stacked on Slice 1) | [PR #222](https://github.com/scarson/hangar-bay/pull/222) |
| 3 | Attempt, request and run deadlines | Review (data integrity) | 🚧 in review, code complete on `claude/ingestion-deadlines` (stacked on Slice 2) | [PR #225](https://github.com/scarson/hangar-bay/pull/225) |
| 4 | Shared rate-limit governor, and the failed-lookup fix | Review (data integrity) | 🚧 in review, code complete on `claude/ingestion-governor` (stacked on Slice 3) | [PR #227](https://github.com/scarson/hangar-bay/pull/227) |
| 5a | Extract enrichment and lock code, no behaviour change | Routine | 🚧 code complete on `claude/extract-item-enrichment` (stacked on Slice 4) | not opened yet |
| 5b-schema | Retry columns only: migration and model fields | Review (schema) | 🚧 code complete on `claude/item-fetch-retry-columns` (stacked on 5a); must be deployed before 5b is merged | not opened yet |
| 5b | Separate discovery and enrichment jobs | Review (architecture, data integrity) | 🚧 code complete on `claude/separate-discovery-and-enrichment` (stacked on 5b-schema). **Before it is merged:** deploy 5b-schema, and compare production's stage timings with the budgets (the slice's gate) | not opened yet |
| 6 | `Expires`-driven discovery, explicit staleness setting | Review (`/ready` contract) | ⬜ after 5b | none |

**Keep this table true.** On claim: set 🚧 with a UTC timestamp and branch. On ship: record the SHA and PR in a separate commit after the work. On deviation or discovery: add one line below and the detail in the slice. All slices edit the same two or three files, so they run one after another. Merge classes come from [git strategy, Merge authority](../../git-strategy.md#merge-authority). A Routine slice still waits for any open Review PR it overlaps.

### Deviations

- **Slice 1, base branch:** built on the unmerged item-fetch branch with `dev` merged in, not on `dev`. Its PR must wait for the item-fetch PR.
- **Slice 1, addition:** the run's log line also carries that run's item-fetch counts, for example `Aggregation run finished: outcome=success duration=12.3s item_fetches_complete=0 item_fetches_empty=0 item_fetches_gone=0 item_fetches_failed=230`. If ESI stopped sending `X-Pages`, every item fetch would fail while the run still recorded a success, and production has no scraper to show the counter. What counts as a successful run is unchanged. `_process_contracts` and `_fetch_item_rows` take an optional tally for this, filled in as fetches happen, so an aborted run still reports its fetches.
- **Slice 1, addition:** the four `result` series of the item-fetch counter exist from startup. Prometheus `increase()` misses the first jump of a series that appears already holding a value.
- **Slice 2, a repeated contract restarts the sweep (changes the slice's step 5):** the slice drops the copy and keeps the first. The independent review showed that this hides live contracts. When a page is served twice with the same `Last-Modified` and `X-Pages`, the repeats are the only sign that another page never arrived. Through `run_aggregation`, two of four live contracts were hidden and the run recorded a success. A repeat now raises, as it does for contract items.
- **Slice 2, matching pages when page 1 has no `Last-Modified` (extends the slice's step 4):** the first page that names a generation speaks for the rest, so later pages that disagree restart the sweep. If no page names one, the page total and repeats are the only checks. An earlier version also compared each page's `Date` with page 1's expiry. The review showed that this could fail a healthy region on every attempt: when the lifetime is shorter than the sweep, or when a cache keeps the original `Date` and its age is subtracted twice. It was removed.
- **Slice 2, one contract in two regions:** the review found that this aborted the run for every region, because one upsert cannot write a row twice. The copy under the region read first is kept and a warning names the other region. A region configured twice is read once.
- **Slice 2, cases the plan left open:** an empty page 1 that advertises more pages restarts the sweep. Any other unusable page (5xx after retries, 403, invalid JSON, missing `X-Pages`) fails the region at once, since reading 31 good pages again would only add load.
- **Slice 2, decision 1:** unanswered, so the ETag cache methods and their tests stay, with no caller in production code.
- **Slice 2, project guides not edited:** the "Aggregation pipeline" bullet in `CLAUDE.md` and `AGENTS.md` still says ETag and Valkey caching avoid refetching unchanged pages, which this slice makes untrue. Those files are Sam's to change.
- **Slice 3, the item reserve is enforced by the client:** the slice says to check between contracts whether the reserve is reached. One contract may take 300 s, the whole reserve, so a fetch begun just before the limit could leave no time for type lookups. During item fetching the client's own deadline is therefore moved earlier by the reserve. The loop stops on any `ESIWorkStoppedError`, so Slice 4's governor error stops it without a further change.
- **Slice 3, addition for a stop during type lookups:** a contract whose item types could not be looked up in time is left out of the write and fetched again next run. Before, its items would have been written with empty names and categories over good ones, and a `COMPLETED` row marked incomplete. This is the per-contract form of what Slice 5b plans per batch.
- **Slice 3, addition for cancelled runs:** a deploy stops the scheduler, which cancels a run in progress. That run left no outcome, no duration and no closing log line. It is now recorded as a failure, or as what it was if its commit had already finished. A commit that was interrupted counts as a failure, because its result is not known. A cancellation that arrives while the lock is being taken now releases the lock, which could otherwise have blocked ingestion for 65 minutes.
- **Slice 3, addition to shutdown:** the review of this slice stopped a real server mid-run and found that none of the above happened. APScheduler cancels its jobs without waiting, and the process exited while the run was still rolling back, with its lock held. The new process then skipped its startup run. The application now waits up to 10 s for running jobs to end (`stop_scheduler`; pitfall DEPLOY-8). Repeated at four stages of a run: each time the lock was released, the failure recorded, the process gone in about 0.2 s, and the restarted server's first run succeeded. Any job added later needs the `@_awaited_on_shutdown` decorator.
- **Slice 3, a budget of zero or less:** taken literally it sent no ESI request and failed every run. It now leaves only the cap of three quarters of the interval, as `AGGREGATION_DEV_CONTRACT_LIMIT=0` means no limit.
- **Slice 3, name resolution:** `resolve_ids_to_names` stops with one warning when time runs out, instead of logging an error for each remaining chunk. Names already stored are kept.
- **Slice 4, a failed lookup no longer erases stored names (fix ahead of the slice):** when ESI failed a type or group lookup, the item was written with an empty name and category over stored ones, and its contract's items were fetched again on every run. Now a failed lookup keeps the stored values, and the contract stays `ENRICHMENT_INCOMPLETE` so that only the lookup is retried, once per type per run. Lookups that succeed still overwrite, empty answers included: a type that stops being a ship loses the label.

  *Design choice.* Which contracts already have their items stored is remembered in the aggregation service, not in the database. After a restart, each such contract is fetched once more. That was chosen because it changes no stored meaning, so any earlier release can take over. Three alternatives were rejected:

  - Stamping `enrichment_version` on incomplete rows survives restarts, but existing tests deliberately pin that column as "enriched at this version".
  - Marking the contract `COMPLETED` after a 404 stops the retries, but the item stays nameless if CCP later serves the type.
  - A retry limit needs the columns of Slice 5b-schema. Slice 5b should replace the in-memory set with them.
- **Slice 4, the lowest reported figure is kept, not the latest:** live responses in one window said 98, 99 and 100 left, in no order, so the latest figure could hide that ESI is about to refuse (pitfall ESI-10). A new window replaces the old figure. A late response from the window before is ignored. Within a window the earliest end is kept, because delay can only make it look later.
- **Slice 4, a lane is held for the reported figure only after an error of its own:** the plan held each lane at its floor whoever caused the errors. Render [shares outbound addresses](https://render.com/docs/outbound-ip-addresses) among all services in a region, so others could keep the figure low for hours. Successful requests cost no budget, so holding healthy lanes protected nothing. It cut enrichment to one fetch a minute with others at 80 errors, and with others at 90 it stretched a 32-page sweep from 10 s until its deadline stopped it at 2661 s.
- **Slice 4, enrichment may cause 20 errors a minute:** the plan stopped it at 50 reported errors left. The limit now counts only errors enrichment causes. It is 20 because others may spend theirs later in the minute: at 50, with others spreading 60 errors over each minute, more than a quarter of user requests were refused in simulation.
- **Slice 4, a 420 or 429 is waited out once:** the client's own backoff is skipped when the governor already holds the next attempt back. It still applies to a 429 with no usable `Retry-After`.
- **Slice 4, small additions:** `Reset` is capped at 60 s like `Retry-After`. The budget gauge reads `NaN` until ESI reports a figure, because 0 would look like a spent budget. Each wait is logged at INFO, since production has no scraper to show the wait counter. The two log lines about a stop during type lookups no longer say that time ran out, because the budget can now be the cause.
- **Slice 5a, two more modules than planned:** discovery and enrichment both split id lists and look up single ESI objects. `chunk_ids` went to `services/db_upsert.py`, whose bind-parameter limit it serves, and `resolve_esi_objects` to `services/esi_lookups.py`. The methods of `ContractEnrichmentService` that the aggregation service calls lost their leading underscore.
- **Slice 5a, what is not identical:** one shared lock has one wording. The matcher's token-mismatch warning now ends like the aggregation's ("Leaving the current holder's lock intact"). The matcher also gains what Slice 3 gave the aggregation: a lock granted just as the run is cancelled is released.
- **Slice 5a, some log records name another module.** `Failed to fetch items for contract ...` is now logged by `services.contract_enrichment`, because a logger is named after its module. So the lock's token-mismatch warning now comes from `services.job_lock` for both jobs, and the warnings about type, group, category and station lookups come from `services.esi_lookups`. Searches of stored logs by logger name have to follow. Level and message are unchanged, and no other assertion changed. The two copies of the release script are one, so the test that ran both now runs one.
- **Slice 5b, built before its gate:** see the slice's gate for what must be true before it is merged.
- **Slice 5b, a hard limit needs two cancellations:** the plan relied on `asyncio.timeout`. When the database does not answer, asyncpg waits without limit for a cancelled query to be confirmed, so the job, its lock and the write lock stayed held for ever. `time_limit` in `services/job_limits.py` cancels again 10 s later (pitfall DEPLOY-9). The backlog measurement each job ends with has a limit of its own, 30 s, enforced the same way.
- **Slice 5b, a stop during type lookups is judged per contract:** the plan wrote nothing for the whole batch. Then 50 or more failing types could use up every run: each would repeat the same batch and store nothing. Now a contract whose types were all found is completed, one with a type ESI refused is put off, and one with a type never asked for is left unchanged. No `raise_when_stopped` flag was needed.
- **Slice 5b, a type, group or category that fails is asked for once per run,** however many batches hold it.
- **Slice 5b, a fetch that ESI is too slow with has failed.** The plan took every stop at the deadline as "nothing learned". A contract whose fetch outlasted a run's 180 s, because ESI trickled its answer, was then first in every run, nothing behind it was reached, and each run was a success. The client now reports a failure when the deadline cuts off one fetch that ESI has kept waiting for 45 s in all (`SLOW_FETCH_SECONDS`). The contract, or the contracts holding the type, get the ordinary first retry time. Waits for the governor or a rate limit do not count as ESI's time, so they change nothing on a contract.
- **Slice 5b, the stall alarm also covers runs that were stopped before they could try any contract** although some were due. It is raised from the third such run in a row, since ESI's rate limits can cause one or two with nothing being wrong.
- **Slice 5b, `last_seen_at` is never lowered.** During a deploy two processes can sweep at once, and an older sweep that commits last would have hidden live contracts until the next one.
- **Slice 5b, shutdown cancels twice:** once at the start and again after 5 of the 10 s, for jobs that have not ended (pitfall DEPLOY-9).
- **Slice 5b, a bump of `ENRICHMENT_VERSION` waits for retry times.** A contract in backoff is re-enriched only once it is due, up to a day later. `services/enrichment_version.py` says how to make them due at once.
- **Slice 5b, watchers are alerted before the taxonomy names are filled in,** because that step may wait for ESI. The names are written in several short transactions, none of them open during a request.
- **Slice 5b, an empty item list counts like a gone contract in the stall alarm,** because neither is a fault of ours.
- **Slice 5b, station lookups moved to the discovery lane** under a route label of their own, `universe_stations`. Only discovery asks for stations, and enrichment's errors must not hold it back.
- **Slice 5b, one more stage:** `resolve_names`, for the name and station lookups between `sweep` and `persist_contracts`. Discovery's log line no longer carries item counts; enrichment's does.
- **Slice 5b, assertions that changed:** the old lock key and the TTL from the interval, as planned. Also the run budget and its clamp, which are gone, and the line that counted skipped contracts, which the queue never reads now. Enrichment that completes none of its contracts through a fault is a `failure`, where the single job reported a success. A contract with an unusable item list no longer aborts the run; its fetch counts as `failed`. Log lines name the job they come from. Tests that relied on items kept in memory between runs now check the retry columns, and items are fetched again when a type lookup is retried. One test was dropped with that memory: `test_a_run_that_misses_a_region_still_knows_its_items_are_stored`. `test_skip_select_reads_across_the_chunk_boundary` went with the query it covered; `test_queue_crosses_a_batch_boundary` covers its successor.
- **The plan's instructions to have a named third-party model review each slice** did not apply in the session that built 5a to 5b.

### Discoveries

- **Slice 5b, randomised check on real PostgreSQL and Valkey.** Discovery, enrichment and the matcher ran at once against an ESI that failed at random. Runs were cancelled and cut off, statements and commits failed, database connections were killed, budgets ran out and `ENRICHMENT_VERSION` was raised. A reader checked every snapshot. No contract was `COMPLETED` without all its items, no listed contract was hidden, none was attempted twice in a run, the retry columns agreed, and no alert was repeated or missing at the end. Deliberately broken copies of the code were caught. It found the need for the second cancellation (pitfall DEPLOY-9).
- **Slice 5b, starvation by failing contracts and types is fixed.** With 300 contracts that always fail and sort first, the healthy ones are completed by the second run. With 60 types ESI refuses, in 120 contracts, all healthy contracts are completed and each type is asked for once.
- **Slice 5b, one bad item value costs its own contract only.** One bad *contract* value, other than a date, still fails the whole discovery run, as before: all contracts of a sweep must become visible in one transaction, so there is no batch to split.
- **Slice 5b, limits that remain.** Calls to Valkey have no timeout, so a frozen Valkey can still hold a job. The matcher's periodic pass has no time limit. A contract that ESI answers with 429 or 420 three times over counts as failed, as the plan says, so its wait doubles although it is not at fault.
- **Slice 5b, merging with the open Discord delivery and requested-items PRs (#220 and #217).** A trial merge with both leaves the matcher's query and inserts without conflict. What conflicts are neighbouring imports, lists of jobs in `main.py`, `core/scheduler.py` and their tests, and the pitfall index.

- **What the governor costs and saves in the item stage.** Simulated with the real client and governor against a model of ESI's limit: 0.3 s a request, one budget per clock minute, 2400 s for the stage. These are not production timings. Others' errors were tried both all at the start of each minute and spread evenly over it.

  | Case | Stage without | Stage with | Effect |
  |---|---|---|---|
  | 230 new contracts, healthy | 69 s | 69 s | None |
  | 8,000 queued, healthy | 2400 s | 2400 s | None |
  | 230 healthy, others on our address at 60, 79, 80 or 99 errors a minute, either way | 69 s | 69 s | None |
  | 20 always answering 503 ahead of 210 healthy | 111 s | 244 s | Slower, all fetched |
  | 100 answering 404 ahead of 230 healthy | 126 s, 38 refusals, 218 fetched | 370 s, no refusals, 230 fetched | Slower, and nothing left out |
  | All 230 answering 503 | 552 s | 2048 s | At most 20 errors a minute instead of 75 |
  | The same, others at 60 at the start of each minute | 552 s, 314 refusals | 2048 s, no refusals | Budget not spent |
  | The same, others at 60 spread evenly | 552 s, 170 refusals | 2048 s, no refusals | Budget not spent |
  | 700 always answering 503 ahead of 300 healthy | 1770 s, all 300 fetched | 2357 s, none fetched | Starved |

- **What user requests lose while every type lookup fails.** Simulated the same way, with a user request about every 5 s, 8 lookups at a time and others' errors spread evenly. Each cell is the share of user requests refused.

  | Others' errors a minute | Allowance 50, 503 / 404 | Allowance 20, 503 / 404 |
  |---|---|---|
  | 45 | 1.5% / 4.6% | 0 / 0 |
  | 60 | 26% / 29% | 0 / 0 |
  | 70 | 38% / 42% | 0 / 0 |
  | 75 | 40% / 45% | 0.2% / 3.1% |

  Lookups in flight can take enrichment to 27 errors, which leaves 73 for everyone else. From there up the governor cannot prevent refusals, only shorten them.
- **The governor makes starvation by failing contracts and types worse, except for timeouts.** The failures at the front of ESI's order are retried every run and use up the errors enrichment may cause. A timeout brings no response, so it spends no budget and is never held back. In simulation none of the healthy ones behind the failures are reached from about these counts:

  | Failing every run | 503 (3 errors each) | 404 (1 error each) |
  |---|---|---|
  | Contracts, in the 2400 s item stage | 267 | 800 |
  | Types, in the 300 s reserved for lookups | 50 | 160 to 170 |

  An allowance of 50 put the contracts answering 503 at about 670, so the lower one costs this. Types have longer when the item stage ends early. The warnings that name how many contracts or ids were left, repeated from run to run, are the sign. Slice 5b's retry times fix it for contracts; types need the same there.
- **What very slow responses still get wrong.** `Reset` is counted from when a response arrives. If the first response of a window is slow, a lane with errors is held too long until a prompt response corrects it. A response more than 30 s late is taken for the wrong window: its figure can be ignored, or end a hold early. And if the first error of a minute was sent just before the minute turned, enrichment's own count expires about a second later and allows 20 more. In the reviewer's simulation that took enrichment past 27 errors in 2 of about 5,000 minutes, up to 52, with every lookup failing. Left as it is: ESI's 420 still stops everything.
- **While one job does both, every governor wait delays discovery.** New contracts are committed only after the item stage, so a low error budget can delay them by up to 2400 s. That is an argument for the split in decision 8. Without the split, committing discovery before fetching items would remove it. In a healthy hour neither matters.
- **ESI's error windows are clock minutes.** `Reset` was 60 less the current second in every response read, so it is rounded up and needs no margin.
- **Worst-case times after Slice 3, at the hourly interval.** "Without the run's deadline" means with the 60 s attempt limit alone.

  | Work | Without the run's deadline | With it |
  |---|---|---|
  | One request: 3 attempts of 60 s and 2 waits of up to 60 s | 300 s | 300 s |
  | One contract's items, per page | 300 s | Cut off 2400 s into the run |
  | The Forge (32 pages): 3 sweeps, each up to 33 requests and a 32 s expiry wait | 29,796 s | Cut off 2700 s into the run |
  | The same with healthy responses of about 35 s a sweep, torn each time | 201 s | 201 s |
  | All ESI work in a run | No limit | 2700 s |

  The deadline covers every attempt of a sweep and its waits; a restart does not renew it. A run's last ESI call therefore ends 900 s before the next run is due and 1200 s before the 3900 s lock TTL. Database time and Valkey reads are not limited until Slice 5b. A run whose database work outlasts the 1200 s loses its lock, and only `max_instances=1` then prevents overlap.
- **A version-bump resweep now takes about three hourly runs.** Some 80 minutes of fetching at 2400 s less the sweep per run. Item filters report partial coverage for that long. Contracts are fetched in ESI's order, oldest first, so a contract listed during a resweep can wait two or three hours to be recognised as a ship. Slice 5b's never-enriched-first order fixes that; until then, avoid a bump.
- **Contracts that always time out can starve the rest until Slice 5b.** One costs about 61.5 s of its run (3 tries of 20 s), so some 40 of them at the front of ESI's order use up the item time of every run, and each run still records a success. Before this slice such a run was slow but reached the others. The warning naming how many contracts were left, repeated from run to run with the same count, is the sign. Slice 5b's retry times fix it, because a contract that failed waits before its next try. Its never-enriched-first order alone would not, because these contracts were never enriched either.
- **Existing defect, not fixed by any slice:** the HTTP client that user requests share (`core/http_client.py`) sends no `X-Compatibility-Date`, so watchlist adds are answered at ESI's oldest published date (pitfall ESI-4, the compatibility-date floor). Only ingestion's own client sends the header. Fix it separately.
- **The Slice 1 stages do not add up to the run.** No stage covers name and station resolution, the already-enriched lookup, taxonomy names, the status updates or the commit. Slice 5b's gate reads `sweep + persist_contracts`, but discovery also resolves names and stations, so compare the stage lines with the run's duration before sizing its budget.
- **A route-wide 403 or 404 on item reads counts as `gone`, not `failed`.** The sign of either wholesale fault is `item_fetches_complete=0` beside a large `gone` or `failed`.
- **Region route, probed again 2026-12-22 (15:18 to 15:36 UTC, seven regions, at our compatibility date):** every page of a region carried the same `Last-Modified`, with `Expires` exactly 1800 s later. An empty region answers 200 with `[]` and `X-Pages: 1`; a page past the end answers 404. Neither 204 nor 304 was seen. So failing on a 404 or 204 first page cannot fail a healthy empty region.
- **A second live straddle.** In a four-page region, pages 1 and 2 were read 8 s before expiry and pages 3 and 4 just after. They came from different generations with `X-Pages: 4` on all of them. No contract was lost that time, because nothing on the early pages had sold. The list is ordered by `contract_id`, so a sale there would have moved a live contract onto a page already read. Every page tried within three seconds of expiry was already new, so a restarted sweep needs no extra pause.
- **If every attempt is torn, or `X-Pages` disappears,** the region fails and its contracts stay visible with their old stamp. In production's single-region setup the run is then a `failure` and `/ready` reports stale data after two hours. With several regions the run is `partial`, which still refreshes `last_success_at`, so one region stuck for days shows only in the logs and `regions_failed` until Slice 6 reports the oldest region. Stored contracts would still leave the site as they expire.
- **What stays unprotected:** if ESI drops `Last-Modified` from every page, a refresh during a sweep can hide a live contract until the next good sweep. A sale on a page already read moves one contract past the reader with no repeat and usually no change in the page total. The sweep still waits out an expiry within 30 s, which avoids many of these, and warns on every multi-page sweep. The spec monitor watches the header.
- **Existing defect, needs a decision: a region that becomes empty keeps its last contracts visible until they expire.** A successful empty sweep stamps nothing, so the newest stamp in the region never moves and every old contract still matches it. No slice fixes this: Slice 6's per-region freshness entry is not read by the visibility rule. It cannot happen in production's one region, The Forge, in practice. The smallest fix needs no migration: after a complete, empty sweep, set `date_expired` to now on the region's unexpired contracts. A later sighting restores the real date, because the upsert writes that column. Its risks are that one wrong empty 200 takes the whole region off the site until the next good sweep, and that a contract's page would show an expiry date that is not the real one. Acting only on a second consecutive empty sweep would limit the first. A `swept_at` per region, read by the visibility rule, avoids the second but needs a migration.

## What already shipped

Checked against the code at `bd96099`, not against the older documents.

| Design step or carried item | State |
|---|---|
| Steps 1 to 3: success invariant, `enrichment_version`, skip-known | Shipped in Plan A, [PR #94](https://github.com/scarson/hangar-bay/pull/94) |
| Step 4: governor | Not shipped. `_wait_out_rate_limit_or_give_up` waits per request only; nothing reads `X-Esi-Error-Limit-*` |
| Step 5: split jobs. Step 6: `Expires` scheduling | Not shipped. One job, one transaction, fixed 3600 s interval |
| Step 7: Discord delivery | Separate track ("Plan C"), being built on a sibling branch |
| Uncached, complete-or-raise item reads; `ESINotModifiedError` removal | In progress: [item-fetch integrity plan](../../plans/2026-09-05-ingestion-item-fetch-integrity-plan.md). **Must merge before Slice 1** |
| Ingestion metrics | Not shipped. `core/metrics.py` has a last-success gauge and a skipped-contract counter |
| Handoff claim: queue scans need no new index | Confirmed, for a different reason. Couriers stay `PENDING_ITEMS` forever, so the status index is a poor fit, but `ix_contracts_date_expired` serves the query: 9 ms for 600,000 synthetic rows with 30,000 live, on a dev machine |

## Facts this plan relies on

**Measured 2026-12-22, single samples:**

- Five hub regions returned `Last-Modified` and `Expires` exactly 1800 s apart, with `Cache-Control: public` and no `max-age`. Pages 1 and 2 agreed on `Last-Modified` in all four regions that have two pages, including where one page was a cache miss. Expiry times fell within two minutes of each other (28 minutes apart in the July sample). The Forge had 32 pages of about 340 KB each.
- `X-Esi-Error-Limit-Remain` and `-Reset` arrived on every route tried, including POST and 404. No `X-Ratelimit-*` header appeared on any. The published specs for 2026-07-21 and 2026-11-19 declare no `x-rate-limit` on the contract routes.
- A 304 also carries `X-Pages`, `Last-Modified` and `Expires`.
- **Mixed generations are real.** A sequential sweep of The Forge started 21 seconds before expiry got pages 1 to 20 from the 14:05:41 generation and pages 21 to 32 from the 14:35:41 one. A second sweep, started 14 seconds after expiry, was consistent on all 32 pages, so the new list is available at once. Both sweeps took about 35 seconds.

**CCP's documentation:**

- The error limit is 100 non-2xx/3xx responses per fixed minute; past it, **every** ESI route returns 420 ([rate limiting](https://developers.eveonline.com/docs/services/esi/rate-limiting/)).
- `Last-Modified` "should be the same for all the pages", and checking that is the recommended guard. Fetching before `Expires` "may count as circumventing the ESI caching" and can lead to a ban ([best practices](https://developers.eveonline.com/docs/services/esi/best-practices/)). So nothing here schedules a poll before expiry.

**Defects in today's code that shaped the order:**

1. **A partial region list is accepted as complete.** `get_public_contracts` returns normally when a page is empty, 404 or 204, or when a 304's cached body was evicted. The rows it did get are restamped, `still_listed_by_esi()` then treats every other contract in the region as delisted, and they vanish from the site until the next good run.
2. **A contract listed twice fails the whole run.** If the list shifts mid-sweep, one contract can appear on two pages. `bulk_upsert` then raises `CardinalityViolationError` and the transaction rolls back. Reproduced against PostgreSQL through `_process_contracts`. If the list shifts the other way, a live contract is skipped and wrongly treated as delisted.

   A sweep that straddles an expiry can do either. Runs start every 3600 s and The Forge's list was replaced after 1800 s, so a process that happens to boot at a bad moment can hit the same expiry **every hour until the next deploy**.
3. **The region page cache almost never helps.** Entries live at most until `Expires` (≤1800 s) and runs are 3600 s apart, so scheduled runs find nothing. The cache still holds about 11 MB in a 25 MB Valkey instance that also stores sessions. The one time it is read is a restart soon after a run, which is when evicted bodies cause defect 1.
4. **A run has no time limit.** With ESI timing out, each item fetch can take over 60 s, for every queued contract. `httpx` timeouts apply per read, so a slow trickle has no limit at all.

## Order, and why it differs from the design

The design runs governor, then job split, then `Expires` scheduling. This plan puts metrics first and makes three more changes:

- **Sweep consistency moves from the job split to second place.** Defects 1 and 2 are live today, the fix is confined to one client method, and it needs none of the later work.
- **Deadlines come before the governor.** A governor adds sleeps. Without a run deadline, a minute's wait in every error window could stretch a run past its lock TTL, which is the fault the July outage exposed.
- **The split is three PRs:** a mechanical extraction, the two new columns, then the behaviour change. The reviewer of the risky part reads only the risky part, and the risky part can be rolled back (see the rollback rule in [Rules for every slice](#rules-for-every-slice)).

## Decisions for Sam

Implementers proceed with the default. Decision 1 blocks only the deletion it names; decision 8 blocks Slice 5a and everything after it.

| # | Decision | Recommendation | Default if unanswered | Reversible |
|---|---|---|---|---|
| 1 | After Slice 2 nothing calls `get_esi_data_with_etag_caching`, `_read_etag_cached_page`, `_store_page_cache`, `_cache_ttl_seconds` or `_last_page_reached`. Delete them and their tests? (`_parse_cache_control` and `_freshness_from_cache_control` stay; Slice 2 uses them) | Delete. The cache does not help the only remaining kind of read | **Keep.** CLAUDE.md requires your permission to discard an implementation | Yes |
| 2 | Slice 5b makes a new contract visible seconds before its items load. Until then it shows no items and is missing from the ships-only view. Today both commit together | Accept. Failed item fetches already look like this | Accept | Yes |
| 3 | `_ENRICHMENT_READINESS_RATIO` is 0.99. After 5b, an hour's new contracts (about 230 in July) could briefly exceed 1% of the live corpus and hide the item-level filters | Lower to 0.95 in the 5b PR | 0.95 | Yes |
| 4 | How old may data be before `/ready` says stale? Today: 2 × 3600 s | Keep 7200 s as an explicit setting, revisit after a week of Slice 6 | 7200 | Yes, by env var |
| 5 | Follow every ESI generation (about 48 sweeps a day instead of 24)? It doubles the restamp writes on the smallest Postgres plan | Yes, if Slice 5b's measured persist time is under 2 minutes | Yes. Setting `DISCOVERY_MIN_INTERVAL_SECONDS=3600` returns to hourly | Yes, by env var |
| 6 | Longest a watchlist add may wait on ESI before its 502. Today it can exceed 60 s | 10 s for the whole request | 10 | Yes |
| 7 | The freshness record lives in Valkey, which may evict it; `/ready` then says stale until the next sweep | Move to Postgres later, on its own | Leave in Valkey | Yes |
| 8 | **Answered by Sam on 2026-12-22: yes, split.** The question was: is the job split (5a, 5b-schema, 5b) worth its cost? A cheaper route to nearly the same latency: keep one job, schedule it from `Expires` (Slice 6), and wake the watchlist matcher when it commits. A run was expected to take minutes once known contracts were skipped, so the split would save about one run's length. What only the split gives is discovery that keeps its pace during a backlog or an `ENRICHMENT_VERSION` resweep | Decide from the stage timings after Slice 3. If `fetch_items` plus `enrich` is normally under 5 minutes, take the cheaper route and re-plan Slice 6 without 5b | **Stop before 5a and ask** | Yes, until 5b ships |
| 9 | `render.yaml` configures one region (The Forge). Slice 6 builds a due time and a freshness entry per region. Build that now? | No, unless more regions are planned soon. One due time, set to the **latest** expiry among the configured regions, never polls early and needs neither the map nor the new record field | Build it as written | Yes |

## Rules for every slice

- Read [implementation pitfalls](../../pitfalls/implementation-pitfalls.md) ESI-1 to ESI-5, SQLA-5, DEPLOY-2 to DEPLOY-4 and DEPLOY-7, and [testing pitfalls](../../pitfalls/testing-pitfalls.md) TEST-2, 4, 11, 12, 21 and 26.
- Failing test first. Break the behaviour each test names and confirm it goes red (TEST-12). Never sleep for real: patch `fastapi_app.core.esi_client_class.asyncio.sleep` or inject a clock.
- `flake8` caps complexity at 10 and `_get_with_transient_retry` is already at 10. Put new logic in helpers.
- `int(MagicMock())` is `1`, and a bare `MagicMock` answers every `headers.get(...)`. Header parsers must accept only `str`. Services built by `_make_service()` have `MagicMock` settings, so set real integers there before using `min()`.
- From `app/backend`: `.venv/bin/pytest -q <paths>`, `.venv/bin/flake8 .`, then the full `.venv/bin/pytest -q` before the PR.
- Rollback for every slice is redeploying an earlier SHA: `gh workflow run deploy.yml --ref main -f sha=<full-sha>`. Slice sections list only what is extra.
- **Never roll back past a migration.** Every deploy, a rollback included, first runs `alembic upgrade head`. If the database is stamped with a revision the older commit does not contain, that command exits with `Can't locate revision identified by ...` and the deploy aborts with the faulty code still serving. Reproduced with the pinned Alembic 1.16.1. The target SHA must contain every migration already applied, including ones from unrelated branches.
- No slice bumps `ENRICHMENT_VERSION` or changes `--workers 1`.

---

## Slice 1: ingestion metrics

**Why first:** later slices need baselines, and this one only observes. **Precondition:** the item-fetch integrity PR is on `dev`; branch from there.

**What each number means**

| Metric | Type and labels | Definition |
|---|---|---|
| `hangar_bay_ingest_run_duration_seconds` | Histogram: `job`, `outcome` | From lock acquired to outcome known. `outcome` is `success`, `partial` or `failure`, matching the freshness record. A run skipped because the lock was held is not observed |
| `hangar_bay_ingest_stage_duration_seconds` | Histogram: `stage` | `sweep`, `persist_contracts`, `fetch_items`, `enrich`, `persist_items`. Slice 5b sizes its budgets from these |
| `hangar_bay_esi_requests_total` | Counter: `route`, `caller`, `outcome` | One per **HTTP attempt**, retries included, because ESI charges attempts. `caller` is `ingestion` or `request` |
| `hangar_bay_ingest_items_fetched_total` | Counter | Item rows returned by complete fetches, before persistence |
| `hangar_bay_ingest_contract_item_fetches_total` | Counter: `result` | One per contract: `complete`, `empty` (HTTP 204 or zero items), `gone` (403/404), `failed` |
| `hangar_bay_ingest_queue_depth` | Gauge: `state` | Live item-bearing contracts not enriched at the current version, after each job: `pending`, `incomplete`, `stale_version` |

**Files:** modify `core/metrics.py`, `core/esi_client_class.py`, `core/dependencies.py`, `services/background_aggregation.py`, `services/scheduled_jobs.py`, `services/contract_service.py` (rename only). Create `services/ingestion_backlog.py` and `tests/services/test_ingestion_backlog.py`. Extend `tests/core/test_esi_client.py`, `tests/core/test_dependencies.py`, `tests/services/test_background_aggregation.py` and `tests/api/test_main_endpoints.py`.

**Steps**

1. `core/metrics.py`: declare the six instruments, following the existing style. Both histograms use `buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1200, 2400, 3600, 5400)`.

2. `core/esi_client_class.py`: add `caller: str = "ingestion"` as the last constructor argument, two module functions and one method. Unknown paths must map to `other`, so labels stay bounded.

   ```python
   _ESI_ROUTES = (  # First match wins: the item route sits beneath the region route.
       ("contract_items", re.compile(r"^(?:/v\d+)?/contracts/public/items/")),
       ("region_contracts", re.compile(r"^(?:/v\d+)?/contracts/public/")),
       ("universe_static", re.compile(r"^(?:/v\d+)?/universe/(?:types|groups|categories|stations)/")),
       ("universe_resolve", re.compile(r"^(?:/v\d+)?/universe/(?:names|ids)/")),
   )

   def esi_route_label(path: str) -> str: ...      # "other" when nothing matches
   def esi_outcome_label(status: int) -> str: ...
   # 304 not_modified; 2xx ok; 420/429 rate_limited; 5xx server_error; anything else client_error

   async def _send(self, path: str, send: Callable[[], Awaitable[httpx.Response]]) -> httpx.Response:
       """Issue one HTTP attempt and count it."""
       route = esi_route_label(path)
       try:
           response = await send()
       except httpx.RequestError:
           esi_requests_total.labels(route, self.caller, "network_error").inc()
           raise
       esi_requests_total.labels(route, self.caller, esi_outcome_label(response.status_code)).inc()
       return response
   ```

   Route all three HTTP calls through it: the `get` in `_get_with_transient_retry` and the `post` in `resolve_ids_to_names` and `resolve_names`. Use `functools.partial(self.http_client.get, path, headers=headers)`; a lambda over the loop variable `chunk` trips flake8 B023.

3. `core/dependencies.py`: pass `caller="request"` in `get_esi_client`.

4. `services/background_aggregation.py`:
   - `_record_run_outcome` gains keyword-only `started_at: float`. Move the outcome computation above its `try`, observe the duration there with `job="aggregation"`, and log `Aggregation run finished: outcome=%s duration=%.1fs`. The observation must not depend on Valkey. In `run_aggregation`, set `started_at = time.perf_counter()` as the first statement inside the lock and pass it at both call sites.
   - Add a small `_stage(name)` context manager that observes `ingest_stage_duration_seconds` and logs `Ingest stage finished: stage=%s duration=%.1fs`, on success and on error. The log line matters: production has no metrics scraper, and `/metrics` there needs a token only Sam holds. Wrap `with _stage("sweep"):` around the `_fetch_regions` call, the contract upsert loop, the `_fetch_item_rows` call, the `_enrich_items_and_find_ships` call, and the item upsert block.
   - In `_fetch_item_rows`, count `complete` or `empty`, and the item rows, **after** `all_items.extend(...)`, so a mapping error is not counted twice. In `except Exception`, count `gone` when the error is an `ESIRequestFailedError` with status 403 or 404, otherwise `failed`.

5. `services/contract_service.py`: rename `_live_item_bearing_contracts` to `live_item_bearing_contracts` (one definition, two uses).

6. `services/ingestion_backlog.py`:

   ```python
   async def measure_enrichment_backlog(db_session: AsyncSession) -> dict[str, int]: ...
       # Always returns all three states, 0 included.
   async def publish_enrichment_backlog() -> None: ...
       # Opens AsyncSessionLocal, sets the gauge; logs a warning and returns on any error.
   ```

   Filter with `live_item_bearing_contracts()` and not (`COMPLETED` and `enrichment_version == ENRICHMENT_VERSION`). `COMPLETED` rows count as `stale_version`, `ENRICHMENT_INCOMPLETE` as `incomplete`, all else as `pending`. It is a separate module because `contract_service` already imports `background_aggregation`; the reverse import would be circular.

7. `services/scheduled_jobs.py`: call `publish_enrichment_backlog()` in `run_aggregation_job` after the aggregation `try` block, as the function's last statement, after the existing `try`/`finally`. It does its own error handling.

**Tests first.** Assert exact deltas with `prometheus_client.REGISTRY.get_sample_value(name, labels)`; an unseen series returns `None`, so read it as 0.

| Test | Asserts |
|---|---|
| `test_each_http_attempt_is_counted_including_retries` | 503, 503, 200 gives `server_error` +2 and `ok` +1 |
| `test_esi_outcome_label_matrix` | 200, 204, 304, 403, 404, 420, 429, 500, 520 |
| `test_network_errors_are_counted_and_still_raised` | One `httpx.ReadTimeout` per attempt, error unchanged |
| `test_name_resolution_posts_are_counted_per_chunk` | 1,001 ids gives +2 on `universe_resolve` |
| `test_route_label_never_contains_an_id` | Every path the client builds maps to a fixed label; an unknown path maps to `other` |
| `test_get_esi_client_is_labelled_as_a_request_caller` | `client.caller == "request"` |
| `test_run_duration_is_observed_once_per_outcome` | Success, partial and failure each +1 on their own label only |
| `test_a_lock_skipped_run_observes_no_duration` | All outcome counts unchanged |
| `test_run_duration_survives_a_freshness_write_failure` | Failing Valkey `set` still observes the duration |
| `test_each_stage_logs_its_duration` | One line per stage; a stage that raises still logs and the error propagates |
| `test_item_fetch_results_are_counted_by_contract` | One each of complete, empty, 404 and 500; the row counter rises by the complete contract's items only |
| `test_backlog_counts_each_state_and_excludes_dead_and_courier_rows` | One seeded row per state, plus expired, delisted and courier rows |
| `test_backlog_resets_an_emptied_state_to_zero` | A state that drains publishes 0, not its last value |
| `test_backlog_failure_does_not_fail_the_job` | Session factory raises: warning logged, job returns |
| `test_metrics_exposes_ingestion_instruments` | `/metrics` lists all six names; the existing bearer tests are untouched |

**Migration:** none. **DEPLOY-2:** counters live in process memory, so one worker keeps them whole; a restart resets them, which Prometheus handles. **Merge class:** Routine; observation only.

**After deploy:** read the run and stage log lines for a day and record the timings here under Discoveries; decision 8 and Slice 5b need them. The repo contains only a development scraper, and counters restart at zero on each deploy, so the metrics themselves are visible in production only through an authenticated `GET /api/v1/metrics`, which is Sam's step.

---

## Slice 2: complete, consistent region sweeps

**Why:** closes defects 1 and 2 and stops storing region pages. A region now yields every contract of one ESI generation, or fails as a unit. A failed region keeps its old watermark, so its contracts stay visible.

**Files:** `core/esi_client_class.py`, `core/exceptions.py`, `tools/esi_spec_monitor/manifest.py` and `snapshot.json`, plus the tests for each.

**Interfaces**

```python
class ESISweepInconsistentError(ESIRequestFailedError): ...   # pages came from different generations

SWEEP_MAX_ATTEMPTS = 3
SWEEP_EXPIRY_GUARD_SECONDS = 30.0   # a sweep starting this close to expiry would straddle it
SWEEP_EXPIRY_SETTLE_SECONDS = 2.0

def _remaining_freshness_seconds(headers: Mapping[str, str]) -> float | None: ...
    # Cache-Control max-age less Age first (ESI-2), else Expires - Date. Never the local clock.

async def get_public_contracts(self, region_id: int) -> list[dict[str, Any]]: ...   # signature unchanged
async def _sweep_region(self, path: str) -> list[dict[str, Any]]: ...               # one attempt
```

**Behaviour**

1. Fetch page 1 with no conditional header and no Valkey access. If there is more than one page and its remaining freshness is between 0 and 30 s, sleep until 2 s past expiry and fetch page 1 once more.
2. Read pages 2 to `X-Pages` from that page 1. Reuse the item paginator's page decoder, renamed so it no longer says "item"; keep its existing error messages for item reads.
3. A later page with a different or missing `Last-Modified`, a different `X-Pages`, or that is empty, 204, 304 or 404, raises `ESISweepInconsistentError`. `get_public_contracts` restarts the sweep, three attempts in all, then lets the error propagate. `_fetch_regions` already isolates and counts a failed region.
4. If page 1 has **no** `Last-Modified`, compare `X-Pages` only and log one warning per sweep. Failing instead would stop all ingestion if CCP dropped a header; this keeps today's exposure.
5. A `contract_id` repeated within a sweep raises `ESISweepInconsistentError`, which restarts it. (Changed after review; see Deviations.)
6. An empty page 1 with `X-Pages: 1` returns `[]`. A 404 or 204 on page 1 now fails the region instead of reading as an empty one.

**Tests first**

| Test | Asserts |
|---|---|
| `test_region_sweep_returns_every_page_of_one_generation` | Three pages with exact ids in order; no Redis access; no `If-None-Match` |
| `test_a_generation_change_mid_sweep_restarts_the_sweep` | Page 2 has a new `Last-Modified`; the second attempt's rows are returned, none from the first |
| `test_a_sweep_that_never_settles_raises` | Exactly 3 attempts, then `ESISweepInconsistentError` |
| `test_a_missing_middle_page_never_truncates_the_list` | Parametrized over empty, 204, 304, 404; never a short list |
| `test_a_changed_page_total_restarts_the_sweep` | `X-Pages` 3 then 2 |
| `test_a_sweep_starting_near_expiry_waits_it_out` | 10 s left: one 12 s sleep, page 1 refetched. 31 s left: no sleep |
| `test_expiry_uses_the_response_date_not_the_local_clock` | Local clock an hour off gives the same wait |
| `test_a_contract_seen_twice_in_a_sweep_restarts_it` | Same id on pages 1 and 2; a whole page served twice; three attempts, then an error |
| `test_pages_without_last_modified_still_sweep_with_a_warning` | Rows returned, one warning |
| `test_an_inconsistent_sweep_does_not_hide_live_contracts` | Through `run_aggregation` and PostgreSQL: seed a region, fail the sweep, then query with `still_listed_by_esi()`; every seeded contract is still visible |

**Existing tests that must change.** Five tests in `test_background_aggregation.py` serve a region as a 304 backed by a cached body, which this slice makes impossible: `test_freshness_success_when_all_regions_304`, `test_a_304_does_not_freshen_a_run_whose_commit_fails`, `test_freshness_recorder_overwrites_a_non_object_prior_record`, `test_a_freshness_cache_failure_never_fails_the_run` and `test_fetch_regions_counts_a_304_region_as_ok`. Keep what each one pins about freshness, commit failure or counting, and serve the region as a 200. Then remove `NOT_MODIFIED`, `_region_etag` and `_cache_holding_regions` from the test file. Name these rewrites in the PR body. `_EsiServer._region_page` must also send `Last-Modified`, or the missing-header warning appears in every test that asserts clean logs.

**ESI-4:** register `Last-Modified` and `X-Pages` for the region endpoint with the `consumed_response_headers` field the item-fetch PR adds, and update `test_the_manifest_declares_the_item_page_total_and_no_other_header`, which pins the exact set. Then regenerate the snapshot. `pdm run esi-spec-monitor --update` sends the repo's hard-coded contact address to CCP. An agent under a no-personal-data rule can regenerate it without that: download `https://esi.evetech.net/meta/openapi.json` at the pinned and newest dates with `curl` and a neutral user agent, then write `serialize(build_snapshot(pinned, newest))` from `tools/esi_spec_monitor/monitor.py`. Checked: this reproduces the item-fetch branch's committed snapshot byte for byte.

**Migration:** none. **DEPLOY-2:** no new shared state. **Merge class:** Review, data integrity: this decides what the watermark treats as delisted. Old `etag:` and `data:` keys expire within 30 minutes.

---

## Slice 3: attempt, request and run deadlines

**Files:** create `core/deadline.py` and `tests/core/test_deadline.py`. Modify `core/esi_client_class.py`, `core/exceptions.py`, `core/dependencies.py`, `core/config.py`, `services/background_aggregation.py`, `app/backend/.env.example` and their tests.

**Interfaces**

```python
@dataclass(frozen=True)
class Deadline:
    expires_at: float                         # time.monotonic() seconds
    @classmethod
    def after(cls, seconds: float) -> "Deadline": ...
    def remaining(self) -> float: ...         # never negative

class ESIWorkStoppedError(ESIRequestFailedError): ...      # our own limit stopped the call; ESI did not fail it
class ESIDeadlineExceededError(ESIWorkStoppedError): ...

ESI_ATTEMPT_TIMEOUT_SECONDS = 60.0            # total for one attempt; httpx's own limits are per read
REQUEST_DEADLINE_SECONDS = 10.0               # core/dependencies.py
ITEM_FETCH_RESERVE_SECONDS = 300              # background_aggregation.py: left for type lookups and writes;
                                              # capped at a third of the run budget

class ESIClient:
    deadline: Deadline | None = None          # constructor argument, and reassigned by the owning job per run
    async def _sleep(self, seconds: float) -> None: ...

class Settings:
    AGGREGATION_RUN_BUDGET_SECONDS: int = 2700
```

**Behaviour**

- `_send` wraps each attempt in `asyncio.timeout(min(60, remaining))`. On timeout it raises `ESIDeadlineExceededError` if the deadline passed; otherwise `httpx.ReadTimeout`, which the existing retry already handles. It refuses to start an attempt when nothing remains.
- `_sleep` replaces every `asyncio.sleep` in the client. If the sleep would outlast the deadline it raises at once instead of sleeping.
- The request-scoped client is built with `deadline=Deadline.after(10)`, so one user request shares one allowance across its calls. `ESIDeadlineExceededError` is an `ESIRequestFailedError`, so the API still answers 502.
- `run_aggregation` sets `self.esi_client.deadline` at the start of each run, from `min(AGGREGATION_RUN_BUDGET_SECONDS, 0.75 × interval)`. **Clamp, do not raise:** production uses recreate deploys, so a validation error at boot would be an outage.
- The service keeps its own `_run_deadline: Deadline | None = None` for its loop checks. Do not read it back from `self.esi_client`: tests that call `_process_contracts` directly pass a `MagicMock` client, and comparing a mock with a number raises.
- `_fetch_item_rows` stops when less than `min(300, budget / 3)` seconds remain or on `ESIDeadlineExceededError`. The cap matters for a short interval: at 400 s or less the whole budget is under 300 s, and an uncapped reserve would never fetch an item. When it stops it logs once how many contracts it left and returns what it has. Those contracts keep their status and are fetched next run. It must not walk the remaining queue logging one error each.
- The lock TTL stays `interval + 300`; the clamp keeps every run inside it, so existing lock tests stand. Update the `ENRICHMENT_VERSION` runbook comment: a resweep now spans several runs instead of one 80-minute run.

**Tests first**

| Test | Asserts |
|---|---|
| `test_a_long_retry_after_cannot_outlast_the_deadline` | `Retry-After: 50` with 20 s left: raises, `asyncio.sleep` never awaited |
| `test_backoff_sleeps_are_clipped_too` | Same for the 5xx backoff |
| `test_a_trickling_response_is_cut_off_and_retried` | `send` that never finishes, attempt limit patched small: counted `network_error`, retried |
| `test_no_attempt_starts_after_the_deadline` | Transport never called |
| `test_request_client_shares_one_deadline_across_calls` | Two sequential calls draw on the same allowance |
| `test_watchlist_add_returns_502_when_esi_exceeds_the_request_deadline` | HTTP level |
| `test_item_fetch_stops_at_the_reserve_and_keeps_what_it_has` | Contracts 1 and 2 persisted `COMPLETED`, 3 and 4 still `PENDING_ITEMS`, one log line |
| `test_contracts_left_by_a_deadline_are_fetched_next_run` | Second run completes 3 and 4 only |
| `test_run_budget_is_clamped_below_the_interval` | Interval 600 gives 450 |
| `test_a_short_interval_still_fetches_items` | Interval 300: at least one contract completes |
| `test_each_run_gets_a_fresh_deadline` | An expired deadline from run 1 does not affect run 2 |

**Migration:** none. **DEPLOY-2:** one job owns the client and `max_instances=1`, so reassigning `deadline` per run is safe. **Merge class:** Review, data integrity: a run can now commit with part of its queue unfetched. **Limit:** this bounds ESI time only. Database time gets a hard limit in 5b.

---

## Slice 4: shared rate-limit governor

**Files:** create `core/esi_governor.py` and `tests/core/test_esi_governor.py`. Modify `core/esi_client_class.py`, `core/dependencies.py`, `core/metrics.py`, `core/exceptions.py`, `main.py`, `services/background_aggregation.py` and tests.

**Interfaces**

```python
class Lane(StrEnum):
    INTERACTIVE = "interactive"; DISCOVERY = "discovery"; ENRICHMENT = "enrichment"

# A lane with an error of its own in the window stops once ESI reports this many or fewer left.
ERROR_BUDGET_FLOOR = {Lane.INTERACTIVE: 5, Lane.DISCOVERY: 10, Lane.ENRICHMENT: 20}
# Enrichment also stops once its own requests have caused this many in the window.
ENRICHMENT_ERROR_ALLOWANCE = 20
ERROR_WINDOW_SECONDS = 60.0
MAX_GOVERNOR_WAITS = 3

def lane_for(route: str, caller: str) -> Lane: ...
    # caller "request" → INTERACTIVE; contract_items and universe_static → ENRICHMENT; else DISCOVERY

class EsiGovernor:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None: ...
    def wait_needed(self, lane: Lane, route: str) -> float: ...     # seconds; 0.0 means go
    def observe(self, lane: Lane, route: str, status: int, headers: Mapping[str, str]) -> None: ...

class ESIBudgetExhaustedError(ESIWorkStoppedError): ...             # status_code 420
```

**Behaviour**

- The governor never sleeps. The client asks `wait_needed` before each attempt and sleeps through `_sleep`, so the Slice 3 deadline clips every governor wait in one place.
- `observe` stores the reported `Remain` and `now + Reset`. Within one window it keeps the lowest `Remain` and the earliest end, and it ignores a late response from the window before. It trusts ESI's figure over a local count, because other clients may share our outbound address. State expires with the window.
- 420 stops **all** lanes until `Reset`, or for 60 s if the header is missing. 429 stops **that route** for `Retry-After`, capped at 60 s.
- Missing or unreadable headers change nothing: the governor fails open.
- **The reported figure holds only a lane that has had an error of its own in the window.** A healthy lane is never held for the errors of others. An error is any response that is neither 2xx nor 3xx, as ESI counts them; a request that got no response is not one. The count ends at the `Reset` of the first error, whichever lane it was in, or 60 s after it if ESI sent none.
- Two limits reserve budget for user requests and discovery. Enrichment stops after **20 errors of its own**. With an error in the window, it also stops when ESI reports **20 or fewer left**. That covers its 8 lookups in flight: the last can be sent at 21 left, and if all 8 fail, 13 remain, above discovery's floor of 10. The first 8 lookups of a window are not covered, because none has failed yet when they are sent.
- If a wait exceeds the client's `rate_limit_wait_budget`, or three waits do not clear it, raise `ESIBudgetExhaustedError`. A user request (1 s budget) therefore fails fast instead of retrying a 420. `_fetch_item_rows` stops on this error just as on a deadline.
- The first time a consumed route sends `X-Ratelimit-Limit`, log one warning with route, group and limit. That signals CCP has moved the route to token buckets.
- `main.lifespan` creates one governor, stores it at `app.state.esi_governor`, and gives it to the ingestion client. `get_esi_client` reads it with `getattr(..., None)`, because tests do not run the lifespan (TEST-10). The constructor default is `governor=None`, meaning ungoverned, which keeps existing client tests valid; two tests pin the production wiring.
- New metrics: gauge `hangar_bay_esi_error_budget_remaining`, and counter `hangar_bay_esi_governor_wait_seconds_total{lane}`.

**Tests first**

| Test | Asserts |
|---|---|
| `test_absent_headers_never_block` | `wait_needed` is 0 for every lane before and after a header-less response |
| `test_non_string_and_garbage_headers_are_ignored` | `MagicMock`, `""`, `"nan"`, `"-1"`, `"abc"` |
| `test_errors_of_others_leave_healthy_lanes_alone` | Remain 40 and 0 on 200 successful responses in each lane: no wait |
| `test_one_error_puts_only_its_own_lane_under_the_floor` | Remain 5 and one error in a lane: only that lane waits |
| `test_a_sweep_is_not_held_for_errors_of_others` | 32 pages, each reporting Remain 0: all fetched, no sleep |
| `test_enrichment_stops_after_twenty_errors_of_its_own` | With and without headers; discovery and interactive go on |
| `test_the_count_of_our_own_errors_starts_again_with_the_window` | 19 more allowed, the 20th stops |
| `test_lookups_in_flight_cannot_take_what_discovery_needs` | 8 at once from Remain 21, all failing: discovery may still send |
| `test_enrichment_yields_before_discovery` | With an error in every lane. Remain 20: enrichment waits `Reset`, discovery and interactive do not. Remain 10: only interactive goes |
| `test_the_budget_reopens_when_the_window_ends` | Clock past `Reset` gives 0 for all lanes |
| `test_a_figure_ending_half_a_window_later_opens_the_next_window` | 29 s later is the same window, 30 s the next |
| `test_a_late_response_cannot_end_a_window_early` | The hold keeps its end |
| `test_a_figure_of_the_window_before_is_not_held_against_this_one` | A late Remain 0 is ignored |
| `test_420_blocks_every_route_until_reset` | Also with `Reset` missing: 60 s |
| `test_429_blocks_only_its_own_route` | Items blocked, region list free |
| `test_a_request_client_fails_fast_when_the_budget_is_spent` | Raises, no sleep, transport not called |
| `test_waits_are_bounded_when_the_budget_never_recovers` | Frozen clock: three waits, then raises. Guards against an endless loop |
| `test_a_governor_wait_is_clipped_by_the_run_deadline` | Slice 3's error, no sleep |
| `test_item_loop_stops_when_the_enrichment_budget_is_spent` | One log line; later contracts not attempted; run still commits discovery |
| `test_the_first_token_bucket_header_is_logged_once` | Two responses, one warning |
| `test_lifespan_and_request_clients_share_one_governor` | Same object |

**Migration:** none. **DEPLOY-2:** in-process state is correct **only** with one worker and one instance; say so in the class docstring. A later second process would need the state in Valkey. **ESI-4:** error-limit headers are not in ESI's published spec, so the monitor cannot track them; the fail-open test is the protection. **Merge class:** Review, data integrity: the lookup fix built with this slice decides what is stored over existing item names. The governor itself persists nothing, and an over-cautious one only delays enrichment.

---

## Slice 5a: extract the lock and enrichment code

**No behaviour change.** Same job, same transaction, same lock key and TTL.

- Create `services/job_lock.py`: `job_lock(settings, key: str, ttl_seconds: int, job_name: str) -> AsyncIterator[Redis]`, plus one `ConcurrencyLockError` and one release script. Both existing copies (aggregation and watchlist matcher) use it. Preserve each current log message, the token check, and closing the client last.
- Create `services/contract_enrichment.py`: `ContractEnrichmentService(esi_client, settings)`. **Move**, do not rewrite, `_fetch_item_rows`, `_enrich_items_and_find_ships`, `_update_item_processing_status`, `_upsert_taxonomy_names`, `_select_already_enriched`, and their private helpers. `_process_contracts` calls it.
- Move `ENRICHMENT_VERSION`, with its runbook comment, to a module of its own, `services/enrichment_version.py`, that imports nothing from the app. `contract_service` imports the constant, and in 5b the enrichment service imports `live_item_bearing_contracts` from `contract_service`. If the constant lived in `contract_enrichment.py`, those two would import each other and the app would not start (reproduced).
- Update importers (`contract_service`, `ingestion_backlog`, `watchlist_matcher`, tests). Leave no re-export behind.

**Tests:** the existing suite is the specification. Change imports and patch targets only. **If any assertion line needs to change, stop: behaviour moved.** Re-verify the lock tests by mutation, since their target moved. Check for ESI-5 work first: the static `/universe/*` lookups in `_enrich_items_and_find_ships` must move to CCP's static data export eventually, and that change should not collide with this one. **Migration:** none. **DEPLOY-2:** unchanged. **Merge class:** Routine, mechanical refactor.

---

## Slice 5b-schema: retry columns

**Why alone:** 5b is the riskiest slice, so it must be possible to roll it back. A rollback target has to contain every applied migration (see [Rules for every slice](#rules-for-every-slice)), so the migration ships first and 5b rolls back to this commit.

**Migration** (`contracts`; follow the lock-timeout pattern in `c7e2a9b41d36_contracts_last_seen_at.py`): `item_fetch_attempts INTEGER NOT NULL DEFAULT 0` with `server_default="0"`, and `next_item_fetch_at TIMESTAMPTZ NULL`. Add the matching model fields. No index, no backfill, and nothing reads either column yet.

**Merge order:** the migration is `b83f6a1c9d27`, on parent `a7c44d19e582`. PR #219 and PR #220 each add a migration on that same parent, so this is the third. Whichever of the three lands later must first change its `down_revision` to the head it finds on `dev` (pitfall DEPLOY-5, one migration head at a time). The three touch different tables or columns, so any order works.

Check `alembic heads` before merging (DEPLOY-5: two heads abort the deploy) and deploy when no run is active (DEPLOY-4).

**Tests first:** `test_rediscovery_does_not_reset_retry_state`: a second sweep through the real writer leaves hand-set values in both columns alone (SQLA-5, TEST-26). Extend `tests/test_migrations.py` as earlier migrations did. **Rollback:** redeploying an older SHA cannot undo this slice, for the reason above. Fix forward, or downgrade the database from the current release first, which is Sam's step. **Merge class:** Review, schema.

---

## Slice 5b: separate discovery and enrichment jobs

**Gate:** decision 8 is answered and 5b-schema is live. Read Slice 1's production stage timings. If `sweep + persist_contracts` exceeds 300 s, resize the budgets below before coding.

**Built before the gate was met, so the gate now applies to the merge.** Nothing of this stack was deployed when 5b was written. Before merging it:

1. 5b-schema is live. Otherwise the code reads columns that do not exist.
2. Slice 1's stage timings have been read in production. `persist_contracts` must stay well under 300 s, which is all the time discovery has for database work. `sweep` plus name and station lookups must stay under 600 s. If either does not, change `DISCOVERY_LIMITS` or `DATABASE_WORK_SECONDS` in `services/job_limits.py`; the hard limits and the lock TTLs follow from them.

| Job (APScheduler id) | Trigger | ESI budget | Hard limit | Lock TTL |
|---|---|---|---|---|
| `discover_contracts` | Interval, `AGGREGATION_SCHEDULER_INTERVAL_SECONDS` | 600 s | 900 s | 960 s |
| `enrich_contracts` | Every 300 s, and woken by discovery | 240 s | 540 s | 600 s |
| `match_watchlists` | Unchanged, 900 s | n/a | n/a | Unchanged, 1200 s |

**Remove what Slice 3 sized for one job:** the `AGGREGATION_RUN_BUDGET_SECONDS` setting and the 300 s item reserve. Each job's budget is the constant in the table. Enrichment keeps a reserve of **60 s** for type lookups. With the old 300 s it would never start, because its whole budget is 240 s. With none, a slow ESI could spend the budget on items, leave no time for type lookups, write nothing, and repeat the same batch for ever.

Hard limit = ESI budget + 300 s for database work, enforced by `asyncio.timeout` inside the lock. Record the outcome outside that timeout but still under the lock, so a cut-off run is recorded as a failure. Use a new lock key per job; the old key then cannot block the first run after deploy. The duration metric's `job` label becomes `discovery` or `enrichment`. Lock TTL = hard limit + 60 s. The TTL can now be shorter than the interval because the run is really cut off first. That changes the rule stated in pitfall DEPLOY-3 (TTL from interval), so update that entry in this PR. It also means a killed process blocks ingestion for at most 16 minutes instead of 65.

**Discovery** (`ContractAggregationService.run_discovery() -> bool`, true when it committed): sweep, resolve names and stations (before taking the write lock), upsert and stamp all contracts in **one** transaction, record freshness, publish the backlog. Do not commit the upsert in chunks: the first chunk would advance the region's watermark and hide every contract not yet restamped. `/ready` freshness now describes discovery alone; the zero-persisted guard stays here.

**Wake-up:** `run_discovery_job(service, scheduler)` calls `scheduler.modify_job("enrich_contracts", next_run_time=now)` after a commit. If enrichment is already running, APScheduler skips the extra run and logs a warning (expected; do not alert on it); the running job re-queries each batch and the 300 s tick covers the remaining gap. Checked against the installed APScheduler 3.11.

**Enrichment** (`ContractEnrichmentService.run_enrichment() -> None`), until the queue or budget is empty:

1. `_next_batch(db_session, limit=200) -> list[int]`: `live_item_bearing_contracts()`, not enriched at the current version, `next_item_fetch_at` null or due. Order: never-enriched before stale-version, untried before retried, then `volume` descending with nulls last, then `contract_id`.
2. Fetch items with **no database session open**.
3. In one transaction: upsert items, write status, reset or advance the retry columns. If it fails, roll back and persist that batch one contract at a time, so one bad row cannot block the queue.
4. Fill the taxonomy name cache in a session of its own, after the item commit and without the write lock. `_upsert_taxonomy_names` mixes reads, ESI calls and writes today, so inside step 3 it would hold the lock while waiting on ESI. A failure here is logged; the next batch retries any name still missing.
5. Call `WatchlistMatcherService.match_contracts(contract_ids)` in its own transaction. Failures are logged, never propagated; the 15-minute full pass catches what was missed.

**Every attempted contract leaves the batch either completed or with a future `next_item_fetch_at`.** Otherwise the loop picks the same 200 rows until its budget ends. Contracts skipped by a deadline or the governor were not attempted and are left unchanged.

That includes a stop **during type lookups**. `_resolve_esi_objects` swallows every exception today, so a spent budget would mark up to 200 healthy contracts incomplete and back them all off. Add a `raise_when_stopped` flag: after its `gather` finishes, it raises the first `ESIWorkStoppedError`. Enrichment sets it, writes nothing for that batch and ends the run. Station lookups in discovery leave it off and degrade as they do now.

`/ready` no longer notices an enrichment stall. If a run attempts contracts, completes none, and at least one failure was something other than gone (403/404), log at ERROR with the queue depth. Without that exception, a single contract accepted between the sweep and the fetch would raise a false alarm.

**Failure handling**

| Result | Effect |
|---|---|
| Complete, all types resolved | `COMPLETED`, version stamped, attempts 0, `next_item_fetch_at` null |
| Transient: network error, 5xx, 420, 429 | attempts +1, retry after `min(300 × 2^(attempts−1), 86400)` s |
| Unresolved type, or an invalid 200 response | attempts +1, first retry after 3600 s, same doubling and cap. The item list is cached for an hour, and CCP forbids refetching before expiry |
| Gone (403/404) or empty | Same 3600 s schedule. Never treated as proof of delisting |
| 8 or more attempts | Still retried daily; shown as queue-depth state `repeatedly_failing` |

As today, a failed fetch never demotes a `COMPLETED` row; an unresolved type marks it `ENRICHMENT_INCOMPLETE`.

**Two concurrency hazards the split creates**

- **Shared client.** `ESIClient.__aenter__` stores its HTTP client on the instance, so two overlapping jobs on one instance would close each other's connection. Build one `ESIClient` per job in `main.lifespan`, sharing the governor.
- **Deadlock.** Discovery updates about 30,000 contract rows while enrichment updates some of the same rows in another order. Pass both services one `asyncio.Lock`, held only around each write transaction. It is enough because of DEPLOY-2; the class docstring must say so.

**Migration:** none; 5b-schema added the columns. Neither may appear in the discovery row dict (SQLA-5).

**Matcher change:** `match_contracts(self, contract_ids: Collection[int]) -> int`, and an optional id filter in `_match_and_notify`. No lock and no prune, but sort the insert payloads by `(user_id, contract_id, watch_type_id)` in both paths. The unique index prevents duplicates, yet two overlapping inserts that meet the same keys in different orders deadlock, `ON CONFLICT DO NOTHING` included (reproduced; the same order does not). The Discord delivery branch may edit the same functions; coordinate before starting.

**Tests first**

| Test | Asserts |
|---|---|
| `test_discovery_commits_before_any_item_fetch` | A second session sees the contract while the item transport is still blocked |
| `test_discovery_makes_every_restamp_visible_at_once` | During the upsert, another session still sees every live contract |
| `test_enrichment_failure_leaves_discovery_fresh` | Freshness record unchanged by a failing enrichment run |
| `test_attempted_contracts_are_never_picked_twice_in_one_run` | Batch of permanent failures: each requested once |
| `test_queue_order_puts_new_before_stale_and_large_before_small` | Exact id order, tiebreaker included |
| `test_queue_crosses_a_batch_boundary` | 201 contracts all complete (TEST-11) |
| `test_retry_backoff_schedule` | Attempts 1, 2, 3 and 20, for each failure row above |
| `test_a_stop_during_type_lookups_changes_nothing` | Status, attempts and retry time all unchanged; run ends |
| `test_a_stalled_enrichment_run_logs_an_error` | Due contracts, none completed: one ERROR line. All of them 404: none |
| `test_slow_item_fetches_still_make_progress` | Item fetches that would fill the budget: the run still completes some contracts |
| `test_no_esi_call_happens_while_the_write_lock_is_held` | Uncached category and station: every request arrives with the lock free |
| `test_overlapping_match_passes_do_not_deadlock` | Two sessions insert the same pairs concurrently; both commit, one row per pair |
| `test_one_unpersistable_contract_does_not_block_its_batch` | Real PostgreSQL error on one item; the others complete, the bad one is rescheduled |
| `test_version_bump_requeues_without_demoting` | Items and ship flag intact until the re-fetch succeeds |
| `test_new_contract_alerts_in_the_run_that_enriches_it` | A notification exists without the periodic pass |
| `test_matcher_failure_keeps_enrichment_committed` | Items persisted, error logged |
| `test_each_job_is_cut_off_before_its_lock_expires` | TTL > hard limit > budget for both jobs, and an overlong body is cancelled and releases the lock |
| `test_jobs_do_not_share_an_esi_client` | Distinct clients, same governor |
| `test_contract_writes_never_overlap` | Second writer waits for the first to commit |
| `test_a_commit_wakes_enrichment` | `next_run_time` moved; unchanged when discovery did not commit |

**Existing tests** drive both halves through `_process_contracts`. Add one helper that runs discovery persistence then enrichment for the same input, and switch callers to it. Assertions stay the same, except those pinning the old lock key and interval-derived TTL, which the cut-off test replaces.

**Rollback:** the 5b-schema commit or any later one that lacks 5b. Do not downgrade the migration; that code ignores both columns and inserts rely on the server default. **DEPLOY-2:** relied on by the write lock, the governor and the absence of row claims. **Merge class:** Review: architecture and data integrity.

---

## Slice 6: `Expires`-driven discovery and explicit staleness

**Gate:** production `persist_contracts` under 120 s, and queue depth returning near zero between sweeps. Re-probe the region route's `Expires`, `Date` and `Cache-Control` first (ESI-2). The spec monitor already flags a change in this route's cache mode as breaking.

**Files:** create `core/esi_schedule.py` and its tests. Modify `core/esi_client_class.py`, `core/config.py`, `core/scheduler.py`, `services/scheduled_jobs.py`, `services/background_aggregation.py`, `api/ops.py`, `app/backend/.env.example` and tests.

**Interfaces**

```python
@dataclass(frozen=True)
class RegionSweep:
    contracts: list[dict[str, Any]]
    last_modified: str | None
    expires_in: float | None        # seconds left when page 1 arrived

async def sweep_region(self, region_id: int, previous_last_modified: str | None) -> RegionSweep: ...
    # replaces get_public_contracts

def next_poll_delay(expires_in: float | None, *, fallback: float, minimum: float) -> float: ...
    # fallback if expires_in is None; else min(max(expires_in + 5, minimum), fallback)

class Settings:
    DATA_STALE_AFTER_SECONDS: int = 7200
    DISCOVERY_MIN_INTERVAL_SECONDS: int = 300   # brake if ESI shortens its cache time
```

**Behaviour**

- One discovery job keeps a due time per region in memory, sweeps the regions that are due, and returns the delay to the earliest next one. `run_discovery_job` applies it with `modify_job("discover_contracts", next_run_time=...)`. A failed region falls back to the interval.
- **Keep the interval trigger.** If rescheduling ever fails, discovery drops to hourly instead of stopping silently, which is how the July outage (DEPLOY-3) went unnoticed. `AGGREGATION_SCHEDULER_INTERVAL_SECONDS` becomes that fallback.
- If page 1 still carries the previous `Last-Modified`, wait 10 s and re-read page 1 only, up to three times, then accept it. This happens only after expiry, so it respects CCP's rule.
- The minimum is short on purpose. With a long one, a process that boots mid-generation takes several cycles to line up with ESI's expiry.
- A restart sweeps every region at once.
- The freshness record gains `regions: {"<region id>": "<last success>"}`. `/ready` reports the age of the **oldest configured region**, so one region failing repeatedly is visible. `data_stale` compares that age with `DATA_STALE_AFTER_SECONDS`. A record without `regions` reads as never ingested.

**Tests first**

| Test | Asserts |
|---|---|
| `test_next_poll_delay_matrix` | None, 0, negative, 1795, 10000 |
| `test_never_polls_before_expiry` | Delay ≥ `expires_in` whenever it is known and below the fallback |
| `test_each_region_follows_its_own_expiry` | Two regions, different expiry, injected clock: only the due one is swept |
| `test_a_failed_region_retries_at_the_fallback_interval` | The other region keeps its own time |
| `test_the_interval_trigger_survives_a_scheduling_error` | `modify_job` raises: the job still has a future run |
| `test_an_unchanged_generation_is_repolled_then_accepted` | Page 1 read at most 4 times, later pages once |
| `test_ready_uses_the_explicit_threshold` | Changing the interval does not move `data_stale`; changing the setting does |
| `test_ready_reports_the_oldest_configured_region` | One fresh and one old; a configured region with no record is stale; a removed region is ignored |

`test_ready_stale_flag_when_ingest_old` derives its times from the interval; rebase it on the new setting. The `/ready` field names and types do not change, so no OpenAPI change is expected; run `pdm run export-openapi` to confirm.

**Migration:** none. **Rollback:** set `DISCOVERY_MIN_INTERVAL_SECONDS=3600` to return to hourly without a code change (settings are read once at start, so the service must restart), or redeploy the previous SHA. **DEPLOY-2:** due times are per process, so one worker is required. **Merge class:** Review: `/ready` semantics are a public contract.

---

## Acceptance after Slice 6

- Median time from page 1's `Last-Modified` to a discovery commit is under 2 minutes over 24 hours. Take it from logs: log both times on each commit.
- Queue depth `pending` returns below 50 between sweeps.
- `client_error` plus `rate_limited` stays under 10 a minute, and `rate_limited` is normally 0.
- No "token mismatch" lock warning in 24 hours.

## Follow-ons, out of scope

- **Bounded concurrency** for backfill (design step 8). Needs real error-budget data from Slice 4.
- **More regions.** `AGGREGATION_REGION_IDS` already accepts them, but a new region adds a large unenriched backlog and can push the readiness ratio under its threshold, hiding item-level filters for everyone. Solve that first.
- **Token-bucket pacing,** if the Slice 4 warning ever fires. Published groups range from 15 to 12,000 tokens per 15 minutes and a success costs 2, so a small group would make backfill a multi-day job.
- **Freshness record in Postgres** (decision 7), **Grafana panels and alerts** for the new metrics, and **deleting long-dead contracts**, which nothing does today.

## Considered and ruled out

| Option | Why not |
|---|---|
| Two enrichment lanes with claimed rows (design) | One enrichment job, woken by discovery and ordered new-first, gives the same latency with no claims or second lock. If the scheduler ever leaves the web process, add `FOR UPDATE SKIP LOCKED` claims then |
| One discovery job and lock per region (design) | One job with per-region due times avoids concurrent writes to the freshness record. Regions due together wait a few seconds for each other |
| Upserting an inconsistent sweep without stamping it (design allows it) | A row inserted that way has a null `last_seen_at`, which counts as visible. If it sold before the next good sweep it would stay listed until it expired |
| Keeping the region ETag cache | It does not survive to the next poll at either cadence (defect 3) |
| Governor that counts errors itself | Other clients may share our address; ESI's own figure is the only correct one |
| Governor before deadlines | See [Order](#order-and-why-it-differs-from-the-design) |
| Passing the deadline in a context variable | Hidden coupling. An attribute on a client owned by one job is visible and easy to test |
| New index for the queue | Measured as unnecessary; see [What already shipped](#what-already-shipped) |
| Self-rescheduling one-shot discovery job | One missed reschedule stops discovery with no error |
| Demoting or deleting contracts on 403/404 | The design keeps discovery as the only authority on existence |

## What I am uncertain about

- **How production behaves today.** I did not query it. Corpus size, churn and run duration are July figures; Slice 1 replaces them.
- **How much of the error budget others on our address use.** Render [shares outbound address ranges](https://render.com/docs/outbound-ip-addresses) among all services in a region, so some of the budget is probably not ours to spend. Healthy requests are unaffected until others spend all 100, and then every route is refused until the minute ends. With enrichment failing, refusals begin when others cause about 73. The budget gauge, the wait counter and the "Holding enrichment requests" log line would show it. Render also sells dedicated outbound addresses.
- **The floors (5, 10, 20), enrichment's allowance of 20 errors and the job budgets** are reasoned or simulated, not measured in production.
- **A restart sweeps before expiry.** Any deploy refetches lists ESI already served us. This is rare, and those pages come from CCP's cache, but strictly it is an early fetch.
- **Whether `Last-Modified` equality always holds.** CCP documents it, and 64 Forge page reads agreed except across an expiry. If healthy sweeps are rejected, Slice 2's three attempts will turn into region failures; watch `partial` and `failure` counts after that deploy.
- **Postgres load at double cadence.** `last_seen_at` is indexed, so each restamp writes a new row version and touches every index on the table. Decision 5 and Slice 6's gate exist for this.
- **Token buckets may arrive with no notice.** Then 429 handling is the only protection until pacing is built.

## Review record

**Round 1: could a fresh agent execute Slice 1 from this document alone?** Checked each step against `dev` and the item-fetch branch.

- The backlog call was placed before a log line that lives in a `finally` block. It is now the function's last statement.
- `empty` did not mention HTTP 204, which the item-fetch branch returns as an empty list.
- Confirmed that branch raises `ESIRequestFailedError` with the real status for 403 and 404, so the `gone` rule works as written.
- Slice 3 would have broken every test that passes a `MagicMock` client by comparing a mock with a number. The service now holds its own deadline.

**Round 2: what would each deploy break in production?**

| Slice | Failure found | Change |
|---|---|---|
| 1 | None beyond one extra short query per run | None |
| 2 | If ESI's page headers disagree on healthy sweeps, all discovery fails | Missing `Last-Modified` only warns; the rest is accepted and listed as uncertain |
| 3 | A boot-time validator on the run budget could stop the service starting | Clamp instead of raise |
| 4 | An endless wait if the budget never recovers | Three waits, then an error |
| 4 | An independent review of the code found healthy lanes held for others' errors, user requests refused with 50 errors allowed, and a late response ending a hold early | A lane needs an error of its own; 20 allowed; responses of the window before are ignored |
| 4 | The same reviewer checked those fixes: both confirmed, with no data problem in 150 more histories. A slow response could still prolong a hold | The earliest end of a window is kept |
| 5b | A spent budget during type lookups would back off 200 healthy contracts | Stop errors leave the batch unchanged |
| 5b | Retrying an unresolved type after 5 minutes refetches items before expiry | First retry after an hour |
| 5b | Chunked discovery commits would hide live contracts mid-write | One transaction |
| 5b | Overlapping jobs would close each other's HTTP client, or deadlock on contract rows | One client per job; one write lock |
| 5b | Enrichment could stall while `/ready` looks healthy | ERROR log on a run with no progress |
| 6 | A 1500 s minimum interval kept a mid-generation boot out of step with ESI for several cycles | Minimum lowered to 300 s |

**Round 3, independent: could a fresh engineer execute it, and should they?** Code claims were checked against the item-fetch branch; the starred findings were reproduced against PostgreSQL or the pinned libraries.

| Slice | Failure found | Change |
|---|---|---|
| All, 5b | Rolling back past a migration aborts the deploy * | Rule added; the migration ships on its own first |
| 1 | Timings that later gates need were readable only with a production token | Stage durations are logged |
| 2 | Existing tests that depend on region 304s were not mentioned; the snapshot step was needlessly handed back * | Tests named; offline method given |
| 3 | A 300 s reserve starves item fetches at short intervals | Reserve capped at a third of the budget |
| 5a | `ENRICHMENT_VERSION` in the enrichment module creates an import cycle * | Constant gets its own module |
| 5b | Slice 3's 300 s reserve exceeds the 240 s budget, so nothing would ever be enriched | Reserve is 60 s; the obsolete setting goes |
| 5b | Taxonomy lookups would call ESI while holding the write lock | Moved after the item commit |
| 5b | Overlapping match passes can deadlock * | Sorted inserts |
| 5b | One accepted contract would log a false stall | Gone contracts excluded |
| 5b, 6 | The split and the per-region state may cost more than they return for one region | Decisions 8 and 9 |

**Nearly missed:** the mixed-generation sweep was a theory until the live test, and it moved Slice 2 ahead of everything but metrics. **With more time:** measure a real production sweep and persist, and rehearse the 5b migration against a production-sized copy.

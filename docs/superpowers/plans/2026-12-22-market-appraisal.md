<!-- ABOUTME: Phased implementation plan for market appraisal, built to the decisions settled in section 10.1 of the spec. -->
<!-- ABOUTME: Collects and measures prices first, then ships the detail page, a list column, and sort and filter after an audit. -->

# Market Appraisal Implementation Plan

> **For Claude:** implement task by task with `superpowers:executing-plans` where available. The
> decisions are settled in §10.1 of the spec; the reasoning is in the
> [decision record](../../audits/market-appraisal-review/decisions.md).

**Goal:** show what a contract's contents would cost at Jita beside the asking price, and never show
a figure that has not earned it.

**Spec:** [`2026-12-22-market-appraisal-design.md`](../specs/2026-12-22-market-appraisal-design.md).
It holds the rules, the evidence and the API fields. This plan does not repeat them; if the two
disagree, the spec wins.

**Architecture:** an hourly job reads The Forge order book, keeps Jita sell price levels in Postgres,
and one pure Python function turns a contract and those prices into an appraisal. The detail page calls
the function on request. Later, the job stores results in their own table so the list can sort.

## Execution Status

| Phase | Ships | Status | Commits / PR |
|---|---|---|---|
| 1, first PR — Prices and rules (tasks 1.1–1.5) | Nothing visible; prices collected and measured in production | 🟨 In review, not merged. Memory beside a running ingestion, in task 1.4, is estimated from production figures, not measured | [#243, prices and rules](https://github.com/scarson/hangar-bay/pull/243) |
| 1, second PR — Detail page (tasks 1.6–1.7) | A value or a reason on each contract's page | ⬜ Blocked on the first PR running in production for 72 hours | — |
| 2 — List column | "vs Jita sell" on the ships view, not sortable | ⬜ Blocked on Phase 1 | — |
| 3 — Audit | Evidence only | ⬜ Blocked on Phase 2 live for 7 days | — |
| 4 — Sort and filter | Sort by the gap, filter by it, ships only | ⬜ Blocked on the audit | — |

### Deviations
- **Task 1.3, 2026-12-27.** The ESI client gained deadlines and a shared rate-limit governor after
  this plan was written. The order fetch is named `get_region_sell_orders_page` because it asks for
  sell orders only. The refresh has an `ESIClient` of its own, since a client's connections last for
  one job's run.
- **Task 1.4, 2026-12-27.** "Stop at a 420 or 429" is a client whose `rate_limit_wait_budget` is 0. It
  also ends a pull that the governor would hold back. Market routes have a governor lane of their own,
  `prices`, so that an error in one job does not hold the other back.
- **Task 1.4, 2026-12-27.** Two rules were added. A pull may take at most three quarters of the
  interval, database work included (pitfall ESI-9, httpx timeouts do not limit a whole call). A pull is
  also discarded if ESI sends no averages, which would make every price `price_disputed`, or if a page
  within the total is empty.
- **Task 1.4, 2026-12-27.** A request that gets no answer is sent up to three times. The ESI client repeats
  server errors, refused connections and slow answers itself, but not a connection that ESI closed.
- **Task 1.5, 2026-12-27.** The measurement after a pull reads one `REPEATABLE READ` snapshot, so an
  ingestion commit cannot mix two sweeps in its counts. It may take at most 5 minutes.
- **Tasks 1.4 and 1.5, 2026-12-27.** The time limits of the pull, its commit and the measurement use
  `time_limit` (`services/job_limits.py`). A plain `asyncio.timeout` left the job stuck until a restart
  when the database stopped answering (pitfall DEPLOY-9, one cancellation does not end such a query).
- **Task 1.4, 2026-12-27.** Only the first run of a process is skipped for prices under an hour old.
  Applied to every run, the check would skip every second one.

### Discoveries
- **2026-12-27, live probe.** Asking for `order_type=sell` gives 293 pages. The 426 in the spec counts
  buy orders too. A page costs 2 tokens of 12,000 per 15 minutes, so a pull uses about 5%.
- **2026-12-27, live probe.** `/markets/{region_id}/orders/` sends `X-Ratelimit-*` headers and no error
  budget. The governor logs its token-bucket warning for this route once per process; that is expected.
  `/markets/prices/` still reports the shared error budget.
- **2026-12-27, first full pull**, run on a development machine into an empty scratch database: 293
  pages and 255,248 Jita sell orders in 50 seconds; 17,183 types; peak memory 91 MB above the idle
  application (105 to 196 MB); 3.5 s of CPU; a 4.6 MB table. Concurrency is not needed. Memory with
  ingestion running, on the production instance, is still unmeasured.
- **2026-12-27, same pull.** 11,680 types had at least 5 sell orders. For 3,193 of them (27%) one unit
  cost more than 1.5 times ESI's average, against 1 of 60 in the spec's sample. The count covers every
  type on sale, not the ones found on ship contracts, so it does not yet say that the limit is wrong.
  The `price_disputed` count in the `market_appraisal_coverage` log event will. 884 more had no average.
- **2026-12-27, from ESI.** 17 groups of the Module category have a name starting "Rig ". They are
  `RIG_GROUP_IDS` in `services/appraisal.py`. "Rig Anchor" and "Rig Synchronizer" were checked by type
  and do fill a rig slot. The IDs came from ESI because production did not serve
  `/contracts/taxonomy` yet.

**Keep this current.** Update the table when a phase starts, ships (commit and PR) or is deferred
(reason and what unblocks it). Record any departure from the plan under Deviations and in the
affected task, in the same session.

## Before any task

- Read `docs/pitfalls/`: ESI-1 to ESI-4, DEPLOY-3 to DEPLOY-5, SQLA-1, SQLA-3, FASTAPI-1 to
  FASTAPI-3, WEB-1, WEB-2, TEST-11, TEST-18, TEST-19, TEST-26, TEST-27.
- Write the failing test first for all code under `app/backend/src/fastapi_app/` and
  `app/frontend/web/src/`.
- Each phase that changes the schema has **one** migration. Check `alembic heads` prints one line.
- After a schema change: `pdm run export-openapi`, then `npm run generate:api`; commit both files.
- Each phase is its own PR, except Phase 1, which is two. All are classified `Review`: they touch the
  schema or the public API.

---

## Phase 1 — Detail page

The smallest honest slice: one page, no ranking, so an error misleads one reader about one contract
and the item prices behind it are on the same page.

It ships as two PRs. The first is tasks 1.1–1.5: collection, storage and the rules, with no change to
the API or the interface. It then runs in production for at least 72 hours, because nobody has yet
run a full pull, measured price movement, or counted how many real contracts the complete rules can
appraise. The second is tasks 1.6–1.7, the page.

### Task 1.1: Price calculation

**Files:** create `services/market_pricing.py`, `tests/services/test_market_pricing.py`

`SellOrderBook` accepts order pages and returns, per type, the price levels covering the cheapest
quarter of the units on sale, the units on sale and the order count (spec §6). It keeps only sell
orders at station 60003760 and ignores order IDs already seen. A second function takes levels and a
quantity and returns the cost of buying that quantity, cheapest first (spec §4.1). Use `Decimal`
throughout, including when parsing ESI's prices.

**Tests:** buy orders and other stations ignored; duplicate order ID counted once; orders at one price
merge into one level but count separately; the last level is cut at the retained depth; the depth
rounds up to a whole unit, so 5 units on sale keep 2; a quantity inside the first level; a quantity
spanning levels takes only what it needs from the last; 100 units at 100M and 9,900 at 190M price one
unit at 100M; a single order; an empty book. Write expected values as literals, not computed from the
module's constants.

### Task 1.2: Storage

**Files:** modify `models/contracts.py` or create `models/market.py`; one Alembic migration

`market_type_prices`: `type_id` primary key, `sell_levels` JSONB, `sell_volume` BigInteger,
`sell_order_count` Integer, `average_price` Numeric nullable, `priced_at` timestamptz. Register the
model where `create_db_tables` and Alembic see it. Tritanium alone had 13 billion units on sale, so
the volume column must be 64-bit.

`sell_levels` is a list of `[price, units]`, cheapest first. Write each price as a **string**, so ISK
never passes through a binary float. `priced_at` is the time the pull started, the same in every row,
so the newest one in the table is the age of the whole snapshot and no second table is needed.

**Tests:** a price with two decimals and a unit count above 2^31 survive a round trip through Postgres
unchanged.

### Task 1.3: ESI access

**Files:** modify `core/esi_client_class.py`; extend its tests

- `get_region_sell_orders_page(region_id, page)` returns the page and the page count.
- `get_market_prices()` returns ESI's averages.
- Both use the existing retry and version-prefix conventions and **must not write to Valkey**. Test
  that no cache operation happens during a fetch.
- Both parse prices as `Decimal` from the response body, and raise on anything but a 200 with a list.
- Do not reuse `get_esi_data_with_etag_caching`: it caches every page (spec §6) and appends `?page=`
  itself, so it cannot carry `order_type`.
- Add both routes to `tools/esi_spec_monitor/manifest.py` and regenerate its snapshot.

### Task 1.4: Refresh job

**Files:** create `services/market_price_refresh.py`; modify `core/scheduler.py`,
`services/scheduled_jobs.py`, `core/config.py`, `main.py`, `render.yaml`

- Settings: `MARKET_PRICE_REFRESH_ENABLED` (default `False`; `"true"` in `render.yaml`) and
  `MARKET_PRICE_REFRESH_INTERVAL_SECONDS` (3600).
- `max_instances=1`. No Valkey lock: production runs one worker (DEPLOY-2) and each write is a
  complete replacement.
- First run 5 minutes after boot, skipped if stored prices are under an hour old. Later runs are never
  skipped for that reason.
- The job has its own `ESIClient`, sharing the process's `EsiGovernor`, with `rate_limit_wait_budget=0`
  so that the first 420 or 429 ends the pull. The whole pull, database work included, may take at most
  three quarters of the interval.
- Take the page total from the page just read, because ESI rebuilds the book during a pull.
- Start with one page at a time. Add concurrency (at most 4) only if a full pull takes over 15
  minutes in production.
- Log pages, orders kept, types priced, duration and outcome. Log a discarded pull at ERROR.
- Before replacing the table, count the types whose one-unit price moved more than 2% since the
  previous successful pull, and the types priced in both. Log both numbers.

**Tests:** a failed page, or a failed averages request, leaves the old prices untouched; a pull with
under half the previous types is discarded; a first pull that prices no types is discarded; every row
of one pull has the same `priced_at`, the start time; a type that disappears loses its row; a second
successful run updates existing rows (TEST-26); a write larger than one batch (TEST-11); 429 stops
the pull; the movement count and its denominator; disabled by default.

**Measure before merging:** peak memory of the container during a full pull with ingestion running.
(Estimated on 2026-12-27: production held about 180 MB through hourly ingestion on the build of 6 August,
and a pull adds 91 to 131 MB. Confirm on Render's graph after the first pull there.)
The simulation added about 70 MB; stop and report if the total exceeds 400 MB of the starter
instance's 512 MB. Confirm that instance size first.

### Task 1.5: Appraisal rules

**Files:** create `services/appraisal.py`, `tests/services/test_appraisal.py`; extend
`market_price_refresh.py` and its tests

`appraise(contract, items, prices, prices_as_of, still_listed, now)` returns the fields in spec §7.
Pure: no database, no clock. `prices_as_of` is the newest `priced_at` in the table, or null when the
table is empty, so "prices never loaded" and "nobody sells this" stay different. `still_listed` is the
result of `still_listed_by_esi()`, which the caller evaluates in its query.

- Blueprints: `is_blueprint_copy`, or category "Blueprint". Rigs: category "Module" with a group
  name starting "Rig ". The IDs are named constants in the module; Discoveries says how the rig groups
  were found.
- Add up offered quantities per type across rows first. The fill, the supply check and the price band
  all use that total, and every row of the type gets the same unit price.
- The supply check is 4 × quantity ≤ units on sale. Do not test against the retained depth, which is
  rounded up.
- After each successful refresh, the job runs `appraise` over the live ship contracts, read-only, and
  logs how many there are, how many are complete, how many can be compared, and how many rows each
  §4.2 reason rejected. A failure here must not fail the refresh.

**Tests**, using shapes seen in the sample:

| Case | Expected |
|---|---|
| Single hull with a price | complete, ratio set |
| Several units of one type spanning price levels | unit price is the average cost of that quantity |
| Hull with rigs and modules | rigs excluded and counted, status still complete, both ratios set |
| Rigs with no ship | rigs priced, `excluded_rig_rows` 0 |
| Hull whose rig has no price | complete; `excluded_rig_rows` 1; rig total, value and ratio with rigs null |
| Hull, priced rigs and one abyssal module | partial; value and ratio with rigs null too |
| 1 ISK Orca requesting 494 PLEX | value shown, no ratio of any kind, `items_requested` |
| Blueprint set plus one container | partial, subtotal set, `item_value` and ratio null |
| Rhea on sale at Jita; Naglfar with none | priced; `no_jita_sell_orders` |
| 60 hulls against 90 on sale | `thin_market` |
| Two rows of one type that pass alone and fail together | `thin_market` |
| 2 units against 5 on sale; 1 against 5 | `thin_market`; priced |
| 4 orders; 5 orders | unpriced; priced |
| Unit price at exactly 0.5× and 1.5× the average, and just outside each | priced twice; `price_disputed` twice |
| Average missing; average 0 | `price_disputed` twice |
| Average 100M; contract offers ten units; five orders on sale: 1 unit at 100M, then 9, 10, 10 and 10 units at 170M | `price_disputed`, because the fill averages 163M |
| Missing price; price of 0 | no ratio, `no_asking_price`; ratio 0 |
| Auction with a buyout; with a buyout but no starting bid; without a buyout | `buyout_to_value` set twice, then null; `ask_to_value` null and `auction` every time |
| Auction of a ship with priced rigs and a buyout | both buyout ratios set, both asking-price ratios null |
| Contract that only requests items | none, no value |
| Auction with a buyout that requests items | no ratio of any kind |
| Prices 3 h old, just over 3 h, and absent | ratio; `prices_stale`; `prices_missing` |
| Prices loaded, but none of the contract's types is on sale | none, `no_jita_sell_orders`, not `prices_missing` |
| Expired contract | value shown, no ratio, `expired` |
| Unexpired contract that is no longer listed | value shown, no ratio, `no_longer_listed` |
| Items not marked complete | none, no value, `items_incomplete` |

**After the first PR is live for 72 hours**, record under Discoveries: pulls that succeeded and
failed, pull duration, peak memory while ingestion ran, size of `market_type_prices`, price movement
per hour, rows rejected per reason, and the shares of live ship contracts that are complete and that
can be compared, reported separately. If a number contradicts the spec, reopen that decision with Sam
before task 1.6. Two to watch: genuine price rises rejected by the 1.5× limit, and movement large
enough to question the hourly interval.

### Task 1.6: API

**Files:** modify `schemas/contracts.py`, `services/contract_service.py`, `api/contracts.py`

Add `appraisal` to `ContractDetailSchema` only, and `unit_price` and `unpriced_reason` to its
items. Read the prices for the page's types and the table's newest `priced_at` from the same database
snapshot, or a refresh between the two reads gives old prices a new time. Use one statement that
returns the time even when no type matches, or one transaction with a consistent snapshot. An empty
table is `prices_missing`; a loaded table without the type is `no_jita_sell_orders`. Evaluate
`still_listed_by_esi()` in the contract query and pass the result to `appraise`. Every new field is
nullable where its source is (FASTAPI-3).

Assert through HTTP that a partial contract's JSON has a null `item_value`, and that an unexpired
contract with an older `last_seen_at` than its region's newest has a value, a null `ask_to_value` and
`no_longer_listed`.

### Task 1.7: Detail page

**Files:** modify `ContractDetailPage.tsx`, `format.ts` and tests; add an E2E case to
`detail.spec.ts`

Follow spec §8. The API returns items in `record_id` order; sort them by line total in the client,
unpriced items last. Give the difference its own formatter (WEB-2) with tests at −2.1%, −2%, 0, +2%,
+2.1%, 9.9× and 10×. Test that no reason code reaches the page as raw text, that a stale, partial or
delisted contract shows no difference, and that the axe check passes.

Also test: "rigs not counted" appears beside both value and difference whenever rigs were left out,
including rigs without a price; both pairs of figures appear when the ones with rigs exist; "Comparison
depends on whether you want these rigs." appears at ratios 1.03 and 0.97 but not at 1.02 and 0.97 or
1.03 and 0.98; four unpriced items show three names and "and 1 more"; an auction shows "Starting bid"
and either "Buyout" or "No buyout"; "Buyout difference" appears only when the buyout can be compared;
no auction shows the "Difference" row.

**Before merging the second PR**, check at least 10 contracts by hand against the game, covering a
bare hull, a rigged ship, several units of one type, requested items, an auction with a buyout, a
contract with an unpriced item, and a link to a contract that is no longer listed.

**Done when** production has completed three refreshes in a row and Sam has checked 10 ship
contracts of his choosing against the game.

---

## Phase 2 — List column

### Task 2.1: Stored results

**Files:** one migration; model `ContractAppraisal`; extend `market_price_refresh.py` and
`background_aggregation.py`

- `contract_appraisals`: `contract_id` primary key, the spec §7 contract-level fields, an index on
  `ask_to_value`, and no foreign key to `contracts`. Spec §6 explains both choices (ingestion's
  long-held locks).
- The job loads live contracts in chunks of 1,000, calls `appraise`, writes the results, and
  deletes rows for contracts no longer live.
- After ingestion commits, appraise the live contracts whose items that run fetched, those whose asking
  price or type changed, and those that have no row. The first group includes contracts with a stored
  "none" whose items have since been completed. The second needs its own detection, because ingestion
  updates `price` even for contracts whose items it skips: compare with the stored values before the
  upsert, and count a change to or from null. A failure here must not mark the ingestion run as failed.
- Buyout ratios and the figures with rigs are not stored: the list does not use them.

**Tests:** every stored field equals the detail result for the same contract; a delisted contract's row
is removed; the second chunk is processed; a contract stored as `items_incomplete` is recomputed when
a later ingestion run completes its items; a contract whose price goes from missing to present is
recomputed although its items were skipped; an appraisal failure leaves ingestion's outcome as
success.

**Measure:** time for a full recompute on a production-sized corpus. The 0.7 s in the spec was for
simplified SQL, not this path. Investigate if it exceeds 60 s.

### Task 2.2: Column

**Files:** `schemas/contracts.py`, `contract_service.py`, `columns.tsx`, `useContracts.ts`

Add `appraisal` to list rows with one lookup per page. Show "vs Jita sell" only when the response
was fetched with ships-only on, carried with the rows like `itemSurfaceReady` (WEB-1). Give it no
`sortField` yet. Show `excl. rigs` after the figure when `excluded_rig_rows` is above 0. Check the
ships view at mobile width: if the column forces horizontal scrolling, hide "Issued" before hiding
this.

---

## Phase 3 — Audit

No product code. This needs a read-only query on the production database, because the list cannot be
sorted by the gap yet; arrange access with Sam before the phase starts.

After Phase 2 has been live for 7 days, take the live ship contracts with the lowest `ask_to_value` at
three moments and check each one by hand against the game. Select them as Phase 4 will rank them: skip
null ratios, apply the same expiry, listing and price-age conditions, and break ties by contract ID.

| Snapshot | Contracts checked | Passes if |
|---|---:|---|
| First | The first 50 | At least 45 hold up, including all of the first 10 |
| Second, at least 24 hours later | The first 10 | All 10 hold up |
| Third, at least 24 hours after the second | The first 10 | All 10 hold up |

Each snapshot is taken from one moment. Record for each contract: contract ID, stored value, the time
its prices were pulled, hand value, the time of the hand check, and verdict, so that ordinary price
movement can be told apart from an appraisal error. A row **holds up** if all of these are true:

- the hand value is within 5%;
- the hand value does not turn "under" into "over" or the reverse, unless one of the two is within 2%
  of Jita sell;
- the reader would not be misled by something the figure omits.

A contract that appears in more than one snapshot is checked again and marked as a repeat: it shows
stability, but adds no new contract to the sample. Also record how many live ship contracts are
complete, partial and none, which replaces the 73% estimate from a sample of 37.

- **All three pass:** proceed to Phase 4.
- **Any fails:** group the failures by cause, propose rule changes to Sam, and start again from the
  first snapshot.

These thresholds were set before any results existed. Do not change them after looking. Save the
findings under `docs/audits/`.

---

## Phase 4 — Sort and filter

**Backend:** `ask_to_value` in `SortableContractFields`, `SORT_MAP` and `NULLABLE_SORTS`;
`max_ask_pct` in `ContractFilters`; `unappraised_excluded` in the response.

- *Sort:* outer-join `contract_appraisals` in both page-fetch paths, with the freshness check **in
  the join condition**, so stale rows become NULL instead of dropping the contract.
- *Filter:* a correlated EXISTS in `_apply_contract_filters`, with the same freshness check. The
  count queries go through that function without the join, so page, total and segment counts agree.
- *Ships only:* `ContractFilters` rejects `max_ask_pct`, or a sort by `ask_to_value`, with a 422 unless
  `is_ship_contract` is true. The Phase 3 audit covers ship contracts only (spec §7).

**Saved searches:** add `max_ask_pct` to `SavedSearchParameters`. It rejects unknown keys, so
without this, saving such a search fails. Put the ships-only rule on `SavedSearchCreateParameters`,
not on the model that also reads stored rows: one bad row there breaks its owner's whole list.

**Frontend:** `SORT_FIELDS`, `DEFAULT_DIRECTION` (`asc`), URL parsing, `toApiQuery`, the filter rail
input "Asks at most __ % of Jita value", the column's `sortField`, and the line reporting how many
contracts have no figure.

In the URL parser in `filters.ts`, settle ships-only first. When it is off, drop `max_ask_pct`, and
replace an `ask_to_value` sort **and its direction** with the segment's defaults. Today
`reconcileSort` replaces only the field and the direction is kept, which would turn this ascending
sort into oldest-first.

**Tests:** NULLs last in both directions, across a page boundary (TEST-4); no duplicates when
combined with a text search, which joins items (SQLA-1); stale figures sort as NULL and match no
filter; matches, contracts above the limit and `unappraised_excluded` add up to the unfiltered total; the URL round-trips; a saved search round-trips.
Ships-only: the API answers 422 when `is_ship_contract` is absent or false, for the sort and for the
filter; creating such a saved search is rejected; turning ships-only off, opening such a URL and
applying such a saved search each clear the filter and give the default sort in its default direction.

**Measure:** query plan and time for the sorted ships view on a production-sized database.

---

## Rollback

Set `MARKET_PRICE_REFRESH_ENABLED` to `"false"`. Within 3 hours every difference is withdrawn as out
of date, with no deploy of new code. To remove figures at once, also empty `market_type_prices` and
`contract_appraisals`; both are rebuilt by the first refresh after it is switched back on.

## Later, each needing its own design

Blueprint copy prices from comparable contracts; abyssal estimates; regional prices for capitals not
sold at Jita; buyouts in the list and sort; the sort and filter outside the ships view, after an audit
of those contracts; a buy-order figure; other hubs; alerts based on appraisal.

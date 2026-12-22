<!-- ABOUTME: Phased implementation plan for market appraisal; every phase is blocked on Sam's review of the spec. -->
<!-- ABOUTME: Ships the detail page first, then a list column, then sort and filter only after a manual audit. -->

# Market Appraisal Implementation Plan

> **For Claude:** implement task by task with `superpowers:executing-plans` where available. **Do not
> start until Sam has answered the decisions in §10 of the spec.**

**Goal:** show what a contract's contents would cost at Jita beside the asking price, and never show
a figure that has not earned it.

**Spec:** [`2026-12-22-market-appraisal-design.md`](../specs/2026-12-22-market-appraisal-design.md).
It holds the rules, the evidence and the API fields. This plan does not repeat them; if the two
disagree, the spec wins.

**Architecture:** an hourly job reads The Forge order book, keeps Jita sell prices in Postgres, and
one pure Python function turns a contract and those prices into an appraisal. The detail page calls
the function on request. Later, the job stores results in their own table so the list can sort.

## Execution Status

| Phase | Ships | Status | Commits / PR |
|---|---|---|---|
| 1 — Detail page | A value or a reason on each contract's page | ⬜ Blocked on spec §10 decisions 1–7 | — |
| 2 — List column | "vs Jita sell" on the ships view, not sortable | ⬜ Blocked on Phase 1 and decision 9 | — |
| 3 — Audit | Evidence only | ⬜ Blocked on Phase 2 live for 7 days | — |
| 4 — Sort and filter | Sort by the gap, filter by it | ⬜ Blocked on the audit and decision 8 | — |

### Deviations
- _None yet._

### Discoveries
- _None yet._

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
- Each phase is its own PR, classified `Review`: it touches the schema and the public API.

---

## Phase 1 — Detail page

The smallest honest slice: one page, no ranking, so an error misleads one reader about one contract
and the item prices behind it are on the same page.

### Task 1.1: Price calculation

**Files:** create `services/market_pricing.py`, `tests/services/test_market_pricing.py`

`SellOrderBook` accepts order pages and returns one price per type (spec §4.1). It keeps only sell
orders at station 60003760 and ignores order IDs already seen.

**Tests:** buy orders and other stations ignored; duplicate order ID counted once; one cheap unit
among many barely moves the price; 5% of a small volume still prices at least one unit; a single
order; an empty book. Write expected values as literals, not computed from the module's constants.

### Task 1.2: Storage

**Files:** modify `models/contracts.py` or create `models/market.py`; one Alembic migration

`market_type_prices`: `type_id` primary key, `sell_price` Numeric, `sell_volume` BigInteger,
`sell_order_count` Integer, `average_price` Numeric nullable, `priced_at` timestamptz. Register the
model where `create_db_tables` and Alembic see it. Tritanium alone had 13 billion units on sale, so
the volume column must be 64-bit.

### Task 1.3: ESI access

**Files:** modify `core/esi_client_class.py`; extend its tests

- `get_region_orders_page(region_id, page)` returns the page and the page count.
- `get_market_prices()` returns ESI's averages.
- Both use the existing retry and version-prefix conventions and **must not write to Valkey**. Test
  that against the fake Redis: zero keys after a fetch.
- Do not reuse `get_esi_data_with_etag_caching`: it caches every page (spec §6) and appends `?page=`
  itself, so it cannot carry `order_type`.
- Add both routes to `tools/esi_spec_monitor/manifest.py` and regenerate its snapshot. The monitor
  sends an email address in its User-Agent; have Sam run it, or change that first.

### Task 1.4: Refresh job

**Files:** create `services/market_price_refresh.py`; modify `core/scheduler.py`,
`services/scheduled_jobs.py`, `core/config.py`, `main.py`, `render.yaml`

- Settings: `MARKET_PRICE_REFRESH_ENABLED` (default `False`; `"true"` in `render.yaml`) and
  `MARKET_PRICE_REFRESH_INTERVAL_SECONDS` (3600).
- `max_instances=1`. No Valkey lock: production runs one worker (DEPLOY-2) and each write is a
  complete replacement.
- First run 5 minutes after boot, skipped if stored prices are under an hour old.
- Start with one page at a time. Add concurrency (at most 4) only if a full pull takes over 15
  minutes in production.
- Log pages, orders kept, types priced, duration and outcome. Log a discarded pull at ERROR.

**Tests:** a failed page, or a failed averages request, leaves the old prices untouched; a pull with
under half the previous types is discarded; a type that disappears loses its row; a second
successful run updates existing rows (TEST-26); a write larger than one batch (TEST-11); 429 stops
the pull; disabled by default.

**Measure before merging:** peak memory of the container during a full pull with ingestion running.
The simulation added about 70 MB; stop and report if the total exceeds 400 MB of the starter
instance's 512 MB. Confirm that instance size first.

### Task 1.5: Appraisal rules

**Files:** create `services/appraisal.py`, `tests/services/test_appraisal.py`

`appraise(contract, items, prices, now)` returns the fields in spec §7. Pure: no database, no clock.

- Blueprints: `is_blueprint_copy`, or category "Blueprint". Rigs: category "Module" with a group
  name starting "Rig ". Look both up in `esi_taxonomy_cache` and write the resulting IDs into the
  module as named constants. Only group 773, "Rig Armor", has been confirmed so far.
- Add up quantities per type across rows before the 25%-of-supply check.

**Tests**, using shapes seen in the sample:

| Case | Expected |
|---|---|
| Single hull with a price | complete, ratio set |
| Hull with rigs and modules | rigs excluded and reported, status still complete |
| Rigs with no ship | rigs priced |
| Hull whose rig has no price | complete; excluded rig total null |
| 1 ISK Orca requesting 494 PLEX | value shown, no ratio, `items_requested` |
| Blueprint set plus one container | partial, subtotal set, `item_value` and ratio null |
| 60 hulls against 90 on sale | `thin_market` |
| Two rows of one type that pass alone and fail together | `thin_market` |
| 4 orders; 5 orders | unpriced; priced |
| Sell price just inside and outside 2× the average; no average | priced; `price_disputed` twice |
| Auction; missing price; price of 0 | no ratio; no ratio; ratio 0 |
| Prices 3 h old, just over 3 h, and absent | ratio; `prices_stale`; `prices_missing` |
| Expired contract | value shown, no ratio, `expired` |
| Items not marked complete | none, no value |

### Task 1.6: API

**Files:** modify `schemas/contracts.py`, `services/contract_service.py`, `api/contracts.py`

Add `appraisal` to `ContractDetailSchema` only, and `unit_price` and `unpriced_reason` to its
items. Load prices for the page's types in one query. Every new field is nullable where its source
is (FASTAPI-3). Assert through HTTP that a partial contract's JSON has a null `item_value`.

### Task 1.7: Detail page

**Files:** modify `ContractDetailPage.tsx`, `format.ts` and tests; add an E2E case to
`detail.spec.ts`

Follow spec §8. The API returns items in `record_id` order; sort them by line total in the client,
unpriced items last. Give the difference its own formatter (WEB-2) with tests at −2.1%, −2%, 0, +2%,
+2.1%, 9.9× and 10×. Test that no reason code reaches the page as raw text, that a stale or partial
contract shows no difference, and that the axe check passes.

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
- After ingestion commits, appraise contracts that have no row. A failure here must not mark the
  ingestion run as failed.

**Tests:** stored result equals the detail result for the same contract; a delisted contract's row
is removed; the second chunk is processed; an appraisal failure leaves ingestion's outcome as
success.

**Measure:** time for a full recompute on a production-sized corpus. The 0.7 s in the spec was for
simplified SQL, not this path. Investigate if it exceeds 60 s.

### Task 2.2: Column

**Files:** `schemas/contracts.py`, `contract_service.py`, `columns.tsx`, `useContracts.ts`

Add `appraisal` to list rows with one lookup per page. Show "vs Jita sell" only when the response
was fetched with ships-only on, carried with the rows like `itemSurfaceReady` (WEB-1). Give it no
`sortField` yet. Check the ships view at mobile width: if the column forces horizontal scrolling,
hide "Issued" before hiding this.

---

## Phase 3 — Audit

No product code. This needs a read-only query on the production database, because the list cannot be
sorted by the gap yet; arrange access with Sam before the phase starts.

After Phase 2 has been live for 7 days, take the 50 ship contracts with the lowest `ask_to_value`,
all from one moment, and check each by hand against the game.

Record for each: contract ID, stored value, hand value, and verdict. A row **holds up** if the hand
value is within 5% **and** the reader would not be misled by something the figure omits. Also record
how many live ship contracts are complete, partial and none, which replaces the 73% estimate from a
sample of 37.

- **45 or more hold up:** proceed to Phase 4.
- **Fewer:** group the failures by cause, propose rule changes to Sam, and repeat with a new 50.

Set the threshold before looking at results, and do not change it afterwards. Save the findings
under `docs/audits/`.

---

## Phase 4 — Sort and filter

**Backend:** `ask_to_value` in `SortableContractFields`, `SORT_MAP` and `NULLABLE_SORTS`;
`max_ask_pct` in `ContractFilters`; `unappraised_excluded` in the response.

- *Sort:* outer-join `contract_appraisals` in both page-fetch paths, with the freshness check **in
  the join condition**, so stale rows become NULL instead of dropping the contract.
- *Filter:* a correlated EXISTS in `_apply_contract_filters`, with the same freshness check. The
  count queries go through that function without the join, so page, total and segment counts agree.

**Saved searches:** add `max_ask_pct` to `SavedSearchParameters`. It rejects unknown keys, so
without this, saving such a search fails.

**Frontend:** `SORT_FIELDS`, `DEFAULT_DIRECTION` (`asc`), URL parsing, `toApiQuery`, the filter rail
input "Asks at most __ % of Jita value", the column's `sortField`, and the line reporting how many
contracts have no figure.

**Tests:** NULLs last in both directions, across a page boundary (TEST-4); no duplicates when
combined with a text search, which joins items (SQLA-1); stale figures sort as NULL and match no
filter; matches, contracts above the limit and `unappraised_excluded` add up to the unfiltered total; the URL round-trips; a saved search round-trips.

**Measure:** query plan and time for the sorted ships view on a production-sized database.

---

## Rollback

Set `MARKET_PRICE_REFRESH_ENABLED` to `"false"`. Within 3 hours every difference is withdrawn as out
of date, with no deploy of new code. To remove figures at once, also empty `market_type_prices` and
`contract_appraisals`; both are rebuilt by the first refresh after it is switched back on.

## Later, each needing its own design

Blueprint copy prices from comparable contracts; abyssal estimates; capitals; buyouts; a buy-order
figure; other hubs; alerts based on appraisal.

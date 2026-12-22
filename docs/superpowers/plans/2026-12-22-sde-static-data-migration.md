<!-- ABOUTME: Spec and plan for moving type, group, category, station and region lookups from ESI to CCP's Static Data Export. -->
<!-- ABOUTME: Settles load strategy, parity, missing types, monitoring and the compatibility-date bump, then slices the work into PRs. -->

# Static data from the SDE: spec and plan

**Date:** 2026-12-22
**Status:** Proposed. No production code exists. Decisions for Sam are in [section 7](#7-decisions-for-sam).

## 1. Problem and recommendation

Ingestion asks ESI what a type, group, category or NPC station is. CCP removed those routes at compatibility date `2026-11-19` and moved the data to the Static Data Export (SDE), an HTTP API at `https://sde.evetech.net` ([announcement](https://developers.eveonline.com/blog/the-sde-over-http-static-data-dynamically); pitfall ESI-5 in [implementation-pitfalls.md](../../pitfalls/implementation-pitfalls.md)). The routes still answer at `2026-07-21`, the date we send. CCP has published no end date.

**Recommendation:** at the start of each hourly aggregation run, check whether the SDE has a new release. If a table we use has changed, download it and replace our copy in Postgres. Ingestion and the watchlist then read Postgres and make no static-data request at all.

Six PRs. The first loads the tables without using them, and compares them with what production already stores. The third switches over. The courier-map PR needs only the first two, and it takes two downloads where an ESI crawl would have taken 22,500 requests.

## 2. What was measured

All on 2026-12-22, against SDE release `20261217T111834Z` (build 3857798) and ESI at `2026-07-21`.

### 2.1 Records

| Thing | SDE record (fields we need) | ESI equivalent | Agrees? |
|---|---|---|---|
| Type 587 | `types`: `typeID`, `name.en` "Rifter", `groupID` 25, `marketGroupID`, `published` | `name`, `group_id`, `market_group_id`, `published` | yes |
| Group 25 | `groups`: `groupID`, `name.en` "Frigate", `categoryID` 6 | `name`, `category_id` | yes |
| Category 6 | `categories`: `categoryID`, `name.en` "Ship" | `name` | yes |
| Station 60003760 | `npcStations`: `stationID`, `solarSystemID` 30000142; **no name** | `system_id`, `name` | system yes; name must be built |
| System 30000142 | `mapSolarSystems`: `securityStatus` 0.945913, `regionID`, `stargateIDs` | `security_status` 0.9459131360054016 | yes; SDE has 6 decimals |
| Stargate 50001249 | `mapStargates`: `solarSystemID`, `destination.solarSystemID` 30000144 | `destination.system_id` | yes |
| Region 10000002 | `mapRegions`: `regionID`, `name.en` "The Forge" | `region_id`, `name` | yes |

Names are objects keyed by language, and the schema guarantees only `en`. Optional fields are left out when they have no value (`marketGroupID` is present on 20,223 of 54,147 types), so absence means NULL, as in ESI-3. The schema lists `published` as optional; every type record carries it today.

### 2.2 Station names: we don't need to build them

`Contract.start_location_name` and `end_location_name` come from `POST /universe/names`, which CCP is keeping. It still returns "Jita IV - Moon 4 - Caldari Navy Assembly Plant" at `2026-11-19`. The station route is called only for `system_id`. **Keep `/universe/names`; do not construct names.**

The construction was still checked, in case CCP retires that route too. CCP's [formula](https://developers.eveonline.com/docs/guides/staticdata/) is `<orbitName> - <corporationName> <operationName>`, without the operation when `useOperationName` is false. It reproduced 5,183 of ESI's 5,211 station names. The other 28 orbit a planet or moon with a special name ("Kor-Azor Prime IV (Eclipticum) - Moon Griklaeum"). That name is in the `uniqueName` field of the `mapPlanets` or `mapMoons` record, and using it explains all 28.

### 2.3 Agreement across the whole dataset

| Compared | Result |
|---|---|
| Set of type ids | identical, 54,147 on each side |
| Type names, all 54,147 | 4 differ, only by a trailing space that ESI keeps and the SDE drops (93847, 93848, 97541, 98457; none is a ship) |
| Category names (48), group to category (1,634) | identical |
| Which types are ships | identical, 589 |
| Name, group, market group and `published` for all 589 ships plus 150 random other types | identical |
| Station to system, 100 random stations | identical. For all 5,211, ESI's station name also begins with the SDE system's name |
| Our 70 k-space regions in `regions.ts` | identical |

Not compared: the names of groups outside the ship category, and the group, market group and `published` flag of the other 53,408 types. The parity check in PR 1 covers the ones production uses.

### 2.4 Sizes

| Table | Rows | Download (gzip) | Uncompressed |
|---|---|---|---|
| `types` | 54,147 | 25.1 MB | 154 MB (eight languages of descriptions) |
| `groups` | 1,634 | 146 KB | 773 KB |
| `categories` | 48 | 4 KB | 10 KB |
| `npcStations` | 5,211 | 204 KB | 1.7 MB |
| `mapSolarSystems`, `mapStargates` | 8,490 and 13,982 | 1.1 MB and 0.5 MB | 4.8 MB and 2.7 MB |

Reading `types` line by line and keeping five fields took 1.3 s of CPU and peaked at 25 MB of memory for the whole process on the development machine. In Postgres those five columns take 5.4 MB with the primary key; stations take 0.4 MB.

Reading is the smaller part of the cost. With the application imported, httpx streaming 54,147 made-up records of similar size, and this repository's `bulk_upsert` writing them to Postgres, reading took 1.4 s of CPU and writing 3.5 s. Memory rose by about 25 MB. **The batch size matters:** the API and the scheduler share one event loop, and each batch blocks it. Batches of 500 rows blocked it for at most 0.2 s; batches of 5,000 for 1.0 s. `/ready` gives its database and cache checks 2 s. Render's half-CPU instance will be slower; that has not been measured.

### 2.5 How the API behaves

- `/tranquility/latest/` answers **302** to the current release. httpx does not follow redirects unless told to.
- The index gives each table a `version` that changes only when that table's data does. The two releases on offer are a day apart, and the newer one changed `types`, mostly in translations. Expect up to one 25 MB download a day.
- "Only the current and the previous release are kept" ([docs](https://developers.eveonline.com/docs/services/static-data/)). An older release URL answers 404, so a release cannot be pinned long term.
- **There is no compatibility date.** A schema change reaches us with the next release. `_schemaChangelog` records past changes, including removed and renamed fields.
- A new release appears about 10 minutes after a Tranquility deployment. The API is not affected by daily downtime.

## 3. Load strategy

| | Hourly sync into Postgres | Committed subset | Fetch each record when needed |
|---|---|---|---|
| Render: one worker, 512 MB | One 25 MB download when `types` changes, read as a stream | Nothing at runtime | One request per unknown type, as today |
| 25 MB Valkey | Not used, and it frees what type bodies occupy today | Not used | Same eviction pressure as today |
| Migration | New tables only; takes no lock on `contracts` | None | None, or one table if results are kept |
| New ship in EVE | Resolved by the next hourly run after CCP publishes | Waits for a PR and a production release | Resolved on first sight after CCP publishes |
| SDE down | Known types unaffected; new types wait | Unaffected | Every type not cached fails; contracts wait |
| SDE changes shape | Load refused, old copy kept | Caught when regenerating | Every lookup fails |
| Tests | Rows in the test database replace about 90 ESI mocks | Small fixture file | The same mocks, with new URLs |
| Licence question | Data stays in the running application | Game data committed to a public repository | Data stays in the running application |

**Chosen: hourly sync.** It picks up new ships without a release of ours, and neither an SDE outage nor a shape change affects types we already know. A committed subset gives up the first; fetching each record into Valkey gives up the second.

**The close alternative is fetching each record and keeping it in Postgres.** It has both properties too, and it is less to build: no 25 MB download, no load checks, no deletion of withdrawn rows. `_select_known_station_systems` already works this way for stations. The hourly sync is still preferred, for narrower reasons:

- **Refresh.** A kept record goes stale. A ship first seen before CCP publishes it would stay unpublished in our copy, and the watchlist would refuse it. Keeping records needs a rule for when to fetch each one again; the sync refreshes everything whenever the table changes.
- **Checking before switching.** A full copy can be compared with everything production stores without any further requests. Kept records can only be compared after fetching each one.
- **No request while a user waits.** Adding to the watchlist reads Postgres, even for a type we have never seen.

If those are not worth the extra machinery to Sam, the alternative is sound (decision 1).

**Fetching each record is also the emergency option.** Four methods in `core/esi_client_class.py` change, but by more than their URLs: each must translate the SDE's fields into the ones its callers read (`name.en`, `groupID`, `categoryID`, `solarSystemID`), and follow the 302 from `/latest/`, which neither the scheduler's nor the API's HTTP client does today. [Section 6](#6-the-day-the-old-routes-stop) says when to use it.

### 3.1 How the sync works

It runs inside `run_aggregation`, under the existing lock, before contracts are fetched. A separate scheduled job would race ingestion on first boot and need its own lock.

1. Read `/tranquility/latest/` and take all table URLs from that one index, so they belong to one release.
2. For each of the four tables, compare `version`, and our own `PROJECTION_VERSION`, with the stored row in `static_data_tables`. Skip unchanged tables. `PROJECTION_VERSION` forces a reload when we add a column; otherwise a new station column would stay empty until CCP next edited a station.
3. Stream and validate the changed tables. Refuse the load if:
   - a required field is missing or has the wrong type;
   - a type's group or a group's category does not exist. Check the tables as they will be **after** the load, taking unchanged ones from Postgres: a new `groups` can orphan stored types even when `types` did not change;
   - a table has fewer rows than its floor (90% of the counts in section 2.4);
   - no type has `published` true, or none has a `marketGroupID`. The schema makes both optional, so renaming either would otherwise load as "nothing is published" or "nothing is on the market".
4. In one transaction of its own, upsert the rows, delete ids that are no longer in the release, and update `static_data_tables`. Commit before contract ingestion begins.
5. On any failure, log an error, count it in a metric, keep the stored copy, and **carry on ingesting**. Put one deadline of 5 minutes on the whole sync (`asyncio.timeout`). httpx's own timeout only limits the wait for each chunk, so a slow trickle would otherwise hold the aggregation lock and delay contracts indefinitely.
6. **An empty `SDE_BASE_URL` skips the sync and the parity log.** The first aggregation run starts at boot, so a load that exhausted memory would restart the service into the same load. This setting stops it from Render's environment page, with no code change. PR 1's rollback relies on it.

### 3.2 A type the SDE does not have

This happens when a contract holds a type CCP has not published yet, or one it has withdrawn.

- The tables mirror the current release exactly, so "no row" means "not in the release".
- The item resolves to no name and no category. `_update_item_processing_status` then marks the contract `ENRICHMENT_INCOMPLETE`, not `COMPLETED`, so every run tries it again. Contracts expire, which bounds the retries.
- **An existing ship flag survives.** `is_ship_contract` is cleared only for completed contracts, and `_build_contract_rows` never supplies it. PR 3 keeps `test_degraded_category_resolution_does_not_clear_a_ship_flag` and adds the missing-type case.
- **One gap to close.** `contract_items` is upserted without `preserve_on_null`. Re-enriching a contract whose type is now missing would blank a stored `type_name`, `group_id` and `category_id`, which is the decay SQLA-5 describes. It would also blank `category`, which `contract_service._primary_label` reads to choose the ship as the contract's headline. PR 3 therefore writes items whose type is missing **without** those columns, so the stored values stay. This is safe because an item's `type_id` never changes, and completeness is judged from this run's lookup, not from the stored row.
- A ship first seen before its type is published is not flagged, so the default view omits it until a later run resolves it. That is also what happens today when a type lookup fails. PR 1 adds a gauge so it can be seen.

## 4. Parity before switching

Section 2.3 is strong evidence but describes one day. The gate is a comparison inside production, against what ESI told us about every id we hold. **It needs no ESI requests**, because our tables already store ESI's answers. PR 1 runs it once per aggregation run, after the sync and in its own database session, and logs one summary line plus up to 20 examples of each kind. The summary gives the SDE release, how many ids were compared for each row below, and the total of each kind of difference:

| Stored by ESI | Compared with |
|---|---|
| `contract_items`: distinct `type_id` with `type_name`, `group_id`, `category_id`, `market_group_id` | `eve_types` and `eve_groups` |
| `esi_taxonomy_cache`: name and parent category | `eve_groups` and `eve_categories` |
| `contracts`: station and system pairs, start and end, for station ids | `eve_npc_stations` |
| `watchlist_items`: `type_name` | `eve_types` |

| Difference | Meaning | Action |
|---|---|---|
| Whitespace only | The four known names, or more like them | Accept |
| Name or market group | Probably renamed or moved since we stored it | Ask both APIs about that id. If they agree today, accept: our row is old |
| Id missing, or a different group, category or system | Could change the ship flag or a filter | **Blocks the switch** until explained the same way |

**Switch when** a production run logs no unexplained blocking difference and the number of ids compared is above zero for types, groups, categories and stations. Without that second condition a sync that never loaded would pass. NULLs on our side are not differences.

**Which name wins:** the SDE's, unmodified. Existing `type_name` values are left alone, because contracts are immutable, are not re-enriched, and expire. No `ENRICHMENT_VERSION` bump is needed. Group and category names in the filter list are rewritten each run, so those follow renames.

## 5. The other consumers

**Drift monitor.** Because the SDE has no compatibility date, the monitor is the early warning and the loader's validation is the protection. PR 2 adds a second projection to `tools/esi_spec_monitor`: for each consumed table, the key and each consumed field's type, whether it is required, and the function that reads it, taken from `<table>.schema.json`. A removed or retyped field, or a required field becoming optional, is breaking. An added field is a note. Data changes are ignored.

**Regions.** Same source, not the same loader. `generate-regions.mjs` is a Node script that writes a committed file; it changes to read `mapRegions.jsonl`, one request instead of 71. The region set and names match today's file.

**Courier jump graph.** Same download code, different output. The branch `claude/courier-reward-per-jump` (unmerged on 2026-12-22) keeps the source separate from the file format, so an SDE source leaves `data_file.py` and the application's loader alone. It does change `generate.py`, whose options, checkpoint handling and error types belong to the ESI crawl. This was tried: a map built from the two SDE tables was written by that branch's writer and accepted by its loader. It gave 8,490 systems, 6,991 links and components of 5,228, 27, 7 and 6. Jita to Perimeter is 1 jump, Jita to Amarr 11 (34 in high-sec), and Jita to 1DQ1-A 42. Those are the values its acceptance tests expect. **That branch has since adopted the SDE itself** (see PR 6 below). No system's security is within 0.0001 of the 0.45 cutoff, so six decimals are enough.

The map stays a committed file. Moving it into Postgres would reopen a settled design and gain nothing while stargates rarely change.

**Watchlist.** Adding by name keeps `POST /universe/ids`, which is not being removed. The published and ship checks read Postgres.

## 6. The day the old routes stop

There are two ways this can happen, and they look different.

**A. The routes answer 404 at our date.** With today's code:

- Types cached in Valkey keep working for up to 24 hours, then fail.
- Already-enriched contracts are untouched. New contracts are stored without item names or ship flags, so new ships never reach the default view, and it empties as old listings expire. Once 1% of live contracts are incomplete, the item-level filters close as well.
- **The run still reports success and `/ready` looks healthy**, because contract fetching works. The daily drift monitor notices only if CCP also removes the routes from the spec it publishes for our date. PR 1's count of incomplete contracts is the direct signal. It is logged as well as exported, because nothing in this repository sets up metrics collection from production.
- Each failed lookup counts against ESI's error limit (a 404 was observed to use one of the 100 allowed per minute). Failures repeat every hour, and hitting the limit also blocks the contract routes. Our [earlier research](../specs/2026-08-01-mcp-surface-research.md) records permanent IP bans for error-limit abuse.
- Watchlist adds fail with "unknown or invalid type".

**B. CCP raises the oldest supported date past ours.** Every ESI call answers 400, contracts included. This shows up as failed runs and `data_stale`. Only raising the compatibility date fixes it, and that needs PRs 3 and 4 first.

| When it happens | Response |
|---|---|
| Before PR 1 is in production | A: ship the per-record fetch (section 3) as a hotfix. B: the same, plus the date bump |
| PR 1 deployed, PR 3 not | Ship PR 3 at once. Section 2.3 stands in for the production gate, and Sam approves skipping it. For B, include PR 4 and the date bump |
| PR 3 deployed | A: nothing happens. B: ship PR 5 |

**After the old routes stop, PR 3 must not be rolled back.** Reverting returns to 404s. Fix forward.

**A deployment cannot be rolled back past a migration.** Render runs `alembic upgrade head` before starting the new code. An older commit does not contain the newer revision, so the command stops with `Can't locate revision identified by ...` and the deployment fails. This was reproduced on a scratch database. It applies to PR 1, and to any later release that happens to carry another branch's migration, such as the courier one. To undo such a release, ship a revert that keeps the migration and its models.

A hotfix still travels through `dev` and a `dev` to `main` release PR, which Sam merges, so it publishes whatever else is on `dev` that day.

## 7. Decisions for Sam

| # | Question | Recommendation | Default if unanswered, and how to undo it |
|---|---|---|---|
| 1 | Sync whole tables into Postgres, or fetch each record on first sight and keep it there? | Sync whole tables. The other is less to build but needs its own refresh rule (section 3) | The sync. PR 1 changes no behaviour, so choosing the other later wastes only PR 1 |
| 2 | Is SDE-derived data acceptable in this public repository? **Sam: yes, 2026-12-22,** for the courier map, confirmed with the licence conditions in view and committed in [PR #219](https://github.com/scarson/hangar-bay/pull/219) | Your call; facts below. `regions.ts` is already committed from ESI | Commit nothing beyond `regions.ts` and hand-written test records. The runtime sync does not depend on this; the courier map does |
| 3 | Build the courier map from the SDE instead of running the ESI crawl? **Sam: yes, 2026-12-22** | Yes: two downloads instead of about 22,500 requests | Don't run the crawl |
| 4 | Show CCP's proprietary notice in the application? The frontend has none today | Yes, as a small separate PR, after checking the current wording | Nothing changes. This plan neither adds nor needs it |
| 5 | How soon to raise the compatibility date after the switch? | In the next release, to protect against case B | It stays at `2026-07-21`. Reverting is one constant and the snapshot |

### Licence and attribution facts

From CCP's [developer licence agreement](https://developers.eveonline.com/license-agreement), read 2026-12-22. No legal conclusion is drawn here.

- Game Data is "the data from or related to EVE that CCP, in its sole discretion, makes available for Developer for utilization in an Application".
- The grant is to "use, display, and distribute the Game Data within an Application used for the Purpose". The Purpose requires that the application be "offered for non-commercial and non-profit use, as provided in Section 4 below".
- On notices: "Developer shall ensure that EVE and the Licensed Materials retain all proprietary notices necessary to protect CCP's intellectual property rights", with a notice "substantially as follows: "© 2014 CCP hf. All rights reserved. "EVE", "EVE Online", "CCP", and all related logos and images are trademarks or registered trademarks of CCP hf.""
- On termination, CCP may ask for the Licensed Materials, which include Game Data, to be returned or destroyed.
- The agreement does not mention the SDE by name, source repositories, or committed data. The SDE documentation page states no licence.
- Our earlier research records that CCP Games became Fenris Creations in May 2026 while the agreement still says "CCP hf."

## 8. The PRs

| PR | Ships | Depends on | Merge class |
|---|---|---|---|
| 1 | Static tables, hourly sync, parity log; nothing reads the tables | none | Review — database schema |
| 2 | Drift monitor covers the SDE | none; merge before PR 3 | Routine |
| 3 | Ingestion and watchlist read Postgres | PR 1 in production with a clean parity line; PR 2 | Review — data-integrity path |
| 4 | Region script reads the SDE | PR 2, for the monitor entry | Routine |
| 5 | Compatibility date raised to `2026-11-19` | PRs 3 and 4 | Review — external API contract |
| 6 | Courier map built from the SDE | PRs 1 and 2; the courier branch merged; decision 3 | Routine. Committing the generated map waits for decision 2 |

PRs 1 and 3 need separate production releases, because the gate reads production logs. Every task is test-first: write the listed tests, watch them fail for the stated reason, then implement. Commands run from `app/backend` unless noted.

**Read first:** pitfalls SQLA-5, SQLA-2, ESI-3, ESI-4, ESI-5, DEPLOY-5, ENV-2 and ENV-3; testing pitfalls on chunk boundaries (TEST-11) and testing the update path as well as the insert (TEST-26).

**Expect conflicts** in `background_aggregation.py` and the monitor with the unmerged branches for item-fetch integrity and courier jumps. Rebase onto them; don't race them.

### PR 1: load static data without using it

**Create**
- `src/fastapi_app/models/static_data.py`, imported in `models/__init__.py` and in the model import in `src/alembic/env.py`, or autogenerate cannot see it:
  - `EveType` (`eve_types`): `type_id` PK, `name`, `group_id`, `market_group_id` nullable, `published`
  - `EveGroup` (`eve_groups`): `group_id` PK, `name`, `category_id`
  - `EveCategory` (`eve_categories`): `category_id` PK, `name`
  - `EveNpcStation` (`eve_npc_stations`): `station_id` PK, `solar_system_id`
  - `StaticDataTable` (`static_data_tables`): `table_name` PK, `version`, `projection_version`, `release`, `row_count`, `loaded_at`
  - No foreign keys between them: tables load independently, and the loader checks references.
- One Alembic migration creating the five tables. Set `down_revision` to whatever `alembic heads` prints at rebase time: the courier branch already adds a revision on `a7c44d19e582`, and other plans add more (DEPLOY-5).
- `src/fastapi_app/core/sde_client.py`. It must not import `Settings`, so the courier tool can use it:
  ```python
  @dataclass(frozen=True)
  class SdeTable:
      name: str
      version: str
      records_url: str

  @dataclass(frozen=True)
  class SdeRelease:
      release: str
      tables: Mapping[str, SdeTable]

  class SdeClient:                      # async context manager owning its httpx client
      def __init__(self, base_url: str, user_agent: str,
                   transport: httpx.AsyncBaseTransport | None = None): ...
      async def latest_release(self) -> SdeRelease: ...
      def records(self, table: SdeTable) -> AsyncIterator[dict]: ...
  ```
- `src/fastapi_app/services/static_data.py`: `sync_static_data(session_factory, client) -> None`, which raises `StaticDataRejected` on a refused load, and `log_static_data_parity(db) -> None`.
- `src/fastapi_app/tests/core/test_sde_client.py` and `tests/services/test_static_data.py`.

**Modify**
- `core/config.py`: `SDE_BASE_URL = "https://sde.evetech.net"`; empty turns the sync off. Requests send the existing `ESI_USER_AGENT`.
- `background_aggregation.run_aggregation`: call the sync and the parity log before `_fetch_regions`, inside a `try` that logs and continues. Give each its own session from `AsyncSessionLocal`, never the ingestion session: after a failed statement Postgres rejects everything else in that transaction, so a parity error would lose the whole ingest.
- `core/metrics.py`: a gauge for the last successful SDE check, a counter for failed syncs, and a gauge for unexpired contracts at `ENRICHMENT_INCOMPLETE`, set and logged at the end of each run. Write that count as its own query: `contract_service` already imports from `background_aggregation`, so borrowing its live-contract helper would create an import cycle.
- `main.create_db_tables`: leave the five tables out of the development drop. Otherwise every backend save under `--reload` downloads 25 MB (ENV-3). Record in ENV-2 that changing these models in development means dropping the tables by hand.

**Traps**
- Set `follow_redirects=True`.
- Split the stream on `b"\n"`. httpx's `aiter_lines` also splits on characters such as U+2028, which JSON allows inside strings. None occurs in `types` today; one in a description would break the load.
- Never collect the raw records in a list. Keep only the projected columns.
- Upsert 500 rows at a time, like the existing writers; delete stale ids in chunks too. The 32,767 bind-parameter limit would allow about 6,500 rows, but batches that size block the API (section 2.4).
- Existing tests call `run_aggregation` 17 times, and their settings object is a `MagicMock`, whose `SDE_BASE_URL` counts as non-empty. Set it to `""` in `_make_service`, or they will try to reach the SDE. `test_run_aggregation_reuses_app_session_factory_and_never_logs_database_url` also asserts that exactly one session is opened.

**Tests first**
- Client: follows the 302; takes every URL from one index; yields records from a gzip body split mid-record and mid-character; a U+2028 inside a string stays in one record; a body that does not end in a newline raises (every table read here ends in one, and a cut-off download usually does not).
- Sync: first load fills all four tables; an unchanged version downloads nothing; one changed table downloads only that one; a changed `PROJECTION_VERSION` reloads; a renamed type is updated; a withdrawn type is deleted; more rows than one batch load completely.
- Refusals, each leaving the previous rows and version untouched: missing required field, wrong type, unknown group, unknown category, a new `groups` that drops a group stored types use, no published type, no market group, too few rows, failure on the second of two changed tables, deadline passed.
- Absent `marketGroupID` is NULL; absent `published` is false.
- Aggregation still ingests contracts when the sync raises, and when a parity query fails in the database. An empty `SDE_BASE_URL` makes no request.
- Parity: one case for each row of the difference table in section 4, and empty static tables report zero compared.
- `test_migrations.py` passes; `create_db_tables` keeps static rows and still drops contracts.

**Check after deploying:** the logs show one load, later runs report no change, memory stays well below 512 MB during the load, `/ready` keeps answering while it runs, and the parity line is there.

**Rollback:** set `SDE_BASE_URL` to an empty value on Render. To remove the code, ship a revert that keeps the migration and the models. Redeploying the previous commit fails (section 6).

### PR 2: drift monitor covers the SDE

**Modify** `tools/esi_spec_monitor/manifest.py` (add `SdeTableDependency(table, key, consumed_fields)`), `monitor.py`, `snapshot.json`, its tests, and the issue text in `.github/workflows/esi-spec-monitor.yml`.

Consumed: the fields in PR 1's models. PR 4 adds `mapRegions` (`regionID`, `name`) and PR 6 adds `mapSolarSystems` and `mapStargates`.

**Trap:** the SDE sends `.schema.json` and `.jsonl` files gzip-compressed even to a client that did not ask, and `urllib` does not decompress. The monitor must do it. The index is not compressed.

The monitor's User-Agent has a contact address written into the code. Ask Sam before sending it to a second host.

**Tests first**, over saved schema documents, with no network: a removed field, a changed type, a required field made optional, a removed table and a changed key are each breaking and name the consumer; an added field is a note; reordered keys are no difference; an unreachable SDE fails the run instead of passing it.

**Rollback:** revert. Nothing at runtime uses it.

### PR 3: read static data from Postgres

**Gate:** a production parity line with no unexplained blocking difference, quoted in the PR body.

**Add to `services/static_data.py`:**
```python
@dataclass(frozen=True)
class TypeRecord:
    type_id: int
    name: str
    market_group_id: int | None
    published: bool
    group_id: int
    group_name: str
    category_id: int
    category_name: str

async def lookup_types(db: AsyncSession, type_ids: Iterable[int]) -> dict[int, TypeRecord]: ...
async def lookup_station_systems(db: AsyncSession, station_ids: Iterable[int]) -> dict[int, int]: ...
```
Unknown ids are absent from the result. Both split large id lists into chunks.

**Modify `background_aggregation.py`**
- `_enrich_items_and_find_ships` takes the session and uses `lookup_types`. Its three return values keep their meaning. Log the missing type ids once per run.
- Write `contract_items` in two sets of batches. Items whose type was found supply all five derived columns (`type_name`, `market_group_id`, `category`, `group_id`, `category_id`). Items whose type is missing leave all five out of the row, which is SQLA-5's first choice: a new row gets NULL and an existing one keeps its values. They need separate `bulk_upsert` calls, because it takes its column list from the first row. `preserve_on_null` does not fit: for `category` and `market_group_id` NULL is also a real answer.
- `_resolve_station_systems` starts from the pairs already on contracts, then adds `lookup_station_systems`. Keep the stored pairs: they cover any station the SDE has dropped, and losing them would write NULL over a good system (SQLA-5).
- `_upsert_taxonomy_names` fills `esi_taxonomy_cache` from the static tables, for the ids **observed** on stored items plus this run's. It needs both, because it runs before this run's items are written. Do not load all 1,634 groups into it: `get_taxonomy` returns every row, so the filter list would fill with groups nobody is selling.
- Delete `_resolve_esi_objects` and `ENRICHMENT_CONCURRENCY` if nothing else has started using them.

**Modify `watchlist_service.py`.** Use `lookup_types`. A `type_id` with no row gives 400 "unknown or invalid type". Two cases give the existing retryable 502 instead: the static tables are empty, or ESI has just resolved the *name* but we have no row yet, which happens in the hour after a new ship appears.

**Delete** the four `get_universe_*` methods with their tests, `_get_esi_object` too if nothing else uses it by then, the four endpoints from the monitor manifest and snapshot, and the parity log. **There is no ESI fallback:** once the routes stop, it would send every miss to a 404 and spend the error limit.

**Tests first**
- A type with no row leaves the contract `ENRICHMENT_INCOMPLETE`; loading the type completes it on the next run and sets the flag.
- A flagged ship contract, re-enriched after a version bump with its type now missing, keeps its flag and all five derived item columns, and stays queued.
- A contract with one known ship and one unknown item is flagged and still queued.
- A station absent from the SDE but known from a contract keeps its system; an unknown station stays NULL.
- The taxonomy list holds only observed groups and follows a rename.
- Watchlist: ship, non-ship, unpublished, unknown id, name newer than our tables, empty tables.
- A full run makes no request to a static `/universe/` route. Assert this at the HTTP layer.

About 90 lines in `test_background_aggregation.py` assign ESI mocks. Replace them with a `seed_static_data(db, ...)` helper that inserts rows. Keep each assertion; only the setup changes.

**Rollback:** redeploy the previous commit, **only while the old routes still answer** and only if the release carried no migration (section 6). Contracts enriched in the meantime stay valid.

### PR 4: region script

**Modify** `app/frontend/web/scripts/generate-regions.mjs`: read `https://sde.evetech.net/tranquility/latest/mapRegions.jsonl`, keep ids below 11,000,000, use `name.en`, keep the existing sort. Stop with an error on a non-200 response or an empty result; today's script checks neither. In the monitor, replace the two ESI region endpoints with the SDE table.

**Check:** running it leaves `regions.ts` unchanged; `regions.test.ts` passes. **Rollback:** revert.

### PR 5: raise the compatibility date

By now the manifest lists four ESI operations: public contracts, contract items, `/universe/names` and `/universe/ids`. The committed snapshot shows all four identical at `2026-07-21` and `2026-11-19`. Live requests at `2026-11-19`, using the versioned paths we send, answered 200 for all four; one contract's items were identical at both dates.

1. Search for any other static `/universe/` caller. The courier-map generator already reads the SDE and calls none.
2. Change `ESI_COMPATIBILITY_DATE` in `core/config.py` and `PINNED_COMPATIBILITY_DATE` in the monitor together. Change the monitor's first and watch `test_esi_compatibility_date.py` fail, since it requires the two to match. After step 3, `test_every_consumed_endpoint_exists_at_the_date_the_client_sends` fails if a removed route is still consumed.
3. Regenerate the snapshot, stating the reason in the PR (ESI-4).
4. Mark ESI-5 resolved in the pitfalls document.

Any date newer than `2026-11-19` needs its own review. **Rollback:** revert, while CCP still accepts the older date.

### PR 6: courier map from the SDE

**Done early, on the courier branch itself** ([courier jumps PR #219](https://github.com/scarson/hangar-bay/pull/219), 2026-12-22), so this PR is no longer needed. It did not wait for PR 1: `tools/route_graph/sde_source.py` has its own small downloader, and the ESI crawler is deleted. When PR 1's `SdeClient` exists, consider moving that module onto it. Still to do here: add the two tables to the monitor manifest, in PR 2. The rest of this section is the original outline.

**Create** `tools/route_graph/sde_source.py`, producing the branch's existing `SolarSystem` records from `mapSolarSystems` and `mapStargates` with `SdeClient`. Set `source_version` to the SDE release. Make it the generator's default source, add `src` to that command's `PYTHONPATH`, and add the two tables to the monitor manifest. In `generate.py`, `--constellation`, `--concurrency` and `--checkpoint` apply only to the ESI crawl, and `main` always opens and deletes a checkpoint; the SDE path needs none of that. Whether to delete the ESI crawler is Sam's call when this lands, since it discards working code.

**Tests first:** links are taken from stargates; a system without gates is kept; a one-way link is refused by the writer; a gate to an unknown system stops the build. Then generate the real map and run `test_solar_system_map_acceptance.py`.

**Rollback:** revert. The application treats a missing map as "jump count unknown".

## 9. Uncertainties

- Load time, memory and API delay on Render are unmeasured. PR 1 measures them before anything depends on them, and can be switched off without a deploy of new code.
- Whether Render can reach `sde.evetech.net` is assumed. PR 1 shows this too.
- No rate limit or User-Agent rule is documented for the SDE API. We make one small request an hour, plus downloads on change.
- CCP has given no end date for the old routes, and may not give notice. The announcement of this removal came on the day it took effect.
- Production's contents were not inspected, so the parity result there is unknown.

## 10. Ruled out

- **ESI fallback for types missing from the SDE.** The two sets are identical today, and after the routes stop it would only spend error limit.
- **Switching the readers with an environment flag.** Two live code paths need two sets of tests, and PR 3 has no migration of its own, so redeploying the previous commit is normally a rollback.
- **Following `_changes` instead of downloading whole tables.** It compares with the previous release only, so a missed release needs the full path anyway.
- **FlatBuffers.** Needs a new dependency to speed up a load that takes seconds and runs at most about once a day.
- **Calling versioned paths such as `/v3/universe/types/587/` at a newer date.** They still answered on 2026-12-22, but this is undocumented.
- **Raising the compatibility date first.** Only that same undocumented behaviour would keep ingestion working.
- **Keeping rows for withdrawn types.** They would look current and mark contracts complete from old data.
- **Loading solar systems, constellations or stargates into Postgres.** Nothing reads them there.

## 11. Review record

**As an implementer new to this code.** Changed as a result:
- The taxonomy cache is written before the run's items, so filling it from stored items alone would miss new groups for an hour. PR 3 now says to use both.
- The incomplete-contracts gauge would have created an import cycle.
- PRs 4 and 6 needed the monitor and the SDE client but were listed as independent.
- Withdrawing `_get_esi_object` could break an unmerged branch, so the deletion is conditional.
- The claim about how often `types` changes was broader than the evidence, which is two releases.

**As the operator on the day the routes stop without notice.** Changed as a result:
- The outage splits into two cases. Raising the oldest supported date breaks every ESI call, and the SDE work alone does not fix that.
- The 404 case is silent: runs succeed and `/ready` stays healthy. PR 1 gained the gauge for this reason.
- Retried 404s threaten the contract routes and risk an IP ban, which settled the question of an ESI fallback.
- Rollback of PR 3 stops being possible on that day.
- The response differs by how far the work has got, so section 6 has a table for it.

**Independent review against the code, the live API and a scratch database.** Changed as a result:
- PR 1's rollback did not work: Alembic refuses to run from a commit that lacks the database's revision. An empty `SDE_BASE_URL` now turns the sync off instead.
- The case for syncing whole tables overlooked keeping fetched records in Postgres, which has both of the properties claimed for the sync alone. The recommendation stands on narrower reasons, and decision 1 now names the real choice.
- Renaming an optional field (`published`, `marketGroupID`) would have loaded as valid data.
- A type missing from the SDE would have blanked an item's `category`, so a ship contract could lose its ship headline.
- Batches sized only by the bind-parameter limit would have blocked the API for a second or more.
- The sync had no overall deadline, the parity log could have aborted ingestion, and a parity line over empty tables would have passed the gate.
- Contract items were fetched at `2026-11-19`, which closes that gap in PR 5.

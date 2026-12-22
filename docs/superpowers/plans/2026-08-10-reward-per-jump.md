<!-- ABOUTME: Implementation plan for courier reward-per-jump, built on a solar-system map crawled from ESI. -->
<!-- ABOUTME: Not user-complete until the full crawl is run and its data file committed; see the notice at the top. -->

# Reward per Jump Implementation Plan

> **For Claude:** REQUIRED SUB-SKILL: Use `superpowers:executing-plans` to implement this plan
> task-by-task.

**Goal:** Give the F008 courier tab an honest ISK-per-jump figure: a jump count for every courier
whose endpoints can be resolved, the reward divided by it, and a per-row statement of which
security tier the route actually achieved.

**Architecture:** Courier endpoints are a small, heavily-repeating set of station pairs (115 Forge
couriers collapse to 39 distinct system pairs), so jump counts are a bounded lookup, not a
pathfinding service. Endpoint→system resolution already exists in `background_aggregation.py` and
already covers both ends. What this plan adds is a committed solar-system map, a search over it, two
jump counts stored per contract, and the API and courier-tab surfaces derived from them.

**Tech Stack:** FastAPI · SQLAlchemy 2.0 async · Alembic · Valkey · React 19 + TanStack
Router/Query · pytest · vitest + Playwright

---

## Not user-complete until the full crawl is run

**The code can ship without its data, and without its data it shows nothing.** The jump counts come
from `app/backend/src/fastapi_app/data/solar_systems.tsv`, which this plan does not produce. Until
that file exists every jump count is unknown, both courier columns read "—", and ingestion logs one
line saying why.

**What remains is one human step.** The full crawl is about 8,500 systems and 14,000 stargates. CCP
asks API clients to identify themselves with a contact, and that contact is Sam's to supply:

```bash
cd app/backend
export ESI_USER_AGENT="<app name and a contact Sam chooses>"   # the script refuses to run without it
pdm run generate-solar-system-map --all                        # resumable: rerun after any stop
pdm run pytest src/fastapi_app/tests/services/test_solar_system_map_acceptance.py
```

The last command runs the checks that are **skipped, not passed,** until then: Jita to Amarr is 11
jumps by the shortest route and 34 staying in high-sec, Jita to G-0Q86 is 31, 5,268 systems have stargates, and they form
components of 5,228, 27, 7 and 6. Commit both generated files only if it passes. Live couriers pick
up counts on the next ingestion run after the deploy; no resweep or version bump is needed.

**There is a clock on this.** CCP removed these ESI routes at compatibility date `2026-11-19`. They
still answer at `2026-07-21`, with no published end date. If they stop answering first, replace
`esi_source.py` with a reader for CCP's Static Data Export; the file format and everything after it
stay as they are.

Decision 1 was settled on 2026-12-22: see the spec's
[decision record](../specs/2026-08-10-reward-per-jump-spec.md#decisions-recorded-2026-12-22). The
rejected alternative, buying counts from ESI's `/route/`, is kept in
[Appendix A](#appendix-a--what-changes-if-sam-chooses-esi-route).

---

## Living Document Contract

This plan is a living document. Every executing agent MUST update it as
execution progresses, not only at completion.

- **On phase claim:** before flipping your own banner, the executor MUST
  check the preceding phase's banner against git reality — a ✅ SHIPPED
  banner's recorded SHA reachable on the default branch, a 🚧 banner live
  per the stale-claim signals below. If a banner does not match reality,
  correct it first. A plan's accuracy is checked by the next agent to
  arrive, not by the one who left it; this is the only read-back the
  contract has. Then flip your own banner to 🚧 IN PROGRESS
  with a claim timestamp (ISO 8601 UTC) and the active branch name. The
  banner MUST NOT include an expected-completion estimate — agents cannot
  reliably estimate their own wall-clock, and a fabricated duration
  becomes a stale anchor that misleads future readers. Followers
  encountering a 🚧 banner determine liveness by observable signals (PR
  existence, recent branch commits), not by arithmetic on expected times.
- **On phase ship:** the executor MUST update that phase's **Execution
  Status** banner with the shipped commit SHA(s) and date. If a PR is
  open, the PR number and URL MUST appear in the Execution Status table.
  Recorded SHAs stay resolvable because this project merges with
  `--merge` and preserves per-commit history.
- **On phase defer:** the executor MUST update the banner with ⏸ status
  AND a prose description of the unblock condition + a link to the
  likely-unblocker artifact (plan page, task, or PR whose own Execution
  Status banner will signal completion). Prose + link is durable across
  paraphrases and scope edits; exact-string coordination between agents
  is not.
- **On PR merge:** the executor MUST record the merge SHA in the banner
  + the Execution Status table.
- **On deviation from the written plan** (scope edits, structural
  refactors, dropped tasks, reordered phases): the executor MUST
  inline-document the deviation in the affected task AND summarize it
  in the Execution Status section's "Deviations" subsection.
  Deviation state MUST NOT live only in PR notes or status reports.
- **On discovery** (pre-existing drift surfaced during execution, new
  bugs found, architectural issues noted): the executor MUST record it
  in the Execution Status section's "Discoveries" subsection with
  pointers to the files/lines affected. Follow-up dispatches read this
  subsection to avoid duplicate discovery work.

**Layout invariant.** The status table is the first content under
`## Execution Status`. Deviations and Discoveries are subsections
*below* it and MUST NOT be placed above it — the table is what a reader
needs in the first screen, and it stops being that the moment a growing
narrative sits on top of it. Entries in both subsections are a one-line
summary plus a pointer to where the detail lives (the affected task, the
file:line); they are not the place to tell the story.

The plan SHOULD reflect reality at the end of every session that touches
it. Anything worth putting in a status report to the user is worth
putting in the plan.

Rationale: `/writing-plans-enhanced` Step 5. Writing at ship time is
cheap; reconstruction by downstream readers is expensive, compounds
across dispatches, and fails silently when state is split across PR
notes and commit messages.

---

## Execution Status
<!-- The status table stays directly below this heading. New content goes in the
     Deviations / Discoveries subsections below it — never above the table. -->

| Phase | Status | Ship SHA(s) | Notes |
|---|---|---|---|
| 0 — Falsify or confirm the data source | ✅ Closed | `733e7b1` | Task 0.1 done in [edge-list findings PR #185](https://github.com/scarson/hangar-bay/pull/185), merge `793b16f`. Task 0.2 superseded: Sam decided the question it was to inform |
| 1 — Solar-system map and jump counts | ✅ Built 2026-12-22, open in [PR #219](https://github.com/scarson/hangar-bay/pull/219) | `532290a`, `4284ede` | Search, loader, file format and crawl. The crawl has run on one constellation only |
| 2 — Storage and ingestion | ✅ Built 2026-12-22, open in [PR #219](https://github.com/scarson/hangar-bay/pull/219) | `eb8c8a5` | Migration `e48b5d2096c1`, on `a7c44d19e582` |
| 3 — API surface | ✅ Built 2026-12-22, open in [PR #219](https://github.com/scarson/hangar-bay/pull/219) | `a0ae5b3` | |
| 4 — Courier tab | ✅ Built 2026-12-22, open in [PR #219](https://github.com/scarson/hangar-bay/pull/219) | `06e6dc7`, `e281f77` | Shows "—" in both columns until Phase 5 |
| 5 — Full crawl and acceptance | ⛔ Needs Sam | — | Needs a User-Agent contact that is Sam's to choose |

### Deviations
- 2026-12-22: Phases 1 and 2 reworked for [Decision 1's outcome](../specs/2026-08-10-reward-per-jump-spec.md#decisions-recorded-2026-12-22): a map crawled from ESI replaces the vendored Fuzzwork CSVs.
- 2026-12-22: [Task 2.1](#task-21-schema) stores the two counts Decision 3 names; the ratio and the tier are derived on read instead of stored.
- 2026-12-22: Task 1.4's comparison against ESI's `/route/` is dropped. It existed to validate a third party's edge list; the edges now come from CCP, and [Phase 5](#phase-5--full-crawl-and-acceptance) checks known distances instead.
- 2026-12-22: [Task 1.3](#task-13-the-esi-crawl)'s tests are all in `test_generate.py`, run through the command line against the in-memory ESI in `fake_esi.py`; there is no separate `test_esi_source.py`.
- 2026-12-22: Tasks 4.1 and 4.2 landed as one commit, `06e6dc7`, so that no commit shows a distance without its tier.

### Discoveries
- 2026-09-05: [Task 0.1's edge-list findings](#task-01-obtain-and-check-the-adjacency-edge-list) were already merged; the plan's unstarted status did not reflect that evidence.
- 2026-09-05: [Task 0.2's live-population access prerequisite](#task-02-measure-whether-the-denominator-choice-actually-reorders-anything) remains unmet; the public list response does not establish the required frozen courier population.
- 2026-12-22: **Open.** The crawl's ESI routes are not in the drift monitor (`app/backend/tools/esi_spec_monitor/manifest.py`). Adding them means regenerating its snapshot over the network. The crawl fails with a clear message if the routes are gone, so this affects early warning, not correctness.
- 2026-12-22: **Open, a design choice for Sam.** The two columns make the courier table 1,258px wide in a container of at most 1,082px, so Deadline and Time left need a horizontal scroll at every desktop width (measured with the e2e fixtures at 1280 to 1920; it was 989px and fitted from 1440 up). [Task 4.2](#task-42-per-row-security-tier-disclosure) forbids restyling the existing columns. Narrowing Route, or hiding Collateral and Volume (the detail page has both), would recover the space.
- 2026-12-22: **Fixed after review.** Routes passed through Zarzakh, which haulers cannot cross. From Jita that gave 1,006 systems the wrong distance. See [Task 1.2](#task-12-the-two-jump-counts) and pitfall ESI-8 (a stargate link is not always a route).
- 2026-12-22: **Fixed after review.** A map with an edited value loaded without complaint; the sidecar now records a hash of it. See [Task 1.1](#task-11-the-data-file-format-its-writer-and-its-loader).
- 2026-12-22: **Fixed after review.** The second tier's label claimed that a route left high-sec when it may never have been in it. See [Task 4.2](#task-42-per-row-security-tier-disclosure).
- 2026-12-22: **Fixed.** Visually hidden text in the Jumps cell made a 50-row page about 4,600px too long. See pitfall WEB-4 (visually hidden text escapes a scroll box).
- 2026-12-22: **Open, a question for touch users.** Where the high-sec route is the long way round, the shorter count reaches a mouse (title) and a screen reader (hidden text), but not a touch screen or a sighted keyboard user. Printing it in the tier line, "High-sec (11 shortest)", would serve everyone; it costs width, so it belongs with the table-width choice above.
- 2026-12-22: **Known issues, to fix only if the ESI crawl is kept** rather than replaced by CCP's Static Data Export:
  - `esi_source.py` calls version-prefixed paths (`/v4/universe/systems/...`), and those ignore the compatibility date: on 2026-12-22 the prefixed spelling still answered at `2026-11-19`, where the documented one is gone (pitfall ESI-5, the removal of ESI's static lookups). The date the script pins and records as its source version therefore selects nothing.
  - A checkpoint has no age limit. A crawl resumed weeks later would join systems and stargates read on either side of a map change, and record only the finishing time.
- 2026-12-22: Existing flake, not from this work: the first test to render a route in `pages.test.tsx` and `a11y.test.tsx` can exceed Testing Library's one-second wait on a heavily loaded machine; `AccountNav.test.tsx` did so once too. It fails the same way on `a0ae5b3`, before any frontend change.

---

## Read before any task in this plan

Every task below assumes these have been read once, at the start of the session:

- [`docs/pitfalls/implementation-pitfalls.md`](../../pitfalls/implementation-pitfalls.md) — in
  particular **ESI-3** (ESI omits fields rather than sending falsy ones, so absence is never zero),
  **ESI-4** — **read its "Where It Stands" paragraph specifically, not just the flaw statement.**
  It is marked Resolved, records that Hangar Bay pins `ESI_COMPATIBILITY_DATE` to `2026-07-21`, and
  states the consequence this plan turns on: `/route/` is a hard cutover at `2025-09-30`, and *any
  future work that calls it must use the POST form*. The opening paragraph still describes the
  historical header-less state, which is what makes reading only the top of the entry misleading,
  **SQLA-2** (the chunked upsert and its partial-index `ON CONFLICT`), and **FASTAPI-1** (a GET
  filter model takes `Annotated[Model, Query()]`, never a bare `Depends`).
- [`docs/pitfalls/testing-pitfalls.md`](../../pitfalls/testing-pitfalls.md) — in particular
  **TEST-11** (a chunked writer needs a test crossing one chunk boundary), **TEST-18** (reconcile
  fixtures against the WRITER, never the model), **TEST-24** (a fixture holding one distinct value
  cannot tell a set-returning query from its base case), and **TEST-26** (testing the INSERT path
  is not testing the upsert path production uses).
- The spec's §1 "Already settled" — three of the original spike's nine work items are **already
  done in the code** and MUST NOT be redone.

---

## Phase 0 — Falsify or confirm the data source

**Execution Status:** ✅ CLOSED 2026-12-22 — Task 0.1 completed 2026-08-10; Task 0.2 superseded by
Sam's Decision 1.

Phase 0 answers two questions that decide whether the spec's recommendation survives. It writes no
production code and ships no feature. **Its output is evidence for Sam, not an implementation.**

Run it before asking Sam to decide, or alongside; either way its findings go into the spec's
Decision 1 section before that decision is taken.

### Task 0.1: Obtain and check the adjacency edge list

**Execution Status:** ✅ DONE — 2026-08-10, [edge-list findings PR #185](https://github.com/scarson/hangar-bay/pull/185).
Source commit `733e7b1eb6e20f834b2bd6c8dc72cdb1beb92b0b`; merge commit
`793b16f9815882e7844968e7f18a6bb8033723e5`, both reachable from `origin/dev` at the 2026-09-05
status check. The [spec appendix's fetched edge-list findings](../specs/2026-08-10-reward-per-jump-spec.md#phase-0-task-01--the-edge-list-actually-fetched-2026-08-10)
record the measurements, security coverage, and unresolved licensing position. No data was vendored.

**Files:**
- Create: `app/backend/tools/route_graph/` (scratch — nothing here ships in this task)

The spec's §2 rests on a measurement I did not make: that Fuzzwork's
`dump/latest/csv/mapSolarSystemJumps.csv` is a 937 KB, 13,978-row directed edge list, and that a
minimal ID-pair form is ~51 KB gzipped.

**Step 1:** Fetch the file. Record its actual size, row count, and column headers.

**Step 2:** Load it into an adjacency dict and count connected components. **Expected: four** —
main New Eden (~5,228 systems), Pochven (27, gate-isolated), and two Jove pockets (7 and 6). If
the count is not four, STOP and report: either the file is not what the spike measured or the map
has changed, and both invalidate the sizing.

**Step 3:** Establish where per-system security status comes from and record it the same way
(size, row count, and specifically **whether it covers every system id appearing in the edge
list** — a security source with gaps silently reclassifies the missing systems). Candidates, in
the order worth trying: Fuzzwork's `mapSolarSystems.csv` (same dump, so one provenance story
rather than two), the CCP SDE's solar-system dataset, and — only as a last resort —
`GET /universe/systems/{id}`, which is 8,490 calls and was already rejected on those grounds as
the spike's Option C. Both options need this — see the spec's §2, "Option A needs per-system
security data anyway."

**Step 4:** Record the licensing position of whatever source is used, including the absence of one.
The spike explicitly could not find a Fuzzwork license page. **Do NOT vendor anything into the
repository in this task.** Vendoring is a distribution decision and it is Sam's.

**Deliverable:** a findings note appended to the spec's appendix. No commit to `app/backend/src/`.

**Do NOT:** write the BFS yet, add a dependency, or commit the data file.

### Task 0.2: Measure whether the denominator choice actually reorders anything

**Execution Status:** SUPERSEDED 2026-12-22, never run. It measured whether the denominator choice
mattered enough to justify the graph; Sam chose the graph. Nothing below depends on it. What follows
is the task as it stood.

The 2026-09-05 access check found no available Render API key or production database connection
in the process or expected root/backend environment files. A public contract-list request returned
HTTP 200 but lacked coverage metadata and `end_location_system_id`; it did not establish support
for the requested courier filter, the courier population, or runtime `AGGREGATION_REGION_IDS`.
Paginating that changing listing does not satisfy the single-instant snapshot requirement.

**Unblock condition:** obtain a read-only, consistent export of the live courier population across
every runtime-configured `AGGREGATION_REGION_IDS` region, with contract IDs, rewards, both endpoint
system IDs, eligibility fields, extraction time, and the deployed configured region list. Freeze
that population once for both rankings and apply the exclusions in Step 1. The held production
database allow rule `198.37.143.189/32` remains unchanged. No ranking measurements are recorded.

**Files:**
- Create: `app/backend/tools/route_graph/inversion_count.py` (scratch)

The spec argues that ESI's `secure` upper bound matters *because the error is length-correlated
and the metric is a ranking*. That is an argument, not a measurement. This task measures it.

**Step 1:** Take the live courier population for **every region the deployment currently
ingests** (`AGGREGATION_REGION_IDS`), in ONE snapshot taken at a single instant and written to a
file, so both rankings are computed over identical input. Include only couriers with both endpoints
resolvable to systems.

Exclusions, stated so two runs cannot disagree: drop couriers with no `reward` (the ratio is
undefined, not zero), drop same-system couriers (zero jumps, ratio undefined), and drop pairs with
no all-high-sec route — the last is a *finding to report separately*, with its count, not a row to
score. Rank descending by reward-per-jump; break ties by `contract_id` ascending so the ordering is
total.

**Step 2:** Compute reward-per-jump twice — once with ESI's `secure` count, once with the true
shortest all-high-sec count from Task 0.1's graph.

**Step 3:** Report: the number of ranking inversions between the two orderings, the top-10 overlap,
and the maximum single-contract ratio difference.

**Step 4:** State the verdict against a threshold fixed BEFORE the numbers are seen, so the
result cannot be rationalized either way. **If fewer than 10% of ranked pairs are inverted AND the
top-10 overlap is 9 or 10, the spec's recommendation is wrong and Option A wins on simplicity** —
say so, in those words, rather than defending the recommendation. Report the three figures
regardless of which side of the line they fall on. A Phase 0 that cannot overturn the thing it was
written to test is theatre.

The threshold is a judgement call, not a derived constant; it is written down in advance precisely
because a threshold chosen after seeing the data is not a threshold.

**Deliverable:** the numbers, appended to the spec's Decision 1 section.

**After completing Phase 0:**

Review the batch once, from a perspective the individual tasks did not apply. Run further rounds
only while the previous round produced material findings; stop when one produces none. A round run
to reach a count, after findings have stopped, manufactures them — and a manufactured finding is
the same defect as a suppressed one.

---

## Phase 1 — Solar-system map and jump counts

**Execution Status:** ✅ BUILT 2026-12-22 on `claude/courier-reward-per-jump` (`532290a`, `4284ede`);
open as [courier jumps PR #219](https://github.com/scarson/hangar-bay/pull/219), not merged.

Three parts that meet only at a file, so the source can change without touching the rest:

| Part | Lives in | Knows about |
|---|---|---|
| Fetch | `app/backend/tools/route_graph/esi_source.py` | ESI |
| Data file | `app/backend/src/fastapi_app/data/` | nothing but its own format |
| Loader and search | `app/backend/src/fastapi_app/services/route_graph.py` | the file |

### Task 1.1: The data file format, its writer and its loader

**Files:**
- Create: `app/backend/src/fastapi_app/data/README.md` — the format reference and refresh procedure
- Create: `app/backend/tools/route_graph/data_file.py` — the writer
- Create: `app/backend/src/fastapi_app/services/route_graph.py` — the loader
- Test: `app/backend/tools/route_graph/tests/test_data_file.py`,
  `app/backend/src/fastapi_app/tests/services/test_route_graph.py`

`solar_systems.tsv` holds one row per system: id, security status, neighbour ids. Everything that
varies between two runs over the same map (source, source version, time) goes in
`solar_systems.provenance.json`, so regenerating an unchanged map leaves the TSV byte-identical and a
refresh diff shows only what CCP changed. The sidecar also carries the counts, which is how the
loader detects a truncated file, and whether the map is complete.

The loader **never raises into ingestion**. Absent, empty, or unusable data gives an empty map whose
every answer is "unknown", with one log line per process. It refuses, as unusable:

- a partial map (a one-constellation proof run) — it would report real routes as non-existent;
- content whose hash, or counts, disagree with the sidecar;
- a neighbour with no row of its own, which has no security status and would silently fail the
  high-sec test;
- a one-way link, since every stargate in New Eden is paired and the search relies on it.

The writer and loader are deliberately separate implementations, joined by a round-trip test.

### Task 1.2: The two jump counts

**Files:** `services/route_graph.py`, `tests/services/test_route_graph.py`

Breadth-first search over the whole map, and over the systems at or above
`HIGH_SEC_MINIMUM = 0.45`, a named constant. Tests use small hand-built maps, each encoding a real
case: a disconnected component, a high-sec route longer than the shortest, no high-sec route, one
system for both ends (0, not unknown), a system missing from the map (unknown, not 0), and the 0.45
cutoff from both sides. Answers are memoized per unordered pair for the life of the process, because
the map is static; the test counts searches, since equal answers cannot reveal a missing memo
(TEST-25). Neither count passes through Zarzakh, though either may start or end there: see the spec's
[Zarzakh is not a through-route](../specs/2026-08-10-reward-per-jump-spec.md#zarzakh-is-not-a-through-route).
Mutation-verify the search, the cutoff and the memo separately.

### Task 1.3: The ESI crawl

**Files:**
- Create: `app/backend/tools/route_graph/esi_source.py`, `app/backend/tools/route_graph/generate.py`
- Test: `app/backend/tools/route_graph/tests/test_esi_source.py`, `tests/test_generate.py` beside it
- Modify: `app/backend/pyproject.toml` (a `generate-solar-system-map` script), `app/backend/.gitignore`

Requirements, each with a test against a mock transport:

- **Identity.** The User-Agent comes from the `ESI_USER_AGENT` environment variable and nowhere
  else, `src/.env` included. Unset or blank, the script exits before any request.
- **Scope is explicit.** `--all` or `--constellation ID`; no default. A constellation run is marked
  incomplete and cannot be written over the committed file.
- **Polite.** Bounded concurrency. On 420 or 429 it stops: no further request is sent, the resume
  time (`Retry-After`, else `X-Esi-Error-Limit-Reset`) is recorded, and a rerun before then is
  refused.
- **Resumable.** Each answer is appended to a checkpoint as it arrives, and a rerun requests only
  what is missing. A half-written last line is discarded.
- **All or nothing.** The data file is written only from a finished crawl.
- **Deterministic.** Output does not depend on response order.
- **Its own compatibility date**, pinned at `2026-07-21` and deliberately not read from `Settings`:
  the app will move past `2026-11-19`, where these routes no longer exist, and the crawl must not
  follow it.

**Prove it on one constellation only**, under 100 requests, output to a scratch directory. Do NOT run
`--all`.

**Done 2026-12-22** on constellation 20000020 (Kimotoro): 40 requests, 7 systems, 9 links. The loader
refused the result as a partial map, as it should.

---

## Phase 2 — Storage and ingestion

**Execution Status:** ✅ BUILT 2026-12-22 on `claude/courier-reward-per-jump` (`eb8c8a5`);
open as [courier jumps PR #219](https://github.com/scarson/hangar-bay/pull/219), not merged.

### Task 2.1: Schema

**Files:** `models/contracts.py`, one migration, `tests/test_migrations.py`

Two nullable integers on `Contract`, the two counts Decision 3 names:

| Case | `shortest_jumps` | `high_sec_jumps` | Served `jumps` | Served `route_security_tier` |
|---|---|---|---|---|
| An all-high-sec route exists | shortest | shortest all-high-sec | the high-sec count | `high_sec` |
| A route exists, but not in high-sec | shortest | NULL | the shortest count | `crosses_low_sec` |
| No route, an unresolvable endpoint, or no map | NULL | NULL | null | null |

The middle row falls back rather than reporting unknown because a null-sec delivery is a real job
with a real distance; hiding it would be worse than disclosing its tier. The last row folds three
causes together, so UI copy must not name one. A reason field is deferred until a surface needs it.

No third tier for null-sec: that needs the systems on the path, not its length, and a threshold
nobody has chosen.

No index. The figure is sorted on within the courier segment, a few hundred rows, which is how
`reward_per_volume` already works.

**One migration** (DEPLOY-5: confirm `alembic heads` prints one line). Adding a nullable column is a
catalogue change with no table rewrite, but it still takes an exclusive lock, so set `lock_timeout`
(DEPLOY-4). The downgrade drops derived data that the next run rebuilds, so it needs no refusal
guard; say so in the docstring.

### Task 2.2: Stamp the counts during ingestion

**Files:** `services/background_aggregation.py`, `tests/services/test_background_aggregation.py`

`_build_one_contract_row` adds both keys to every row, filled only for couriers: `bulk_upsert` takes
its column set from the first row, so a batch led by a row without them would drop them for all.

**Existing rows need no backfill.** Ingestion re-upserts every listed contract on every run, so live
couriers gain counts on the first run after the map lands. Contracts no longer listed are not shown.
Do not bump `ENRICHMENT_VERSION`: it re-fetches items, which is unrelated.

**NULL overwrites on conflict (SQLA-5).** The counts are a pure function of two system ids, which are
themselves protected by the station read-back, and of the committed map. A NULL therefore means the
answer is now unknown, not that a lookup failed. Do not add them to `NAME_COLUMNS_PRESERVED_ON_NULL`.

**Tests:** each table row above; a same-system courier (0); a non-courier (NULL); a mixed batch led by
a non-courier; a re-sighted courier whose destination changed; a courier stored before the map
existed; and ingestion with no map at all.

---

## Phase 3 — API surface

**Execution Status:** ✅ BUILT 2026-12-22 on `claude/courier-reward-per-jump` (`a0ae5b3`);
open as [courier jumps PR #219](https://github.com/scarson/hangar-bay/pull/219), not merged.

### Task 3.1: Expose the fields and the sorts

**Files:**
- Modify: `app/backend/src/fastapi_app/schemas/contracts.py`
- Modify: `app/backend/src/fastapi_app/services/contract_service.py`
- Test: `app/backend/src/fastapi_app/tests/api/test_contract_filters.py`

**BEFORE starting work:** as Task 1.1.

Add `jumps`, `shortest_jumps`, `reward_per_jump` and `route_security_tier` to the contract response
schema, all optional, and `jumps` and `reward_per_jump` to `SortableContractFields` beside the
existing `reward_per_volume`. The ratio is `reward / jumps`, NULL at zero jumps, computed in SQL for
the sort and once more for the row, exactly as `reward_per_volume` is.

**The NULL-placement decision is the spec's Decision 4(a) and is not the executor's to re-open:**
unknown-jump rows sort **last under ascending and descending alike**. That deliberately breaks sort
symmetry, and it is the point — the alternative puts ~10% of couriers in the "best value" position
under one direction.

**Test:** both directions, asserting the full ordered id list rather than a digest of it (TEST-25 —
every lossy observable admits a wrong implementation that is wrong in exactly the way the digest is
blind to). Include at least one NULL-jump row and assert it is last in **both** directions; a
fixture with NULLs at only one end cannot tell the intended asymmetry from ordinary NULL handling.

Add an HTTP-level test that sends the sort as a real query param (TEST-1 — a filter can work
perfectly at the service layer while being unreachable over HTTP).

**Do NOT commit at the end of this task.** Task 3.2 regenerates the client from this schema
change, and the generated files must land in the SAME commit as the change that caused them.
Tasks 3.1 and 3.2 share one commit boundary, taken at the end of 3.2.

### Task 3.2: Regenerate the client chain

**Files:**
- Modify: `app/frontend/web/openapi.json` (generated)
- Modify: `app/frontend/web/src/lib/api/schema.d.ts` (generated)

Run, in this order, from the stated directories:

```bash
cd app/backend && python -m pdm run export-openapi
```

```bash
cd app/frontend/web && npm run generate:api
```

(`python -m pdm` rather than a bare `pdm` — on this project's Windows setup PDM is reachable only
through the module form, which is also how `python -m pdm run lint` is invoked.)

Commit both regenerated files **in the same commit as the schema change that caused them**. Never
hand-edit either; they are generated and are exempt from the comment rules.

**Commit — this is the single commit for Tasks 3.1 and 3.2 together**, carrying the schema
change, the service change, the tests, and both regenerated files:

`feat(api): expose jumps and reward per jump, sortable`

**After completing Phase 3:** review the batch once, per the rule above.

---

## Phase 4 — Courier tab

**Execution Status:** ✅ BUILT 2026-12-22 on `claude/courier-reward-per-jump` (`06e6dc7`, `e281f77`);
open as [courier jumps PR #219](https://github.com/scarson/hangar-bay/pull/219), not merged.

### Task 4.1: The jumps and ISK/jump cells

**Files:**
- Modify: `app/frontend/web/src/features/contracts/columns.tsx`
- Modify: `app/frontend/web/src/features/contracts/format.ts`
- Test: `app/frontend/web/src/features/contracts/format.test.ts`,
  `app/frontend/web/src/features/contracts/columns.test.ts`

**BEFORE starting work:** as Task 1.1.

The display rules are the spec's Decision 4(b) and are settled: **unknown reads `'—'`, genuinely
zero reads `'0'`**, and reward-per-jump for a zero-jump contract is `'—'` rather than an infinity.
This mirrors `formatVolume`, where `formatVolume(0)` is `'0'` and absent is `'—'`.

**The formatter takes the SERVER's `reward_per_jump`, it does not recompute from reward and
jumps.** Phase 3 exposes the authoritative value and the list sorts on it; a client-side division
can disagree with the column the rows are ordered by, which is the worst kind of disagreement
because it looks like a sorting bug. This mirrors `formatRewardPerVolume`, which consumes the
server-derived figure for the same reason.

```typescript
it('distinguishes a zero-jump route from an unresolvable one', () => {
  expect(formatJumps(0)).toBe('0')
  expect(formatJumps(null)).toBe('—')
})

it('renders no rate where the server derived none', () => {
  // A zero-jump contract has an undefined ratio, so the backend sends null —
  // the frontend must not divide by zero on its own and invent an Infinity.
  expect(formatRewardPerJump(null)).toBe('—')
})
```

An unknown count carries the hint "Jump count unknown", which holds for all three causes in Task
2.1's last row.

**Commit:** `feat(web): render courier jumps and ISK per jump`

### Task 4.2: Per-row security-tier disclosure

**Files:**
- Modify: `app/frontend/web/src/features/contracts/columns.tsx`
- Test: `app/frontend/web/src/features/contracts/components/pages.test.tsx`

**Task 4.1 and Task 4.2 both modify `columns.tsx`. Run them in order, in one agent — do NOT
dispatch them in parallel.**

Per-row disclosure is how F008 §15.2's honesty requirement is met, and it replaces a user-facing
preference picker — **do NOT build a picker.**

The wire values are Task 2.1's two: `'high_sec'` and `'crosses_low_sec'`. Render them as
**"High-sec"** and **"Not all high-sec"** respectively, and render a NULL tier as nothing at all
rather than as a third label — an unresolvable route has no tier to disclose, and inventing
"Unknown" here would put it in the same visual family as a measured one.

**Never label anything "Safe"** — the spike found ESI's `secure` returning routes through 23
low/null systems, and the same word would be a straightforward lie under either data source.
**Do NOT** restyle, reorder, or re-title the existing courier columns while adding these; the tier
is an addition to the row, not a redesign of it.

**Commit:** `feat(web): disclose which security tier each courier route achieved`

### Task 4.3: E2E

**Files:**
- Modify: `app/frontend/web/e2e/fixtures/contracts.ts`
- Create: `app/frontend/web/e2e/reward-per-jump.spec.ts`

Fixture dates MUST be built from the clock (`expiryInDays()` / `daysFromNow()`), never hardcoded —
TEST-17 records a fixture literal that turned `dev` CI red on a calendar boundary, on a branch
whose diff could not explain it. Selectors are role/label only, no CSS or test-ids. Playwright
`retries` stay at **0**.

Every fixture-lane spec MUST intercept `GET /me` (TEST-9), even though this one does not touch
auth.

**BEFORE marking this task complete:**

If any test assertion races, flakes, or fails nondeterministically, the fix is deterministic
synchronization — NOT assertion removal or weakening. If synchronization cannot make the assertion
pass reliably, STOP and raise it. Do not ship a weaker test. Weakened assertions rationalized as
"CI stability fixes" are the exact pattern this rule prevents (TEST-2).

**Commit:** `test(e2e): cover the courier reward-per-jump surface`

**BEFORE marking Phase 4 complete — all five frontend lanes green, from `app/frontend/web`:**

```bash
npx eslint . && npx tsc -b && npm run test && npm run test:future-clock && npm run e2e
```

`routeTree.gen.ts` churns on every build — `git checkout --` it before staging, and never commit
it. Same for `package-lock.json` unless a dependency change is deliberate.

**After completing Phase 4:** review the batch once, per the rule above.

---

## Phase 5 — Full crawl and acceptance

**Execution Status:** ⛔ NEEDS SAM — blocked on a User-Agent contact, which is Sam's to supply. The
commands are in [the notice at the top](#not-user-complete-until-the-full-crawl-is-run).

**Files:**
- Create (by the script): `app/backend/src/fastapi_app/data/solar_systems.tsv` and
  `solar_systems.provenance.json`
- Test: `app/backend/src/fastapi_app/tests/services/test_solar_system_map_acceptance.py`, written in
  Phase 1; it skips with an explicit reason while the file is absent

The expected figures were measured on 2026-08-10 from a different source (see
[the spec's edge-list findings](../specs/2026-08-10-reward-per-jump-spec.md#phase-0-task-01--the-edge-list-actually-fetched-2026-08-10)),
so they are an independent check on the crawl. **If one fails, stop and find out why** before changing
an expectation: CCP does occasionally add stargates, and that is a legitimate reason, but it has to be
the actual one.

---

## Appendix A — what changes if Sam chooses ESI `/route/`

Phases 3–4 are unchanged; they consume stored values and do not care where those came from.
**Phase 2 is NOT unchanged** — Task 2.3's in-process memo is specific to the local-graph option, and
under Option A it is replaced by the durable `system_route_jumps` table below plus an asynchronous
acquisition step, which also changes the interface Task 2.2 calls. Re-read Phase 2 against A.1–A.6
before executing it. Phase 1 is replaced entirely:

- **A.1** — **The POST shape, not the legacy GET.** This project sends
  `X-Compatibility-Date: 2026-07-21` on every ESI request (`core/config.py`), which is above the
  `2025-09-30` cutover, so `GET /route/` already 404s for us. The endpoint is
  `POST /route/{origin_system_id}/{destination_system_id}` with a JSON body
  (`preference: Shorter | Safer | LessSecure`) returning an OBJECT `{"route": [...]}`. The spike's
  "we need a list-shaped helper" note applied to the legacy GET and no longer applies; `_get_esi_object`
  handles an object response. **Never send `security_penalty`** — it is measurably non-monotonic.
- **A.2** — `ESIClient.get_route(origin, destination, preference)` with a long Valkey TTL. The POST
  shape is documented `not-cached` with no ETag, so OUR cache is the only cache; route geography is
  static, which is what makes that safe.
- **A.3** — A `system_route_jumps` table keyed `(origin, destination, preference)`, read back
  before fetching. This is the same durable-cache trick `_select_known_station_systems` already
  plays for stations, and it is what makes steady state cost zero requests.
- **A.4** — **Add `GET /route/` to the ESI drift-monitor manifest.** Non-optional per F008 §15.2:
  without it, the day CCP raises the compatibility floor is the day couriers 404 in production.
- **A.5** — Decision 2 becomes live: handle both the legacy `GET` and the newer `POST` shape, or
  pin below `2025-09-30`. The spec recommends handling both.
- **A.6** — Per-system security data is **still required**, because F008 §15.2 requires "does a
  high-sec route exist?" to be answered from the returned system list rather than from the flag.
  Task 0.1's Step 3 covers this either way.

- **A.7** — ESI's router goes through Zarzakh, which haulers cannot cross (pitfall ESI-8). Its answer
  would have to be checked for system `30100000` and asked again with that system avoided.

Under this option, the stored high-sec count is an **upper bound**, and that must be stated in the
UI copy and in the field's schema description rather than left implicit.

## Appendix B — explicitly out of scope

- **"Jumps from my location."** Permanently out of this line of work per F008 §15.2. The vendored
  graph would make it possible; that is a consequence to note, not a reason to build it.
- **A user-facing route-preference picker.** Demoted to optional refinement by the survey recorded
  in F008 §15.2; per-row disclosure is the mechanism instead.
- **`security_penalty`.** Measurably non-monotonic (0 → 45 jumps, 5–20 → 11, 25+ → 45). Pin to
  default, never expose. Moot under the vendored-graph option.
- **Storing an `insecure` / prefer-low-sec count.** The spec's Decision 3 rejects it: no surface
  asks the question, and a stored column nothing reads drifts out of meaning.

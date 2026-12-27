<!-- ABOUTME: Specifies the approved contract-search and saved-search correctness repairs. -->
<!-- ABOUTME: Tracks implementation, regression evidence, and review gates for the September 5 hunt. -->

# Contract search bug-hunt remediation plan

> **For agentic workers:** Use `superpowers:subagent-driven-development` (recommended) or `superpowers:executing-plans` to implement the checked steps. Every delegated agent MUST use GPT-6 Astra; use high reasoning effort for independent reviews.

**Goal:** Preserve the requested contract view across history, readiness failures and saved-search replay. Explain failed operations. Sort by the displayed headline.

**Architecture:** Keep URL state and fetch-time result metadata separate. Narrow saved creation through a request-only parameter subclass. Preserve stored reads. Compute the existing displayed headline as a SQL sort key before pagination. Keep the public `ship_name` sort parameter.

**Tech Stack:** Python 3.14+, FastAPI, Pydantic, SQLAlchemy async/PostgreSQL; React 19, TanStack Query/Router, TypeScript, Vitest/Testing Library; unchanged PDM/npm dependency locks.

## Living Document Contract

This plan is a living document. Every executing agent MUST update it as
execution progresses, not only at completion.

Where this project has no git repository, every reference below to a SHA,
a branch, or a PR means the nearest durable equivalent the project does
offer (a dated revision, a build identifier, a release tag), and where
none exists the banner states that plainly. An invented SHA is worse than
an absent one: it reads as an anchor and sends the next agent looking for
a commit that never existed.

- **Before any phase claim:** no phase may be claimed while the
  **Plan review** line in Execution Status reads ⬜ NOT RUN. An unreviewed
  plan is not executable. Run the review (`plan-review-cycle`) and let its
  completion flip the line, or — if this plan was legitimately exempted by
  the user — record that at the line as ⏭ SKIPPED with the date, so the
  exemption is visible instead of indistinguishable from an omission. A
  line still reading ⬜ at execution time means the gate was skipped
  silently, which is the one state this record exists to make impossible.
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
  See `/writing-plans-enhanced` §Plan construction requirements for the
  stale-claim reclaim protocol.
- **On phase ship:** the executor MUST update that phase's **Execution
  Status** banner with the shipped commit SHA(s) and date. If a PR is
  open, the PR number and URL MUST appear in the Execution Status table.
  Recorded SHAs stay resolvable because this project merges with
  `--merge` and preserves per-commit history; under a squash-merge
  workflow, record the squashed commit that landed on the default branch
  instead, or the banner points at a SHA no reader can find.
  **The banner ships in its own commit, after the work.** A commit
  cannot contain its own hash, so the banner naming a SHA cannot ride
  in the commit that SHA identifies. Commit the work with a pathspec
  that excludes this plan, read the SHA back from git, then commit the
  banner and table update on top. Amending is not a way out — it
  rewrites the SHA you just recorded. Where the phase ships through a
  PR, **On PR merge** below is a second such update for the same
  reason, and lands after the merge.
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

**Layout invariant.** Only the two one-line headers — **Plan review** and
**Overall** — sit above the status table; the table follows them directly.
Deviations and Discoveries are subsections
*below* it and MUST NOT be placed above it — the table is what a reader
needs in the first screen, and it stops being that the moment a growing
narrative sits on top of it. Entries in both subsections are a one-line
summary plus a pointer to where the detail lives (the affected task, the
file:line); they are not the place to tell the story.

The plan SHOULD reflect reality at the end of every session that touches
it. Anything worth putting in a status report to the user is worth
putting in the plan.

Rationale: `/writing-plans-enhanced` §Plan construction requirements.
Writing at ship time is
cheap; reconstruction by downstream readers is expensive, compounds
across dispatches, and fails silently when state is split across PR
notes and commit messages.

## Execution Status

**Plan review:** ✅ COMPLETED 2026-09-05 — 4 rounds, terminating round independent (cold read, GPT-6 Astra/high); cross-provider review omitted under Sam's Astra-only constraint
**Overall:** 6/6 phases shipped; 0 deferred. Merged into `dev` as `dc1b5d0` on 2026-12-27 ([PR #221](https://github.com/scarson/hangar-bay/pull/221)).

| Phase | Status | Ship SHA(s) | Notes |
| --- | --- | --- | --- |
| 1 — Restore trustworthy fixtures | ✅ SHIPPED 2026-12-27 | `1da22d4` (merged in `dc1b5d0`) | O1 |
| 2 — Keep results attached to their requests | ✅ SHIPPED 2026-12-27 | `75c6b7e` (merged in `dc1b5d0`) | B1, B3 |
| 3 — Validate saved-search boundaries | ✅ SHIPPED 2026-12-27 | `57bfa3f`, `c27fe8c` (merged in `dc1b5d0`) | B2, B6; approved stored-text policy |
| 4 — Explain saved-row operations and criteria | ✅ SHIPPED 2026-12-27 | `62fa209` (merged in `dc1b5d0`) | B4, B5 |
| 5 — Order displayed headlines | ✅ SHIPPED 2026-12-27 | `66767a2`, `c8ed0bb` (merged in `dc1b5d0`) | Approved Name-sort semantics |
| 6 — Verify and integrate | ✅ SHIPPED 2026-12-27 | `dc1b5d0`, [PR #221](https://github.com/scarson/hangar-bay/pull/221) | All findings |

### Deviations

- Execution runs in a Linux container, so `npx vitest run`/`npm run` and `.venv/bin/*` replace the plan's `npm.cmd` and `python -m pdm run` spellings. The commands they invoke are the same.
- The plan's instruction to use one named third-party model for delegated agents does not apply to this execution session. One agent executed the tasks sequentially, with no delegated writers.
- The `superpowers:*` skills are not installed in this environment. Their disciplines (red before green, root-cause debugging, verification before claims) were followed directly.
- The sort measurement uses its own disposable databases rather than the `db_session` fixture, so each corpus is seeded once. It also adds a 60,000-contract ships-only case and a selective type filter to the planned matrix.

### Discoveries

- Source drift since the audited base `d43da7c`: none in `app/backend/src` or `app/frontend/web/src`. Only documentation, the deploy workflow, `pdm.lock`/`pyproject.toml` and the frontend dependency manifests moved (vitest and vite minor versions included).
- Database preflight: satisfied. This worktree has its own disposable PostgreSQL instance that no other process shares, so both `DATABASE_URL_TESTS` and the fixed-name `m4_equiv_check` migration database are exclusively owned and may be dropped.
- The frontend unit suite is sensitive to machine load: the first page render in a test file takes about 450 ms, against a one-second default wait. The base commit fails the same tests under the same load. A longer suite-wide wait is the likely remedy and is left as a separate decision.
- Two guards from Task 2.1 have no test that fails without them: the `!isPlaceholderData` clause and the recheck inside the page-correction updater. The request-identity comparison already covers the reachable cases. Both stay as the second layer the task specifies.
- Leaving a valid page alone while another request's rows are held exposed the pager to a mismatch: `Pagination` in `ContractsPage.tsx` took its page from the URL and its total from the held response, so Back to page 3 briefly read "Page 3 of 1". This work introduced it; before, the page was rewritten to 1 at once. The pager now takes both from the response, as WEB-1 (view shape must follow the rows, not the URL) requires, except when only the page differs. The held total is still right then, so the pager follows the URL and two quick clicks on Next move two pages.
- An independent review found no high- or medium-severity product defects. Its smaller findings are fixed on the branch: `cd00fe4` (pager), `46e4bcc` and `a2d6696` (row failures), `214c32f` (save form), `f70e411` (keyboard focus), `3512718` (320 px layout) and `f1175b5` (filter limits), with missing guard tests in `db08f89` and `e3ad944`. Details are in the [verification note](../bug-hunts/2026-09-05-contract-search-remediation-verification.md).
- Outside this work, `search_id` in `api/saved_searches.py` and `item_id` in `api/watchlist.py` accept integers wider than their columns and return a server error.
- Focus also falls to the page body when a saved-search form closes by success or Cancel, and when a deleted row disappears. Left as found.

## Sources and approved scope

The [consolidated findings and test-gap analysis](../bug-hunts/2026-09-05-contract-search-consolidated.md) is the source specification. Sam explicitly approved both stored-text compatibility and displayed-headline sorting on September 5, 2026. Implement all six confirmed findings and the fixture repair O1. The fixture repair is included under Sam's delegated choice of scope. No confirmed finding is deferred. The [boundary investigation](../bug-hunts/2026-09-05-contract-search-boundary-planning.md) and [headline SQL investigation](../bug-hunts/2026-09-05-contract-search-sort-planning.md) explain source mechanisms and selected approaches. Their proposed runtime checks remain to be executed.

Audited production base: `d43da7c9313de7ce19aa9de21242b07949da4364`. Reports landed in `74667ca` and `2d19d06`. Recheck source drift against freshly fetched `origin/dev` before implementation, following [repository git and merge authority](../git-strategy.md). Concurrent project work owns other branches and the root checkout. Coordinate before any merge or root-dev update. Keep the unrelated root `.codex/config.toml` untouched. Continue in this isolated worktree or a dedicated `.claude/worktrees/` worktree. Never commit on local `dev`.

Use one implementation branch/PR with the phase order below. Several phases touch `ContractsPage`, its tests, or saved-search UI. Do not dispatch simultaneous writers to those files. Record a completed task in branch notes. A phase remains IN PROGRESS until its commits are integrated. Later phases can start after their task dependencies pass while the preceding phase's branch is observably live. Mark SHIPPED only when its commits are reachable on `origin/dev`. Then record the merge and banner in a subsequent documentation commit. The eventual implementation PR is **Review — public API validation and contract ordering semantics**. Sam retains merge authority even though the design is approved.

## Global execution constraints

- Preserve existing search predicates, segment counts, pagination partitioning, title/primary-label output, saved-price ceiling `1e15`, finite-number checks, ownership/authentication, count-cap concurrency policy and the three-character omission policy. Only the explicitly described validation, feedback, readiness, history and ordering behavior changes.
- Do not truncate stored/input text. Do not migrate/delete existing rows. Do not add a criteria-editing API. Do not loosen price limits. Do not add dependencies. Do not hand-edit generated API/router files. New files require two ABOUTME header comments. Preserve comments unless their described behavior becomes false. Match surrounding formatting. Avoid repo-wide `pdm run format` (ENV-7).
- Read [implementation pitfalls](../pitfalls/implementation-pitfalls.md) and [testing pitfalls](../pitfalls/testing-pitfalls.md). For every production task, invoke `superpowers:test-driven-development`. Write intended-behavior tests. Run them. Observe the relevant assertion failure. Implement minimally. Then rerun green. Import/configuration failures are not TDD evidence. O1 is test-only and follows its own warning-reproduction check.
- Use actual application hooks/components/router. Stub only HTTP at the existing fetch seam (TEST-5). Backend tests use real PostgreSQL. Add no E2E mocks. Keep unexpected output visible. Fix races with deterministic synchronization (TEST-2). Never weaken assertions to fix races. Do not copy the archived audit probes into regression tests unchanged: they intentionally assert defects.
- Before marking each task complete, review its tests against the testing pitfalls. Run the listed checks. Inspect stdout/stderr. Commit exact paths with a Conventional Commit before marking the task complete. Record red/green evidence and any deviation in this plan. For each completed phase, review the batch once from a perspective its individual tasks did not apply. Run further rounds only while material findings continue. Stop after a clean round.

### Runtime and database preflight

Run commands from the cwd named for each lane: `app/frontend/web` for npm and `app/backend` for Python/PDM. On this Windows host, `npm.cmd` works. The available PDM invocation is `python -m pdm`. Frontend dependencies were installed from the unchanged lockfile. Backend SQLAlchemy/asyncpg/pytest were absent during planning. Discover existing configured runtimes before installation. Any necessary restoration must use trusted repository manifests/locks and [external-resource safety](../security/external-resource-safety.md). Do not invent package or registry coordinates.

The backend fixture in `src/fastapi_app/tests/conftest.py` **drops/recreates all tables** in `DATABASE_URL_TESTS`. Its full-suite migration fixture also connects to the same server's `postgres` database and forcibly drops/recreates the fixed-name `m4_equiv_check` database. Before any backend test or measurement, verify that its database targets are disposable and distinct from application/production data. Serialize all processes sharing the primary target. Before the full suite, verify disposal authority for `m4_equiv_check`. Also verify exclusive access to that PostgreSQL server's migration-test target. Different `DATABASE_URL_TESTS` names do not isolate concurrent full-suite runs. Use an isolated disposable PostgreSQL instance when exclusivity cannot otherwise be established. If the applicable targets cannot be verified, stop the backend lane. Record the unmet gate. Continue independent frontend work. Do not start the application ingestion lifespan as a way to run tests. Never print credential values. Never copy them into tracked files. Follow ENV-8 and TEST-10/TEST-23.

## Phase 1 — Restore trustworthy fixtures

**Execution Status:** ✅ SHIPPED 2026-12-27 — claimed 2026-12-22T14:21:43Z on `claude/contract-search-remediation`. Tasks complete in `1da22d4`; merged into `dev` as `dc1b5d0`.

**Evidence:** before the change, the two files passed 149 tests with six `Query data cannot be undefined` stderr warnings. After it they pass 149 tests with no stderr. No behavioral assertion changed.

### Task 1.1 — Give authenticated component tests real response shapes

**Source:** O1 — unread-count warnings in six passing tests. **Depends on:** none. **Produces:** a clean account-adjacent frontend test baseline.

**Modify:** `app/frontend/web/src/features/watchlists/components/WatchButton.test.tsx`, `app/frontend/web/src/features/contracts/components/pages.test.tsx`. **Read:** `src/features/notifications/hooks/useNotifications.ts` (exports `useUnreadCount`), `src/test/http.ts`, and the notification responder in `SavedSearchesPage.test.tsx` (all frontend-relative).

- [x] Read testing pitfalls §1/§7 and TEST-5/TEST-8. Run `npm.cmd test -- src/features/watchlists/components/WatchButton.test.tsx src/features/contracts/components/pages.test.tsx --reporter=dot`. Reproduce the six `Query data cannot be undefined` warnings before editing.
- [x] In the three authenticated watch-button tests and three detail watch-button gate tests, route notification requests before their broad contract response. Use the actual notification envelope. Preserve the endpoint/method assertions and all existing behavioral assertions:

```ts
if (new URL(url).pathname === '/api/v1/me/notifications/') {
  return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
}
```

- [x] Keep unexpected endpoints visible. Do not install a global console suppression. Do not change production notification logic. Rerun both files. Require no unexpected stderr. Review against testing pitfalls before completion.
- [x] Commit: `test(web): preserve watch-button assertions with valid notification fixtures`.

## Phase 2 — Keep results attached to their requests

**Execution Status:** ✅ SHIPPED 2026-12-27 — claimed 2026-12-22T14:22:11Z on `claude/contract-search-remediation`. Tasks complete in `75c6b7e`; merged into `dev` as `dc1b5d0`.

**Evidence:** red first on intended assertions: Back settled on page 1 instead of 3; a held item-exchange page rewrote an auction page 3 to 1; the failed taxonomy refresh left the controls open and captured `itemSurfaceReady: true`. Green: 400 tests over the contracts and watchlist features with clean output. Mutation checks: comparing raw URL state instead of the request breaks both shared-cache cases, dropping the identity check breaks the debounce case, and dropping `isSuccess` breaks the readiness case. The `isPlaceholderData` clause and the updater recheck survive their own mutations. They are retained as the plan's defense in depth, not as independently tested behavior. The existing transient-redirect test now gives its page-9 envelope a distinct total, because the held page-1 rows no longer trigger the redirect and shared its old synchronization text.

### Task 2.1 — Protect page correction and readiness transitions

**Source:** B1 and B3. **Depends on:** Task 1.1. **Produces:** shared `isItemSurfaceReady` predicate and response-owned page correction. No API changes.

**Modify:** `app/frontend/web/src/features/contracts/hooks/useTaxonomy.ts`, `hooks/useContracts.ts`, `components/ContractsPage.tsx`, `hooks/hooks.test.tsx`, `components/pages.test.tsx` (the last four paths share the contracts feature prefix).

- [x] Invoke TDD. Read both pitfalls, especially WEB-1, TEST-2/5/7/8/25/29/30. Write intended-behavior tests in the existing real router/hook harness. Use the [runtime observation source](../bug-hunts/2026-09-05-contract-search-runtime-observations.tsx.txt) as fixture evidence, with expected outcomes corrected.
- [x] Back regression: serve Tristan with total 200 and Rifter with total 10, reflecting requested page in each row label. Start `/contracts?search=Tristan&page=3`. Click Next. Enter Rifter. Await its page 1. Then go Back. Assert final full URL search and visible `Tristan page 3`, never page 1. Separately hold placeholder responses between different populations. Assert no clamp before matching data. Seed an out-of-range cached result for `Rifter`. Then navigate to the same page with raw ` Rifter `. After debounce, the shared cached response must still permit valid correction. Cover two different sub-three-character terms that both serialize to absent search. Preserve existing genuine invalid-page and zero-total behavior.

```ts
act(() => router.history.back())
await screen.findByText('Tristan page 3')
expect(router.state.location.search).toMatchObject({ search: 'Tristan', page: 3 })
```

- [x] Readiness regression: complete taxonomy -> begin ordinary held refetch -> failure with retained complete data -> changed `min_me` -> replacement rows -> successful complete recovery. During the ordinary refetch, the live gate remains open. After error, the controls close. Later rows capture false readiness. Held rows retain their own fetch-time warning state until replaced. Assert cache status, returned metadata, actual warning and control behavior. Call count alone is insufficient. Keep cold failure/timeout and partial/complete tests.
- [x] Run `npm.cmd test -- src/features/contracts/hooks/hooks.test.tsx src/features/contracts/components/pages.test.tsx --reporter=dot` and capture failures in intended assertions.
- [x] Share readiness in `useTaxonomy.ts`. Both `useItemSurfaceReady` and `useContracts` consume it:

```ts
export function isItemSurfaceReady(
  taxonomy: Pick<ReturnType<typeof useTaxonomy>, 'isSuccess' | 'data'>,
): boolean {
  return taxonomy.isSuccess && taxonomy.data?.coverage === 'complete'
}
```

- [x] Keep readiness in the query key and fetch-time metadata. Keep cold readiness gating. In `ContractsPage`, compare canonical API-query identity using `hashKey` from `@tanstack/react-query` and existing `toApiQuery`. Raw text can differ while sharing the same cached request. Keep `sameSearch` unchanged for debounce state equality. Exclude placeholder responses. Recheck canonical identity inside the updater:

```ts
const sameRequest = (a: ContractSearch, b: ContractSearch) =>
  hashKey([toApiQuery(a)]) === hashKey([toApiQuery(b)])
const pageOutOfRange = data !== undefined && !isPlaceholderData && sameRequest(data.countsSearch, search)
  && data.total > 0 && search.page > pageCount
// Inside the guarded effect, with data included in the dependency list:
navigate({
  search: (prev) => sameRequest(data.countsSearch, prev)
    ? { ...prev, page: pageCount }
    : prev,
  replace: true,
})
```

- [x] Define the pure `sameRequest` helper outside the component. Read `isPlaceholderData` from the existing query result. Narrow `data` explicitly before the callback for TypeScript. Preserve response size fallback and the transient correction loading branch. An `isPlaceholderData` check alone does not cover the settled query held during debounce. Canonical identity alone does not exclude held data during a readiness-key transition.
- [x] Rerun targeted tests and `npm.cmd run lint`. Use deferred responses/fake-timer advancement with settled React work if a test races. Never remove/relax the URL assertion. Never remove/relax the metadata or warning assertion. Review pitfalls before completion. Commit `fix(web): preserve requested pages and readiness after refresh errors`.

## Phase 3 — Validate saved-search boundaries

**Execution Status:** ✅ SHIPPED 2026-12-27 — claimed 2026-12-22T14:28:31Z on `claude/contract-search-remediation`. Tasks complete in `57bfa3f`, `c27fe8c`; merged into `dev` as `dc1b5d0`.

**Evidence:** Task 3.1 red: creation returned 201 for 101 ASCII, 101 astral and 101-with-padding text, and the OpenAPI creation reference still pointed at the stored model (7 failures). Green: 113 tests over the three API files, and the generated diff contains only the creation/read split. The stored-row test (GET, rename and delete of a 101-character row) passed before and after, since it guards the approved compatibility decision. Task 3.2 red: 33 failures on missing guidance, missing guards and UTF-16 counting. The pure helper table could only fail as an absent export. Green: 439 tests over the contracts and saved-search features, lint and build. Six mutations (query-function guard, `enabled` gate, effective-text check, stale-data suppression, submit guard, UTF-16 length) are each caught. The `enabled` mutation survived at first, so the hook test now also asserts that invalid text never becomes a failed request.

### Task 3.1 — Bound creation while preserving stored reads

**Source:** B2 and approved stored-text compatibility. **Depends on:** database preflight; Task 2.1 before this phase is integrated. **Produces:** `SavedSearchCreateParameters` in OpenAPI. Stored `SavedSearchParameters` remains permissive.

**Modify:** `app/backend/src/fastapi_app/schemas/account.py`, `tests/api/test_account_schemas.py`, `tests/api/test_saved_searches.py`, `tests/api/test_contracts.py` (tests are under `app/backend/src/fastapi_app/`). **Regenerate:** `app/frontend/web/openapi.json`, `app/frontend/web/src/lib/api/schema.d.ts`.

- [x] Invoke TDD. Read FASTAPI-3, TEST-1/10/18/23/27 and boundary/error-output guidance. Add schema and HTTP tests for 100 accepted/101 rejected search code points, two/three astral-character minimum, 100/101 astral-character maximum, absent text, extra-key rejection and existing `1e15` price limits. Pin raw backend validation without server trimming. Add browse Unicode HTTP checks alongside existing ASCII tests.
- [x] Through real POST, assert the nested `search_parameters.search` 422 location for rejected input. Assert that rejected input causes no saved-row write. Directly seed one 101-character saved ORM row and an ordinary sibling to represent already-stored data. GET returns both. Rename returns unchanged long parameters. Delete succeeds. Do not use the narrowed create model to arrange that preservation fixture.
- [x] Test `app.openapi()` creation and response schema references. Assert that the request nested string has `maxLength: 100`. Assert that the response nested string has no maximum. Assert that both forbid extras. Inspect the string member of `anyOf`.
- [x] Run `python -m pdm run pytest src/fastapi_app/tests/api/test_account_schemas.py src/fastapi_app/tests/api/test_saved_searches.py src/fastapi_app/tests/api/test_contracts.py -q`. Record actual validation/HTTP failures. Then implement only:

```python
class SavedSearchCreateParameters(SavedSearchParameters):
    search: Optional[str] = Field(default=None, min_length=3, max_length=100)


# Within SavedSearchCreate, retaining every other existing field/validator:
search_parameters: SavedSearchCreateParameters
```

- [x] Keep GET/POST/PUT response models on `SavedSearchParameters`. No database migration or service rewrite is needed. Rerun the targeted backend tests. Regenerate using `python -m pdm run export-openapi` from backend, then `npm.cmd run generate:api` from frontend. Inspect the generated diff for creation/read separation. Never patch generated files manually.
- [x] Review tests against pitfalls. Commit `fix(api): bound saved creation and preserve stored search reads`.

### Task 3.2 — Explain invalid text and save restrictions before dispatch

**Source:** B2 and B6. **Depends on:** Tasks 2.1 and 3.1. **Consumes:** request schema `SavedSearchCreateParameters`, canonical API-query comparison and readiness metadata. **Produces:** `searchText(value)` and actionable saved-create feedback. `useContracts` retains its query fields. It adds `searchError: string | undefined` for live input and `isSearchBlocked: boolean` for either live/effective invalid text.

**Modify:** frontend `src/features/contracts/filters.ts`, `filters.test.ts`, `hooks/useContracts.ts`, `hooks/hooks.test.tsx`, `components/FilterRail.tsx`, `components/filter-controls.test.tsx`, `components/ContractsPage.tsx`, `components/pages.test.tsx`; `src/features/saved-searches/components/SaveSearchControl.tsx`, its `.test.tsx`, `components/SavedSearchesPage.test.tsx`, `hooks/useSavedSearches.ts`, its `.test.tsx`. **Read:** API `extractDetail`/`raiseApiError` and Input prop forwarding. Do not change the global API error contract.

- [x] Invoke TDD. Read WEB-1, FASTAPI-3, TEST-1/2/5/25/30 and Unicode/boundary/error-path guidance. Add pure tests for raw URL preservation, trimming, absent/blank/two/three code points, 100/101 ASCII and astral code points, combining characters and padded 100-character text. Count code points, not UTF-16 units/graphemes. Preserve existing ECMAScript trim. Do not normalize Unicode. Do not impose an HTML `maxLength`.
- [x] Add real router tests: cold overlong URL; warm valid rows -> overlong paste -> correction; correction while the debounced effective text is still invalid; non-text changes and manual hook refetch while invalid; Apply of a stored overlong row with other criteria preserved. Explicitly finish debounce/readiness work before asserting absence of a list request. On invalid state, assert no list request. Assert no stale rows/counts/pagination/status. Assert no generic Retry. Assert no permanent skeleton. Assert a visible correction message even when mobile filters are collapsed. Correction restores normal rows and payload.
- [x] Add save tests for each price bound at `1e15` and `1000000000000001`, invalid text, disabled Save plus direct form submission, retained name and recovery. Browsing above the saved ceiling remains allowed. Add hook/form tests for count-limit 400 with detail, duplicate 409, 422 validation arrays for both a 101-character saved-search name and unsupported criteria, malformed error body, 500, network failure, 401 auth invalidation and success-only saved-list invalidation. Unknown 422 guidance must cover the name and criteria. It must not falsely diagnose a price limit. Retain the name so it can be corrected.
- [x] Run `npm.cmd test -- src/features/contracts/filters.test.ts src/features/contracts/hooks/hooks.test.tsx src/features/contracts/components/filter-controls.test.tsx src/features/contracts/components/pages.test.tsx src/features/saved-searches --reporter=dot`. Capture the relevant failing assertions before implementing.
- [x] Export this helper from `filters.ts` beside the bounds. Both serializers consume its `text`. Overlong text remains identifiable. It is never silently omitted. Keep the serializer safe during render:

```ts
export const MAX_SEARCH_LENGTH = 100
export function searchText(value: string | undefined): {
  text: string | undefined; error: string | undefined
} {
  const text = value?.trim()
  const length = text === undefined ? 0 : Array.from(text).length
  return {
    text: length < MIN_SEARCH_LENGTH ? undefined : text,
    error: length > MAX_SEARCH_LENGTH ? 'Search must be 100 characters or fewer.' : undefined,
  }
}
```

- [x] In `useContracts`, validate live and effective text. Require both to be valid in `enabled`. Repeat the validation guard immediately before `api.GET` in `queryFn` because manual `refetch` bypasses `enabled`. Return the query fields. Also return `searchError` from live validation and `isSearchBlocked` from either validation. Preserve Task 2.1's captured metadata and query key. Throw a normal validation Error before transport if manually invoked while invalid. UI validation has priority over the query error.
- [x] `ContractsPage` renders `searchError` first. Next, it renders a loading state when `isSearchBlocked` remains true after correction. Ordinary query pending/error/data branches follow. Throughout `isSearchBlocked`, hide stale response-derived rows, counts, segments, stamps, warnings and live-region text. Disable page correction throughout `isSearchBlocked`. Associate the input using `aria-invalid`/`aria-describedby`. Provide a results-area message outside the collapsed FilterRail. Provide a way to reveal the field. Keep raw text and other criteria in the URL. Existing Saved Searches Apply navigation requires no persistence rewrite.
- [x] `SaveSearchControl` uses `SavedSearchCreate['search_parameters']` for the outgoing serializer type. It uses `searchText` for text. Compute local save error from invalid text or either non-finite/negative/above-`1e15` price. Render which bound needs correction. Disable submit. Repeat the guard in `submit` before serialization/mutation. Preserve the entered name while criteria are corrected. Reset stale server feedback on a fresh attempt or cancellation.
- [x] In the create hook, destructure parsed `error`. Pass `extractDetail(error)` into existing `raiseApiError`. Keep shared `extractDetail` intentionally string-only. In the form, map server 400 count detail to “Remove a saved search before saving another”. Preserve 409 conflict wording. Map 422 to “The search name or criteria are invalid. Use a name of 100 characters or fewer, review the criteria, and save again”. Other failures keep retry guidance. Do not dump validation arrays. Do not dump user input. Local validation supplies specific text/min/max-price guidance. The fallback also covers server rejection of an overlong saved-search name.
- [x] Rerun targeted tests. Run `npm.cmd run lint` and `npm.cmd run build`. Inspect generated code for only intended output. Use deterministic timer/response fences rather than weaker assertions. Review pitfalls. Commit `fix(web): validate search boundaries and explain save restrictions`.

## Phase 4 — Explain saved-row operations and criteria

**Execution Status:** ✅ SHIPPED 2026-12-27 — claimed 2026-12-22T14:39:07Z on `claude/contract-search-remediation`. Tasks complete in `62fa209`; merged into `dev` as `dc1b5d0`.

**Evidence:** red: 20 failures, all on a missing row alert or a missing summary fragment. The expired-session, true, null and absent cases passed before the change and guard existing behavior. Green: 74 saved-search tests including an axe pass over a failed rename, plus lint and typecheck. Mutation checks: resetting an in-flight delete, or not clearing a rename failure, is caught. Beyond the listed conflict and retry text, a 404 says the row is gone and a 422 states the name limit, because retrying cannot fix either.

### Task 4.1 — Render row failures and active summary restrictions

**Source:** B4 and B5. **Depends on:** Task 3.2 (shared saved-page tests). **Produces:** accessible row recovery without API changes.

**Modify:** `app/frontend/web/src/features/saved-searches/components/SavedSearchesPage.tsx`, `SavedSearchesPage.test.tsx`, `SavedSearchesPage.a11y.test.tsx` in the same directory. **Read:** `useSavedSearches.ts` error/invalidation behavior and existing `ApiError`.

- [x] Invoke TDD. Read TEST-2/5/7/8 and error/negative-property guidance. Real-row tests must cover rename 409, generic/network rename error, failed deletion, preserved row/input, error isolation between two rows, cancellation, fresh attempt and successful recovery. Preserve delete confirmation/blur/five-second disarm and pending protection. Include failure after disarm so the error remains visible outside the confirmation-only button branch. Auth expiration continues through existing hooks.
- [x] Pure summary tests cover each of the five contract types and multiple types. They also cover explicit `is_bpc:true`, false and absence. Expected examples include `Types: courier, auction` and `Excludes blueprint copies`. A false value must not imply originals only. Preserve ranges, taxonomy/region compactness and default sorting for partial stored blobs.
- [x] Run `npm.cmd test -- src/features/saved-searches/components/SavedSearchesPage.test.tsx src/features/saved-searches/components/SavedSearchesPage.a11y.test.tsx --reporter=dot` and observe relevant failing assertions.
- [x] Render row-scoped `role="alert"` errors with actionable rename conflict/delete retry text. Read the actual mutation error. Keep the entered name. Retain the failed-delete row. Permit retry. Clear the relevant mutation error with `reset()` on fresh interaction/attempt, cancel or success. Keep error output outside markup hidden by rename/delete mode. Do not confuse list query failure with mutation failure.
- [x] Add the local summary fragments without changing saved data or Apply:

```ts
if (p.contract_type?.length) {
  parts.push(`Types: ${p.contract_type.map(type => type.replaceAll('_', ' ')).join(', ')}`)
}
if (p.is_bpc === true) parts.push('BPC only')
else if (p.is_bpc === false) parts.push('Excludes blueprint copies')
```

- [x] Rerun targeted tests and accessibility cases. Inspect errors and retained state. Review pitfalls. Then commit `fix(web): explain saved-row failures and active restrictions`.

## Phase 5 — Order displayed headlines

**Execution Status:** ✅ SHIPPED 2026-12-27 — claimed 2026-12-22T14:42:05Z on `claude/contract-search-remediation`. Tasks complete in `66767a2`, `c8ed0bb`; merged into `dev` as `dc1b5d0`.

**Evidence:** red: 24 failures in the API filter file, every one on returned order apart from the nullable-sort exhaustiveness check that pins Name's departure from that set. Green: 202 tests over the service, filter and contract API files, executed on PostgreSQL (grouped query included), plus lint. Mutations are each caught: requested items admitted, empty names admitted, ship priority dropped, title trimmed of spaces only, and the ID tiebreak removed on either path. Measured cost is in the [headline sort measurement](../bug-hunts/2026-09-05-contract-search-sort-performance.md): unfiltered Name sort is faster; a type filter matching half the corpus makes the page query 35 to 143 ms slower at 10,000 contracts, which is listed for Sam's review.

### Task 5.1 — Use the displayed label before pagination

**Source:** approved Name-sort decision in the consolidated report. **Depends on:** database preflight and earlier phases before integration. **Produces:** one non-null contract-level SQL key for both sort directions. Public sort spelling and displayed labels stay unchanged.

**Modify:** `app/backend/src/fastapi_app/services/contract_service.py`, `tests/services/test_contract_service.py`, `tests/api/test_contract_filters.py` (tests under the same `fastapi_app` directory). **Temporary measurement file:** `app/backend/src/fastapi_app/tests/services/test_contract_sort_performance.py`, created only for the measurement step and archived outside the regression suite afterward. **Archive:** `docs/bug-hunts/2026-09-05-contract-search-sort-performance.md` and exact diagnostic source beside it, created by this task.

- [x] Invoke TDD. Read SQLA-1/3, WEB-1, TEST-1/2/3/4/12/18/23/25/27 and the complete [headline SQL design and fixture expectations](../bug-hunts/2026-09-05-contract-search-sort-planning.md). Its SQLAlchemy expression is the selected implementation, with runtime PostgreSQL validation required.
- [x] Add `test_primary_label_sort_key_matches_displayed_headline` with literal labels. Compare real DB key results to unchanged `_primary_label`. Cover named offered ship priority, record-order versus lexical-order conflict, requested distractors, missing/empty/whitespace names, category string versus ID disagreement, title fallback, every courier destination branch, loan/unknown and large valid IDs. Batch all 29 Python whitespace characters and non-whitespace U+200B/U+FEFF in `test_primary_label_sort_key_matches_python_title_whitespace`. Assert bound btrim output matches literal labels/Python stripping. Do not normalize item/destination names.
- [x] Add API `test_name_sort_uses_displayed_headlines`, `test_name_sort_paginates_equal_headlines_in_both_directions`, `test_name_sort_orders_fallbacks_with_named_items`, and `test_name_sort_preserves_database_collation`. Exercise Name alone and search/type-triggered joined pagination, requested/module matching rows that differ from offered headlines, both directions, ID-ascending equal-key ties, at least two pages, full ID partition, totals and segment counts. Use literal ASCII expectations. For locale-sensitive labels, compare with PostgreSQL ordering an independently declared literal reference relation. Do not use Python sorting or the production key for that comparison.
- [x] Update the two deliberate conflicting test groups specified in the planning evidence. Replace `test_ship_name_sorts_both_ways_and_leaves_item_less_contracts_last` with headline expectations. Retain volume checks. Remove `ship_name` from `ITEM_BEARING_JOINED_SORTS`' nullable matrix. Add a separate headline ordering test on that same corpus. Preserve nullable-sort exhaustiveness and all other sort cases. Name the replacement tests with `name_sort` for focused selection.
- [x] Preserve `test_a_page_past_the_end_of_the_joined_path_loads_from_an_empty_id_list` in `tests/api/test_contract_filters.py`: include `type_ids=587` alongside its Name sort so both seeded contracts still match and the request still requires joined-ID pagination. Retain its empty-items, total and requested-page assertions. Update the test and `_paged_contract` docstrings' join-trigger explanations, which become false when Name alone no longer requires the join. Preserve the helper's shared-timestamp rationale. Follow TEST-25: a passing empty-page assertion on the simple path does not cover an empty joined ID list.
- [x] Establish TDD red through the API expectations first: `python -m pdm run pytest src/fastapi_app/tests/api/test_contract_filters.py -k name_sort -q`. Those tests use existing interfaces. They must fail on returned ordering. An import failure for the proposed helper does not qualify. Then add the helper/parity tests as the implementation proceeds. Run the service/filter files with `-k "primary_label_sort_key or name_sort"` for green. Establish the baseline performance measurements described in the measurement step before the production change.
- [x] Implement `_primary_label_sort_key` exactly from the selected SQL design. Explicitly alias offered named items. Order by category `ship` priority then record ID. Correlate only to Contract. Coalesce to Python-equivalent trimmed title, courier text, contract ID fallback. Bind the explicit 29-character whitespace set. Test it independently. Map `ship_name` to this expression. Remove it from nullable sorts and join triggers. Preserve filter-induced joins. In grouped-ID pagination, order the contract-level key directly. Do not wrap it in per-joined-item min/max. Keep min/max for every other joined sort. Keep ascending ID ties unchanged. Keep page-only entity loading.
- [x] Verify grouped SQL by execution on PostgreSQL, including correlated subquery functional dependency. Compilation alone is insufficient. Keep display helpers unchanged. Preserve database collation. Add no migration/index/schema change based on speculation.
- [x] Run the bounded baseline/candidate diagnostic from the planning evidence: disposable corpora of 1,000 and 10,000 contracts with 1/8/32-item fanout, both directions/pages/filter paths, five post-warmup samples, unchanged date sort control. Capture real page/count queries with their bind parameters, `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`, and service times with a session-local timeout. Do not perform test DDL on a live snapshot. Investigate full item-table scans per parent, headline subplans multiplied by joined fanout, material slowdowns or timeouts before proceeding. Archive exact measured results and diagnostic source. Report synthetic evidence's limits rather than inventing a performance pass threshold. Broader indexes or architecture require Sam's decision if measurements demand them.
- [x] Rerun the three service/filter/contract API files. Inspect clean output and preservation checks. Review pitfalls. Then commit `fix(api): order contracts by their displayed headlines`. Commit the measurement evidence separately if needed. Do not leave temporary measurement tests in normal discovery.

## Phase 6 — Verify and integrate

**Execution Status:** ✅ SHIPPED 2026-12-27 — claimed 2026-12-22T14:56:07Z on `claude/contract-search-remediation`. Verification is complete. Merged into `dev` as `dc1b5d0`.

**Evidence:** the [verification record](../bug-hunts/2026-09-05-contract-search-remediation-verification.md) holds every command and result. Backend 878 passed. Frontend 584 passed, and again on the future clock, with two workers. Playwright fixture lane 146 passed. A 21-check browser trace against the real API and database passed. With default workers on a loaded machine the frontend suite fails intermittently, as the base commit also does.

The last two items are open. The status and report updates in the fifth are made; the push, PR and CI wait belong to the coordinating session, and Sam merges.

### Task 6.1 — Prove the composed flow and prepare the Review PR

**Source:** B1–B6, O1 and approved Name ordering. **Depends on:** Tasks 1.1–5.1. **Files:** this plan, consolidated report and an execution evidence note `docs/bug-hunts/2026-09-05-contract-search-remediation-verification.md` (created here); source edits only if a verified in-scope failure requires correction through TDD.

- [x] Read both pitfalls. Invoke `superpowers:verification-before-completion`. Confirm each finding has intended-behavior red/green evidence. For any timing-dependent assertion that flakes, use deterministic synchronization. If that cannot make the original assertion reliable, stop and raise.
- [x] From frontend run `npm.cmd test -- --reporter=dot`, `npm.cmd run test:future-clock`, `npm.cmd run lint`, and `npm.cmd run build`. Require no unexpected stderr. Require no assertion weakening. After the full-suite database preflight covers both `DATABASE_URL_TESTS` and exclusive disposable `m4_equiv_check`, run backend `python -m pdm run lint`, `python -m pdm run pytest`, and the schema export. Run frontend API generation again. Verify no unexplained generated diff. Compare skips and warnings with recorded expectations. Missing database checks remain a failed completion gate.
- [x] Trace the real UI/API path for search correction, Back, saved creation/Apply/rename/delete and ascending/descending Name sorting on an already-authorized disposable environment. Use real APIs/data for any E2E verification. Add no new network-intercept E2E fixtures. Preserve backend HTTP and real-router tests as automated evidence. Record exactly what ran and any unavailable manual/E2E surface. Do not describe source inspection as browser execution.
- [x] Review the combined diff once for URL/request ownership, stored response permissiveness, notification fixture shapes and unchanged count/filter domains. Run further review only while material findings remain. Ensure no temporary probes, credential files, dependency changes or unrelated work entered the diff.
- [ ] Update this plan and consolidated report with verification and unresolved concerns. Commit exact paths. Create a PR to `dev` with `## Merge classification` set to `Review — public API validation and contract ordering semantics`. Include concrete behavior and test evidence. Coordinate concurrent project work before merge/root operations. Wait for CI through a dedicated monitoring tool. Sam merges this Review PR. Do not use `--auto` as a gate, squash, or rebase-merge.
- [ ] After an authorized merge, verify actual reachable commits. Update phase banners/status and merge references in their own documentation commit. Report DONE only for executed and verified work. Report environmental or performance gaps explicitly if they remain.

## Execution recommendation

Use fresh GPT-6 Astra agents sequentially under subagent-driven development, with review after each task. The plan is self-contained for a fresh implementation context. Shared frontend files and the read/write schema dependency make concurrent writers wasteful. A separate task using executing-plans is suitable if Sam wants independent scheduling. Parallel agents are useful only for read-only review or a carefully isolated SQL investigation. The present bug-hunt cycle produces this reviewed plan. Implementation status remains NOT STARTED until execution begins.

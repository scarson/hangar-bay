<!-- ABOUTME: What was run to verify the contract-search bug-hunt remediation, with results and gaps. -->
<!-- ABOUTME: Covers automated suites, a real browser-to-database trace, and the concerns left for review. -->

# Contract search remediation: verification

Verification of the [remediation plan](../plans/2026-09-05-contract-search-bug-hunt-remediation-plan.md) for the six bugs, the fixture issue and the Name-sort decision in the [consolidated findings](2026-09-05-contract-search-consolidated.md). Run 2026-12-22 on `claude/contract-search-remediation`, whose last product change is `f1175b5`. The suites and the trace were run on that change, after the fixes that followed an independent review. Nothing here has been merged or deployed.

## Result

The product behavior is verified in unit, API and browser tests and in a real browser against the real API and PostgreSQL. Two things need attention in review: the frontend unit suite has failed intermittently on a heavily loaded machine, with or without this work, and the Name sort costs more under broad item filters.

## Automated checks

| Check | Result |
| --- | --- |
| Backend `pdm run pytest` (full, migration equivalence included) | 953 passed |
| Backend suite with continuous integration's settings (no `.env` file, so the environment is production) | 953 passed |
| Backend `pdm run lint` | Clean |
| Frontend unit suite, two workers | 593 passed; no warnings in the output |
| Frontend unit suite, default workers | 593 passed in one run; earlier, 1 of 5 completed runs passed; see the next section |
| Frontend `npm run test:future-clock`, two workers | 593 passed; no warnings in the output |
| Frontend `npm run test:future-clock`, default workers | Not repeated; before the review fixes, 583 passed and 1 failed for the same cause |
| Frontend `npm run lint`, `npm run build` | Clean |
| `pdm run export-openapi`, then `npm run generate:api` | Regenerated and committed with the filter-limit change |
| Playwright fixture lane, desktop and mobile | 157 passed, 8 skipped: the 3 opt-in live-smoke tests, and 5 that apply to only the other screen size |

Playwright ran through a temporary config outside the repository. It reused the project's config, pointed at the Chromium build already installed (revision 1243, where Playwright 1.61.1 expects 1228), and served this checkout on its own port with three workers.

Red-before-green evidence for each fix is recorded per phase in the plan.

### Unit suite under load

This section describes the runs made before the review fixes. With the default worker count, on four cores shared with other work at a load average of 6 to 15, runs failed one to four tests each. The failures were timeouts: a one-second wait for a file's first page render, or the five-second limit on an accessibility test.

- **It is not specific to this work.** The base commit `bd96099`, run alternately with this branch, failed two of three runs with one and seven failures. Both sides failed the same tests, including ones in files this work does not touch. Two earlier base runs passed.
- **The cause is a slow first render.** In a separate probe, the first page render in a test file took about 450 ms and the second about 70 ms, close enough to the one-second default to be pushed past it when the CPU is contended.
- **This work adds load.** The suite had grown by 75 tests. Tests common to both versions ran about 10% slower on the branch in the median, within the variation between runs.

No assertion, timeout or retry setting was changed. The likely remedy is a longer suite-wide wait for asynchronous queries, which affects all 16 files that render the whole app, so it is left as a separate decision.

## Fixes after the independent review

- **Pager.** The page number and the total now describe the same search, so Back no longer shows "Page 3 of 1" while the earlier rows load. Quick clicks on Next still add up.
- **Saved rows.** The answer to a cancelled rename is ignored, so it cannot close a reopened form or hide a delete failure. When a rename and a delete both fail, both messages show.
- **Save form.** Editing the name clears a failure about it.
- **Keyboard focus.** The name field takes the focus when the save form opens. After a failed save, rename or delete, the focus returns to the name field or the delete button, unless the user has moved it. Checked in Chromium at both screen sizes, because jsdom does not drop focus from a disabled button.
- **320 px.** A saved search's whole name and summary are readable, with the actions below them.
- **Filter limits.** Integers beyond their column and text containing NUL return 422, on the contract list and when a search is saved. Stored rows beyond those limits still list, rename and delete.
- **Two guards now have tests that fail without them:** the one against sending a save twice, and the one that opens the filter rail before focusing its search field.

## Browser to database trace

The real app served a disposable database, with a real Chromium driving the built-in development proxy. The server ran without its startup lifespan, which owns the ingestion scheduler and the ESI client, so no contract data was fetched. The corpus was 160 seeded contracts, and the signed-in session was created directly with the app's session code rather than through EVE sign-in.

All 21 checks passed:

- **Over-long search.** A shared URL with 101 characters showed the explanation and sent no list request. Correcting the text loaded results. On a narrow screen, "Edit search" opened the collapsed filters and focused the field.
- **Paging.** Back from a one-page search result to page 2 of the wider list kept page 2 and its rows. Page 99 was corrected to the last page.
- **Name sort.** Ascending and descending, unfiltered and under a search, the displayed names were in order across every page with no contract repeated or missing.
- **Saving.** Creation was stored. A duplicate name, a 101-character name rejected by the server, and a price above the saved ceiling each gave their own message.
- **Saved rows.** Summaries named contract types and the blueprint-copy exclusion. A rename conflict and a delete of a row removed elsewhere were explained on the row. Rename and delete then succeeded.
- **Stored over-long text.** A 101-character row inserted directly into the database still listed, renamed and applied. Applying it explained the problem, sent nothing, and kept its price bound once corrected.

The trace database sorts by code point (`C.UTF-8`), and the display order was checked against that rule.

## For review

- **Name-sort cost.** Unfiltered Name sort is faster than before. A type filter matching about half of a 10,000-contract corpus made the page query 35 to 143 ms slower. The [headline sort measurement](2026-09-05-contract-search-sort-performance.md) has every sample.
- **Names order the way the database collates them.** Under a code-point collation, "Zealot" sorts before "atron". Production's collation was not checked.

## Not verified

- Production latency, cold-cache cost of the headline lookup, and PostgreSQL 18, which production runs. Tests ran on 16.16.
- Real EVE sign-in, and the live-smoke lane against ingested data.
- Continuous integration for these commits; none has run.

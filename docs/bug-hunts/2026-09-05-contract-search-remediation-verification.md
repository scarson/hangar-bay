<!-- ABOUTME: What was run to verify the contract-search bug-hunt remediation, with results and gaps. -->
<!-- ABOUTME: Covers automated suites, a real browser-to-database trace, and the concerns left for review. -->

# Contract search remediation: verification

Verification of the [remediation plan](../plans/2026-09-05-contract-search-bug-hunt-remediation-plan.md) for the six bugs, the fixture issue and the Name-sort decision in the [consolidated findings](2026-09-05-contract-search-consolidated.md). Run 2026-12-22 on `claude/contract-search-remediation`, whose last product change is `499f661`. Nothing here has been merged or deployed.

## Result

The product behavior is verified in unit, API and browser tests and in a real browser against the real API and PostgreSQL. Two things need attention in review: the frontend unit suite fails intermittently on a heavily loaded machine, with or without this work, and the Name sort costs more under broad item filters.

## Automated checks

| Check | Result |
| --- | --- |
| Backend `pdm run pytest` (full, migration equivalence included) | 878 passed |
| Backend `pdm run lint` | Clean |
| Frontend unit suite, two workers | 584 passed, twice; no warnings in the output |
| Frontend unit suite, default workers | 1 of 5 completed runs passed; see the next section |
| Frontend `npm run test:future-clock`, two workers | 584 passed; no warnings in the output |
| Frontend `npm run test:future-clock`, default workers | 583 passed, 1 failed; same cause |
| Frontend `npm run lint`, `npm run build` | Clean |
| `pdm run export-openapi`, then `npm run generate:api` | No difference from the committed files |
| Playwright fixture lane, desktop and mobile, existing specs unchanged | 146 passed; the 7 opt-in live-smoke tests skipped |

Playwright ran through a temporary config outside the repository. It reused the project's config, pointed at the Chromium build already installed (revision 1243, where Playwright 1.61.1 expects 1228), and served this checkout on its own port with three workers.

Red-before-green evidence for each fix is recorded per phase in the plan.

### Unit suite under load

With the default worker count, on four cores shared with other work at a load average of 6 to 15, runs failed one to four tests each. The failures were timeouts: a one-second wait for a file's first page render, or the five-second limit on an accessibility test.

- **It is not specific to this work.** The base commit `bd96099`, run alternately with this branch, failed two of three runs with one and seven failures. Both sides failed the same tests, including ones in files this work does not touch. Two earlier base runs passed.
- **The cause is a slow first render.** In a separate probe, the first page render in a test file took about 450 ms and the second about 70 ms, close enough to the one-second default to be pushed past it when the CPU is contended.
- **This work adds load.** The suite grew by 75 tests. Tests common to both versions ran about 10% slower on the branch in the median, within the variation between runs.

No assertion, timeout or retry setting was changed. The likely remedy is a longer suite-wide wait for asynchronous queries, which affects all 16 files that render the whole app, so it is left as a separate decision.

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

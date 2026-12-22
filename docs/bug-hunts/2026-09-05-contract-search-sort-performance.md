<!-- ABOUTME: Measured cost of ordering contracts by their displayed headline, against the item-name order it replaces. -->
<!-- ABOUTME: Holds the method, every recorded sample, what the plans show, and what a synthetic corpus cannot show. -->

# Contract headline sort: measured cost

The Name sort orders by the headline each row displays, computed by `_primary_label_sort_key` in the [contract service](../../app/backend/src/fastapi_app/services/contract_service.py). The [sort design](2026-09-05-contract-search-sort-planning.md) requires a before/after measurement because that key is a correlated lookup evaluated for every matching contract before the page is cut. This note is that measurement, taken 2026-12-22.

## Result

- **Name sort with no item filter is faster.** The count query no longer joins the items table, which was most of the request. Median service time fell to between 0.28 and 0.85 of the previous time at 10,000 and 60,000 contracts. An independent run at 60,000 contracts agrees: unrestricted medians of 427–521 ms against 822–1,095.
- **Name sort under a filter that matches much of the corpus is slower in the page query.** A type filter matching 5,333 of 10,000 contracts added 35 to 143 ms to the page query in all eight comparisons. Service medians were 1.00 to 1.51 times the previous time. Under a broad text search the page query gained 44 to 87 ms in three of four comparisons and lost 35 ms in the fourth. At 60,000 contracts, with 32,000 matching, the whole request is slower: 2.1 to 2.6 seconds against 1.7 to 2.2 for the search, and 0.9 to 1.1 against 0.6 to 0.8 for the type filter.
- **A selective type filter costs little.** With 178 matching contracts the page query gained 1.4 to 5.5 ms. With 1,076 matching out of 60,000, service medians stayed within 48 to 59 ms on both sides.
- **The plan has the intended shape.** In every Name-sort case the headline lookup ran exactly once per matching contract, through `ix_contract_items_contract_id`. It never scanned the items table per contract and never multiplied with the joined item rows.
- No statement reached the 30-second timeout. No index, migration or schema change was made.

The cost to watch is linear growth in lookups. Each reads about three to eight buffers, so an unfiltered Name sort touches about 30,000 buffers at 10,000 contracts where the previous plan touched 1,821, and 237,937 at 60,000 where it touched 10,851. Every measurement here ran with a warm cache. On a server whose items table does not fit in memory, those lookups become scattered reads, and what that costs on the production server is unknown.

## Method

The [diagnostic source](2026-09-05-contract-search-sort-performance.py) is kept beside this note and outside test discovery. It loads the previous service from git (`66b8c27`) next to the current one and calls both on the same database, alternating which goes first. Each case has one unrecorded warm-up per version, then five recorded calls to `get_contracts`. The page and count statements are captured from the driver and replayed once each with their real parameters under `EXPLAIN (ANALYZE, BUFFERS, FORMAT JSON)`.

The corpus is one fifth item-less couriers; the rest carry 1, 8 or 32 items in equal shares. That gives 10,915, 109,315 and 656,000 items for 1,000, 10,000 and 60,000 contracts. "Later page" is halfway through the results at 50 rows a page. `search` and `type` both match the same 53% of contracts, through 26,662 item rows at the 10,000 size.

Differences from the design's method:

- The corpora live in dedicated disposable databases instead of the `db_session` fixture, so each is seeded once and reused.
- The 60,000-contract ships-only case and the selective type filter were added. The first is there because August's [production audit of the list query](../perf-audits/2026-08-02-contract-list-watermark-subquery.md) counted 34,116 live contracts, well above 10,000.

PostgreSQL 16.16, `shared_buffers` 128 MB, `work_mem` 4 MB, JIT on, `C.UTF-8` collation.

### How far to trust the timings

The machine was shared with other work. Before the change, the same diagnostic ran at 10,000 contracts with identical code on both sides, and the ratio of the two service medians ranged from 0.56 to 1.73. A single service ratio inside that range therefore proves nothing. The conclusions above rest on the plans, buffers and row counts, which do not depend on load, and on differences that repeat in the same direction across every direction and page.

## 10,000 contracts

| Filter, order, page | Matching | Service ms before | Service ms after | Page query ms before / after | Count query ms before / after | Page buffers before / after | Headline lookups | Joined rows after |
|---|---|---|---|---|---|---|---|---|
| unrestricted, name asc, 1 | 10,000 | 444 (414–454) | 194 (184–219) | 119.2 / 149.3 | 193.4 / 9.6 | 1,821 / 29,668 | 10,000 | 0 |
| unrestricted, name asc, 100 | 10,000 | 314 (204–402) | 131 (88–195) | 131.9 / 183.8 | 267.1 / 9.5 | 1,821 / 29,668 | 10,000 | 0 |
| unrestricted, name desc, 1 | 10,000 | 416 (324–491) | 230 (190–275) | 69.8 / 78.3 | 190.9 / 3.7 | 1,821 / 29,668 | 10,000 | 0 |
| unrestricted, name desc, 100 | 10,000 | 262 (165–292) | 167 (110–392) | 166.8 / 141.1 | 274.9 / 3.8 | 1,821 / 29,668 | 10,000 | 0 |
| ships-only, name asc, 1 | 4,000 | 222 (209–458) | 90 (85–103) | 61.8 / 37.5 | 134.6 / 3.5 | 1,826 / 12,969 | 4,000 | 0 |
| ships-only, name asc, 40 | 4,000 | 193 (182–218) | 92 (78–107) | 46.0 / 34.2 | 187.4 / 4.3 | 1,826 / 12,969 | 4,000 | 0 |
| ships-only, name desc, 1 | 4,000 | 312 (244–644) | 111 (103–160) | 46.5 / 65.2 | 167.1 / 6.9 | 1,826 / 12,969 | 4,000 | 0 |
| ships-only, name desc, 40 | 4,000 | 331 (289–366) | 128 (118–156) | 67.1 / 72.1 | 256.1 / 6.0 | 1,826 / 12,969 | 4,000 | 0 |
| unrestricted, date issued desc, 1 | 10,000 | 81 (73–370) | 83 (69–92) | 0.2 / 0.3 | 9.8 / 9.8 | 21 / 21 | 0 | 0 |
| unrestricted, date issued desc, 100 | 10,000 | 80 (38–110) | 81 (47–98) | 11.9 / 15.6 | 13.8 / 13.8 | 259 / 259 | 0 | 0 |
| region, name asc, 1 | 2,000 | 204 (178–237) | 87 (80–96) | 75.2 / 43.3 | 63.8 / 1.6 | 1,812 / 6,097 | 2,000 | 0 |
| region, name asc, 20 | 2,000 | 159 (150–556) | 99 (91–121) | 62.9 / 48.7 | 60.5 / 6.6 | 1,812 / 6,097 | 2,000 | 0 |
| region, name desc, 1 | 2,000 | 114 (99–136) | 72 (68–97) | 31.8 / 19.1 | 32.9 / 1.3 | 1,812 / 6,097 | 2,000 | 0 |
| region, name desc, 20 | 2,000 | 126 (102–147) | 107 (64–477) | 66.9 / 24.0 | 45.1 / 2.0 | 1,812 / 6,097 | 2,000 | 0 |
| search, name asc, 1 | 5,333 | 640 (381–833) | 644 (394–758) | 282.6 / 326.5 | 333.0 / 402.4 | 1,821 / 19,229 | 5,333 | 26,662 |
| search, name asc, 53 | 5,333 | 477 (341–562) | 606 (368–619) | 127.5 / 214.1 | 141.1 / 185.3 | 1,821 / 19,229 | 5,333 | 26,662 |
| search, name desc, 1 | 5,333 | 553 (313–688) | 434 (372–720) | 209.9 / 264.5 | 211.2 / 183.4 | 1,821 / 19,229 | 5,333 | 26,662 |
| search, name desc, 53 | 5,333 | 556 (392–574) | 523 (302–802) | 285.7 / 251.1 | 218.8 / 274.4 | 1,821 / 19,229 | 5,333 | 26,662 |
| type, name asc, 1 | 5,333 | 119 (106–169) | 169 (144–194) | 30.4 / 110.2 | 48.5 / 48.1 | 1,843 / 19,251 | 5,333 | 26,662 |
| type, name asc, 53 | 5,333 | 309 (236–382) | 372 (266–422) | 70.7 / 106.1 | 84.1 / 49.0 | 1,843 / 19,251 | 5,333 | 26,662 |
| type, name desc, 1 | 5,333 | 232 (139–401) | 231 (198–433) | 32.4 / 158.8 | 49.0 / 51.0 | 1,843 / 19,251 | 5,333 | 26,662 |
| type, name desc, 53 | 5,333 | 361 (254–691) | 421 (288–438) | 41.4 / 184.6 | 53.0 / 89.7 | 1,843 / 19,251 | 5,333 | 26,662 |
| narrow-type, name asc, 1 | 178 | 55 (36–68) | 46 (43–56) | 1.7 / 3.7 | 2.2 / 2.1 | 843 / 1,411 | 178 | 1,666 |
| narrow-type, name asc, 2 | 178 | 41 (36–51) | 49 (41–182) | 2.6 / 4.0 | 3.2 / 2.3 | 843 / 1,411 | 178 | 1,666 |
| narrow-type, name desc, 1 | 178 | 44 (34–59) | 39 (34–254) | 2.3 / 3.7 | 2.2 / 4.0 | 843 / 1,411 | 178 | 1,666 |
| narrow-type, name desc, 2 | 178 | 56 (55–64) | 51 (47–66) | 2.2 / 7.7 | 6.8 / 3.2 | 843 / 1,411 | 178 | 1,666 |

The broad type case again, in a separate run:

| Filter, order, page | Matching | Service ms before | Service ms after | Page query ms before / after | Count query ms before / after | Page buffers before / after | Headline lookups | Joined rows after |
|---|---|---|---|---|---|---|---|---|
| type, name asc, 1 | 5,333 | 180 (123–274) | 271 (217–300) | 29.5 / 169.6 | 61.1 / 48.7 | 1,843 / 19,251 | 5,333 | 26,662 |
| type, name asc, 53 | 5,333 | 298 (197–554) | 306 (274–374) | 39.0 / 153.3 | 46.1 / 55.1 | 1,843 / 19,251 | 5,333 | 26,662 |
| type, name desc, 1 | 5,333 | 141 (107–386) | 177 (159–264) | 48.1 / 128.6 | 69.4 / 50.4 | 1,843 / 19,251 | 5,333 | 26,662 |
| type, name desc, 53 | 5,333 | 194 (165–265) | 207 (180–239) | 41.4 / 173.3 | 44.0 / 66.6 | 1,843 / 19,251 | 5,333 | 26,662 |

## 60,000 contracts, ships only

| Filter, order, page | Matching | Service ms before | Service ms after | Page query ms before / after | Count query ms before / after | Page buffers before / after | Headline lookups | Joined rows after |
|---|---|---|---|---|---|---|---|---|
| ships-only, name asc, 1 | 24,000 | 1769 (1318–2057) | 566 (453–753) | 388.8 / 359.9 | 1460.9 / 37.9 | 10,871 / 101,729 | 24,000 | 0 |
| ships-only, name asc, 240 | 24,000 | 1412 (1130–1430) | 506 (457–856) | 651.1 / 520.9 | 1717.5 / 41.8 | 10,871 / 101,729 | 24,000 | 0 |
| ships-only, name desc, 1 | 24,000 | 1819 (950–2098) | 516 (333–643) | 433.6 / 550.5 | 1630.9 / 43.0 | 10,871 / 101,729 | 24,000 | 0 |
| ships-only, name desc, 240 | 24,000 | 1295 (1073–1480) | 474 (357–536) | 350.2 / 459.0 | 1230.1 / 46.9 | 10,871 / 101,729 | 24,000 | 0 |

The later pages spilled 1,059 temporary blocks while sorting; the previous plan did not spill.

## 60,000 contracts, every filter: independent run

The reviewer of this work measured the Name sort again on a corpus of 60,000 contracts and 656,000 items. Each range is a range of medians. The cache was warm and the machine shared. Per-sample data was not recorded here, so these are the reviewer's figures as reported.

| Filter | Matching | Service ms before | Service ms after |
|---|---|---|---|
| unrestricted | 60,000 | 822–1,095 | 427–521 |
| ships-only | not reported | 721–857 | 244–305 |
| region | not reported | 227–285 | 105–137 |
| narrow type | 1,076 | 48–59 | 54–56 |
| broad search | 32,000 | 1,739–2,184 | 2,124–2,592 |
| broad type | 32,000 | 647–836 | 857–1,093 |

The unrestricted page query read 10,851 buffers before and 237,937 after.

## 1,000 contracts

| Filter, order, page | Matching | Service ms before | Service ms after | Page query ms before / after | Count query ms before / after | Page buffers before / after | Headline lookups | Joined rows after |
|---|---|---|---|---|---|---|---|---|
| unrestricted, name asc, 1 | 1,000 | 98 (69–126) | 47 (35–58) | 5.6 / 9.8 | 16.2 / 1.0 | 191 / 2,975 | 1,000 | 0 |
| unrestricted, name asc, 10 | 1,000 | 92 (67–311) | 70 (63–82) | 16.6 / 16.4 | 19.0 / 0.5 | 191 / 2,975 | 1,000 | 0 |
| unrestricted, name desc, 1 | 1,000 | 99 (77–114) | 60 (53–63) | 5.0 / 10.8 | 18.3 / 0.5 | 191 / 2,975 | 1,000 | 0 |
| unrestricted, name desc, 10 | 1,000 | 61 (59–70) | 70 (62–356) | 9.9 / 16.1 | 13.4 / 0.6 | 191 / 2,975 | 1,000 | 0 |
| ships-only, name asc, 1 | 400 | 88 (58–315) | 50 (36–58) | 8.2 / 7.6 | 14.1 / 0.8 | 192 / 1,307 | 400 | 0 |
| ships-only, name asc, 4 | 400 | 101 (72–109) | 79 (75–90) | 7.9 / 6.7 | 13.7 / 0.5 | 192 / 1,307 | 400 | 0 |
| ships-only, name desc, 1 | 400 | 111 (105–176) | 71 (53–258) | 4.7 / 7.4 | 9.5 / 0.8 | 192 / 1,307 | 400 | 0 |
| ships-only, name desc, 4 | 400 | 129 (125–143) | 103 (69–135) | 13.9 / 9.4 | 30.2 / 4.9 | 192 / 1,307 | 400 | 0 |
| region, name asc, 1 | 200 | 114 (73–124) | 53 (42–79) | 7.8 / 6.8 | 7.1 / 0.3 | 184 / 613 | 200 | 0 |
| region, name asc, 2 | 200 | 53 (44–76) | 58 (41–358) | 11.7 / 2.6 | 15.1 / 0.3 | 184 / 613 | 200 | 0 |
| region, name desc, 1 | 200 | 114 (101–148) | 74 (59–131) | 2.5 / 1.4 | 1.8 / 0.2 | 184 / 613 | 200 | 0 |
| region, name desc, 2 | 200 | 76 (68–106) | 68 (51–74) | 2.5 / 2.1 | 1.9 / 0.3 | 184 / 613 | 200 | 0 |
| search, name asc, 1 | 533 | 145 (94–570) | 138 (73–192) | 23.0 / 38.8 | 29.5 / 21.5 | 191 / 1,930 | 533 | 2,662 |
| search, name asc, 5 | 533 | 78 (69–299) | 129 (75–208) | 34.7 / 23.7 | 26.8 / 15.6 | 191 / 1,930 | 533 | 2,662 |
| search, name desc, 1 | 533 | 167 (138–191) | 185 (111–207) | 19.7 / 43.5 | 18.8 / 34.2 | 191 / 1,930 | 533 | 2,662 |
| search, name desc, 5 | 533 | 170 (119–191) | 168 (134–194) | 40.9 / 48.8 | 41.8 / 37.3 | 191 / 1,930 | 533 | 2,662 |
| type, name asc, 1 | 533 | 114 (62–547) | 86 (69–120) | 2.2 / 15.3 | 3.1 / 6.0 | 195 / 1,934 | 533 | 2,662 |
| type, name asc, 5 | 533 | 91 (61–498) | 76 (52–95) | 2.3 / 13.6 | 3.2 / 6.0 | 195 / 1,934 | 533 | 2,662 |
| type, name desc, 1 | 533 | 124 (98–223) | 137 (86–606) | 7.3 / 21.7 | 9.6 / 7.5 | 195 / 1,934 | 533 | 2,662 |
| type, name desc, 5 | 533 | 79 (68–131) | 97 (89–439) | 3.0 / 12.6 | 6.2 / 7.2 | 195 / 1,934 | 533 | 2,662 |
| unrestricted, date issued desc, 1 | 1,000 | 44 (39–63) | 51 (37–68) | 0.4 / 0.2 | 0.4 / 0.4 | 16 / 16 | 0 | 0 |
| unrestricted, date issued desc, 10 | 1,000 | 33 (28–40) | 26 (22–33) | 0.5 / 0.5 | 0.5 / 0.5 | 35 / 35 | 0 | 0 |

## Reproducing it

From `app/backend`, copy the diagnostic to `src/fastapi_app/tests/services/test_contract_sort_performance.py`, then remove it afterward. Set `PERF_DATABASE_URL` to an empty disposable database, `PERF_CONTRACTS` to the corpus size, `PERF_OUTPUT` to a JSON path, and `PERF_BASELINE_SOURCE` to a file holding `git show 66b8c27:app/backend/src/fastapi_app/services/contract_service.py`. Set `AGGREGATION_REGION_IDS=[10000002,10000043,10000030,10000032,10000042]` so the listing watermark is computed as it is for ingested regions. `PERF_FILTERS` limits a run to a comma-separated subset. The 60,000 ships-only run took about 90 seconds including seeding; the others took under 45.

## Limits

- The corpus is synthetic. It says how cost scales, not what production's latency will be.
- No production or representative snapshot was measured. The production server runs PostgreSQL 18 on a small plan, and neither was reproduced.
- Cold-cache behavior was not measured at any size. The rise in buffers makes it the main open question for the production server.
- Above 10,000 contracts, this note's own samples cover the ships-only filter alone. The other filters at 60,000 rest on the reviewer's ranges, without plans or per-sample timings here.

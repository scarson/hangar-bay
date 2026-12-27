<!-- ABOUTME: Design for valuing a contract's contents against Jita prices and showing the gap to the asking price. -->
<!-- ABOUTME: Compares price sources with measured evidence, sets the "not appraisable" rules, and lists the decisions that are Sam's. -->

# Market appraisal — design

**Date:** 2026-12-22, decisions settled 2026-12-27
**Status:** **All decisions in §10 are settled by a Codex and Claude review that Sam delegated. Nothing
here is implemented.** The reasoning is in the
[decision record](../../audits/market-appraisal-review/decisions.md).
**Plan:** [`2026-12-22-market-appraisal.md`](../plans/2026-12-22-market-appraisal.md) (phased build)
**Product case:** [`2026-07-26-m5-direction-options.md`](2026-07-26-m5-direction-options.md), "Market
appraisal", which also names the main risk: a wrong number is worse than no number.

All figures were measured on 2026-12-22, 14:21–14:28 UTC, from public ESI (400 requests). Sample
sizes are given with each figure; methods and limits are in [Appendix A](#appendix-a--measurements).
"Jita" means Jita IV - Moon 4, station 60003760, unless stated otherwise.

---

## 1. Summary

**Design:** value a contract at what the same items, in the same quantities, would cost to buy from
sell orders at Jita, using The Forge order book, refreshed hourly. Show a difference from the asking
price only when every offered item other than a ship's rigs could be priced, the contract asks for
nothing but ISK, and it is still on offer. In every other case, say why there is no figure.

Four measurements shaped this:

1. **Most contracts cannot be appraised, but most ship contracts can.** Of 200 random Forge item
   exchanges, 5 (2.5%) were fully priceable; the rest were mainly blueprints and abyssal modules.
   Of 37 ship contracts, 27 (73%) were, which is an upper estimate (Appendix A). Ships are the
   default view, so that is where this works.
2. **The one-request price source is not accurate enough.** ESI's average price puts a Rokh at
   140.9M ISK. The cheapest one on sale in Jita was 160.4M. A 150M contract would read as 6% over
   market when it is 6% under the cheapest alternative.
3. **Rigs decide the answer for many ships.** Counting rigs, 13 of 28 priced ship contracts asked
   less than their value. Leaving rigs out, 4 did. One Probe went from 40% under its value to 9 times
   its value. Which figure is right depends on whether the buyer wants those rigs, so the headline
   leaves them out, says so, and the contract page shows both.
4. **Sorting by the gap brings the mistakes to the top.** Every valuation error that overstates
   value looks like a bargain, so the sort ships last, after a manual audit of its first page.

## 2. What the player is asking

"Is this Rokh cheap enough to fly it back?" The alternative to accepting the contract is buying the
same ship and modules in Jita. So the useful figure is **replacement cost**: sell orders, at Jita,
for the quantities in the contract. It is not what the player would receive for reselling the
contents, and the interface must not suggest that it is. The interface calls the figure "Jita
replacement cost" for that reason.

## 3. Price sources compared

| Source | Cost | Coverage | Accuracy against Jita sell orders | Verdict |
|---|---|---|---|---|
| ESI `/markets/prices/` **average** | 1 request/hour, 1.1 MB | 14,312 of 16,378 listed types | 45 of 60 types within about 10%; 6 off by more than about 25% (range −48% to +46%) | Not as the value. Useful as a cross-check |
| ESI `/markets/prices/` **adjusted** | same request | 16,378 types, 7,908 of them zero | 11 of 35 types within 10%; range 0 to 1.58× | Reject |
| ESI **Forge order book** | 426 pages per pull | 19,001–20,000 types have orders in the region | It is the reference | **Recommend** |
| ESI market **history** | 1 request per type | not measured | not measured; traded prices, so useful for thin items | Later, for selected types |
| Third-party appraisal APIs (Janice, Fuzzwork, EVE Tycoon) | 1+ request per contract or type | not measured | not measured | Not recommended: a new outside dependency for data ESI provides. Fuzzwork's author asks integrators to fetch it from CCP themselves ([MCP research §3f](2026-08-01-mcp-surface-research.md)) |

**Why the average price fails here.** Half of the 28 priced ship contracts asked within 12% of
their value. For hulls the average price was off by up to 12%, so the error is as large as the gap
being reported. Replacing order-book prices with averages changed under to over, or the reverse,
for 3 of the 28 (6 of 28 if rigs are counted; §4.3 explains why they are not).

The average also exists for things it should not price. It gave a set of expired filaments a value
of 212M ISK against a 50M ask; the one of those types I checked had no sell orders at all.

**Selected comparisons** (from 42 comparison types; see Appendix A). "Jita sell" in this section and
in Appendix A is the average of the cheapest 5% of units on sale, the estimator used when these
measurements were taken. §4.1 replaces it with a price for the contract's own quantity.

| Type | Average | Jita sell | Average vs sell |
|---|---:|---:|---:|
| Rokh | 140.9M | 160.5M | −12% |
| Dominix | 152.8M | 145.9M | +5% |
| Rhea | 6.83B | 6.40B | +7% |
| Damage Control II | 372k | 350k | +6% |
| Republic Fleet Large Shield Extender | 30.7M | 23.0M | +33% |
| Caldari Navy Ballistic Control System | 132.5M | 90.7M | +46% |
| Yan Jung Null Shell | 226k | 432k | −48% |
| Naglfar, Phoenix, Thanatos, Revelation | 2.2–2.5B | none on sale at Jita | — |

## 4. Valuation policy

### 4.1 Unit price

The unit price of a type is **what the contract's quantity of it would cost to buy at Jita, divided
by that quantity**:

1. Add up the offered quantity of the type across all of the contract's rows.
2. Buy that quantity from the Jita sell orders, cheapest first, taking only the units needed from the
   last order.
3. Divide the total cost by the quantity. Every row of that type gets this unit price.

Amounts stay in exact decimals through totals, ratios and limit checks. Rounding is for display only.

- **Why not a fixed share of the market.** The first version of this design averaged the cheapest 5%
  of units on sale. That prices a different quantity from the contract's, and one large overpriced
  order can distort it. A hypothetical case: 100 units at 100M and 9,900 at 190M. The cheapest 5% is
  500 units averaging 172M, so a contract offering one unit for 120M would read "30% under Jita" when
  one unit costs 100M there. The 2× price band in that version would not have caught it.
- **One cheap unit can set the price of a one-unit contract.** That is correct: a buyer who needs one
  can buy that one. It may be gone by the time they look, but the error makes the contract look
  dearer, never cheaper. For 59 of 60 types the lowest order was within 2% of the 5% figure; for the
  Rifter it was 15% below.
- **Why not buy orders or a midpoint.** The 5% rule applied to buy orders gave 278 ISK for a Damage
  Control II whose best bid was 310,700, because large junk bids dominate the volume. A usable buy
  figure needs its own rule. This departs from the ecosystem habit of always showing buy and sell
  together ([gap analysis §3.2](2026-08-01-contract-coverage-gap-analysis.md)); §10 records the
  decision.

### 4.2 When a type has no usable price

A row is unpriced if any of these holds. The first match is the reason shown.

| Reason | Rule | Evidence |
|---|---|---|
| `blueprint` | Any blueprint, copy or original | 25 single originals asked a median of 8.9× the average price, up to 176×; the price does not reflect research level. 36 single copies asked a median of 0.9% of the original's average price, so pricing them as originals would make almost every one a false bargain |
| `not_on_market` | The type has no market group | Covers abyssal and mutated modules (47 of 200 contracts), which F008 §15.1 records as having none |
| `no_jita_sell_orders` | Nobody is selling it at Jita | 4 of 7 capitals sampled, tournament ships, event items |
| `thin_market` | Fewer than 5 sell orders, or 4 × the contract's quantity of the type is more than the units on sale | 1 of 60 types had fewer than 5. One contract held 60 Leopards against 90 on sale |
| `price_disputed` | The unit price from §4.1 is above 1.5× or below 0.5× ESI's average, or the average is missing or not above zero | 1 of 60 types fell outside these limits (Yan Jung Null Shell, 1.9×), measured with the 5% estimator |

Prices exactly on a limit pass. The band is checked after the quantity is filled, not on the cheapest
unit: ten units that cost 163M each on average fail against a 100M average, even if the first costs
100M. The upper limit is tighter because an overstated value creates a false bargain, while an
understated one only hides a real one. The cost is that a genuine price jump is withheld until ESI's
average catches up.

The limits 5, 25%, 0.5× and 1.5× are judgements that fit this sample. They are named constants. The
refresh job counts what each one rejects (§6), and the audit in Phase 3 of the plan tests them.

### 4.3 Rigs

On a contract that offers a ship, **rigs are left out of the main value and difference**. Removing a
rig destroys it, so its market price cannot be recovered, and ESI does not say whether a rig is
fitted or loose in the cargo hold. All 22 multi-item ship contracts that could be priced contained
rigs, at 1% to 94% of total value.

This understates a ship whose rigs the buyer wants: replacing the same fit does cost the rigs. With
rigs out, the median ship in the sample asked 12% over its value; with them in, 1%. So the exclusion
is always visible:

- Wherever the value or difference is shown and a rig was left out, the text says "rigs not counted".
- When every excluded rig has a usable price and the contract is complete, the contract page also
  shows the value with rigs. It shows the difference with rigs only when §4.4 allows the one without.
- When the asking price or buyout being compared is more than 2% over the value without rigs and more
  than 2% under the value with them, the page adds "Comparison depends on whether you want these rigs."

The list, the sort and the filter use only the figure without rigs. Rigs sold without a ship are
priced normally.

### 4.4 Whole contracts

| State | When | What is shown |
|---|---|---|
| **Complete** | Ingestion marked the items complete, at least one offered row is priced, and every other offered row is priced or is an excluded rig | The value, and the difference if the contract is comparable |
| **Partial** | Ingestion marked the items complete, at least one offered row is priced, and at least one other is unpriced and is not an excluded rig | "Priced 12 of 13 items", the unpriced items by name with their reasons, and a subtotal on the detail page only. Never a difference, never sortable |
| **None** | Ingestion has not marked the items complete, or no offered row is priced | The reason |

Rows are counted as item rows. Excluded rigs have their own count and belong to neither the priced nor
the unpriced one, so a ship can be complete while its rigs are not counted. Every comparison needs a
value above zero; an asking price of zero is valid.

A partial total must not be compared with the price. One 48M ISK blueprint set had a single
priceable row: a container worth 9,576 ISK.

A complete contract can be compared with an ISK amount only if all of these hold:

- **It requests no items.** 3 of 37 ship contracts asked for PLEX on top of a token price. One Orca
  was listed at 1 ISK plus 494 PLEX; ignoring the PLEX makes it look almost free. PLEX itself had no
  orders in The Forge, so it cannot be priced from this source.
- **It has not expired.** The detail page still serves expired contracts, and today's prices say
  nothing about an offer that has ended.
- **It is still listed.** A contract that was accepted or withdrawn keeps a future expiry date, and
  the detail page still serves it. The test is `still_listed_by_esi()` in `contract_service.py`, the
  rule the list already uses. There is no separate limit on the age of contract data: when ingestion
  stalls, the list deliberately keeps showing those contracts, and the page shows "Last seen".
- **The prices are fresh** (§6).

What it is compared with depends on the type:

- **Item exchange:** the asking price, which must be present. A missing price is not zero (pitfall
  ESI-3).
- **Auction:** never the starting bid. If there is a buyout above zero, the contract page compares the
  buyout, whether or not the starting bid is known. 399 of 31,225 live contracts were auctions and
  165 had a buyout; how many of those offer a ship was not measured. This comparison is not in the
  list, the sort or the filter.

### 4.5 Location

The value is always the Jita value, wherever the contract is. 94% of item exchanges are at Jita 4-4,
but only 72% of those with a volume of 500 m³ or more, where the ships are. Hauling cost is not
modelled; the location is already on the row, and the label says "Jita".

**Capitals follow the same rules as every other hull.** Those with no sell orders at Jita, 4 of the 7
sampled, are unpriced as `no_jita_sell_orders`. Those that pass the rules in §4.2 are priced; a Rhea
was on sale at Jita for 6.40B. There is no regional substitute: The Forge had only 4 sell orders for a
Naglfar, spread from 2.2B to 4.0B.

## 5. Manipulation

| Trick | Defence | What remains |
|---|---|---|
| Token price plus requested PLEX or items | Not comparable (§4.4) | None known |
| Title promises more than the contract holds | Titles are never read; the value comes from the item rows | None known |
| Blueprint copy presented as the ship or as an original | Blueprints are never priced | None known |
| Overpriced sell orders on a thin item, to inflate its value | The quantity is filled from the cheapest orders up, so orders above the price needed cannot raise it. They can still help an item meet the 5-order minimum and the 25% supply limit. The last defence is the upper limit of 1.5× ESI's average | **An item can still be inflated up to 1.5× ESI's average** by someone who controls the cheapest orders. ESI does not identify sellers, so orders from one person cannot be detected. The limit is relative to the average, which can itself be wrong |
| Contract placed somewhere dangerous, or in a structure the buyer cannot enter | None here; the location is on the row | **The figure takes no account of it** |
| One very cheap order, to make rivals look expensive | None needed: the cheap unit is a real offer that a buyer can take | Contracts for one or a few units look dearer until it sells |
| Expensive rigs on a cheap hull | Rigs left out of the main figure and of the list; the page names the figure with rigs as such | A buyer may give weight to the figure with rigs without wanting them |
| Padding with modules or cargo the buyer does not want | Each item's price and line total are on the detail page, most valuable first | **The value is what the contents cost to buy, wanted or not.** The list shows only the total |

## 6. Storage and refresh

**Prices** go in a new Postgres table, `market_type_prices`: one row per type with sell price levels,
units on sale, order count, ESI average and `priced_at`. **Not Valkey:** the instance is 25 MB and
evicts keys under pressure (pitfall DEPLOY-3), and an evicted price would look like an unpriceable
item.

**Price levels** are pairs of price and units, cheapest first, with orders at the same price merged.
They cover the cheapest quarter of the units on sale, rounded up to a whole unit, and the last level
is cut to fit. A contract that needs more than a quarter is `thin_market` (§4.2), so no deeper level
is ever read. That limit is tested as 4 × quantity ≤ units on sale, never against the rounded-up
depth. Units on sale and the order count describe the whole book and are taken before merging. Prices
are stored as exact decimals, not floating-point numbers.

**The pull must not use the existing paginated fetch.** `get_esi_data_with_etag_caching` stores every
raw page in Valkey. The order book is about 101 MB of JSON, four times the instance, and filling it
would evict user sessions. The pull streams pages, keeps only Jita sell orders, and stores nothing.
It asks ESI for sell orders only, which was 293 pages on 2026-12-27 against 428 for the whole book. The
figures below were measured or estimated for the whole book, so they are upper bounds.

| Cost | Figure |
|---|---|
| Requests | 426 pages, hourly |
| ESI rate limit | 2 tokens per page, about 850 of the 12,000 allowed per 15 minutes in the `market-order` group. The 420 error budget shared by the contract routes is not reported on this route |
| Download | about 10 MB compressed |
| Duration | 6 to 16 minutes one page at a time (estimated from 6 pages; no full pull was run) |
| Memory | about 70 MB extra at peak, in a simulated full pull |
| CPU | 1.4 s in total for that simulation |
| `market_type_prices` | 2.2 MB, written in 0.2 s |
| `contract_appraisals` (31,000 rows) | 12 MB including bloat, recomputed in 0.7 s |
| Sorted ship list | 3 ms; 18 ms across all contracts |

Database timings are from a synthetic corpus on a development machine. Production is a much smaller
instance, so its times will be longer. The memory and database figures were taken with one price per
type, before price levels were added. The first pull request of Phase 1 measures memory and
`market_type_prices` in production. Phase 2 measures `contract_appraisals` and the time of a full
recompute with the Python function.

**Refresh rules**

- ESI rebuilds this data every 5 minutes, so a pull spans several versions and orders can move
  between pages. Duplicates are removed by order ID. A missed order can change the price, the units on
  sale or the order count, even for a type with many orders. The result is a set of observations made
  over several minutes, not a snapshot of one moment.
- ESI's averages are fetched first. If any request fails after retries, or the pull yields less
  than half the previous number of types, the whole pull is discarded and the last good prices stay.
- A successful pull replaces the table in one transaction. A type nobody sells any more loses its
  price instead of keeping an old one.
- `priced_at` is the time the pull **started**, the same for every row, so the age shown is never
  less than the true time since we asked ESI. ESI's own copy can be a few minutes older.
- A pull that prices no types counts as failed. So the newest `priced_at` in the whole table says
  whether prices exist and how old they are, whatever types a contract holds. An empty table means
  `prices_missing`; a loaded table without a row for the type means `no_jita_sell_orders`.
- A 420 or 429 stops the pull until the next hour. Contract ingestion has priority.
- The refresh is **off by default** and enabled in `render.yaml`. A development backend drops its
  tables and restarts on every saved file (pitfall ENV-3), so it would otherwise start a 426-page
  pull each time; about 14 of those in 15 minutes would use up the rate limit.
- On startup the pull is skipped if the stored prices are less than an hour old.
- After each successful pull the job logs what is needed to test this design's assumptions:
  duration; how many types moved more than 2% in the price of one unit since the previous successful
  pull, out of how many priced in both; and, for live ship contracts, how many are complete, how many
  can be compared, and how many rows each reason in §4.2 rejected. It uses the same Python function as
  the page. The hourly interval has no evidence behind it yet, because Appendix A is one snapshot.

**Contract results** for sorting go in a separate table, `contract_appraisals`, and **not on
`contracts`**. Ingestion updates `contracts` inside one transaction that has run for over an hour
(pitfall DEPLOY-4). An hourly update of the same rows would wait on those locks. The new table has
no foreign key to `contracts`, for the same reason.

One Python function decides every appraisal. The detail page calls it directly; the background job
calls it to fill the table. A second version of these rules in SQL would drift from the first.

The job recomputes every live contract after each price refresh. After each ingestion run it also
appraises the live contracts that would otherwise wait up to an hour for a correct figure:

- those whose items that run fetched, including any stored as "none" because items were incomplete;
- those whose asking price or type changed, including a price that appeared or disappeared. Ingestion
  rewrites these on every sighting, even when it skips the items;
- those without a stored result.

The job deletes rows for contracts that are no longer live.

**Staleness.** Every value carries "Jita prices as of 23m ago". When prices are more than 3 hours old
the difference is withdrawn from the page, the sort and the filter, and the reason becomes "Jita prices
are out of date". Unit prices stay visible with their age. The query checks the age itself, so a
stopped job cannot leave old figures in the sort. Before the first pull there are no prices, and
every contract gives the reason "Jita prices not loaded yet".

## 7. API

A new `appraisal` object on contract responses:

| Field | Meaning |
|---|---|
| `status` | `complete`, `partial` or `none` |
| `reasons` | The item codes in §4.2, and the contract codes `items_requested`, `auction`, `no_asking_price`, `expired`, `no_longer_listed`, `items_incomplete`, `prices_stale` and `prices_missing` |
| `basis` | `jita_sell`, so a later basis cannot be mistaken for this one |
| `item_value` | Without rigs on a ship contract. Null unless `complete` |
| `priced_subtotal` | Null unless `partial`. A separate name, so a partial sum cannot pass as a value |
| `ask_to_value` | Price ÷ `item_value`. Item exchanges only; null unless §4.4 allows the comparison. Always null for an auction |
| `excluded_rig_rows` | How many offered rig rows were left out. 0 when none were |
| `excluded_rig_value` | What those rigs cost. Null if none were left out or any of them has no usable price |
| `item_value_with_rigs` | `item_value` + `excluded_rig_value`. Null unless the status is `complete` and `excluded_rig_value` is set |
| `ask_to_value_with_rigs` | Price ÷ `item_value_with_rigs`. Null unless both that and `ask_to_value` are set |
| `buyout_to_value` | Buyout ÷ `item_value`. Auctions only; null unless the buyout is above zero and §4.4 allows the comparison |
| `buyout_to_value_with_rigs` | Buyout ÷ `item_value_with_rigs`. Null unless both that and `buyout_to_value` are set |
| `priced_rows`, `unpriced_rows` | Coverage, not counting excluded rigs |
| `prices_as_of` | When the price pull started |

Detail items also get `unit_price` and `unpriced_reason`. An excluded rig has the reason
`rig_not_counted`, and keeps its unit price if it has one. The three rig-inclusive fields and
`buyout_to_value` are on the detail response only.

**Sort:** `ask_to_value`, joining `NULLABLE_SORTS`, so contracts without a figure come last in both
directions.

**Filter:** `max_ask_pct`, "asks at most this % of Jita value". A contract without a figure never
matches. The response reports how many were left out for that reason in `unappraised_excluded`,
following the existing `unknown_system_excluded`.

**Ships only.** The audit that allows the sort and filter to ship looks only at ship contracts. So the
API answers 422 to either of them unless `is_ship_contract` is true, and creating a saved search with
either is rejected unless `ships_only` is true. Opening them to other contracts needs an audit of
those contracts.

## 8. Interface

- **Wording:** "8% under Jita sell" and "12% over Jita sell". No badge, no "deal", "good" or
  "cheap", and no red or green. The words carry the meaning.
- **Detail page:** under Price in Economics, a "Jita replacement cost" row and a "Difference" row,
  then coverage and price age. Help text: "What these items cost to buy from Jita sell orders.
  Hauling not included." Each offered item shows its unit price and line total, or the reason it has
  none, with the most valuable first. Rigs left out read "not counted".
- **Rigs:** when any were left out, the value and difference both say "rigs not counted". When the
  figures with rigs exist, a second value and difference follow, labelled "with rigs", and the
  sentence from §4.3 appears if the two differences point opposite ways.
- **Partial:** below "Priced 12 of 13 items", the first three unpriced items with their reasons, then
  "and N more".
- **Auctions:** the price is labelled "Starting bid", followed by a "Buyout" row that reads "No
  buyout" when there is none. The comparison is a "Buyout difference" row; there is no "Difference"
  row.
- **List:** a "vs Jita sell" column showing `−8%` or `+12%`, or `+12% excl. rigs` when rigs were left
  out, with the full wording for screen readers. Rows without a figure show the reason in short form,
  such as "Blueprint" or "Wants items", not a dash.
- **Only on the ships view.** With 2.5% of all item exchanges priceable, the column would be nearly
  empty elsewhere. The column set follows the response and not the URL (pitfall WEB-1). The sort and
  filter are also ships-only: with ships-only off, the client drops the filter and replaces the
  appraisal sort **and its direction** with the defaults. `reconcileSort` in `filters.ts` already
  does this for sorts no visible column explains, but keeps the direction.
- **Rounding:** whole percentages. A ratio from 0.98 to 1.02, before rounding, reads "Within 2% of
  Jita sell"; the list shows "Within 2%". Ten times the value or more reads "10× or more"; one
  shuttle in the sample asked 62,796 times its value.
- **Sort active:** a line above the table says how many matching contracts have no figure.

## 9. Not in this design

Blueprint copy prices, abyssal estimates, regional prices for capitals that are not sold at Jita,
buyouts in the list or sort, resale value, hauling cost, hubs other than Jita, price history, and
alerts based on appraisal. Blueprint copies are 55% of
contracts and would add the most coverage. Pricing them means comparing contracts with each other,
which is a separate design.

## 10. Decisions for Sam

Sam delegated these to a Codex and Claude review: whatever the two agreed on is settled. They agreed on
all nine, and on two more that were missing. The
[decision record](../../audits/market-appraisal-review/decisions.md) has both sides' verdicts and the
reasoning.

### 10.1 Outcomes

| # | Decision | Settled rule | Changed? |
|---|---|---|---|
| 1 | Price source | Forge order book, hourly. The job logs price movement and duration so the interval can be checked (§6) | No |
| 2 | Basis | Jita sell only. The value is labelled "Jita replacement cost" (§8) | Label |
| 3 | Rigs on ships | Left out of the main figure, always stated. The contract page also shows the figure with rigs (§4.3) | Yes |
| 4 | Partial contracts | Never a difference. Unpriced items are named (§8) | Wording |
| 5 | Requested items and auctions | No difference when items are requested. An auction's buyout is compared on the contract page; its starting bid never is (§4.4) | Yes |
| 6 | Capitals | Same rules as every hull, no regional substitute (§4.5) | Yes |
| 7 | Limits | The contract's own quantity, filled from the cheapest orders, instead of the cheapest 5%. 5 orders, 25% of supply, 0.5× to 1.5× ESI's average, 3 hours, 2% (§4.1, §4.2, §6) | Yes |
| 8 | Sort and filter | Ship last, after a gate of 70 hand checks on ship contracts: 45 of the first 50 and all of the first ten, then all of the first ten at two later snapshots (plan, Phase 3) | Yes |
| 9 | Where the list column appears | Ships view only, and the sort and filter with it, enforced by the API too (§7, §8) | Extended |
| 10 | Contracts no longer listed (was missing) | No difference once a contract has left ESI's public list (§4.4) | New |
| 11 | Measuring before release (was missing) | Phase 1 ships as two pull requests, with at least 72 hours of production measurement before the contract page is public (plan, Phase 1) | New |

### 10.2 As first proposed

The recommendations that went into the review, kept for the record. §10.1 replaces them.

| # | Decision | Recommendation | What the alternative costs |
|---|---|---|---|
| 1 | Price source | Forge order book, hourly | Average price: 1 request, but errors as large as the gap being shown |
| 2 | Basis | Jita sell only, labelled as such | Buy and sell together matches other tools, but needs a separate rule for junk bids |
| 3 | Rigs on ships | Leave out and show separately | Counting them: 13 of 28 ships look under value instead of 4 |
| 4 | Partial contracts | Never show a difference | More rows with a figure, and false ones |
| 5 | Requested items and auctions | No difference in this version | Valuing both sides needs a PLEX price source |
| 6 | Capitals | Unpriced in this version | A regional price from as few as 4 orders |
| 7 | Limits: 5% of volume, 5 orders, 25% of supply, 2× band, 3-hour cut-off, 2% "at Jita sell" | Start with these and review at the audit | Tighter limits lose coverage; looser ones let in worse prices |
| 8 | Sort and filter | Ship last, only if at least 45 of the top 50 results survive a manual check | Shipping sooner puts unaudited errors on the first page |
| 9 | Where the list column appears | Ships view only | Shown everywhere, about 97% of rows would have a reason and no figure |

---

## Appendix A — Measurements

**Request budget.** 400 sequential requests, `X-Compatibility-Date: 2026-07-21`, no 420 or 429
responses, all responses cached locally. The brief limited this to a few hundred requests, which
ruled out a full order-book pull; per-type requests were used for prices instead.

**`/markets/prices/`.** One response, 1,135,489 bytes, one-hour cache. 16,378 types; 14,312 with an
average; adjusted price is zero for 7,908.

**Order book.** 426 pages of 1,000. Pages 1, 26, 39, 79, 167, 204 and 335 averaged 237 KB raw and
23 KB gzipped, with no repeated order IDs. Of 7,000 orders, 79% were sell orders at Jita 4-4.
`Expires` and `Last-Modified` were 5 minutes apart. Page times for six pages: 0.5, 0.6, 0.7, 1.1,
1.3 and 9.1 s; the duration range uses their median and mean. `/markets/10000002/types/` has 20
pages of up to 1,000 types.

**Type prices.** Orders were fetched for 84 types; 60 had sell orders at Jita. 42 were chosen for
comparison: 10 hulls, 7 capitals, 8 modules, 6 faction items, 8 thinly traded items, and PLEX,
Tritanium and Large Skill Injector. 35 of them had both an average and a Jita sell price. The other
42 were chosen because they held most of the value in the sampled contracts, so the 60 are not a
random sample of the market.

| Jita 5% price ÷ ESI average, 60 types | Outside the band |
|---|---:|
| Within a factor of 1.1 | 15 |
| Within a factor of 1.25 | 6 |
| Within a factor of 1.5 | 1 |
| Within a factor of 2 | 0 |

**Contracts.** All 32 pages: 31,225 live contracts (30,740 item exchanges, 399 auctions, 86
couriers). Two seeded random samples of item exchanges:

*Sample A: 200 of all 30,740* (736 item rows). Categories overlap; intervals are 95% Wilson.

| Contains | Contracts | Share |
|---|---:|---|
| Blueprint copy | 110 | 55% (48–62) |
| Abyssal or mutated item | 47 | 24% (18–30) |
| Blueprint original | 27 | 14% (9–19) |
| Requested items | 2 | 1% (0.3–4) |
| Ship | 1 | 0.5% |
| **Fully priceable** | **5** | **2.5% (1–6)** |

*Sample B: 70 of the 529 with a volume of 500 m³ or more*, to reach ships. 37 offered a ship, which
suggests roughly 280 ship contracts in The Forge (220–340).

| Ship contracts in sample B | Contracts | Share of 37 |
|---|---:|---|
| Fully priceable | 27 | 73% (57–85) |
| Capital with no Jita sell orders | 4 | 11% |
| Rare hull with no sell orders anywhere in the region | 3 | 8% |
| Requests PLEX | 3 | 8% |

Order prices were fetched for the types making up about 90% of most contracts' value; smaller rows
used ESI's average. For 6 of the 28 ship contracts below, averages supplied most of the value. The
order-count and supply limits were not tested on those rows, so 73% is an upper estimate; the
Leopard contract, for one, fails the 25% supply limit.

**Asking price ÷ value, 28 priced ship contracts** (27 from sample B, 1 from A):

| | Lower quartile | Median | Upper quartile | Below 1.0 |
|---|---:|---:|---:|---:|
| Rigs counted | 0.94 | 1.01 | 1.12 | 13 |
| Rigs left out | 1.03 | 1.12 | 1.36 | 4 |

**Outliers and their causes**

| Contract | Ratio | Cause |
|---|---|---|
| Amarr Shuttle, 1B ISK | 62,796 | Scam or joke ("Back after 8 years, help a noob out") |
| Rupture, 600M ISK | 13.7 | Overpriced, or bait |
| Probe, 4M ISK | 0.60, or 9.3 without rigs | Rigs were 94% of the counted value |
| Two Algos, 18M ISK | 1.5, or 2.7 without rigs | Rigs were 46% of the counted value |
| Orca at 1 ISK, Charon and Vehement at 0 | near 0 | The rest of the price was requested PLEX |

The four still under 1.0 without rigs were a Damavik (0.92), an Echo (0.95), a Deluge (0.96) and a
Dominix (0.9998).

**Simulations.** Memory and CPU: the 7 sampled pages replayed to 426 pages with types spread over
19,500 IDs, giving 336,300 Jita sell orders. Database: 31,000 contracts, 155,000 item rows and
19,500 prices in a throwaway Postgres 16 database; production runs 18. The appraisal timing used a
simplified SQL version of the rules, so the Python version needs its own measurement.

**Not measured:** price movement over time (one snapshot), history, third-party services, a full
pull, production memory, and how long underpriced contracts survive. Cheap contracts sell first, so
a snapshot of live ones leans expensive.

**Method, for a repeat.** Fetch every contract page. Draw both samples with a fixed seed. Fetch
items for each, then names in bulk. Classify rows as in §4.2. Fetch orders by type, largest share of
contract value first. Price each type by sorting its Jita sell orders by price and averaging the
cheapest 5% of units. Ships and rigs were identified by name from the sampled items; production
should use category and group IDs. ESI confirmed that one rig, Large Trimark Armor Pump II, is in
group 773, "Rig Armor", category 7.

## Appendix B — Reasoning and doubts

**Considered and dropped**

- *Launch on the average price and upgrade later.* It is far cheaper, and it was my starting
  assumption. The Rokh and the reversed ship contracts ended it: some of the first figures users see
  would point the wrong way.
- *Fetch only the types found in contracts.* One request per type, so it costs more than a full pull
  beyond 426 types. The 270 sampled contracts already held more than that.
- *Count rigs at half price.* There is no evidence for any particular fraction.
- *Show partial totals as "at least X".* It is true and still misleads: next to a price it reads as
  a comparison.
- *Hide contracts far below value.* Some are real mistakes by sellers and are what a player hopes to
  find. The audit should decide.

**Still uncertain**

- The 5-order minimum cannot tell five sellers from one. If the audit finds inflated items, the next
  step is checking traded volume in market history.
- 28 priced ships is a small sample for setting limits.
- If contract ingestion ever stores an incomplete item list, a requested item could go missing and a
  contract could wrongly become comparable. Appraising only contracts marked complete helps, but
  does not catch a list that was cut short and still marked complete.

**What the Codex review changed** is in the
[decision record](../../audits/market-appraisal-review/decisions.md): mainly pricing the contract's own
quantity, showing ships with and without rigs, and withdrawing the difference once a contract is sold.
The notes in the rest of this appendix predate that review.

**What the author's two review passes changed**

*As a trader looking for a figure that would mislead me:* expired contracts no longer show a
difference; padding and dangerous locations were added to §5 as risks that remain; differences
within 2% read "at Jita sell", since the price is no more exact than that; and the claim that
averages reverse 6 of 28 results now says it is 3 under the recommended rig rule.

*As an engineer checking cost and failure:* the refresh is off by default, because the development
server would restart it on every save; a failed averages request now discards the pull, since
without averages every type would read as disputed; the stored results lost their foreign key; and
the freshness check moved into the query, so a stopped job cannot leave old figures in the sort.

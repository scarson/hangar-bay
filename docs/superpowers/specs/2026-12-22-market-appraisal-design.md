<!-- ABOUTME: Design for valuing a contract's contents against Jita prices and showing the gap to the asking price. -->
<!-- ABOUTME: Compares price sources with measured evidence, sets the "not appraisable" rules, and lists the decisions that are Sam's. -->

# Market appraisal — design

**Date:** 2026-12-22
**Status:** **Awaiting Sam's review. Nothing here is implemented.**
**Plan:** [`2026-12-22-market-appraisal.md`](../plans/2026-12-22-market-appraisal.md) (phased build, blocked on §10)
**Product case:** [`2026-07-26-m5-direction-options.md`](2026-07-26-m5-direction-options.md), "Market
appraisal", which also names the main risk: a wrong number is worse than no number.

All figures were measured on 2026-12-22, 14:21–14:28 UTC, from public ESI (400 requests). Sample
sizes are given with each figure; methods and limits are in [Appendix A](#appendix-a--measurements).
"Jita" means Jita IV - Moon 4, station 60003760, unless stated otherwise.

---

## 1. Summary

**Recommendation:** value a contract at what the same items would cost to buy from sell orders at
Jita, using The Forge order book, refreshed hourly. Show a difference from the asking price only
when every offered item could be priced and the contract asks for nothing but ISK. In every other
case, say why there is no figure.

Four measurements shaped this:

1. **Most contracts cannot be appraised, but most ship contracts can.** Of 200 random Forge item
   exchanges, 5 (2.5%) were fully priceable; the rest were mainly blueprints and abyssal modules.
   Of 37 ship contracts, 27 (73%) were, which is an upper estimate (Appendix A). Ships are the
   default view, so that is where this works.
2. **The one-request price source is not accurate enough.** ESI's average price puts a Rokh at
   140.9M ISK. The cheapest one on sale in Jita was 160.4M. A 150M contract would read as 6% over
   market when it is 6% under the cheapest alternative.
3. **Fitted rigs create false bargains.** Counting rigs, 13 of 28 priced ship contracts asked less
   than their value. Leaving rigs out, 4 did. One Probe went from 40% under its value to 9 times
   its value.
4. **Sorting by the gap brings the mistakes to the top.** Every valuation error that overstates
   value looks like a bargain, so the sort ships last, after a manual audit of its first page.

## 2. What the player is asking

"Is this Rokh cheap enough to fly it back?" The alternative to accepting the contract is buying the
same ship and modules in Jita. So the useful figure is **replacement cost**: sell orders, at Jita,
for the quantities in the contract. It is not what the player would receive for reselling the
contents, and the interface must not suggest that it is.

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

**Selected comparisons** (from 42 comparison types; see Appendix A):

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

The unit price of a type is the **average price of the cheapest 5% of units on sale at Jita**,
weighted by volume.

- **Why not the lowest order.** One cheap unit should not set the price. The two agreed within 2%
  for 59 of 60 types; for the Rifter the lowest order was 15% below the 5% figure.
- **Why not deeper.** Averaging the cheapest 25% raises the price by a median of 0.3%. Averaging
  all of them raises it by 10%, and by up to 8 times, because of orders nobody expects to fill.
- **Why not buy orders or a midpoint.** The same 5% rule on buy orders gave 278 ISK for a Damage
  Control II whose best bid was 310,700, because large junk bids dominate the volume. A usable buy
  figure needs its own outlier rule. This departs from the ecosystem habit of always showing buy
  and sell together ([gap analysis §3.2](2026-08-01-contract-coverage-gap-analysis.md)), so it is
  listed for Sam in §10.

### 4.2 When a type has no usable price

A row is unpriced if any of these holds. The first match is the reason shown.

| Reason | Rule | Evidence |
|---|---|---|
| `blueprint` | Any blueprint, copy or original | 25 single originals asked a median of 8.9× the average price, up to 176×; the price does not reflect research level. 36 single copies asked a median of 0.9% of the original's average price, so pricing them as originals would make almost every one a false bargain |
| `not_on_market` | The type has no market group | Covers abyssal and mutated modules (47 of 200 contracts), which F008 §15.1 records as having none |
| `no_jita_sell_orders` | Nobody is selling it at Jita | 4 of 7 capitals sampled, tournament ships, event items |
| `thin_market` | Fewer than 5 sell orders, or the contract holds more than 25% of the units on sale | 1 of 60 types had fewer than 5. One contract held 60 Leopards against 90 on sale |
| `price_disputed` | Sell price is more than 2× or less than half ESI's average, or there is no average | 0 of 60 types fell outside this band, so it should rarely remove honest prices |

The limits 5, 25%, 2× and 5% are judgements that fit this sample. They are named constants, and
the audit in Phase 3 of the plan is where they get tested.

### 4.3 Rigs

On a contract that offers a ship, **rigs are left out of the value** and listed as "not counted".
Removing a rig destroys it, so its market price cannot be recovered, and ESI does not say whether a
rig is fitted or loose in the cargo hold. All 22 multi-item ship contracts that could be priced
contained rigs, at 1% to 94% of total value.

This understates a ship whose rigs the buyer wants. That is the safer direction, and the detail
page shows the rig total so the buyer can add it back. Rigs sold without a ship are priced normally.

### 4.4 Whole contracts

| State | When | What is shown |
|---|---|---|
| **Complete** | Every offered row is priced or is an excluded rig | The value, and the difference if the contract is comparable |
| **Partial** | Some rows priced, some not | "Priced 12 of 13 items", the reasons, and a subtotal on the detail page only. Never a difference, never sortable |
| **None** | No row priced, or the contract's items are not marked complete by ingestion | The reason |

A partial total must not be compared with the price. One 48M ISK blueprint set had a single
priceable row: a container worth 9,576 ISK.

A complete contract is **comparable** only if all of these hold:

- **It is an item exchange.** An auction's price is its starting bid. 399 of 31,225 live contracts
  were auctions; 165 had a buyout. Comparing the buyout is possible later.
- **It requests no items.** 3 of 37 ship contracts asked for PLEX on top of a token price. One Orca
  was listed at 1 ISK plus 494 PLEX; ignoring the PLEX makes it look almost free. PLEX itself had no
  orders in The Forge, so it cannot be priced from this source.
- **It has an asking price.** A missing price is not zero (pitfall ESI-3).
- **It has not expired.** The detail page still serves expired contracts, and today's prices say
  nothing about an offer that has ended.
- **The prices are fresh** (§6).

### 4.5 Location

The value is always the Jita value, wherever the contract is. 94% of item exchanges are at Jita 4-4,
but only 72% of those with a volume of 500 m³ or more, where the ships are. Hauling cost is not
modelled; the location is already on the row, and the label says "Jita".

Capitals cannot be valued this way. Regional sell orders exist, but only 4 for a Naglfar, spread
from 2.2B to 4.0B. They stay unpriced in this design.

## 5. Manipulation

| Trick | Defence | What remains |
|---|---|---|
| Token price plus requested PLEX or items | Not comparable (§4.4) | None known |
| Title promises more than the contract holds | Titles are never read; the value comes from the item rows | None known |
| Blueprint copy presented as the ship or as an original | Blueprints are never priced | None known |
| Overpriced sell orders on a thin item, to inflate its value | 5-order minimum, and the 2× band around ESI's average | **An item can still be inflated up to 2×** by posting 5 or more orders. ESI does not identify sellers, so orders from one person cannot be detected |
| Contract placed somewhere dangerous, or in a structure the buyer cannot enter | None here; the location is on the row | **The figure takes no account of it** |
| One very cheap order, to make rivals look expensive | 5% of volume rather than the lowest order | Small effect on low-volume items |
| Expensive rigs on a cheap hull | Rigs left out | None known |
| Padding with modules or cargo the buyer does not want | Each item's price and line total are on the detail page, most valuable first | **The value is what the contents cost to buy, wanted or not.** The list shows only the total |

## 6. Storage and refresh

**Prices** go in a new Postgres table, `market_type_prices`: one row per type with sell price, units
on sale, order count, ESI average and `priced_at`. **Not Valkey:** the instance is 25 MB and evicts
keys under pressure (pitfall DEPLOY-3), and an evicted price would look like an unpriceable item.

**The pull must not use the existing paginated fetch.** `get_esi_data_with_etag_caching` stores every
raw page in Valkey. The order book is about 101 MB of JSON, four times the instance, and filling it
would evict user sessions. The pull streams pages, keeps only Jita sell orders, and stores nothing.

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
instance, so its times will be longer.

**Refresh rules**

- ESI rebuilds this data every 5 minutes, so a pull spans several versions and orders can move
  between pages. Duplicates are removed by order ID. An occasional missed order does not matter for
  a type with five or more.
- ESI's averages are fetched first. If any request fails after retries, or the pull yields less
  than half the previous number of types, the whole pull is discarded and the last good prices stay.
- A successful pull replaces the table in one transaction. A type nobody sells any more loses its
  price instead of keeping an old one.
- A 420 or 429 stops the pull until the next hour. Contract ingestion has priority.
- The refresh is **off by default** and enabled in `render.yaml`. A development backend drops its
  tables and restarts on every saved file (pitfall ENV-3), so it would otherwise start a 426-page
  pull each time; about 14 of those in 15 minutes would use up the rate limit.
- On startup the pull is skipped if the stored prices are less than an hour old.

**Contract results** for sorting go in a separate table, `contract_appraisals`, and **not on
`contracts`**. Ingestion updates `contracts` inside one transaction that has run for over an hour
(pitfall DEPLOY-4). An hourly update of the same rows would wait on those locks. The new table has
no foreign key to `contracts`, for the same reason.

One Python function decides every appraisal. The detail page calls it directly; the background job
calls it to fill the table. A second version of these rules in SQL would drift from the first.

The job recomputes every live contract after each price refresh, and appraises newly ingested
contracts after each ingestion run, so they do not wait up to an hour for a figure. It deletes rows
for contracts that are no longer live.

**Staleness.** Every value carries "Jita prices as of 23m ago". After 3 hours without a refresh the
difference is withdrawn from the page, the sort and the filter, and the reason becomes "Jita prices
are out of date". Unit prices stay visible with their age. The query checks the age itself, so a
stopped job cannot leave old figures in the sort. Before the first pull there are no prices, and
every contract gives the reason "Jita prices not loaded yet".

## 7. API

A new `appraisal` object on contract responses:

| Field | Meaning |
|---|---|
| `status` | `complete`, `partial` or `none` |
| `reasons` | Codes from §4.2 and §4.4, for example `blueprint`, `items_requested`, `auction`, `expired`, `prices_stale`, `prices_missing` |
| `basis` | `jita_sell`, so a later basis cannot be mistaken for this one |
| `item_value` | Null unless `complete` |
| `priced_subtotal` | Null unless `partial`. A separate name, so a partial sum cannot pass as a value |
| `ask_to_value` | Price ÷ value. Null unless the contract is comparable |
| `excluded_rig_value` | Rigs left out, or null if there are none or they have no price |
| `priced_rows`, `unpriced_rows` | Coverage |
| `prices_as_of` | When the prices were pulled |

Detail items also get `unit_price` and `unpriced_reason`, which reads `rig_not_counted` for an
excluded rig.

**Sort:** `ask_to_value`, joining `NULLABLE_SORTS`, so contracts without a figure come last in both
directions.

**Filter:** `max_ask_pct`, "asks at most this % of Jita value". A contract without a figure never
matches. The response reports how many were left out for that reason in `unappraised_excluded`,
following the existing `unknown_system_excluded`.

## 8. Interface

- **Wording:** "8% under Jita sell" and "12% over Jita sell". No badge, no "deal", "good" or
  "cheap", and no red or green. The words carry the meaning.
- **Detail page:** under Price in Economics, a "Jita sell value" row and a "Difference" row, then
  coverage and price age. Each offered item shows its unit price and line total, or the reason it
  has none, with the most valuable first. Rigs read "not counted".
- **List:** a "vs Jita sell" column showing `−8%` or `+12%`, with the full wording for screen
  readers. Rows without a figure show the reason in short form, such as "Blueprint" or "Wants
  items", not a dash.
- **Only on the ships view.** With 2.5% of all item exchanges priceable, the column would be nearly
  empty elsewhere. The column set follows the response and not the URL (pitfall WEB-1).
- **Rounding:** whole percentages. Anything within 2% reads "at Jita sell", because the unit price
  itself is no more exact than that. Ten times the value or more reads "over 10×"; one shuttle in
  the sample asked 62,796 times its value.
- **Sort active:** a line above the table says how many matching contracts have no figure.

## 9. Not in this design

Blueprint copy prices, abyssal estimates, capitals, buyout comparison, resale value, hauling cost,
hubs other than Jita, price history, and alerts based on appraisal. Blueprint copies are 55% of
contracts and would add the most coverage. Pricing them means comparing contracts with each other,
which is a separate design.

## 10. Decisions for Sam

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

**What the two review passes changed**

*As a trader looking for a figure that would mislead me:* expired contracts no longer show a
difference; padding and dangerous locations were added to §5 as risks that remain; differences
within 2% read "at Jita sell", since the price is no more exact than that; and the claim that
averages reverse 6 of 28 results now says it is 3 under the recommended rig rule.

*As an engineer checking cost and failure:* the refresh is off by default, because the development
server would restart it on every save; a failed averages request now discards the pull, since
without averages every type would read as disputed; the stored results lost their foreign key; and
the freshness check moved into the query, so a stopped job cannot leave old figures in the sort.

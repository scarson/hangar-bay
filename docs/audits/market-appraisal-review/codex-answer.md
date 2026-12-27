<!-- ABOUTME: Codex's first answer to prompt.md, verbatim (gpt-6.3-astra, high reasoning effort, 2026-12-27). -->
<!-- ABOUTME: An input to the review, not its outcome; decisions.md beside it records what was settled. -->

| # | Decision | Verdict | Reason |
|---|---|---|---|
| 1 | Price source | **AGREE** | The Forge order book answers the replacement-cost question, although the hourly refresh interval remains unvalidated. |
| 2 | Basis | **AGREE** | Jita sell is the right starting point for someone deciding whether to buy a ship to fly. |
| 3 | Rigs on ships | **CHANGE** | Excluding rigs from the headline comparison is defensible, but the design conceals how much that exclusion can change the answer. |
| 4 | Partial contracts | **AGREE** | A subtotal cannot establish whether the asking price is reasonable for the entire bundle. |
| 5 | Requested items and auctions | **CHANGE** | Requested items and auction starting bids prevent comparison, but an explicit buyout supplies a usable purchase price. |
| 6 | Capitals | **CHANGE** | Apply the ordinary Jita eligibility rules to every hull, including capitals, and refuse regional substitutes. |
| 7 | Pricing limits | **DISAGREE** | The cheapest 5% of supply can give the opposite answer from the actual cost of buying the contract quantity, even when every safeguard passes. |
| 8 | Sort and filter | **CHANGE** | The proposed audit can approve a ranking whose five most prominent results are all misleading. |
| 9 | List column | **CHANGE** | Ships-only is the right default, but hiding the column while its sort or filter remains active makes a shared search unintelligible. |

Sam, **decision 7 is the one I would resolve before approving implementation.** It changes what data the refresh job must retain and what the product can honestly claim to measure.

I reviewed the design, build plan, `PRODUCT.md`, and relevant source files at `origin/dev` revision `22bb5d2c`. I checked the published measurements and their arithmetic. I did not independently reproduce the ESI survey. The counterexamples below are hypothetical where identified.

## 1. Price source — AGREE

**Who loses:** A buyer looking at a recently repriced hull, especially immediately after a market-moving event.

The Rokh example is persuasive. A 150M ask is approximately 6.5% above the ESI average and 6.5% below the quoted Jita sell price. The choice of source reverses the conclusion.

The stronger evidence is the three reversals among 28 ship contracts under the recommended rig policy. That is enough to reject averages as a dependable substitute, although it cannot establish a population error rate. Six contracts were themselves priced predominantly using averages, weakening the comparison.

The hourly interval has a different evidentiary status. Appendix A measured no price movement over time, and the estimated 6–16-minute pull duration comes from six pages.

**Rule:** Use the Forge order book hourly, retain the existing failure and rollback protections, and measure actual price movement and pull duration before treating hourly freshness as adequate.

**Confidence:** High on source, low on cadence. Repeated snapshots showing frequent reversals within an hour would justify a shorter interval or stricter withdrawal rules.

## 2. Basis — AGREE

**Who loses:** A trader buying fitted ships to strip and resell, or a buyer who wants the hull and intends to liquidate unwanted cargo.

The Damage Control II example demonstrates that applying the proposed sell-side algorithm to buy orders produces nonsense. It does not establish that useful buy-side pricing is impossible. A best-bid or quantity-specific liquidation calculation remains unexplored.

Nevertheless, `PRODUCT.md` makes the prospective ship buyer the primary user. Replacement cost answers that player's question. The ecosystem survey establishes a convention, not evidence that Hangar Bay's audience needs both figures immediately.

**Rule:** Keep sell-only. Use the detail label **“Jita replacement cost”** and explain that it uses sell orders and excludes hauling, taxes and resale proceeds.

**Confidence:** High. Evidence that a substantial share of users primarily evaluate contracts for resale would change the prioritization.

## 3. Rigs on ships — CHANGE

**Who loses:** A pilot looking for exactly the fitted ship being sold, particularly an inexpensive hull with expensive rigs.

The Probe is the strongest example against the proposed presentation. Its 4M asking price compares with approximately 6.67M including rigs and 430k excluding them. Both calculations describe plausible buyer decisions.

The design calls the former a false bargain without establishing whether the buyer wants the rigs. Their destruction on removal establishes poor recoverability. Their contribution to replacement cost depends on the intended fit.

Similarly, 13 versus four contracts below value measures sensitivity to the accounting policy. It does not establish nine false positives. All 22 priceable multi-item ship contracts contained rigs, making this a central issue.

**Rule:**

- Keep rigs out of the sortable comparison.
- Label that comparison **“Jita replacement cost excluding rigs.”**
- When every rig has a usable price, show the inclusive replacement total alongside the exclusive total on detail.
- When the two totals put the ask on opposite sides of Jita, state **“Comparison depends on whether you want these rigs.”**

Do not invent a depreciation percentage.

**Confidence:** High on disclosure, medium on the default exclusion. Evidence about how buyers use fitted ships could justify making the inclusive total primary.

## 4. Partial contracts — AGREE

**Who loses:** A pilot considering a fully priced 2B ship bundled with one unpriced, apparently incidental item.

That buyer could benefit from knowing how the priced portion compares with the ask. The design still supplies the subtotal and item prices.

The blueprint-container example establishes the danger of presenting incomplete valuations as complete ones. It does not establish how often the reverse situation occurs. However, row counts cannot distinguish a missing 10k item from a missing 10B item.

**Rule:** Preserve the separate `priced_subtotal`, prohibit a difference, and exclude partial contracts from comparison sorting and filtering. Show the identities of unpriced rows prominently.

**Confidence:** High. I would reconsider if an independent method could establish reliable bounds on the missing value.

## 5. Requested items and auctions — CHANGE

**Who loses:** A player who can immediately purchase an auctioned ship at a stated buyout.

The Orca requesting 494 PLEX is decisive evidence against treating its ISK price as the entire consideration. The absence of a Forge PLEX price supports withholding that comparison.

It provides no justification for withholding an auction buyout comparison. Of 399 auctions, 165 had buyouts, approximately 41%. Appendix A does not establish how many are ship auctions with otherwise priceable contents.

The implementation cost is also overstated by grouping these cases together. The backend already exposes `buyout`, and `columns.tsx` already distinguishes starting bids from buyouts.

**Rule:** For an otherwise eligible auction with a positive explicit buyout and no requested items, show **“Buyout vs Jita replacement cost”** on detail. Never compare a starting bid. Keep auction buyouts out of the initial item-exchange ranking.

**Confidence:** Medium-high. I would defer this if a corpus query found negligible eligible ship buyouts or established that the recorded buyout cannot reliably represent an available purchase.

## 6. Capitals — CHANGE

**Who loses:** A buyer looking at a capital-class hull that actually has a sufficiently liquid Jita market.

Four of seven sampled capitals lacked Jita sell orders. That supports withholding prices for those four. It does not establish that every capital must be excluded. The design itself quotes a Jita sell price for a Rhea.

The four Naglfar orders spread between 2.2B and 4.0B are convincing evidence against quietly substituting a regional reference.

**Rule:** Apply identical station, liquidity, quantity and dispute checks to every hull. A capital without eligible Jita orders receives the applicable ordinary reason. Do not introduce a capital-specific exclusion or a regional fallback.

This also resolves the ambiguity between §4.2's general eligibility rules and §4.5's blanket statement about capitals.

**Confidence:** High. Evidence of a capital-specific market mechanic that makes an otherwise eligible Jita order unusable would justify an exception.

## 7. Pricing limits — DISAGREE

**Who loses:** A buyer purchasing several doctrine ships at once, or a buyer considering one ship in a market with substantial overpriced inventory.

The design promises the cost of buying the quantities in the contract. Its algorithm prices a different quantity.

Consider this hypothetical Jita sell book, with prices in millions of ISK.

| Orders | Units | Unit price |
|---|---:|---:|
| Five orders | 100 total | 100M |
| One order | 9,900 | 190M |

Assume an ESI average of 100M and a contract offering one unit for 120M.

The cheapest 5% consists of 500 units. Their weighted price is 172M.

| Calculation | Result |
|---|---:|
| Proposed comparison | **30% under Jita** |
| Actual replacement of one unit | **20% over Jita** |

Every proposed eligibility check passes. There are six orders, ample supply, and the calculated price is within twice the ESI average.

The expensive order affects the result by increasing the number of units included in the cheapest 5%. This is a structural weakness in the estimator.

### What the measurements establish

| Limit | Assessment |
|---|---|
| Cheapest 5% | Agreement within 2% for 59 of 60 selected types supports typical single-unit behavior in that sample. It does not validate quantity-specific purchases. |
| Five orders | Only one sampled type fell below the threshold. There is almost no evidence about its discriminatory power. |
| 25% of supply | The Leopard illustrates concentration risk. No evidence establishes 25% as the correct boundary. |
| 2× average | No sampled type breached it. Consequently, the sample demonstrates no successful rejection of a misleading price. |
| Three hours | No time-series measurements support this cutoff. |
| 2% neutral band | Agreement between two estimators does not establish either estimator's accuracy within 2%. |

### Alternative to build

1. Aggregate offered quantities by type, as Task 1.5 already requires.
2. Calculate the cost of filling that quantity from the cheapest available Jita sell orders, consuming each price level only as necessary.
3. Retain the five-order, 25%-supply and factor-of-two checks provisionally.
4. Use the existing 5% estimator as a diagnostic. If it and the quantity-specific calculation put the contract on opposite sides of the ask outside the neutral band, withhold the comparison as price-sensitive pending audit.
5. Retain three hours provisionally, measuring age from the oldest contributing market observation.
6. Render the neutral range as **“Within 2% of Jita”** rather than asserting equality.

This requires retaining sufficient price-level depth. The single `sell_price` in Task 1.2 cannot reconstruct the cost of different quantities. The memory and storage simulation must therefore be repeated.

**Confidence:** Very high that the proposed estimator can contradict the stated product promise. Medium on the interim safeguards. A representative comparison of actual contract quantities against executable order-book costs would establish whether a simpler approximation is adequate.

## 8. Sort and filter — CHANGE

**Who loses:** The player who opens the cheapest-looking result first, especially if an inflated market price has pushed it to the top.

The proposed threshold permits five failures anywhere in the first 50, including positions one through five.

There is another problem. A valuation within 5% of the hand value can still reverse a displayed 3% discount. The audit's qualitative misleading-result check might catch that, but the acceptance criteria should require it explicitly.

One snapshot after seven days also cannot establish stability across refreshes or expose errors concentrated in particular market conditions.

**Rule:** Keep ranking last. Require all of the following before enabling it.

- Audit the first 50 eligible results at three separate snapshots on different days.
- Require at least 45 of 50 to pass at each snapshot.
- Require all first ten results at each snapshot to pass.
- Fail any result whose independently calculated comparison reverses direction outside the neutral band, regardless of whether its value is within 5%.
- Investigate every repeated failure mechanism before release.

Record the market observation time for each hand check so ordinary price movement can be distinguished from appraisal error.

These are proposed release criteria, not statistically established thresholds.

**Confidence:** High that the current gate is insufficient, medium on the replacement numbers. Repeated independent audits would provide the evidence to revise them.

## 9. List column — CHANGE

**Who loses:** A player who follows a shared appraisal-sorted URL and widens the search beyond ships, or deliberately filters to a priceable non-ship category.

The 2.5% estimate supports keeping the column off the general unfiltered marketplace. It does not establish coverage within filtered subsets. Sample A contained only five fully priceable contracts.

There is also an interaction with existing behavior. `filters.ts` explicitly reconciles sorts that the current column set cannot express, because otherwise no visible header explains the ordering. Task 2.2 makes the appraisal column conditional on ships-only, while Phase 4 does not specify what happens when that condition changes.

**Rule:** Show the column whenever ships-only is active **or** the response corresponds to an active `ask_to_value` sort or `max_ask_pct` filter. Keep it hidden by default elsewhere. Continue deriving visibility from the returned search state, consistent with WEB-1.

**Confidence:** High. A deliberate policy that clears appraisal sorting and filtering when leaving ships-only would also resolve the inconsistency, at the cost of losing useful search state.

---

## The missing decision before Phase 1

**When is a contract still available enough to justify a comparison?**

Section 4.4 checks expiration. The existing product already knows that expiration alone is insufficient.

In `app/backend/src/fastapi_app/services/contract_service.py`:

- `still_listed_by_esi()` at line 155 checks whether a contract was seen in its region's latest ingestion.
- `outstanding_contract()` at line 230 combines listing presence with lifecycle checks.
- The list applies expiration and listing checks at lines 336–341.

The detail endpoint in `api/contracts.py:61` deliberately retrieves contracts by ID without those restrictions. An accepted or withdrawn contract can therefore remain accessible through a shared link with a future expiration date.

Under the proposed rules, that page can calculate a fresh discount for a ship someone has already bought.

**My recommendation:** Preserve historical detail pages and item valuations, but require the existing listing-presence check as well as expiration before displaying a difference. Return `no_longer_listed` when appropriate. Where ingestion freshness cannot establish availability, say so explicitly and withhold the comparison.

Pass that eligibility information into the pure appraisal function. Fresh market data and fresh contract availability are independent requirements.

This needs settling before Task 1.5 because it affects the function inputs, response reasons and detail-page acceptance tests.

## Which recommendations interact badly?

Three combinations deserve explicit tests.

| Decisions | Failure |
|---|---|
| **2 + 3 — Replacement cost and rig exclusion** | A pilot replacing the exact fit sees the Probe as roughly nine times Jita despite being able to save 40% against purchasing the complete fit. |
| **7 + 8 — Estimation and ranking** | An inflated valuation produces a lower ask-to-value ratio, promoting the estimator's largest overstatements to the most visible positions. |
| **8 + 9 — Ranking and column visibility** | A shared or modified search can remain ordered or filtered by a comparison the player cannot see. |

The first interaction is demonstrated by the design's own sample. The second follows directly from the ratio's mathematics. The third follows from the planned interface and the existing URL behavior.

## Is the contract page the right first release?

**Yes, as the first public feature. I would precede it with a measurement phase.**

The detail page is the best place to explain exclusions, show individual prices and let a buyer independently inspect the result. The proposed list-first alternatives would increase exposure to errors before their causes are understood.

However, the plan currently postpones the substantial valuation audit until *after* the list column has been public for seven days. Ten hand-picked contracts and three successful refreshes demonstrate limited operational success. They do not establish valuation reliability.

I would ship in this order:

| Phase | Deliverable | Release condition |
|---|---|---|
| 0 | Internal price collection and appraisal measurements | Complete real pulls alongside ingestion, measure resources and price drift, and compare quantity-specific costs against the proposed estimator. |
| 1 | Contract detail | Independently check representative hulls, fitted ships, bulk bundles, requested-item contracts, missing prices and delisted links before public exposure. |
| 2 | Unsortable list column | Confirm actual comparable coverage and agreement between stored and detail results. |
| 3 | Ranking and filtering | Pass the revised repeated audit. |

Phase 0 can reuse the production-bound collection work. It need not become a separate prototype.

The most important measurement is **the fraction of live ship contracts that receive a trustworthy, actionable comparison under the complete rules**. Appendix A's 73% is explicitly an upper estimate, uses substituted average prices, and does not fully exercise the eligibility checks. It is too early to use that figure as the expected product coverage.

**DONE_WITH_CONCERNS** — Review complete. The quantity-insensitive estimator and missing availability rule are high-severity issues that should block Phase 1 design approval. The remaining concerns can be resolved in their respective phases. No files were edited.

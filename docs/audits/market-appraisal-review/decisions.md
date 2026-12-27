<!-- ABOUTME: Records how Codex and Claude settled the open decisions in the market appraisal design, and why. -->
<!-- ABOUTME: Gives both sides' first verdicts, the agreed rule for each decision, and what the follow-up round changed. -->

# Market appraisal decisions: outcome of the Codex review

**Date:** 2026-12-27
**Result:** all nine decisions are settled, plus two that were missing from the list. Nothing is open for
Sam. The contract page (Phase 1 of the plan) is unblocked.

Sam delegated these decisions: get a Codex review, then go with whatever Codex and Claude agree on.

- **Documents reviewed:** the [design](../../superpowers/specs/2026-12-22-market-appraisal-design.md) and
  the [build plan](../../superpowers/plans/2026-12-22-market-appraisal.md). Both now contain the
  outcomes. The design has the exact rules; if this record and the design differ, the design wins.
- **Codex:** `gpt-6.3-astra`, high reasoning effort, given [`prompt.md`](prompt.md) unchanged. Its first
  answer is in [`codex-answer.md`](codex-answer.md), verbatim. It was told not to edit files and edited
  none.
- **Claude:** `claude-opus-5-6`, which did not write the design. It wrote its verdicts down before
  reading Codex's answer, and Codex did not see them until the follow-up round.
- **Rounds:** the first answer and one follow-up round. No decision needed a second. Codex then checked
  the edited design, plan and this record. It confirmed all eleven outcomes and corrected drafting
  errors, which are fixed.

Neither side repeated the ESI measurements. Both checked the arithmetic in Appendix A of the design and
the claims about existing code against `origin/dev`.

## Outcomes

| # | Decision | Design's recommendation | Codex, first answer | Claude, first view | Outcome |
|---|---|---|---|---|---|
| 1 | Price source | Forge order book, hourly | AGREE | AGREE | **Settled as recommended.** Every refresh also logs its duration and how many types moved more than 2% |
| 2 | Basis | Jita sell only | AGREE, with a new label | AGREE | **Settled as recommended, relabelled.** The value is "Jita replacement cost"; the difference still reads "8% under Jita sell" |
| 3 | Rigs on ships | Leave out, show separately | CHANGE | CHANGE | **Settled, changed.** Left out of the main figure, which says "rigs not counted". The contract page also shows value and difference with rigs, and says so when the two point opposite ways |
| 4 | Partial contracts | Never a difference | AGREE | AGREE | **Settled as recommended.** The page names the first three unpriced items and why |
| 5 | Requested items and auctions | No difference | CHANGE: compare buyouts | AGREE | **Settled, changed.** Requested items: no difference. Auctions: the buyout is compared, on the contract page only; the starting bid never is |
| 6 | Capitals | Unpriced | CHANGE | CHANGE | **Settled, changed.** The ordinary rules apply to every hull. No regional substitute |
| 7 | Limits | Cheapest 5% of units; 5 orders; 25% of supply; 2× band; 3 hours; 2% | DISAGREE | CHANGE: tighter upper band | **Settled, changed.** Price the contract's own quantity from the cheapest orders up. Band 0.5× to 1.5× ESI's average. 5 orders, 25%, 3 hours and 2% stay |
| 8 | Sort and filter | Last, if 45 of the top 50 survive a check | CHANGE: three checks of 50, first ten all pass | CHANGE: ships only | **Settled, changed.** Last, after 70 checks: 45 of the first 50 including all of the first ten, then all of the first ten at two later snapshots at least 24 hours apart |
| 9 | List column | Ships view only | CHANGE: also show it when the sort or filter is active elsewhere | AGREE | **Settled as recommended, and extended.** Column, sort and filter exist only on the ships view, and the API enforces it |
| 10 | Contracts no longer listed | Not in the list | Named as missing | Named as missing | **Settled, new.** No difference once `still_listed_by_esi()` is false. Reason `no_longer_listed`; item values stay |
| 11 | Measuring before release | Not in the list | A measurement phase before Phase 1 | Not raised | **Settled, new.** Phase 1 becomes two pull requests, with at least 72 hours of production measurement between them |

## Why the rules changed

### Price the contract's own quantity (decision 7)

This is the most important change, and Codex found it. The design promises the cost of "the quantities
in the contract" and then averages the cheapest 5% of all units on sale, which is a different quantity.

Codex's hypothetical case: 100 units at 100M, 9,900 at 190M, an ESI average of 100M, and a contract
offering one unit for 120M. The cheapest 5% is 500 units averaging 172M, so the page would say "30%
under Jita" when a replacement costs 100M. Every safeguard in the design would have passed. Claude
checked the arithmetic and had noticed only that the 5% price was being applied to as much as 25% of
supply, which it had judged acceptable because that error understates the value. Codex's case shows an
error in the harmful direction.

Filling the quantity from the cheapest order up is also harder to manipulate: expensive orders added on
top no longer raise the figure, although they can still help an item pass the 5-order and 25% limits. It costs storage, because one price per type is not enough. The table
keeps price levels for the cheapest quarter of supply, which is as deep as the 25% limit can ever need.

**Considered and dropped:** Codex first proposed keeping the 5% estimator as a check, and withholding the
difference when the two estimates put the asking price on opposite sides of Jita, both outside the 2%
neutral band. Claude objected that this would have withheld the correct answer in
Codex's own example, because of the estimator known to be wrong. Codex withdrew it.

**The upper limit of 1.5×** was Claude's proposal. An overstated value creates a false bargain, so that
side deserves the tighter limit. In Appendix A it would have excluded 1 of 60 types (Yan Jung Null
Shell, 1.9×). Codex agreed, and added that the sample used the 5% estimator, so it does not show how
many contracts the limit will exclude. The job therefore counts rejections per reason.

### Show ships with and without rigs (decision 3)

Both sides found the same weakness. The design called the figures that include rigs "false bargains", but
13 contracts under value against 4 shows only that the choice matters, not which choice is right. The
Probe at 4M is about 9 times its value without rigs and 40% under it with them. Both are true, for
different buyers. Leaving rigs out remains the safer default.

Claude added a count of excluded rigs, because a null rig value could mean "no rigs" or "rigs without a
price". Codex added that the figures with rigs must also require a complete contract. Otherwise a ship
with priced rigs and an unpriced abyssal module would get a difference that decision 4 forbids.

### Compare auction buyouts (decision 5)

Claude first agreed with deferring this, and changed its view. A buyout is a price a player can pay now,
the backend already returns it, and the comparison reuses everything else. The contract page currently
labels a starting bid "Price" and does not show the buyout, so that is corrected in the same task. Codex
added that a missing starting bid must not block the comparison, and that rigged ships at auction get
the same two figures as any other ship.

How many auctions offer a ship is not known. Of 31,225 contracts, 165 had a buyout.

### Use the ordinary rules for capitals (decision 6)

"Capitals unpriced" could have been built as a category exclusion, although the design itself quotes a
Rhea at 6.40B from Jita sell orders. Both sides wrote the same replacement rule independently.

### Keep sort and filter to ships (decisions 8 and 9)

Codex wanted the column to appear wherever the sort or filter was active, so that a shared link could
explain its own order. Claude objected that the audit covers ship contracts only, and that 5 of 200
contracts could be priced across the whole market, so sorting the rest would publish the unaudited order
that decision 8 exists to prevent. Codex agreed, and pointed out that a rule in the web client alone
leaves the public API open. The API therefore rejects the combination with a 422.

On the audit, Codex asked for three checks of 50, and for the first ten to be all correct, because five
failures could otherwise be the first five results. Claude accepted the second part and questioned the
first: one person does these checks by hand in the game. They settled on 50, then 10, then 10. What that
gives up is repeat coverage of ranks 11 to 50.

### Contracts that are already gone (decision 10)

Both sides named this as the missing decision. A contract that was accepted or withdrawn keeps a future
expiry date. The list hides it with `still_listed_by_esi()`, but the contract page serves it, so a shared
link could show "40% under Jita sell" for a ship someone has already bought.

Codex first wanted a further limit on the age of contract data. It withdrew that: when ingestion stalls,
the list deliberately keeps showing contracts, and a second rule would contradict it.

### Measure before the page is public (decision 11)

No full order-book pull has ever been run, price movement was never measured, and the 73% of ship
contracts said to be priceable is an upper estimate. Codex proposed a separate phase. Claude proposed
two pull requests inside Phase 1. Codex accepted, on condition that the appraisal function is in the
first one, because the share of contracts that can be appraised cannot be counted without it.

## The three closing questions

These are Claude's answers after the follow-up round. Codex's first answers are in
[`codex-answer.md`](codex-answer.md).

**Which decision was missing?** Availability: whether a contract that has left ESI's public list may still
show a difference. It affects the inputs of the appraisal function, so it had to be settled before
Phase 1. It is decision 10.

**Which recommendations combine badly?** Five combinations, each now covered by a rule or a test:

- *Replacement cost and no rigs:* someone replacing an exact fit was told the opposite of the truth. The
  page shows both figures.
- *An inflated value and a sort by the gap:* the sort puts the largest overstatements first. The quantity
  fill and the 1.5× limit reduce them, and the first ten results must all pass the audit.
- *A ships-only column and a sort that works everywhere:* the list could be ordered by a figure nobody
  could see. All three are ships-only.
- *A stored result and late item data:* a contract stored as "none" while its items were incomplete would
  have kept that result until the next hourly refresh. The same applies to an asking price that changes
  while the items are skipped. The plan recomputes both kinds after each ingestion run.
- *No price rows for a contract and no prices at all:* both look like an empty query result. The age of
  the whole price table is read along with the rows, so the two reasons stay different.

**Is Phase 1 the right first step?** Yes. The contract page shows each item's price beside the total, so a
reader can check it, and it ranks nothing. Prices should be collected and measured in production before
the page is public, which is decision 11.

## What is still uncertain

None of this blocks Phase 1. Each item names where it gets measured.

- **The hourly interval** rests on one snapshot. The first pull request of Phase 1 logs price movement.
- **The limits** (5 orders, 25%, 0.5× and 1.5×) fit a sample of 60 types that was not random, priced with
  the estimator that has been replaced. The same logs count what each limit rejects.
- **Cost of the price levels.** The design's memory and storage figures assumed one price per type. The
  plan stops the build if memory exceeds 400 MB.
- **The audit thresholds** are release criteria chosen by judgement, not statistical bounds.

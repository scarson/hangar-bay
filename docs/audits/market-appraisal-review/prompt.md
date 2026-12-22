<!-- ABOUTME: Prompt for a cross-model review of the nine open decisions in the market appraisal design. -->
<!-- ABOUTME: Piped to `codex exec`; the answer is recorded beside this file once the review has run. -->

You are an independent, adversarial reviewer of a design that is not built yet. Do not edit any file.

`.private-journal/` and `.serena/` are out of scope. The checkout may be on another branch, so read
the documents from the remote branch:

- `git show origin/dev:docs/superpowers/specs/2026-12-22-market-appraisal-design.md` (the design)
- `git show origin/dev:docs/superpowers/plans/2026-12-22-market-appraisal.md` (the build plan)
- `git show origin/dev:PRODUCT.md` (what the product is for)

Read other files the same way when a claim about existing code matters.

The feature shows what a contract's contents would cost at Jita beside its asking price. The design's
section 10, "Decisions for Sam", lists nine decisions with a recommendation for each. Another model
wrote the recommendations. Your job is to find out which of them are wrong, not to confirm them.

For each decision, 1 to 9:

1. Name the most plausible contract or player for whom the recommendation gives a misleading result
   or withholds a useful one.
2. Check the evidence the design cites. Say when a sample is too small, a figure does not support the
   conclusion, or an option was dismissed without evidence. Appendix A has the measurements.
3. Give a verdict:
   - `AGREE`: build it as recommended.
   - `CHANGE`: right direction, but state the exact rule, number or wording to use instead.
   - `DISAGREE`: state which alternative to build and why.
4. Say how confident you are, and what evidence would change your mind.

Then answer three more questions:

- Which decision is missing from the list and must be settled before the first phase, the contract
  page, is built?
- Can two of the recommendations combine to give a wrong or confusing result?
- Is the first phase the right first thing to ship? If not, what is?

Drop any finding you cannot defend against the design's own evidence. Start with a table of the nine
decisions, each with its verdict and one sentence of reasoning. Put the detail after it.

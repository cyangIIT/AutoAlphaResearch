# Architecture

This document explains how the pieces fit together. It describes the full system; the public
excerpt in this repository includes the parts marked **[included]** and omits the proprietary
signal library, data panel, and idea logs (marked **[private]**).

## Design principle

Idea generation used to live *inside* the expensive validation cycle, where a `$0` gate could
block the whole cycle — so a drained idea inbox throttled everything to a crawl. The system was
re-shaped into **independent tracks** so cheap, continuous search never waits on expensive
validation, and expensive validation never runs without a real candidate.

Every scheduled tick runs the tracks in order and writes **one structured record**, so
"the tick succeeded" is separable from "the scout ran", "validation ran", and "a full cycle
completed". There is **no starvation guard**: a drained inbox simply yields zero test-now
candidates and validation is skipped — the scout still ran, so the program keeps searching at
bounded cost.

## The four tracks

### Track A — Scout `[included: prompt]`
A cheap, fast model reads recent papers, practitioner posts, and macro news for genuinely new,
point-in-time-testable ideas. It is bounded by a short prompt, a hard wall-clock timeout, and a
max-cards cap. Every candidate is normalized to the shared card schema and deduped against the
registry. **"Nothing new this tick" is a valid, honest result** (the scout returns an empty set).

- Brief: [`prompts/scout_prompt.md`](../prompts/scout_prompt.md)
- Contract: `engine/card_schema.py`

### Track B — Triage `[included]`
Deterministic Python, **zero model tokens**, runs every tick. It sorts each normalized card into
exactly one bucket using only the registry and the panel's known inputs:

| Bucket | Meaning |
|---|---|
| `TEST_NOW` | fresh, on-panel, non-duplicate, above the priority bar — the **only** thing that unlocks a validation cycle |
| `DATA_UNLOCK` | promising but blocked by missing data → handed to Track C |
| `WATCHLIST` | on-panel but below the priority bar, or needs an engine extension |
| `REJECT_DUPLICATE` | already tested / materially equivalent to a prior terminal verdict |
| `REJECT_UNTESTABLE` | vague (no design/hypothesis/mechanism) or flagged not point-in-time-safe |

- Module: [`engine/triage_inbox.py`](../engine/triage_inbox.py)

### Track C — Data-Unlock `[included: not shown]`
When a real idea is blocked by missing data, instead of re-discovering it every tick, it is
captured **once** into a durable, scored backlog with a single active project. A bounded planning
run (at most every N hours) turns the active project into a **point-in-time-safe build plan plus
an explicit human action**. The planner never claims data was acquired and never bypasses
paywalls, terms-of-service, authentication, or licensing. (The manager module is part of the
private system and is not included in this excerpt.)

### Track D — Validation `[included: gate/orchestration logic]`
The full audit — runs **only** when Track B produced at least one `TEST_NOW` candidate.

1. **Freeze** a pre-registration (`prereg.json`) with a `sha256`, before any backtest.
2. Run the deterministic audit battery on a point-in-time panel.
3. For any survivor, spawn a **separate, stronger adversarial agent instructed to refute it by
   default.**
4. Write honest verdicts and a next-cycle backlog.

- Orchestration + gate mapping: [`engine/run_cycle_tests.py`](../engine/run_cycle_tests.py)
- Brief: [`prompts/validation_prompt.md`](../prompts/validation_prompt.md)
- The signal-construction library and the audit primitives it calls (`build_signal`, the
  backtest engine, the evaluation battery) are **[private]**.

## The audit battery (frozen gates)

A design must clear all of these, all frozen before results exist:

- **Predictive t > 2** on the net-of-cost spread.
- **Beats a synthetic null** — a within-date permutation null; the Probabilistic Sharpe Ratio is
  measured against the null median and 95th percentile, not against zero.
- **Deflated Sharpe Ratio > 0.95**, deflated by the **cumulative** trial count across the whole
  program (see below). This is usually the binding constraint.
- **Cost survives** a sweep to a realistic break-even.
- **Not a sector bet** — a cap on maximum sector concentration.
- **Holdable long-only** — the borrow-free, long-only book must also carry an edge, not just the
  long/short spread.
- **IS/OOS split** — in-sample and out-of-sample Sharpe must be consistent.
- **Factor-residual alpha** — regressed on FF5 + momentum, the residual alpha must be real (not
  rentable factor beta).

### Why the bar *rises*

The Deflated-Sharpe deflation uses `n_trials = (everything ever tested) + (designs in this
cycle)`. Every trial the program takes raises the expected maximum Sharpe under the null, so the
threshold a new "discovery" must clear goes **up** over time. This is what makes an honest
multiple-testing correction: the more you search, the more a good-looking backtest is likely to
be luck, and the audit is designed to reflect that rather than hide it. The bar is never reset.

Trials are deflated **within a universe family** (e.g. large-cap vs. small-cap are different
selection problems), so exploring a genuinely new universe is not penalized by unrelated prior
trials — while the original family keeps its full cumulative count. This is a scoping rule, not a
loophole.

## The registry — the "never re-test" guarantee `[included]`

A single append-only log is the source of truth for what has been tried. Each idea gets a stable
**dedup key** (a hash of family + normalized signal spec) and a **canonical key** (a hash of the
structured design + core backtest parameters). Before any test, the scout and the runner check
the registry; identical keys are skipped and near-matches are surfaced. This is what stops the
search from looping and what makes the Deflated-Sharpe trial count meaningful.

- Module: [`engine/registry.py`](../engine/registry.py)

## Safety wrapper `[included]`

Every model call in the system — scout, validation, planning — goes through a single wrapper so
the research-only safeguards live in exactly one place and cannot drift per-stage:

- Brokerage **order/cancel tools are disallowed on every single call.** The system never trades.
- The model tier is a required argument; nothing self-escalates to a more expensive model.
- A hard wall-clock timeout bounds every run.
- A mock mode lets the whole loop run in tests and dry-runs **without spending any tokens.**

- Module: [`engine/claude_runner.py`](../engine/claude_runner.py)

## Observability `[included]`

Every model call's cost is attributed **by stage** to a spend ledger, so the system can report
scout vs. validation vs. data-unlock spend separately, and distinguish *scheduler tick fired* ≠
*scout ran* ≠ *validation ran* ≠ *full cycle completed*.

- Module: [`engine/attach_usage.py`](../engine/attach_usage.py)

## Integrity rules (non-negotiable)

- Pre-register and freeze specs and gates **before** results exist.
- Never lower a gate to make something pass; if a design fails, archive it — don't tune it back.
- Never re-test a logged idea.
- The Deflated-Sharpe bar rises with the cumulative trial count and is never reset.
- Report the holdable long-only book alongside the long/short spread.
- Data-unlock planning never claims data was acquired and never bypasses paywalls/ToS/licensing.
- **No backtest outcome approves live capital** — promotion to a paper account is a separate,
  explicit, human-gated step.

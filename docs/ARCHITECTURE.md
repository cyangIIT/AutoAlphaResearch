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

### Three layers of trust, not one undifferentiated pile of "the AI"

Every stage in the system falls into exactly one of three roles, and — this is the part that's
actually enforced, not just documented — each one is only *able* to do the job it's assigned:

1. **Python is the judge.** Every backtest, every cost model, every statistical test, every
   pass/fail decision is deterministic code. No language model computes a number that a verdict
   depends on.
2. **Inexpensive models are research assistants.** They read the news, draft hypotheses, and
   write up structured research cards constantly and cheaply. They propose; they never decide,
   and their tool access makes it structurally impossible for them to do otherwise (see
   [Safety wrapper](#safety-wrapper-included) below).
3. **A frontier model is a rare specialist**, reachable only in two narrow places: attacking a
   survivor from several independent angles at once before it can be promoted (Track D), and
   periodically challenging the whole program's search direction (Track E). It is never asked to
   compute a statistic, and it cannot write anything back directly.

## The tracks (four continuous, one periodic)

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
The full audit — runs **only** when Track B produced at least one `TEST_NOW` candidate. The
numbers here are computed by plain Python whether or not a model is anywhere in the loop — a
model-orchestrated cycle and the fully deterministic batch path (below) call the exact same
compute function and are verified to produce byte-identical results.

1. **Freeze** a pre-registration (`prereg.json`) with a `sha256`, before any backtest. A card's
   own `bt` (its search direction — universe, cadence, cost assumptions) is carried in VERBATIM,
   but every cost/borrow parameter is first passed through a **one-way clamp**: a card may always
   make its own test *stricter*, never cheaper than the universe's frozen cost floor.
2. Run the deterministic audit battery on a point-in-time panel.
3. For any survivor, run a **panel of independent adversarial reviews** — several separate,
   stronger-model passes, each attacking from a different angle (data leakage, factor crowding,
   real-world cost/capacity), instructed to refute by default. Promotion into the curated
   real-alpha home requires *all* of them to independently conclude the finding survives; any one
   dissent, or an inconclusive review, withholds promotion for human judgment.
4. Write honest verdicts and a next-cycle backlog.

- Orchestration + gate mapping: [`engine/run_cycle_tests.py`](../engine/run_cycle_tests.py)
- The high-throughput batch path (many candidates at once, same compute, plus the refutation
  panel and promotion logic): [`engine/parallel_research.py`](../engine/parallel_research.py)
  `[included]`
- Brief: [`prompts/validation_prompt.md`](../prompts/validation_prompt.md)
- The signal-construction library and the audit primitives it calls (`build_signal`, the
  backtest engine, the evaluation battery) are **[private]**.

### Track E — Program Review `[included]` (periodic, frontier-tier)
Everything above runs continuously and cheaply. This track is the opposite: rare, expensive, and
strategic rather than computational. On a deterministic trigger (the registry crosses a record-
count threshold, enough time has elapsed, or an implausible result was just quarantined as a
likely artifact), a frontier-tier model reads a compact, fully computed dossier of program state
— coverage of the search grid, verdict history, scout yield, spend — and is asked to do the one
thing the other tracks structurally cannot: challenge whether the *search itself* is still well
aimed. Its output is a written critique plus a handful of new direction proposals, which re-enter
the pipeline as ordinary cards, through the same triage and audit gates as anything else. It has
no path to change a verdict, a gate, or a piece of state directly — its tool access is read-only
by construction, matching the safety wrapper's per-stage policy below.

- Module: [`engine/program_review.py`](../engine/program_review.py)
- Brief: [`prompts/program_review_prompt.md`](../prompts/program_review_prompt.md)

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

Every model call in the system — scout, validation, planning, review — goes through a single
wrapper so the research-only safeguards live in exactly one place and cannot drift per-stage.
This is the literal enforcement point of the system's three-layer trust model: **Python computes
every result; inexpensive models may only propose; a frontier model is reachable only where the
architecture explicitly allows it, and even then cannot write anything back directly.**

- Brokerage **order/cancel tools are disallowed on every single call.** The system never trades.
- **Per-stage tool policy.** A cheap, high-frequency stage (idea-sourcing) has its write, shell,
  and sub-agent tools stripped at the wrapper level — not just discouraged by the prompt. It is
  not merely told it shouldn't edit a file or run a command; it is not given the tool to do it
  with. A review-tier call additionally loses network access, since its job is to read what
  Python already computed, not to go find new information.
- **Per-stage model-tier limits.** Each stage has an explicit allow-list of model tiers; nothing
  can self-escalate to a more expensive or more capable model than its role warrants.
- **A daily spend cap.** Once a stage (or the whole program) crosses its budget for the day, the
  wrapper refuses the call outright rather than letting a runaway loop keep spending.
- A hard wall-clock timeout bounds every run.
- A mock mode lets the whole loop run in tests and dry-runs **without spending any tokens.**

- Module: [`engine/claude_runner.py`](../engine/claude_runner.py)

## Gate integrity `[included]`

"Never lower a gate" is only a checkable promise if every gate lives in one place. A single
frozen manifest holds every statistical threshold in the system — the predictive-t bar, the
Deflated-Sharpe bar, cost floors per universe, the anomaly-quarantine thresholds, the minimum
signal coverage a design must clear before it's even allowed to spend validation budget — under
one version tag and one content hash. That hash is stamped onto every result the system produces
and pinned in a test, so a change to an evidence standard is a visible, diffable, testable event —
never a quiet edit three functions deep in an unrelated file.

- Module: [`engine/gates.py`](../engine/gates.py)

## Tamper evidence `[included]`

Determinism is only meaningful relative to a fixed (code, data, gate) triple — a deterministic
function of silently-drifting inputs still drifts. Three checks run every cycle:

- **The code itself is sealed.** This repository (and the private engine it excerpts) is under
  version control; an uncommitted change to the judge's own logic is flagged as drift rather than
  silently taking effect.
- **The registry is hash-chained.** Every appended tested-idea record carries a hash of the
  record before it, so the append-only ledger — the "never re-test, never re-litigate a verdict"
  guarantee — is provable, not just a house rule. `registry.py verify` walks the chain.
- **Every result is stamped** with the gate manifest's version/hash, the fixed synthetic-null
  random seed, and a fingerprint of the exact data panel it ran against — so "these two runs
  produced the same numbers" is a claim you can actually check, not just assert.

- Module: [`engine/integrity.py`](../engine/integrity.py)

## Observability `[included]`

Every model call's cost is attributed **by stage** to a spend ledger, so the system can report
scout vs. validation vs. data-unlock spend separately, and distinguish *scheduler tick fired* ≠
*scout ran* ≠ *validation ran* ≠ *full cycle completed*.

- Module: [`engine/attach_usage.py`](../engine/attach_usage.py)

## Integrity rules (non-negotiable)

- Pre-register and freeze specs and gates **before** results exist.
- Never lower a gate to make something pass; if a design fails, archive it — don't tune it back.
  Since the gate manifest is hashed and pinned, "lower a gate" now also means "fail a test."
- A model-authored parameter may only ever make its own test *stricter* — never cheaper, never
  looser — and every such clamp is disclosed, not applied silently.
- Never re-test a logged idea; the registry's hash chain makes the ledger itself tamper-evident.
- The Deflated-Sharpe bar rises with the cumulative trial count and is never reset.
- Report the holdable long-only book alongside the long/short spread.
- Data-unlock planning never claims data was acquired and never bypasses paywalls/ToS/licensing.
- **No backtest outcome approves live capital** — promotion to a paper account is a separate,
  explicit, human-gated step.

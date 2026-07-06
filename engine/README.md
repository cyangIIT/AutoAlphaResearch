# engine/ — the framework excerpt

These files are a **readable excerpt** of the research loop. Some run standalone on the Python
standard library; others are included so you can *read* the architecture but depend on the
private signal library and data panel, which are intentionally not published here.

Python 3.9+ · standard library only for the runnable core (no `pip install` needed).

## Runs standalone (deterministic, `$0`, no model, no data)

| File | What it is | Try it |
|---|---|---|
| `registry.py` | The tested-ideas registry: dedup keys, the "never re-test" guarantee, a tamper-evident hash chain over every appended record, and stats over what has been tried. | `python registry.py stats` · `python registry.py check --text "value quality"` · `python registry.py verify` |
| `card_schema.py` | The normalized idea-card contract shared across tracks, including a one-way clamp on model-authored backtest parameters (cost floors only ever rise, never fall). Includes a tiny self-demo. | `python card_schema.py` |
| `triage_inbox.py` | Track B: deterministic, zero-model triage that classifies an idea inbox, including a deterministic priority score that a model's own number can never exceed. | `python triage_inbox.py` |
| `claude_runner.py` | The single safety-enforcing model-call wrapper: order tools disabled on every call, PLUS a per-stage tool policy (a scout-tier call can't write files or run shell commands even if asked) and per-stage model-tier limits (no stage can self-escalate to a frontier model) and a daily budget breaker. Mock mode spends no tokens. | reads standalone; its live path needs a model CLI |
| `gates.py` | The frozen, hashed manifest of every statistical gate constant in the system — one file, one content hash, so "did anyone loosen a bar" is a diffable, testable question. | `python gates.py` |
| `integrity.py` | Runtime tamper-evidence: is this very repo's tracked code unmodified since its last commit, and is the registry's hash chain intact. (Try it — this repository IS sealed by this mechanism.) | `python integrity.py` |
| `program_review.py` | The periodic "research lead" stage: builds a deterministic dossier of program state (registry coverage, the unexplored search grid, scout yield) that a rarely-invoked frontier model reviews. The dossier itself needs no model. | `python program_review.py --dossier` · `python program_review.py --status` |

> Note: with the private signal library absent, `card_schema.py` falls back to a built-in list of
> **published** factor blocks, so `triage_inbox.py` still runs and demonstrates the logic.

## Reference-only (read these; they need the private pieces to execute)

| File | What it is | Depends on |
|---|---|---|
| `orchestrate_tick.py` | The one-tick orchestrator — the clearest single-file view of the architecture, including the integrity check and the research-lead review stage. | the scout/data-unlock track modules (not included) |
| `run_cycle_tests.py` | Track D: frozen pre-registration → backtest → audit battery → verdict → registry. The gate mapping, the cumulative Deflated-Sharpe deflation (by universe family), and the promotion logic are all here. | the private signal library + point-in-time factor panel |
| `attach_usage.py` | Per-stage cost/token accounting for spend-by-stage observability. | the reporting module (not included) |
| `parallel_research.py` | The process-pool batch drain: runs the SAME deterministic compute as the serial path (byte-identical, verified) across many candidates at once, plus the 3-lens adversarial refutation panel that gates promotion into the curated real-alpha home. | the queue/registry/enhancement modules (not included) |

## What's private (not in this repo)

- The **signal library** (`build_signal` and the factor math it dispatches).
- The **point-in-time factor panel** and all market/fundamental/alternative data.
- The **backtest engine** and the **audit primitives** (`neutralize`, `run_backtest`,
  `evaluate_design`) that `run_cycle_tests.py` calls.
- The **idea logs**, the full tested-ideas history, and the strategy notes.
- The scout and data-unlock **track modules**, the research queue, and the scheduler wiring.

The point of the excerpt is the *discipline*: how ideas are deduped, how a cycle is frozen before
it runs, how the multiple-testing bar rises, how a model is structurally prevented from writing
its own grade, and how nothing here is allowed to trade.

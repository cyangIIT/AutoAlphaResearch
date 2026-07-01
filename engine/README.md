# engine/ — the framework excerpt

These files are a **readable excerpt** of the research loop. Some run standalone on the Python
standard library; others are included so you can *read* the architecture but depend on the
private signal library and data panel, which are intentionally not published here.

Python 3.9+ · standard library only for the runnable core (no `pip install` needed).

## Runs standalone (deterministic, `$0`, no model, no data)

| File | What it is | Try it |
|---|---|---|
| `registry.py` | The tested-ideas registry: dedup keys, the "never re-test" guarantee, and stats over what has been tried. | `python registry.py stats` · `python registry.py check --text "value quality"` |
| `card_schema.py` | The normalized idea-card contract shared across tracks. Includes a tiny self-demo. | `python card_schema.py` |
| `triage_inbox.py` | Track B: deterministic, zero-model triage that classifies an idea inbox. | `python triage_inbox.py` |
| `claude_runner.py` | The single safety-enforcing model-call wrapper (order tools disabled on every call; mock mode spends no tokens). | reads standalone; its live path needs a model CLI |

> Note: with the private signal library absent, `card_schema.py` falls back to a built-in list of
> **published** factor blocks, so `triage_inbox.py` still runs and demonstrates the logic.

## Reference-only (read these; they need the private pieces to execute)

| File | What it is | Depends on |
|---|---|---|
| `orchestrate_tick.py` | The one-tick orchestrator — the clearest single-file view of the three-track architecture. | the scout/data-unlock track modules (not included) |
| `run_cycle_tests.py` | Track D: frozen pre-registration → backtest → audit battery → verdict → registry. The gate mapping, the cumulative Deflated-Sharpe deflation (by universe family), and the promotion logic are all here. | the private signal library + point-in-time factor panel |
| `attach_usage.py` | Per-stage cost/token accounting for spend-by-stage observability. | the reporting module (not included) |

## What's private (not in this repo)

- The **signal library** (`build_signal` and the factor math it dispatches).
- The **point-in-time factor panel** and all market/fundamental/alternative data.
- The **backtest engine** and the **audit primitives** (`neutralize`, `run_backtest`,
  `evaluate_design`) that `run_cycle_tests.py` calls.
- The **idea logs**, the full tested-ideas history, and the strategy notes.
- The scout and data-unlock **track modules**, and the scheduler wiring.

The point of the excerpt is the *discipline*: how ideas are deduped, how a cycle is frozen before
it runs, how the multiple-testing bar rises, and how nothing here is allowed to trade.

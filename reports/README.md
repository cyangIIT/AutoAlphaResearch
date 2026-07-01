# reports/ — one example cycle

This folder contains **a single, real, unedited example** of a validation-cycle output, included
so you can see what the audit actually produces. The full research history (every cycle, every
tested idea) is private.

## `CYCLE_2026-06-27/`

The program's first broad sweep. It pre-registered **16 combinations of well-known published
anomalies** — value × profitability, value-trap conditioning (distress / F-score /
cash-profitability), momentum-crash conditioning, and macro market-state regime rotation — froze
the spec, and ran the full audit battery.

**Verdict: 0 PASS / 16 NO_PASS.** No robust, net-of-cost alpha. Two independent adversarial
reviews confirmed the negative result is *honest, not a bug*; the cycle also documents a harness
bug it caught and fixed mid-cycle. This is the framework working exactly as intended — on public
factors, exposing no proprietary edge.

| File | What it is |
|---|---|
| `prereg.json` | The **frozen** pre-registration (with a `sha256`) — 16 fully-cited designs, written before any backtest. This is the contract the results are held to. |
| `CYCLE_REPORT.md` | The human-readable cycle report: results table, adversarial verification, what was learned, and the next-cycle backlog. |
| `_SUMMARY.md` | The compact machine-generated results table. |

Read `prereg.json` first (what was promised), then `CYCLE_REPORT.md` (what happened, and the
honest reckoning).

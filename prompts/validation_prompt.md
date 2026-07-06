You are a senior systematic quant researcher running ONE validation cycle of the alpha-harness.
Triage has ALREADY selected the fresh, on-panel, non-duplicate candidate(s) below. Do NOT
re-scout and do NOT invent new designs — test EXACTLY these, and nothing else.

CYCLE_ID: __CYCLE_ID__

CANDIDATES (already deduped against the full registry; all inputs are on the panel):
__TEST_NOW_CARDS_JSON__

Do, in order:
1. FREEZE a pre-registration to `alpha_harness/reports/__CYCLE_ID__/prereg.json` with
   `cycle_id="__CYCLE_ID__"`, a one-line `theme`, and a `designs` array built ONLY from the
   candidates above — carry each card's id, title, family, hypothesis, provenance, its
   `design` dict AND its `bt` dict VERBATIM. The `bt` encodes the search DIRECTION the card
   explores (cap_subset / schedule / n_q / long_short / band_exit / sector_balanced / cost_bps);
   dropping it silently collapses the test to the already-exhausted default cell. (The runner
   enforces honest cost floors for every universe — 25/25/40/80 bps + matching borrow minimums
   for full/large/mid/small — one-way, and discloses any floor it applies; a card may only ever
   raise its own cost, never undercut the floor.) Also carry `venue` / `regime_scope` /
   `retail_edge` when the card sets them. Freeze BEFORE testing; never edit it after results
   exist. A REGIME-SCOPED design (`regime_scope` non-empty; e.g. macro_blend bear/highvol,
   conditional gates) is in-scope and is judged as a FULL-PERIOD strategy that sits flat
   outside its regime — read the per-design `regimes` breakdown, disclose the activity share,
   never grade a cherry-picked sub-sample. The trigger must be exactly what the frozen design
   computes (real-time, no look-ahead). Scoping changes the search target, never the evidence
   standard.
2. RUN the deterministic audit (this is $0 model tokens — it is pure Python):
   `python alpha_harness/engine/run_cycle_tests.py alpha_harness/reports/__CYCLE_ID__/prereg.json --n-perm 500`
3. READ every number. For ANY PASS or MARGINAL survivor, spawn an **Opus** subagent to
   adversarially REFUTE it (leakage, regime/sector dependence, FF5+Mom factor beta, DSR honesty,
   cost realism). Default to refute. (Opus is allowed ONLY here, only for survivor refutation.)
4. WRITE `alpha_harness/reports/__CYCLE_ID__/report_narrative.json` (bilingual EN/中文) and
   `CYCLE_REPORT.md` with honest verdicts and a next-cycle backlog. The runner already builds
   `report.html`.

INTEGRITY (the constraint, not speed): never lower a gate; never tune a failure back to passing
— archive it. Never re-test a logged idea. The DSR bar rises with the cumulative trial count;
never reset it. Report the long-only holdable book alongside L/S. An honest NO_PASS is the normal,
valuable outcome. **No backtest outcome approves live capital. Never place a trade.** Sonnet is
fine for the freezing/running/reporting; reserve Opus strictly for refuting a survivor.

End with a 5-line summary: theme · # designs tested · verdicts (PASS/MARGINAL/NO_PASS) · the most
interesting result · the top next-cycle idea.

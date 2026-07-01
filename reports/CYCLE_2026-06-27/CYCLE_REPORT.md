---
report_type: cycle_report
cycle_id: CYCLE_2026-06-27
date: 2026-06-27
prereg_sha256_16: 215335866b8fe83d
dsr_n_trials: 76
classification: NO_PASS (16/16)
---

# Cycle 1 — technical×fundamental interactions + macro regime rotation

**Verdict: 0 PASS / 0 MARGINAL / 16 NO_PASS.** No real, robust alpha found. This is the
expected, integrity-preserving outcome — and the harness is now proven end to end on real
data with two independent adversarial reviews confirming the negative result is *honest, not
a bug*.

## Theme & rationale
The factor_lab single-anomaly zoo is exhausted (59 published singles → 0 survive, 3 marginal
value-yields). So cycle 1 asked the one open question: **does COMBINING the dead/marginal
pieces — technical×fundamental interactions, value-trap conditioning, momentum-crash
conditioning, and macro market-state regime rotation — revive a real edge?** 16 designs were
scouted from 2024–2026 + canonical literature (24 candidates → 16 distinct, deduped), frozen
in `prereg.json` (sha `215335866b8fe83d`) **before** any backtest, and run through the
factor_lab audit battery (within-date permutation null ×400, PSR vs null median/p95, **DSR
deflated by N=76**, cost sweep, S0→S9 waterfall, regime/sector diagnostics, gates G1–G8).

## Results (net 25bps + borrow; L/S decile + long-only-active vs EW universe)

| design | family | L/S net Sh (t) | L/S DSR | LO Sh (t) | LO DSR | S9 | Sh0-BE bps | verdict |
|---|---|---|---|---|---|---|---|---|
| regime_valqual_bear | macro | +0.03 (0.1) | 0.02 | **+0.50 (1.95)** | 0.40 | +0.05 | 30 | NO_PASS |
| regime_volmanaged_mf | macro | +0.17 (0.6) | 0.06 | **+0.44 (1.64)** | 0.30 | +0.19 | 44 | NO_PASS |
| v_cond_cashprof | conditional | −0.02 (−0.1) | 0.01 | **+0.43 (1.71)** | 0.18 | −0.03 | 23 | NO_PASS |
| v_cond_nondistress | conditional | +0.01 (0.0) | 0.02 | +0.23 (0.9) | — | −0.00 | — | NO_PASS |
| v_cond_fscore | conditional | +0.05 (0.2) | 0.01 | +0.17 (0.7) | — | +0.06 | — | NO_PASS |
| residmom_cond_nondistress | conditional | +0.21 (0.9) | 0.085 | +0.03 (0.1) | — | +0.20 | — | NO_PASS |
| regime_valmom_bear | macro | +0.21 (0.9) | 0.074 | +0.13 (0.6) | — | +0.22 | — | NO_PASS |
| wh52_cond_prof | conditional | +0.15 (0.7) | 0.03 | −0.22 (−1.0) | — | +0.15 | — | NO_PASS |
| mom_cond_lowvol | conditional | +0.15 (0.6) | 0.05 | −0.00 (−0.0) | — | +0.17 | — | NO_PASS |
| noa_x_accr | combo* | +0.06 (0.2) | 0.01 | +0.09 (0.3) | — | +0.06 | — | NO_PASS |
| v_x_grossprof | combo* | +0.00 (0.0) | 0.01 | +0.11 (0.4) | — | −0.00 | — | NO_PASS |
| pead_cond_lowaccr | conditional | −0.01 (−0.1) | 0.01 | −0.09 (−0.3) | — | −0.03 | — | NO_PASS |
| mom_cond_nonlottery | conditional | −0.10 (−0.4) | 0.00 | −0.26 (−1.1) | — | −0.08 | — | NO_PASS |
| regime_lowbeta_highvol | macro | −0.09 (−0.3) | 0.01 | −0.12 (−0.5) | — | −0.07 | — | NO_PASS |
| accr_x_iss | combo* | −0.15 (−0.6) | 0.00 | +0.20 (0.7) | — | −0.13 | — | NO_PASS |
| assetgrowth_cond_prof | conditional | −0.20 (−0.7) | 0.00 | −0.16 (−0.6) | — | −0.18 | — | NO_PASS |

\* `combo` (interact) designs used a suboptimal `interact` encoding — see "Harness fix" below.
Per-design full evaluations in `<design>.json`; machine summary in `_cycle_results.json`.

## Adversarial verification (two independent skeptics)

**1. False-negative / bug auditor → the all-NO_PASS is TRUSTWORTHY.**
- Correctness gate passes: the harness reproduces a known zoo single through its own pipeline
  (`sales_yield` → LO Sharpe 0.873, t 3.32, identical to the leaderboard); a random signal →
  ~0 gross Sharpe; cost accounting reconciles to the cent.
- PIT clean: `macro_blend` regimes use the prior month-end state (shift+ffill), 0 leakage; the
  `conditional` double-sort encoding is monotone-preserved through `neutralize` (within-date
  Spearman 0.965).
- DSR honest: registry = 60 seed + 16 = 76; expected-max Sharpe over 76 trials ≈ 0.64, so the
  best book (regime_valqual_bear, 0.50/t1.95) is genuinely sub-threshold on t, PSR, *and* DSR
  independently.
- **One real bug found** (fixed, see below); two power/doc caveats (bear regime only 21/190
  months; the LO "no-trade band" is inert for L/S designs — same as the zoo, so comparison
  stays valid). None creates a false negative.

**2. Near-miss judge → the three near-misses are one rentable value/HML-RMW beta, not alpha.**
- All three share the identical regime fingerprint: deeply negative 2020 COVID, huge 2021,
  positive 2022, **negative 2023–2025 (AI mega-cap)**. Strip 2021 and every one goes flat-to-
  negative OOS. The long-only "edge" is the short-growth leg (L/S-net ≈ 0), i.e. factor beta
  rentable via ETFs, not residual selection alpha. FF5+UMD residual ≈ 0.
- `regime_valqual_bear` = **ARTIFACT** (flight-to-quality thesis falsified by its own −32% in
  the 2020 bear). `v_cond_cashprof` = **DEAD** (L/S break-even 23bps < 25bps cost; LO edge ≈
  turnover cost). `regime_volmanaged_mf` = **WEAK** — only the momentum vol-timing overlay has
  life, not the value/quality core.

## Harness fix applied (integrity)
- **`interact()` primitive corrected** (`engine/combo_signals.py`): the old `min`-less
  rank-product with a `* sign(rA+rB)` flip understated "both-high" combos (value×gross-
  profitability measured at LO t0.40 vs ~1.44 under a clean encoding). Replaced with a
  fuzzy-AND `min(rankA, rankB)` so the weaker leg binds. The 3 `interact` designs this cycle
  (v_x_grossprof, accr_x_iss, noa_x_accr) remain NO_PASS even under the corrected encoding
  (independently measured), so no cycle-1 verdict changes — but future interaction tests are
  now honest. Re-test of the corrected interactions is in the backlog with fresh ids.
- Summary prose corrected to stop advertising an inert no-trade band for L/S designs.

## What we learned
1. **Combining dead singles does not trivially revive alpha** under a multiple-testing-honest
   bar. 16 economically-motivated combinations all die.
2. **The only thing still alive on this panel is the value/quality premium** — and it is
   *rentable beta concentrated in 2021–22, negative in the current (2023–25) regime*, not
   residual alpha. Stacking value screens (distress, F-score, cash-profitability,
   gross-profitability) re-prices the same beta; it does not generate selection alpha.
3. **The two elements with genuine market-neutral life across the whole sample are
   momentum-crash-management ones**: `residual_momentum` had the cycle's best L/S DSR
   (0.085, p 0.0075), and the value↔momentum bear rotation was the *only* design positive in
   the 2023–25 regime (+10.7%/yr, Sharpe 0.72) — because it holds momentum in risk-on and
   rotates only in bear states.

## Next-cycle backlog (pre-registered hypotheses, not yet frozen)
1. **PRIMARY — crash-managed residual momentum as a turnover-capped, genuinely long-only
   book**: core = `residual_momentum`; overlay = de-gross / rotate to `low_vol`+`quality` on
   the bear/high-vol regime; impose a no-trade rebalance band to pull turnover from ~1.1 → ~0.5;
   pre-register a kill condition that the book must beat an **FF5+UMD-adjusted** benchmark
   (prove residual alpha, not rented beta) and must be **non-negative in 2023–2025**.
2. Re-test the corrected `interact` designs (value×gross-profitability, profitability×low-
   investment) with the fixed primitive and fresh ids.
3. AI-mega-cap-regime-aware conditioning (the current regime is hostile to value/quality/low-
   vol tilts — explore a mega-cap / dispersion conditioning variable).
4. **Do NOT re-test**: any value-screening variant (one HML/RMW beta), the flight-to-quality
   value↔quality rotation (falsified by 2020), BAB regime timing (worst in cycle), and
   asset_growth / accruals×issuance combos (negative across the board).

## Integrity footer
Pre-registered and frozen before results; no gate lowered; DSR deflated by the cumulative
N=76 and rising. All 16 verdicts logged to `state/tested_ideas.jsonl` (registry now 76). The
near-misses are honestly characterized as rentable beta, not alpha. **No result approves live
capital.**

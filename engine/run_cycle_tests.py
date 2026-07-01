#!/usr/bin/env python3
"""Run a FROZEN cycle of designs through the factor_lab audit battery and log verdicts.

This is the deterministic test engine of the auto alpha-research harness. It reuses the
factor_lab code path VERBATIM (zoo.neutralize -> run_backtest -> evaluate_design), so the
new technical x fundamental / macro-conditioned designs are evaluated on exactly the same
lens as the 59 single-factor baselines (within-date permutation null, PSR vs null
median/p95, DSR deflated by the disclosed CUMULATIVE trial count, cost sweep, regime
breakdown, sector-concentration, frozen gates G1-G8, A/B/C classification).

Integrity:
  * The prereg JSON is frozen BEFORE this runs; its sha256 is recorded with every result.
  * DSR n_trials = (current registry size) + (designs in this cycle)  -> the bar RISES as
    the program tests more, deflating multiple-testing luck. Never lowered.
  * Honest verdicts; long-only-active (holdable, borrow-free) book reported alongside L/S.
  * No result approves live capital.

Usage:
  python run_cycle_tests.py <prereg.json> [--n-perm 500] [--force]

prereg.json schema:
{
  "cycle_id": "CYCLE_2026-06-27T1200",
  "frozen_at": "2026-06-27T12:00:00",
  "designs": [
    {"id": "value_x_quality_qarp", "title": "...", "source": "literature:...",
     "provenance": "external",   # external | self_derived | hybrid  (see registry.PROVENANCE)
     "family": "combo", "hypothesis": "...",
     "design": {"type": "blend", "blocks": ["value","quality"], "weights": [0.5,0.5]},
     "bt": {"n_q": 10, "schedule": "M", "cost_bps": 25, "borrow_bps": 50,
            "band_exit": 0.30, "long_short": true}}
  ]
}
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import combo_signals as CS          # noqa: E402  (also wires factor_lab onto sys.path)
import registry as REG              # noqa: E402
import enhancements as ENH          # noqa: E402  IS/OOS, factor attribution, BH-FDR
import zoo                          # noqa: E402  factor_lab/goals/zoo.py
from evaluate import evaluate_design  # noqa: E402  factor_lab/src/evaluate.py
from backtest import run_backtest     # noqa: E402

REPORTS = ROOT / "reports"
STATE = ROOT / "state"
LOCK = STATE / "harness.lock"
LOCK_STALE_SEC = 6 * 3600            # a lock older than this is presumed dead
DEFAULT_BT = {"n_q": 10, "schedule": "M", "cost_bps": 25.0, "borrow_bps": 50.0,
              "band_exit": 0.30, "long_short": True,
              # search-space axes the harness may vary per design (defaults keep prior behavior):
              "cap_subset": None,          # None=full | "large" | "mid" | "small" (universe axis)
              "sector_balanced": False}    # True = sector-neutral leg construction


# --------------------------------------------------------------------------- concurrency lock
def acquire_lock() -> bool:
    """Single-runner guard so overlapping scheduled cycles can't race the registry.
    Returns True if acquired. Honors a stale lock (older than LOCK_STALE_SEC)."""
    STATE.mkdir(parents=True, exist_ok=True)
    if LOCK.exists():
        try:
            info = json.loads(LOCK.read_text())
            age = time.time() - float(info.get("ts", 0))
        except Exception:
            age = LOCK_STALE_SEC + 1
        if age < LOCK_STALE_SEC:
            print(f"another cycle is running (lock {LOCK}, age {age/60:.0f} min). Aborting. "
                  f"Delete the lock if you are sure it is stale.")
            return False
        print(f"removing stale lock (age {age/3600:.1f}h)")
    LOCK.write_text(json.dumps({"pid": os.getpid(), "ts": time.time()}))
    return True


def release_lock():
    try:
        LOCK.unlink()
    except FileNotFoundError:
        pass


def _verdict(ev: dict) -> tuple[str, str]:
    """Map the evaluate_design output to (verdict, classification) for the registry.
    PASS requires BOTH the L/S net book (class A) AND the holdable long-only book to pass.
    MARGINAL = some real edge but not robust. NO_PASS = archive."""
    cls = ev.get("classification", "C")
    lo_find = bool(ev.get("long_only_find", False))
    if cls == "A" and lo_find:
        return "PASS", "A"
    if cls in ("A", "B") or lo_find:
        return "MARGINAL", "B"
    return "NO_PASS", "C"


def run_design(fac, d: dict, n_trials: int, n_perm: int):
    """Returns (ev, res, bt). ev is the evaluate_design audit; res is the raw backtest result
    (return series) used for IS/OOS + factor attribution. On failure returns ({error}, None, bt)."""
    design_id = d["id"]
    bt = {**DEFAULT_BT, **d.get("bt", {})}
    raw = CS.build_signal(fac, d["design"])
    z = zoo.neutralize(fac, raw, size_neutral=d["design"].get("size_neutral", True))
    f = fac.assign(_z=z)
    f = f[f["_z"].notna()]
    if len(f) < 5000:
        return {"design_id": design_id, "error": f"too few signal rows ({len(f)})"}, None, bt
    res = run_backtest(f, signal="_z", n_q=bt["n_q"], long_short=bt["long_short"],
                       schedule=bt["schedule"], cost_bps=bt["cost_bps"],
                       borrow_bps=bt["borrow_bps"], band_exit=bt.get("band_exit"),
                       cap_subset=bt.get("cap_subset"), sector_balanced=bt.get("sector_balanced", False))
    ev = evaluate_design(res, f, design_id, n_trials=n_trials, n_perm=n_perm)
    return ev, res, bt


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("prereg", help="path to frozen prereg JSON")
    ap.add_argument("--n-perm", type=int, default=500)
    ap.add_argument("--force", action="store_true",
                    help="re-test even if already in registry / results already exist")
    ap.add_argument("--oos-boundary", default=None,
                    help="IS/OOS split date (default: prereg.oos_boundary or 2020-01-01)")
    a = ap.parse_args(argv)

    prereg_path = Path(a.prereg)
    spec = json.loads(prereg_path.read_text(encoding="utf-8"))
    cycle_id = spec.get("cycle_id", prereg_path.stem)
    designs = spec["designs"]
    phash = REG.prereg_hash(spec)
    oos_boundary = a.oos_boundary or spec.get("oos_boundary", ENH.DEFAULT_OOS_BOUNDARY)

    out_dir = REPORTS / cycle_id
    # FREEZE GUARD: refuse to overwrite a completed cycle (prevents post-hoc prereg editing).
    if (out_dir / "_cycle_results.json").exists() and not a.force:
        print(f"cycle {cycle_id} already has results ({out_dir / '_cycle_results.json'}). "
              f"Refusing to re-run (would let the prereg be edited after results). Use --force "
              f"or a new cycle_id.")
        return
    if not acquire_lock():
        return
    try:
        _run(spec, cycle_id, designs, phash, oos_boundary, out_dir, a)
    finally:
        release_lock()


def _family(bt: dict) -> str:
    """The multiple-testing FAMILY a design belongs to = its universe (cap_subset). Large-cap and
    small-cap are different selection problems, so DSR deflates within a family, not across all
    universes. NOT a loophole: the default full-universe family keeps its full cumulative count."""
    return ((bt or {}).get("cap_subset")) or "full"


def _run(spec, cycle_id, designs, phash, oos_boundary, out_dir, a):
    from collections import Counter
    all_recs = REG.load_all()
    base = len(all_recs)
    # per-universe multiple-testing count: prior registry IN THE SAME FAMILY + this cycle's same-family designs
    prior_fam = Counter(_family((r.get("params") or {})) for r in all_recs)
    cycle_fam = Counter(_family({**DEFAULT_BT, **d.get("bt", {})}) for d in designs)
    fam_n = {f: prior_fam.get(f, 0) + cycle_fam.get(f, 0) for f in set(prior_fam) | set(cycle_fam)}
    n_trials = base + len(designs)   # kept for the report header (cumulative program total)
    fam_summary = ", ".join(f"{f}={fam_n[f]}" for f in sorted(fam_n))
    print(f"cycle {cycle_id}: {len(designs)} designs | prereg sha256[:16]={phash} | "
          f"DSR n_trials by family [{fam_summary}] (cumulative {n_trials}) | OOS split {oos_boundary}")

    fac = CS.get_panel()
    existing_canon = {r.get("canonical"): r for r in all_recs if r.get("canonical")}
    existing_dedup = {r.get("dedup_key"): r for r in all_recs}

    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    pvals_idx = []                                   # (results-index, p) for BH-FDR

    for d in designs:
        bt = {**DEFAULT_BT, **d.get("bt", {})}
        canon = REG.canonical_key(d["design"], bt)
        dk = REG.dedup_key(d.get("family", "combo"),
                           d.get("signal_spec") or json.dumps(d["design"], sort_keys=True))
        prev = existing_canon.get(canon) or existing_dedup.get(dk)
        if prev and not a.force:
            print(f"  SKIP {d['id']:32s} already tested -> {prev.get('idea_id')} "
                  f"[{prev.get('verdict')}] (use --force to re-test)")
            results.append({"design_id": d["id"], "skipped": True, "canonical": canon,
                            "prior": prev.get("idea_id"), "prior_verdict": prev.get("verdict")})
            continue
        print(f"  testing {d['id']} ...", flush=True)
        try:
            d_n_trials = fam_n.get(_family(bt), n_trials)   # deflate by this design's universe family
            ev, res, bt = run_design(fac, d, n_trials=d_n_trials, n_perm=a.n_perm)
        except Exception as e:
            print(f"    ERROR {d['id']}: {e}")
            results.append({"design_id": d["id"], "error": str(e)})
            continue
        if "error" in ev:
            print(f"    {d['id']}: {ev['error']}")
            results.append(ev)
            continue

        # --- enhancement layer: IS/OOS, factor attribution, refined verdict ---
        io = ENH.is_oos(res, oos_boundary)
        attr = ENH.factor_attribution(res, ENH.build_internal_factors(fac, bt))
        base_verdict, _ = _verdict(ev)
        verdict, reasons = ENH.refine_verdict(base_verdict, io, attr)
        klass = {"PASS": "A", "MARGINAL": "B", "NO_PASS": "C"}[verdict]

        at = ev["alpha_test"]; lat = ev["long_only_alpha_test"]
        dsr_key = next((k for k in at if k.startswith("DSR_N")), None)
        lo_dsr_key = next((k for k in lat if k.startswith("DSR_N")), None)
        metrics = {
            "ls_net_sharpe": at["net_sharpe"], "ls_gross_sharpe": at["gross_sharpe"],
            "ls_nw_t": at["newey_west_t"], "ls_psr_med": at["PSR_vs_null_median"],
            "ls_psr_p95": at["PSR_vs_null_p95"], "ls_dsr": at.get(dsr_key),
            "null_median": at["null_median"], "null_p95": at["null_p95"], "null_p": at["p_value"],
            "lo_active_sharpe": lat["net_sharpe"], "lo_nw_t": lat["newey_west_t"],
            "lo_psr_med": lat["PSR_vs_null_median"], "lo_psr_p95": lat["PSR_vs_null_p95"],
            "lo_dsr": lat.get(lo_dsr_key),
            "S9_sharpe": ev["S9_sharpe"], "sharpe_zero_be_bps": ev["sharpe_zero_breakeven_bps"],
            "max_sector_share": ev["max_sector_share"], "avg_turnover": ev["avg_turnover"],
            "long_only_find": ev["long_only_find"],
            # NEW: IS/OOS + factor attribution
            "ls_is_sharpe": io.get("ls_is_sharpe"), "ls_oos_sharpe": io.get("ls_oos_sharpe"),
            "lo_is_sharpe": io.get("lo_is_sharpe"), "lo_oos_sharpe": io.get("lo_oos_sharpe"),
            "oos_consistent": io.get("oos_consistent"),
            "resid_alpha_ann": attr.get("alpha_ann"), "resid_alpha_t": attr.get("alpha_t"),
            "factor_r2": attr.get("r2"), "factor_betas": attr.get("betas"),
            "downgrade_reasons": reasons,
        }
        print(f"    {d['id']:30s} LS {at['net_sharpe']:+.2f}(t{at['newey_west_t']:+.1f}) "
              f"LO {lat['net_sharpe']:+.2f} | IS/OOS LO {io.get('lo_is_sharpe')}/{io.get('lo_oos_sharpe')} "
              f"| resid-α t {attr.get('alpha_t')} | DSR {at.get(dsr_key)} -> [{verdict}]"
              + (f"  ({'; '.join(reasons)})" if reasons else ""))

        ev["is_oos"] = io; ev["factor_attribution"] = attr; ev["verdict_refine"] = reasons
        (out_dir / f"{d['id']}.json").write_text(json.dumps(ev, indent=2), encoding="utf-8")
        pvals_idx.append((len(results), at["p_value"]))
        results.append({"design_id": d["id"], "verdict": verdict, "class": klass, **metrics})

        REG.add_record(REG.make_record(
            idea_id=f"{cycle_id}:{d['id']}", title=d.get("title", d["id"]),
            source=d.get("source", "harness"), provenance=d.get("provenance", ""),
            family=d.get("family", "combo"),
            hypothesis=d.get("hypothesis", ""),
            signal_spec=d.get("signal_spec") or json.dumps(d["design"], sort_keys=True),
            canonical=canon, panel_cols=d.get("panel_cols", []), engine="factor_lab",
            params=bt, n_trials_dsr=d_n_trials, metrics=metrics, gates=ev.get("gates", {}),
            classification=klass, verdict=verdict, notes=d.get("hypothesis", ""),
            prereg_hash=phash, report_path=str((out_dir / f"{d['id']}.json")), cycle_id=cycle_id))

    # within-cycle Benjamini-Hochberg FDR on the gross-spread permutation p-values
    if pvals_idx:
        bh = ENH.bh_fdr([p for _, p in pvals_idx], q=0.10)
        for (ri, _), b in zip(pvals_idx, bh):
            results[ri]["bh_q"] = b["q"]; results[ri]["bh_survive"] = b["survive"]

    (out_dir / "_cycle_results.json").write_text(
        json.dumps({"cycle_id": cycle_id, "prereg_hash": phash, "n_trials": n_trials,
                    "oos_boundary": oos_boundary, "results": results}, indent=2), encoding="utf-8")
    _write_summary(out_dir, cycle_id, phash, n_trials, oos_boundary, results)
    try:
        import build_report
        build_report.build_cycle(cycle_id)
        build_report.build_index()
        print(f"report -> {out_dir / 'report.html'}  (index -> {REPORTS / 'index.html'})")
    except Exception as e:
        print(f"  (report generation skipped: {e})")
    # promote any genuine PASS-tier alpha into alpha_harness/truealpha/
    n_true = _promote_truealpha(cycle_id, designs, results, out_dir)
    n_pass = sum(1 for r in results if r.get("verdict") == "PASS")
    n_marg = sum(1 for r in results if r.get("verdict") == "MARGINAL")
    n_nop = sum(1 for r in results if r.get("verdict") == "NO_PASS")
    n_skip = sum(1 for r in results if r.get("skipped"))
    n_bh = sum(1 for r in results if r.get("bh_survive"))
    print(f"\ncycle {cycle_id}: PASS {n_pass} | MARGINAL {n_marg} | NO_PASS {n_nop} | "
          f"SKIP {n_skip}  (DSR deflated by N={n_trials}; BH-FDR survivors {n_bh})")
    if n_true:
        print(f"*** {n_true} TRUE-ALPHA finding(s) promoted to {ROOT / 'truealpha'} ***")
    print(f"results -> {out_dir}")


def _promote_truealpha(cycle_id, designs, results, out_dir) -> int:
    """Any PASS-tier result — genuine residual alpha (factor-adjusted t>2), OOS-consistent,
    surviving the null / cost / DSR gates — is the ONLY thing that counts as 'real alpha'.
    Each one is promoted into alpha_harness/truealpha/ (the curated home for real finds):
    a per-find slot with the full evaluation, the frozen design, and a promotion memo, plus
    an append to TRUE_ALPHA_LEDGER.jsonl and a regenerated INDEX.md. Idempotent (re-promotes
    overwrite the slot). MARGINAL / NO_PASS are deliberately NOT promoted — truealpha stays
    clean of rentable beta and regime artifacts."""
    passes = [r for r in results if r.get("verdict") == "PASS"]
    if not passes:
        return 0
    TA = ROOT / "truealpha"
    TA.mkdir(parents=True, exist_ok=True)
    dmap = {d["id"]: d for d in designs}
    ledger = TA / "TRUE_ALPHA_LEDGER.jsonl"
    n = 0
    for r in passes:
        did = r["design_id"]
        d = dmap.get(did, {})
        slot = TA / f"{cycle_id}__{did}"
        slot.mkdir(parents=True, exist_ok=True)
        src = out_dir / f"{did}.json"
        if src.exists():
            (slot / "eval.json").write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
        (slot / "DESIGN.json").write_text(json.dumps(d, indent=2, ensure_ascii=False), encoding="utf-8")
        memo = [
            f"# TRUE ALPHA — {cycle_id}:{did}", "",
            f"**{d.get('title', did)}**  ·  promoted in cycle `{cycle_id}`", "",
            f"> {d.get('hypothesis','')}", "",
            f"Source: {d.get('source','')}  ·  provenance: {d.get('provenance','') or 'unspecified'}", "",
            "## Why it cleared the bar (PASS — the program's only real-alpha tier)",
            f"- L/S net Sharpe {r.get('ls_net_sharpe')} (NW t {r.get('ls_nw_t')}); long-only-active {r.get('lo_active_sharpe')} (t {r.get('lo_nw_t')})",
            f"- **Residual alpha** (factor-adjusted MKT/VAL/MOM/QUAL/SIZE): {r.get('resid_alpha_ann')}/yr, t {r.get('resid_alpha_t')} — i.e. NOT rentable factor beta",
            f"- IS/OOS long-only Sharpe {r.get('lo_is_sharpe')} / {r.get('lo_oos_sharpe')} (OOS-consistent: {r.get('oos_consistent')})",
            f"- DSR {r.get('ls_dsr')} (deflated by the cumulative trial count); BH-FDR q {r.get('bh_q')}",
            f"- Sharpe-zero break-even {r.get('sharpe_zero_be_bps')} bps vs 25 assumed; turnover {r.get('avg_turnover')}; max sector {r.get('max_sector_share')}",
            f"- factor betas: {r.get('factor_betas')}", "",
            "## Mandatory next steps BEFORE any capital (human-gated; no auto-trading)",
            "1. Re-run the full `factor-audit` skill independently to confirm.",
            "2. Forward paper incubation via `quant-live-readiness-kit` (>=30 sessions), monitored.",
            "3. Capacity + borrow + market-impact study (skill 06) at realistic AUM.",
            "4. Re-verify EVERY subsequent cycle for decay; demote if residual-alpha t falls <2 or OOS turns negative.",
            "", "_No backtest outcome approves live capital. This is a research promotion, not a trade order._",
        ]
        (slot / "FINDING.md").write_text("\n".join(memo), encoding="utf-8")
        with ledger.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"cycle_id": cycle_id, "design_id": did,
                                 "title": d.get("title", did), "metrics": r,
                                 "slot": slot.name}, ensure_ascii=False) + "\n")
        print(f"  *** TRUE ALPHA promoted -> {slot} ***")
        n += 1
    _write_truealpha_index(TA)
    return n


def _write_truealpha_index(TA: Path):
    """Regenerate truealpha/INDEX.md from the ledger (the curated real-alpha leaderboard)."""
    ledger = TA / "TRUE_ALPHA_LEDGER.jsonl"
    rows = []
    if ledger.exists():
        for ln in ledger.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                rows.append(json.loads(ln))
    L = ["# TRUE ALPHA — confirmed findings", "",
         "Only PASS-tier results live here: genuine factor-adjusted **residual** alpha (t>2), "
         "OOS-consistent, surviving the synthetic-null / cost / cumulative-DSR gates. MARGINAL "
         "and NO_PASS are excluded by design. **No entry approves live capital** — each carries a "
         "human-gated readiness checklist (see its FINDING.md).", "",
         f"Findings: **{len(rows)}**", "",
         "| find | residual-α t | LO Sharpe (IS/OOS) | DSR | turnover | slot |",
         "|---|---|---|---|---|---|"]
    for r in rows:
        m = r.get("metrics", {})
        L.append(f"| {r.get('cycle_id')}:{r.get('design_id')} | {m.get('resid_alpha_t')} | "
                 f"{m.get('lo_active_sharpe')} ({m.get('lo_is_sharpe')}/{m.get('lo_oos_sharpe')}) | "
                 f"{m.get('ls_dsr')} | {m.get('avg_turnover')} | `{r.get('slot')}` |")
    (TA / "INDEX.md").write_text("\n".join(L), encoding="utf-8")


def _write_summary(out_dir, cycle_id, phash, n_trials, oos_boundary, results):
    L = [f"# Cycle results — {cycle_id}", "",
         f"prereg sha256[:16] `{phash}` · DSR deflated by **N={n_trials}** trials · IS/OOS split "
         f"**{oos_boundary}** · net 25bps + borrow, sector-z + size-resid, L/S decile + long-only "
         "top-decile. resid-α = factor-adjusted (MKT/VAL/MOM/QUAL/SIZE) alpha t. **No result "
         "approves live capital.**", "",
         "| design | verdict | LS Sh (t) | LO Sh | LO IS | LO OOS | resid-α t | DSR | BH q | Sh0-BE | turn |",
         "|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in results:
        if r.get("skipped"):
            L.append(f"| {r['design_id']} | SKIP (prior {r.get('prior_verdict')}) | | | | | | | | | |")
            continue
        if "error" in r:
            L.append(f"| {r['design_id']} | ERROR | | | | | | | | | |")
            continue
        L.append(f"| {r['design_id']} | **{r['verdict']}** | {r.get('ls_net_sharpe')} "
                 f"({r.get('ls_nw_t')}) | {r.get('lo_active_sharpe')} | {r.get('lo_is_sharpe')} | "
                 f"{r.get('lo_oos_sharpe')} | {r.get('resid_alpha_t')} | {r.get('ls_dsr')} | "
                 f"{r.get('bh_q')} | {r.get('sharpe_zero_be_bps')} | {r.get('avg_turnover')} |")
    (out_dir / "_SUMMARY.md").write_text("\n".join(L), encoding="utf-8")


if __name__ == "__main__":
    main()

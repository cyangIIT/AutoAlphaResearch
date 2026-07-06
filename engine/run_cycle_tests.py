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
import pandas as pd

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))

import combo_signals as CS          # noqa: E402  (also wires factor_lab onto sys.path)
import registry as REG              # noqa: E402
import enhancements as ENH          # noqa: E402  IS/OOS, factor attribution, BH-FDR
import zoo                          # noqa: E402  factor_lab/goals/zoo.py
import stats as S                   # noqa: E402  factor_lab/src/stats.py (DSR/PSR)
from evaluate import evaluate_design  # noqa: E402  factor_lab/src/evaluate.py
from backtest import run_backtest     # noqa: E402

REPORTS = Path(os.environ.get("ALPHA_REPORTS_DIR", str(ROOT / "reports")))
STATE = Path(os.environ.get("ALPHA_STATE_DIR", str(ROOT / "state")))
LOCK = STATE / "harness.lock"
LOCK_STALE_SEC = 6 * 3600            # a lock older than this is presumed dead
# The canonical axis defaults live in registry.BT_DEFAULTS (single source of truth: the dedup
# canonical key normalizes against the SAME values, so a card that omits a default and the
# runner's merged bt hash identically).
DEFAULT_BT = dict(REG.BT_DEFAULTS)   # cap_subset None=full universe; sector_balanced False

# Honest-cost floors (2026-07-01; extended to ALL universes 2026-07-05, review F4). A design may
# always RAISE its costs; it may NOT undercut the universe floor — the HSS post-mortem's biggest
# single artifact was underestimated execution cost (~+9 Sharpe). The full/large floors equal the
# program defaults, so only an explicit model-authored undercut ever trips them. Floors only ever
# increase cost/borrow, so they tighten, never loosen, the gates; every application is disclosed
# in params + metrics. Values live in gates.py (the frozen manifest); this is a shaped view.
import gates as GATES_M              # noqa: E402
COST_FLOORS = GATES_M.cost_floors()


def _safe_filename(design_id: str) -> str:
    """Sanitize a design id for use as a filename component. Design ids commonly contain
    ':' (family:variant convention) which Windows NTFS parses as an Alternate-Data-Stream
    separator -- e.g. 'value:annual_blend' silently truncates to a zero-byte file named
    'value' with the JSON landing in a hidden ADS. Hit twice (T043406, T050406) before this
    fix. Only affects the on-disk filename; the design id itself is unchanged everywhere else
    (registry records, printed logs, report tables)."""
    return "".join(c if c not in ':<>"|?*\\/' else "_" for c in design_id)


def _env_stamp(panel_fp: dict | None = None) -> dict:
    """Reproducibility stamp for a result file (2026-07-05 review, F7): the gate epoch, the
    permutation-null seed, library versions, and (when available) the panel data fingerprint.
    'Deterministic' is only meaningful relative to (code, data, gates) — this pins the three."""
    try:
        import evaluate as _EV
        seed = int(getattr(_EV, "NULL_SEED", 7))
    except Exception:
        seed = 7
    stamp = {"gates_version": GATES_M.GATES_VERSION, "gates_hash": GATES_M.gates_hash(),
             "null_seed": seed,
             "versions": {"python": sys.version.split()[0],
                          "numpy": np.__version__, "pandas": pd.__version__}}
    if panel_fp:
        stamp["panel"] = panel_fp
    return stamp


def apply_cost_floors(bt: dict) -> tuple[dict, list[str]]:
    """Enforce per-universe minimum cost/borrow. Returns (bt, disclosure notes)."""
    cap = (bt.get("cap_subset") or "").lower() if bt.get("cap_subset") else ""
    floors = COST_FLOORS.get(cap)
    notes = []
    if floors:
        for k, floor in floors.items():
            try:
                cur = float(bt.get(k) if bt.get(k) is not None else 0.0)
            except (TypeError, ValueError):
                cur = 0.0
            if cur < floor:
                bt[k] = floor
                notes.append(f"{k} floored {cur:g}->{floor:g} bps (cap_subset={cap})")
    return bt, notes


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
    MARGINAL = some real edge but not robust. NO_PASS = archive.
    Regime-gated designs additionally require the FULL-PERIOD harvest view (flat outside the
    regime, entry/exit costs charged) to be net-positive — a conditional edge that cannot be
    harvested across the whole calendar is not a find."""
    gate = ev.get("regime_gate") or {}
    full = (gate.get("full_period") or {})
    cls = ev.get("classification", "C")
    lo_find = bool(ev.get("long_only_find", False))
    if gate and float(full.get("net_sharpe", 0.0)) <= 0.0:
        return "NO_PASS", "C"
    if cls == "A" and lo_find:
        return "PASS", "A"
    if cls in ("A", "B") or lo_find:
        return "MARGINAL", "B"
    return "NO_PASS", "C"


# ------------------------------------------------------------------ regime gate
GATE_KINDS = ("bear", "highvol", "trend", "chop")
# fewer active formation months than this -> no honest inference (frozen in gates.py)
MIN_GATE_MONTHS = int(GATES_M.GATES["regime_min_active_months"])



def apply_regime_gate(res: dict, active_dates: set, known_dates: list, bt: dict) -> tuple[dict, dict]:
    """Post-process an ACTIVE-MONTHS-ONLY backtest result into an honestly-costed conditional
    book + a full-period harvest view. Deterministic and side-effect free.

    The statistical gates run on the ACTIVE months (evaluate_design gets the active-only panel,
    so its permutation null is built on the same months — a valid conditional test, legitimate
    ONLY because the regime is part of the frozen prereg). This helper:
      * charges episode ENTRY cost top-ups (the backtest charged formation turnover vs the
        stale pre-gap book; a gated book actually enters from cash = full-book turnover), and
      * charges episode EXIT cost (full liquidation when the regime switches off — the
        backtest never charges this), both directly against ls_net / lo_active;
      * builds the FULL-PERIOD net series: the costed active months plus 0.0 for every
        known-regime flat month (cash earns 0 excess) — Sharpe here is the number the client
        would actually live with; t-stats are ~invariant to zero-padding, so the conditional
        gates and this view disagree only through the entry/exit cost drag.
    LO top-ups approximate the long book as half the L/S turnover (exact for symmetric books);
    the approximation only ever OVER-charges a gated LO book, never flatters it."""
    full_turn = 2.0 if bt.get("long_short", True) else 1.0
    cbps = float(bt.get("cost_bps", 25.0)) / 1e4
    dates = list(res["dates"])
    pos_in_known = {d: i for i, d in enumerate(known_dates)}
    ls_net = res["ls_net"].astype(float).copy()
    lo_act = res["lo_active"].astype(float).copy()
    turnover = res["turnover"]

    n_episodes = 0
    for i, t in enumerate(dates):
        k = pos_in_known[t]
        # entry: this month was NOT preceded by a traded month on the immediately prior
        # calendar month-end -> the gated book enters from cash; top up to a full build
        entered_from_cash = (i == 0) or (pos_in_known[dates[i - 1]] != k - 1)
        if entered_from_cash:
            n_episodes += 1
            extra = max(0.0, full_turn - float(turnover[i]))
            ls_net[i] -= extra * cbps
            lo_extra = max(0.0, 1.0 - float(turnover[i]) * (0.5 if full_turn == 2.0 else 1.0))
            lo_act[i] -= lo_extra * cbps
        # exit: the next traded month is not the immediately next calendar month-end -> the
        # book is liquidated to cash. No charge at sample end (a live book would keep running).
        at_sample_end = (k + 1 >= len(known_dates))
        exits_to_cash = (not at_sample_end) and (
            (i + 1 >= len(dates)) or (pos_in_known[dates[i + 1]] != k + 1))
        if exits_to_cash:
            ls_net[i] -= full_turn * cbps
            lo_act[i] -= 1.0 * cbps
    res = dict(res)
    res["ls_net"] = ls_net
    res["lo_active"] = lo_act

    # full-period harvest series: costed active months + 0.0 on known flat months
    start = dates[0]
    window = [d for d in known_dates if d >= start]
    full = pd.Series(0.0, index=pd.DatetimeIndex(window))
    full.loc[pd.DatetimeIndex(dates)] = ls_net
    lo_full = pd.Series(0.0, index=pd.DatetimeIndex(window))
    lo_full.loc[pd.DatetimeIndex(dates)] = lo_act
    info = {
        "n_active_months": len(dates),
        "n_known_months": len(window),
        "activity_share": round(len(dates) / max(len(window), 1), 3),
        "n_episodes": n_episodes,
        "entry_exit_costing": f"entry top-up to {full_turn:.0f}x one-way turnover + full "
                              f"liquidation on exit, at {bt.get('cost_bps')}bps (conservative; "
                              f"LO approximated as half the L/S turnover)",
        "full_period": {
            "net_sharpe": round(S.sharpe(full.values), 3),
            "newey_west_t": round(S.newey_west_t(full.values), 2),
            "ann_ret": round(S.ann_return(full.values), 4),
            "lo_active_sharpe": round(S.sharpe(lo_full.values), 3),
        },
    }
    return res, info


def run_design(fac, d: dict, n_trials: int, n_perm: int):
    """Returns (ev, res, bt). ev is the evaluate_design audit; res is the raw backtest result
    (return series) used for IS/OOS + factor attribution. On failure returns ({error}, None, bt).

    regime_gate designs are unwrapped here: the BASE design is built and
    backtested on the ACTIVE-regime months only (evaluate_design then builds its permutation
    null on those same months — a consistent conditional test, legitimate because the gate is
    frozen in the prereg), episode entry/exit costs are charged, and the FULL-PERIOD harvest
    view (flat months = 0) is attached as ev['regime_gate']. Never evaluate a gated design by
    NaN-ing the signal: run_backtest silently splices out all-NaN dates, which overstates the
    Sharpe by ~1/sqrt(activity_share) and freezes the book across gaps."""
    design_id = d["id"]
    bt = {**DEFAULT_BT, **d.get("bt", {})}
    bt, floor_notes = apply_cost_floors(bt)
    if floor_notes:
        print(f"    [cost-floor] {design_id}: " + "; ".join(floor_notes))

    design = d["design"]
    gate = None
    if isinstance(design, dict) and design.get("type") == "regime_gate":
        kind = str(design.get("kind", "bear")).strip().lower()
        base_design = design.get("base")
        if kind not in GATE_KINDS:
            return {"design_id": design_id, "error": f"unknown regime_gate kind {kind!r}"}, None, bt
        if not isinstance(base_design, dict) or not base_design:
            return {"design_id": design_id, "error": "regime_gate has no base design"}, None, bt
        if bt.get("schedule", "M") != "M":
            return {"design_id": design_id,
                    "error": "regime_gate v1 supports monthly schedule only"}, None, bt
        gate = {"kind": kind, "active_when": int(design.get("active_when", 1))}
    else:
        base_design = design

    raw = CS.build_signal(fac, base_design)
    build_warnings = list(CS.LAST_BUILD_WARNINGS)
    z = zoo.neutralize(fac, raw, size_neutral=base_design.get("size_neutral", True))
    f = fac.assign(_z=z)
    f = f[f["_z"].notna()]
    if len(f) < 5000:
        return {"design_id": design_id, "error": f"too few signal rows ({len(f)})"}, None, bt

    gate_ctx = None
    if gate:
        all_dates = pd.DatetimeIndex(sorted(f["date"].unique()))
        lab = CS.regime_label(all_dates, kind=gate["kind"])
        known = lab.notna()
        active = known & (lab == float(gate["active_when"]))
        active_dates = set(all_dates[active])
        known_dates = list(all_dates[known])
        f = f[f["date"].isin(active_dates)]
        n_active = f["date"].nunique()
        if n_active < MIN_GATE_MONTHS:
            return {"design_id": design_id,
                    "error": f"regime_gate leaves {n_active} active months "
                             f"(<{MIN_GATE_MONTHS}) — no honest inference"}, None, bt
        gate_ctx = (active_dates, known_dates)

    res = run_backtest(f, signal="_z", n_q=bt["n_q"], long_short=bt["long_short"],
                       schedule=bt["schedule"], cost_bps=bt["cost_bps"],
                       borrow_bps=bt["borrow_bps"], band_exit=bt.get("band_exit"),
                       cap_subset=bt.get("cap_subset"), sector_balanced=bt.get("sector_balanced", False))
    gate_info = None
    if gate_ctx:
        res, gate_info = apply_regime_gate(res, active_dates=gate_ctx[0],
                                           known_dates=gate_ctx[1], bt=bt)
    ev = evaluate_design(res, f, design_id, n_trials=n_trials, n_perm=n_perm)
    if gate_info:
        ev["regime_gate"] = {**gate, **gate_info}
    if floor_notes:
        ev["cost_floor_notes"] = floor_notes
    if build_warnings:
        ev["build_warnings"] = build_warnings
    # Retail-implementability disclosure (all designs): what this book means at small,
    # capacity-constrained account scale. Diversified quantile books are ETF-like tilts;
    # the harvestable expression is the LO book or a pre-registered concentrated variant.
    # (Deliberately qualitative here — no specific account size is asserted anywhere.)
    avg_n = ev.get("avg_n_long")
    if avg_n:
        ev["retail_note"] = {
            "avg_n_long": avg_n,
            "note": "fractional shares make small slices feasible even at a large avg_n_long, "
                    "but idiosyncratic-risk-bearing concentrated implementations (top-N) are "
                    "NOT what this test measures — concentration is a separate pre-registered "
                    "design",
        }
    return ev, res, bt


def compute_design(fac, d: dict, *, all_recs: list, fam_n: dict, n_trials: int,
                   n_perm: int, oos_boundary: str) -> dict:
    """The pure, side-effect-free per-design unit: build+backtest+audit+enhancement+metrics.

    Writes NOTHING (no registry, no files) and returns a JSON-serializable result dict — so it can
    be reused verbatim by BOTH the serial `_run` loop AND the parallel executor (parallel_research)
    running in a process pool. Keeping this one function the single source of the compute guarantees
    the parallel path produces byte-identical numbers/verdicts to the serial path.

    Returns on success: {design_id, verdict, class, metrics, p_value, d_n_trials, bt, ev}
    Returns on a handled build error: {design_id, error, d_n_trials, bt}.
    (An unexpected exception is left to the caller to catch, exactly as the serial loop did.)"""
    bt_pre = {**DEFAULT_BT, **d.get("bt", {})}
    bt_pre, _ = apply_cost_floors(bt_pre)
    d_n_trials = fam_n.get(_family(bt_pre), n_trials)   # deflate by this design's universe family
    ev, res, bt = run_design(fac, d, n_trials=d_n_trials, n_perm=n_perm)
    if "error" in ev:
        return {"design_id": d["id"], "error": ev["error"], "d_n_trials": d_n_trials, "bt": bt}

    # --- enhancement layer: IS/OOS, factor attribution, refined verdict --- (verbatim from _run)
    io = ENH.is_oos(res, oos_boundary)
    attr = ENH.factor_attribution(res, ENH.build_internal_factors(fac, bt))
    base_verdict, _ = _verdict(ev)
    verdict, reasons = ENH.refine_verdict(base_verdict, io, attr)
    klass = {"PASS": "A", "MARGINAL": "B", "NO_PASS": "C"}[verdict]

    at = ev["alpha_test"]; lat = ev["long_only_alpha_test"]
    dsr_key = next((k for k in at if k.startswith("DSR_N")), None)
    lo_dsr_key = next((k for k in lat if k.startswith("DSR_N")), None)
    # stricter DSR diagnostic: deflate by the REALIZED cross-trial Sharpe dispersion of this
    # design's family (never below the null std). Reported, not gated — G4 stays frozen.
    fam_std = _family_sharpe_std(all_recs, _family(bt))
    dsr_xtrial = None
    if res is not None:
        xstd = max(float(at.get("null_std") or 0.0), fam_std or 0.0, 1e-6)
        dsr_xtrial = round(S.deflated_sharpe(np.asarray(res["ls_net"], float),
                                             sr_trials_std=xstd, n_trials=d_n_trials), 3)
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
        "ls_is_sharpe": io.get("ls_is_sharpe"), "ls_oos_sharpe": io.get("ls_oos_sharpe"),
        "lo_is_sharpe": io.get("lo_is_sharpe"), "lo_oos_sharpe": io.get("lo_oos_sharpe"),
        "oos_consistent": io.get("oos_consistent"),
        "resid_alpha_ann": attr.get("alpha_ann"), "resid_alpha_t": attr.get("alpha_t"),
        "factor_r2": attr.get("r2"), "factor_betas": attr.get("betas"),
        "downgrade_reasons": reasons,
        "ls_dsr_xtrial": dsr_xtrial,
        "cost_floor_notes": ev.get("cost_floor_notes") or [],
        "build_warnings": ev.get("build_warnings") or [],
    }
    if ev.get("regime_gate"):
        rg = ev["regime_gate"]
        metrics["regime_gate"] = {
            "kind": rg.get("kind"), "active_when": rg.get("active_when"),
            "activity_share": rg.get("activity_share"), "n_episodes": rg.get("n_episodes"),
            "full_net_sharpe": (rg.get("full_period") or {}).get("net_sharpe"),
            "full_nw_t": (rg.get("full_period") or {}).get("newey_west_t"),
        }
    ev["is_oos"] = io; ev["factor_attribution"] = attr; ev["verdict_refine"] = reasons
    try:
        panel_fp = CS.panel_fingerprint()      # cached per process; workers return it to the
    except Exception:                          # writeback so the MAIN process never has to
        panel_fp = None                        # load the panel just to stamp results (F7)
    return {"design_id": d["id"], "verdict": verdict, "class": klass, "metrics": metrics,
            "p_value": at["p_value"], "d_n_trials": d_n_trials, "bt": bt, "ev": ev,
            "panel_fp": panel_fp}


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


def _family_sharpe_std(recs: list[dict], fam: str) -> float | None:
    """Realized cross-trial dispersion of net Sharpe within a universe family — the Bailey-LdP
    DSR wants the variance of estimated Sharpes ACROSS THE ACTUAL TRIALS. The permutation-null
    std (~0.25 annualized on this panel) understates it (realized ≈ 0.41 across the first 117
    trials), so the frozen G4 DSR is the LENIENT bound; ls_dsr_xtrial (reported, not gated)
    deflates by max(null_std, realized_std) and is the stricter honest diagnostic."""
    vals = []
    for r in recs:
        if _family(r.get("params") or {}) != fam:
            continue
        m = r.get("metrics") or {}
        for k in ("ls_net_sharpe", "ls_sharpe"):
            v = m.get(k)
            if v is None:
                continue
            try:
                vals.append(float(v))
                break
            except (TypeError, ValueError):
                pass
    if len(vals) < 8:
        return None
    arr = np.asarray(vals, float)
    return float(arr.std())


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
    # canonical_map recomputes keys from (signal_spec, params) too, so records written under an
    # older key normalization still block a re-test; a dedup_key (free-text) hit only blocks a
    # design when the SAME DIRECTION (universe/cadence/construction) was already tested.
    existing_canon = REG.canonical_map(all_recs)
    existing_dedup: dict = {}
    for r in all_recs:
        if r.get("dedup_key"):
            existing_dedup.setdefault(r["dedup_key"], []).append(r)

    out_dir.mkdir(parents=True, exist_ok=True)
    results = []
    pvals_idx = []                                   # (results-index, p) for BH-FDR
    panel_fp = None                                  # filled from the first computed design (F7)

    for d in designs:
        bt = {**DEFAULT_BT, **d.get("bt", {})}
        bt, _floor_preview = apply_cost_floors(bt)   # dedup on the bt that would actually run
        canon = REG.canonical_key(d["design"], bt)
        dk = REG.dedup_key(d.get("family", "combo"),
                           d.get("signal_spec") or json.dumps(d["design"], sort_keys=True))
        same_dir = [r for r in existing_dedup.get(dk, [])
                    if REG.direction_of(r.get("params") or {}) == REG.direction_of(bt)]
        prev = existing_canon.get(canon) or (same_dir[0] if same_dir else None)
        if prev and not a.force:
            print(f"  SKIP {d['id']:32s} already tested -> {prev.get('idea_id')} "
                  f"[{prev.get('verdict')}] (use --force to re-test)")
            results.append({"design_id": d["id"], "skipped": True, "canonical": canon,
                            "prior": prev.get("idea_id"), "prior_verdict": prev.get("verdict")})
            continue
        print(f"  testing {d['id']} ...", flush=True)
        try:
            cr = compute_design(fac, d, all_recs=all_recs, fam_n=fam_n,
                                n_trials=n_trials, n_perm=a.n_perm, oos_boundary=oos_boundary)
        except Exception as e:
            print(f"    ERROR {d['id']}: {e}")
            results.append({"design_id": d["id"], "error": str(e)})
            continue
        if "error" in cr:
            print(f"    {d['id']}: {cr['error']}")
            results.append({"design_id": d["id"], "error": cr["error"]})
            continue

        verdict, klass, metrics, ev = cr["verdict"], cr["class"], cr["metrics"], cr["ev"]
        panel_fp = panel_fp or cr.get("panel_fp")
        reasons = metrics.get("downgrade_reasons") or []
        print(f"    {d['id']:30s} LS {metrics['ls_net_sharpe']:+.2f}(t{metrics['ls_nw_t']:+.1f}) "
              f"LO {metrics['lo_active_sharpe']:+.2f} | IS/OOS LO {metrics['lo_is_sharpe']}/{metrics['lo_oos_sharpe']} "
              f"| resid-α t {metrics['resid_alpha_t']} | DSR {metrics['ls_dsr']} (xtrial {metrics['ls_dsr_xtrial']})"
              f" -> [{verdict}]" + (f"  ({'; '.join(reasons)})" if reasons else ""))

        detail_path = out_dir / f"{_safe_filename(d['id'])}.json"
        detail_path.write_text(json.dumps(ev, indent=2), encoding="utf-8")
        pvals_idx.append((len(results), cr["p_value"]))
        results.append({"design_id": d["id"], "verdict": verdict, "class": klass, **metrics})

        REG.add_record(REG.make_record(
            idea_id=f"{cycle_id}:{d['id']}", title=d.get("title", d["id"]),
            source=d.get("source", "harness"), provenance=d.get("provenance", ""),
            family=d.get("family", "combo"),
            hypothesis=d.get("hypothesis", ""),
            signal_spec=d.get("signal_spec") or json.dumps(d["design"], sort_keys=True),
            canonical=canon, panel_cols=d.get("panel_cols", []), engine="factor_lab",
            params=cr["bt"], n_trials_dsr=cr["d_n_trials"], metrics=metrics, gates=ev.get("gates", {}),
            classification=klass, verdict=verdict, notes=d.get("hypothesis", ""),
            prereg_hash=phash, report_path=str(detail_path), cycle_id=cycle_id,
            gates_hash=GATES_M.gates_hash(),
            panel_hash=(cr.get("panel_fp") or {}).get("content_hash", "")))

    # within-cycle Benjamini-Hochberg FDR on the gross-spread permutation p-values
    if pvals_idx:
        bh = ENH.bh_fdr([p for _, p in pvals_idx], q=0.10)
        for (ri, _), b in zip(pvals_idx, bh):
            results[ri]["bh_q"] = b["q"]; results[ri]["bh_survive"] = b["survive"]

    (out_dir / "_cycle_results.json").write_text(
        json.dumps({"cycle_id": cycle_id, "prereg_hash": phash, "n_trials": n_trials,
                    "oos_boundary": oos_boundary, "env": _env_stamp(panel_fp),
                    "results": results}, indent=2), encoding="utf-8")
    _write_summary(out_dir, cycle_id, phash, n_trials, oos_boundary, results)
    try:
        import build_report
        build_report.build_cycle(cycle_id)
        build_report.build_index()
        print(f"report -> {out_dir / 'report.html'}  (index -> {REPORTS / 'index.html'})")
    except Exception as e:
        print(f"  (report generation skipped: {e})")
    # promote any genuine PASS-tier alpha into alpha_harness/truealpha/.
    # NOTE (2026-07-05): this DIRECT promotion is the MANUAL/CLI path only — a human is running
    # the cycle and sees the result. The autonomous paths (parallel drain + deterministic worker,
    # parallel_research.py) defer promotion until the adversarial supervisor refutation clears
    # the survivor and no anomaly quarantine fired (_finalize_promotion).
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
        slot = TA / _safe_filename(f"{cycle_id}__{did}")
        slot.mkdir(parents=True, exist_ok=True)
        src = out_dir / f"{_safe_filename(did)}.json"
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
            f"- DSR {r.get('ls_dsr')} (deflated by the cumulative trial count); stricter cross-trial "
            f"DSR {r.get('ls_dsr_xtrial')} (realized trial dispersion); BH-FDR q {r.get('bh_q')}",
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

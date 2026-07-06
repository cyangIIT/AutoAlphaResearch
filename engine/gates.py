#!/usr/bin/env python3
"""gates.py — the SINGLE human-readable manifest of every STATISTICAL gate constant in the
harness (2026-07-05 architecture review, F8).

"Never lower a gate" is only auditable if the gates live in one place, under version control,
with a content hash stamped into every result. This module is that place:

  * GATES is the frozen constants dict; GATES_VERSION names the current gate EPOCH.
  * gates_hash() is stamped into every _cycle_results.json and registry record, so any change
    to an evidence standard is visible per-cycle (results are comparable within a gate epoch).
  * verify_consistency() cross-checks the mirror constants that (for import-weight or
    dependency-direction reasons) still live in their consumer modules. The regression test
    pins gates_hash() to a literal — changing a gate without bumping GATES_VERSION fails CI.

Scheduling/budget knobs (triage priority bar, timeouts, model tiers, budget caps) are
deliberately NOT here — they are env-tunable operations controls, not evidence standards.
factor_lab/src/evaluate.py's G1-G8 literals are mirrored here for documentation and sealed
against silent edits by the integrity code manifest (engine/integrity.py), because factor_lab
must stay importable without alpha_harness.

Pure stdlib; imported by card_schema / run_cycle_tests / parallel_research / triage_inbox.
"""
from __future__ import annotations

import hashlib
import json

# Bump the version IN THE SAME COMMIT as any change to GATES — the pinned-hash regression test
# (test_architecture_hardening.py) exists precisely to make a silent gate change impossible.
GATES_VERSION = "2026-07-05.1"

GATES = {
    # ---- evaluate.py frozen gate battery (mirrored; sealed by the code manifest) ----------
    "G1_nw_t": 2.0,                    # L/S net NW t-stat > 2 with positive mean
    "G3_psr_med": 0.95,                # PSR vs null median
    "G3_psr_p95": 0.50,                # PSR vs null 95th pct
    "G4_dsr": 0.95,                    # deflated Sharpe (cumulative trial count)
    "class_A_net_sharpe": 1.0,         # class A additionally needs net Sharpe > 1
    "lo_find_nw_t": 2.0,               # long-only holdable book: same bar shape
    "lo_find_psr_med": 0.95,
    "lo_find_psr_p95": 0.50,
    "lo_find_dsr": 0.95,
    "null_seed": 7,                    # evaluate.permutation_null seed (fixed => reproducible)
    "default_n_perm": 500,

    # ---- regime-gated (conditional-alpha) designs; run_cycle_tests ------------------------
    "regime_min_active_months": 24,    # fewer active formation months -> no honest inference
    "regime_full_period_net_sharpe_min": 0.0,   # full-period harvest view must be net-positive

    # ---- honest-cost floors, ALL universes (F4: a card may RAISE costs, never undercut) ----
    # "full" (cap_subset unset) and "large" floors == the program defaults, so defaults never
    # trip a floor; only an explicit model-authored undercut does. small/mid unchanged from
    # the 2026-07-01 audit.
    "cost_floor_bps":   {"full": 25.0, "large": 25.0, "mid": 40.0, "small": 80.0},
    "borrow_floor_bps": {"full": 50.0, "large": 50.0, "mid": 100.0, "small": 200.0},

    # ---- model-authored bt clamp bounds (card_schema.clamp_bt) -----------------------------
    "bt_n_q_allowed": [3, 5, 10],
    "bt_band_exit_min": 0.0,
    "bt_band_exit_max": 0.5,

    # ---- anomaly quarantine (parallel_research; review triggers, never pass-makers) --------
    "anomaly_ls_sharpe": 3.0,
    "anomaly_lo_sharpe": 2.5,

    # ---- enhancement-layer guards (enhancements.py) ----------------------------------------
    "attribution_r2_degenerate": 0.98, # factor R^2 >= this cannot hold a PASS
    "bh_fdr_q": 0.10,
    "default_oos_boundary": "2020-01-01",

    # ---- feasibility floors (triage build probe mirrors run_design) ------------------------
    "min_signal_rows": 5000,
}


def gates_hash() -> str:
    """Content hash of (GATES_VERSION, GATES) — stamped into every result and registry record."""
    blob = json.dumps({"version": GATES_VERSION, "gates": GATES},
                      sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:16]


def cost_floors() -> dict:
    """run_cycle_tests.apply_cost_floors-shaped view: cap_subset key ('' = full universe)."""
    out = {}
    for uni, key in (("full", ""), ("large", "large"), ("mid", "mid"), ("small", "small")):
        out[key] = {"cost_bps": GATES["cost_floor_bps"][uni],
                    "borrow_bps": GATES["borrow_floor_bps"][uni]}
    return out


def verify_consistency() -> list[str]:
    """Cross-check the mirror constants still living in consumer modules. Returns a list of
    mismatch descriptions (empty = consistent). Import errors are reported, never raised —
    this must be safe to call from a tick."""
    problems: list[str] = []
    try:
        import parallel_research as PR
        if float(PR.ANOMALY_LS_SHARPE) != float(GATES["anomaly_ls_sharpe"]):
            problems.append(f"parallel_research.ANOMALY_LS_SHARPE={PR.ANOMALY_LS_SHARPE} != {GATES['anomaly_ls_sharpe']}")
        if float(PR.ANOMALY_LO_SHARPE) != float(GATES["anomaly_lo_sharpe"]):
            problems.append(f"parallel_research.ANOMALY_LO_SHARPE={PR.ANOMALY_LO_SHARPE} != {GATES['anomaly_lo_sharpe']}")
    except Exception as e:                                    # pragma: no cover
        problems.append(f"parallel_research import failed: {e!r}")
    try:
        import run_cycle_tests as RC
        if int(RC.MIN_GATE_MONTHS) != int(GATES["regime_min_active_months"]):
            problems.append(f"run_cycle_tests.MIN_GATE_MONTHS={RC.MIN_GATE_MONTHS} != {GATES['regime_min_active_months']}")
        for cap, floors in cost_floors().items():
            have = RC.COST_FLOORS.get(cap)
            if have != floors:
                problems.append(f"run_cycle_tests.COST_FLOORS[{cap!r}]={have} != {floors}")
    except Exception as e:                                    # pragma: no cover
        problems.append(f"run_cycle_tests import failed: {e!r}")
    try:
        import enhancements as ENH
        if str(ENH.DEFAULT_OOS_BOUNDARY) != str(GATES["default_oos_boundary"]):
            problems.append(f"enhancements.DEFAULT_OOS_BOUNDARY={ENH.DEFAULT_OOS_BOUNDARY} != {GATES['default_oos_boundary']}")
    except Exception as e:                                    # pragma: no cover
        problems.append(f"enhancements import failed: {e!r}")
    return problems


if __name__ == "__main__":
    print(f"gates {GATES_VERSION}  hash {gates_hash()}")
    probs = verify_consistency()
    if probs:
        print("CONSISTENCY PROBLEMS:")
        for p in probs:
            print(f"  - {p}")
        raise SystemExit(1)
    print("mirror constants consistent")

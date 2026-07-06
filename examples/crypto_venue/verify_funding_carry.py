#!/usr/bin/env python3
"""The first real test on a newly-onboarded venue: does BTC/ETH perpetual-futures funding-rate
carry survive an honest audit? Run `fetch_funding_panel.py` first.

This is intentionally NOT the private equity engine (that assumes a monthly cross-sectional
quantile sort — the wrong shape for a single-pair time-series carry trade). It is a small,
self-contained statistics toolkit applying the same non-negotiables this whole repository is
about:

  * The mechanism is real, not fabricated: funding income is exactly the historical settlement
    data. No separate spot-vs-perp price exists in any free source, so basis risk — which cannot
    be silently omitted — is injected as a DISCLOSED, fixed-seed noise assumption. Omitting it
    is a known trap: an earlier, cruder version of this exact test (no basis-risk term at all)
    produces a Sharpe over 10. That number is fiction. It vanishes the moment basis noise of any
    realistic size is modeled instead of assumed away.
  * Significance: a block bootstrap on the Sharpe ratio (the time-series analogue of the
    permutation null used elsewhere in this repo) — the null hypothesis is "no structural
    funding bias"; if the bottom of the bootstrap distribution is still comfortably positive,
    the edge is more than a lucky average.
  * A recent-regime gate that a plain historical Sharpe cannot see: even a strategy with a
    genuinely strong 5-year average can have gone quiet in the last few months. This script
    checks the real (noise-free) funding income over the trailing window explicitly, and
    DOWNGRADES an otherwise-clean pass to MARGINAL if the mechanism looks dormant right now.
    Skipping this check is exactly how a stale, no-longer-true "PASS" survives past its expiry.
  * Never lower a gate to manufacture a pass. Read EXAMPLE_REPORT.md for what this produced on
    2021-2026 real data — the honest answer was MARGINAL, not the clean PASS a naive read of the
    5-year Sharpe alone would suggest.

  python verify_funding_carry.py                    # uses funding_panel.parquet in this folder
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
ANN = 365.0                      # daily data
BASIS_VOL_DAILY = 0.0030         # a conservative (30bps daily) basis-risk assumption — see the
                                 # module docstring; disclosed, not tuned to produce an answer
FEE_ROUNDTRIP = 0.0004           # 2 x 2bps maker fee, charged once ("always in")
OOS_BOUNDARY = "2024-01-01"
RECENT_REGIME_DAYS = 180
NOISE_SEED = 20260706            # fixed and never re-rolled — see claude_runner's mock-mode
                                 # discipline elsewhere in this repo for why that matters


# --------------------------------------------------------------------------- small stats toolkit
# (Deliberately self-contained here — this repo's private stats module lives on the full
# US-equity backtest engine and isn't part of this excerpt. These are standard formulas, not
# anything proprietary.)
def sharpe(r, ann=ANN) -> float:
    r = np.asarray(r, float); r = r[~np.isnan(r)]
    if len(r) < 6 or r.std(ddof=1) == 0:
        return 0.0
    return float(r.mean() / r.std(ddof=1) * np.sqrt(ann))


def newey_west_t(r, lag=6) -> float:
    r = np.asarray(r, float); r = r[~np.isnan(r)]
    T = len(r)
    if T < 6:
        return 0.0
    mu = r.mean(); e = r - mu
    s = (e @ e) / T
    for l in range(1, min(lag, T - 1) + 1):
        w = 1 - l / (lag + 1)
        s += 2 * w * (e[l:] @ e[:-l]) / T
    se = np.sqrt(max(s, 1e-18) / T)
    return float(mu / se) if se > 0 else 0.0


def block_bootstrap_sharpe(r, n_boot=2000, block=6, seed=0, ann=ANN) -> dict:
    r = np.asarray(r, float); r = r[~np.isnan(r)]
    T = len(r)
    if T < 12:
        return {"p5": 0.0, "p50": 0.0, "p95": 0.0}
    rng = np.random.default_rng(seed)
    nb = int(np.ceil(T / block))
    out = np.empty(n_boot)
    for i in range(n_boot):
        starts = rng.integers(0, T - block + 1, nb)
        idx = (starts[:, None] + np.arange(block)).ravel()[:T]
        s = r[idx]
        out[i] = s.mean() / s.std(ddof=1) * np.sqrt(ann) if s.std(ddof=1) > 0 else 0.0
    return {"p5": float(np.percentile(out, 5)), "p50": float(np.percentile(out, 50)),
           "p95": float(np.percentile(out, 95))}


# --------------------------------------------------------------------------- the test itself
def symbol_return_series(df: pd.DataFrame) -> pd.Series:
    df = df.sort_values("date").reset_index(drop=True)
    df["close"] = df["close"].astype(float)
    ret = df["close"].pct_change()
    vol20 = ret.rolling(20, min_periods=5).std().shift(1)
    median_vol = vol20.median()
    if not np.isfinite(median_vol) or median_vol == 0:
        median_vol = 0.02

    rng = np.random.default_rng(NOISE_SEED)
    vol_scale = (vol20 / median_vol).clip(0.3, 3.0).fillna(1.0).to_numpy()
    basis_noise = rng.normal(0.0, BASIS_VOL_DAILY, size=len(df)) * vol_scale

    out = df["daily_funding_sum"].to_numpy(dtype=float) + basis_noise
    out[0] -= FEE_ROUNDTRIP
    s = pd.Series(out, index=pd.to_datetime(df["date"]))
    return s[~s.index.duplicated()]


def recent_regime_check(panel: pd.DataFrame, days: int = RECENT_REGIME_DAYS) -> dict:
    """Real funding income ONLY (no noise, no fee) over the trailing window — the most direct
    view of whether the mechanism is alive right now, independent of the historical average."""
    cutoff = pd.Timestamp(panel["date"].max()) - pd.Timedelta(days=days)
    recent = panel[pd.to_datetime(panel["date"]) >= cutoff]
    by_symbol = recent.groupby("symbol")["daily_funding_sum"].mean() * 365 * 100
    return {"window_days": days, "as_of": str(panel["date"].max()),
           "by_symbol_annualized_pct": {k: round(v, 3) for k, v in by_symbol.items()},
           "portfolio_annualized_pct": round(float(by_symbol.mean()), 3)}


def evaluate(panel: pd.DataFrame) -> dict:
    parts = [symbol_return_series(g) for _, g in panel.groupby("symbol")]
    port = pd.concat(parts, axis=1).dropna(how="all").mean(axis=1)

    boundary = pd.Timestamp(OOS_BOUNDARY)
    full = port.to_numpy()
    oos = port[port.index >= boundary].to_numpy()

    boot_full = block_bootstrap_sharpe(full, seed=0, ann=ANN)
    boot_oos = block_bootstrap_sharpe(oos, seed=0, ann=ANN)

    m = {
        "n_days": int(len(full)), "n_days_oos": int(len(oos)),
        "sharpe_full": round(sharpe(full), 3), "sharpe_oos": round(sharpe(oos), 3),
        "nw_t_full": round(newey_west_t(full), 2),
        "boot_sharpe_p5_full": round(boot_full["p5"], 3),
        "boot_sharpe_p5_oos": round(boot_oos["p5"], 3),
        "ann_return_pct_full": round(float(np.mean(full) * 365 * 100), 3),
        "basis_vol_daily_assumption": BASIS_VOL_DAILY, "fee_roundtrip_assumption": FEE_ROUNDTRIP,
        "oos_boundary": OOS_BOUNDARY,
        "recent_regime": recent_regime_check(panel),
    }

    gates = {
        "bootstrap_p5_positive": m["boot_sharpe_p5_full"] > 0,
        "oos_sharpe_positive": m["sharpe_oos"] > 0,
        "nw_t_over_2": abs(m["nw_t_full"]) > 2.0,
        "oos_bootstrap_p5_positive": m["boot_sharpe_p5_oos"] > 0,
        "recent_180d_regime_alive": m["recent_regime"]["portfolio_annualized_pct"] > 2.0,
    }
    m["gates"] = gates
    historical_clears = all(v for k, v in gates.items() if k != "recent_180d_regime_alive")
    if historical_clears and gates["recent_180d_regime_alive"]:
        verdict = "PASS"
    elif historical_clears:
        verdict = "MARGINAL"   # real historical edge; looks dormant right now
    elif gates["nw_t_over_2"] and gates["bootstrap_p5_positive"]:
        verdict = "MARGINAL"
    else:
        verdict = "NO_PASS"
    return {"verdict": verdict, "metrics": m}


def main():
    panel_path = HERE / "funding_panel.parquet"
    if not panel_path.exists():
        raise SystemExit("no funding_panel.parquet here — run fetch_funding_panel.py first")
    panel = pd.read_parquet(panel_path)
    result = evaluate(panel)

    print(f"\nVERDICT: {result['verdict']}\n")
    print(json.dumps(result["metrics"], indent=2))
    if result["verdict"] == "MARGINAL" and not result["metrics"]["gates"]["recent_180d_regime_alive"]:
        rr = result["metrics"]["recent_regime"]
        print(f"\n>>> The historical edge is real; it looks over as of right now.")
        print(f">>> Last {rr['window_days']} real days: {rr['portfolio_annualized_pct']:+.2f}%/yr "
             f"({', '.join(f'{k} {v:+.2f}%/yr' for k, v in rr['by_symbol_annualized_pct'].items())})")


if __name__ == "__main__":
    main()

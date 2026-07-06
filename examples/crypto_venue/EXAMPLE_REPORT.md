---
report_type: venue_onboarding_example
venue: crypto (BTC/ETH perpetual futures)
verdict: MARGINAL
data_range: 2021-01-01 to 2026-06-30
generated_by: fetch_funding_panel.py + verify_funding_carry.py (this folder, unedited output)
---

# Onboarding the crypto venue — funding-rate carry, first real test

**Verdict: MARGINAL — not PASS, not NO_PASS.** The historical edge is real and survives every
standard check. It also looks dormant as of the most recent real data. Both of those things are
true at once, and the report says so instead of picking the more flattering half.

## Why this exists

The rest of this repository excerpts a research loop built for one venue: US equities. Equity
single-factor alpha is close to exhausted (the known-anomaly zoo this program descends from
tested dozens of published anomalies and found essentially nothing net of cost). The obvious next
question is whether the same discipline — pre-registered hypothesis, disclosed assumptions,
synthetic-null-style significance test, honest verdict — survives contact with a genuinely
different venue. This folder is that test, run for real, output unedited.

## Hypothesis (pre-specified, not fit to the data)

Perpetual-futures funding payments are structurally biased toward longs paying shorts — retail
traders prefer leveraged long exposure, and the funding mechanism exists specifically to pull the
perpetual's price back toward spot when one side is crowded. A position collecting funding
(economically: long spot, short the perpetual) should show a persistent, low-beta return stream.
This is a well-documented mechanism, not something mined from this dataset.

## Data

`fetch_funding_panel.py` pulls real historical funding-rate and price data for BTC and ETH
perpetuals directly from **Binance's public static archive** (`data.binance.vision`) — free, no
API key, no login, no ToS bypass. 2021-01-01 through 2026-06-30, 4,014 symbol-days.

One real finding from actually running this end to end, kept here rather than smoothed over:
Binance's own archive is not internally consistent — monthly files from roughly 2024 onward carry
a CSV header row; 2021–2023 files do not (the first line is already data, in Binance's documented
fixed column order). The fetch script handles both; this was discovered by running the full range,
not by reading the docs carefully enough in advance.

## What is and isn't measured

No free source available from where this was run exposes a clean spot-vs-perpetual price series
(only the perpetual's own mark price), so **basis risk cannot be measured, only modeled** — and
modeling it is required, not optional. An earlier, cruder version of exactly this test (funding
income alone, basis risk assumed away) shows a Sharpe over 10. That number is fiction: it vanishes
the moment any realistic basis-risk noise is added back in. `verify_funding_carry.py` injects a
disclosed, fixed-seed (reproducible) noise term instead of omitting the risk.

## Results

| metric | full sample | out-of-sample (≥2024-01-01) |
|---|---|---|
| Sharpe | **1.84** | 1.47 |
| Bootstrap Sharpe, 5th percentile | 1.14 | 0.53 |
| Newey-West t | 4.24 | — |
| Annualized return | 12.3%/yr | — |

Every one of the four standard gates clears: the bootstrap 5th-percentile Sharpe is comfortably
positive both in and out of sample, and the full-sample t-stat is well above the usual bar. Read
in isolation, this is a clean PASS.

## The gate a plain historical Sharpe can't see

The last 180 real days of the same data (no noise, no fee — the plainest possible read) show:

| symbol | annualized funding income, last 180 days |
|---|---|
| BTCUSDT | +1.13%/yr |
| ETHUSDT | +0.43%/yr |
| **portfolio** | **+0.78%/yr** |

Against a 5-year average of 12.3%/yr, that is close to flat. The mechanism the whole trade depends
on has gone quiet. A strategy report that stops at the historical Sharpe would be describing a
regime that has already ended. `verify_funding_carry.py` checks this explicitly and downgrades an
otherwise-clean pass to **MARGINAL** when it fails — the same principle as this repo's
out-of-sample check, applied one step further forward, to right now.

## What this doesn't establish

- No live trade is implied, backtested at trading size, or authorized by this result.
- Exchange counterparty risk (a total, non-hedgeable loss in an exchange failure) isn't modeled.
- Whether the funding regime is cyclical (likely to recover) or structurally compressed (more
  capital chasing the same trade) is an open question this data alone can't answer.
- This is two assets, equal-weighted, always-in — not the cross-sectional, many-perpetual version
  of the same idea, which would need funding+price data for a much larger universe.

## Try it yourself

```bash
python fetch_funding_panel.py          # ~10 minutes, ~260 small requests to a public archive
python verify_funding_carry.py
```

Nothing here requires this repository's private equity engine — it's a small, self-contained
statistics toolkit, on purpose, so the discipline is visible without anything proprietary attached
to it.

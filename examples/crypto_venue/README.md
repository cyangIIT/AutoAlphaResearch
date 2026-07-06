# examples/crypto_venue — onboarding a new venue, end to end

Everything else in this repository excerpts a system built around ONE venue: US equities, on a
private point-in-time factor panel. This folder is a different kind of example: a **complete,
runnable, self-contained** demonstration of opening a new venue, using the same discipline
(pre-registered hypothesis, disclosed assumptions, honest verdict) with none of the private
equity engine — just two small scripts and a public, free, key-free data source.

| File | What it is |
|---|---|
| `fetch_funding_panel.py` | Fetches real BTC/ETH perpetual-futures funding-rate + price history from Binance's public static archive. Free, no key, no ToS bypass. Runnable as-is. |
| `verify_funding_carry.py` | Tests the funding-rate-carry hypothesis on that panel: a small, self-contained statistics toolkit (Sharpe, Newey-West t, block-bootstrap significance), a disclosed basis-risk assumption, and a recent-regime gate that a plain historical Sharpe can't see. |
| `EXAMPLE_REPORT.md` | The real, unedited output of running both scripts above, 2021-01-01 through 2026-06-30. **Verdict: MARGINAL** — a real historical edge that looks dormant right now. |

## Run it

```bash
pip install pandas pyarrow numpy       # the only dependencies; no key, no signup
python fetch_funding_panel.py          # ~10 minutes — a public archive, not a live trading API
python verify_funding_carry.py
```

## Why a *new* example folder, and not just more equity engine files

The private signal library and factor panel are what stay out of this repository (see the
top-level README). A new venue is a genuine opportunity to show the same discipline with **zero**
ambiguity about what's proprietary — there is no proprietary anything here, just a public data
source and open statistical methods, and the result is exactly as unflattering-when-warranted as
the equity example cycle (`reports/CYCLE_2026-06-27/`) already is.

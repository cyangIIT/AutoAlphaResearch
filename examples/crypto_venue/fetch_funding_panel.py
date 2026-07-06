#!/usr/bin/env python3
"""Onboarding a NEW venue, end to end: fetch a real, point-in-time daily panel of BTC/ETH
perpetual-futures funding rate + price, free, no API key, no ToS bypass.

This is a genuinely standalone, runnable example of the "Data-Unlock" track described in
docs/ARCHITECTURE.md, for a venue outside the private US-equity panel this repo otherwise
excerpts. It fetches from Binance's PUBLIC STATIC ARCHIVE (data.binance.vision) — monthly
CSV-in-ZIP files, no authentication, no rate-limit surprises, and (as of 2026-07) reachable
even from networks where Binance's LIVE trading API returns HTTP 451 (geo-restricted) — the
archive is a separately-hosted historical-data product, not the live exchange API.

  python fetch_funding_panel.py                      # 2021-01-01 through the last full month
  python fetch_funding_panel.py --start 2024-01 --end 2024-06

Output: funding_panel.parquet (columns: date, symbol, close, daily_funding_sum, n_settlements)
and funding_panel_meta.json (provenance + row counts, so anyone reading the panel later knows
exactly where every row came from — no unlabeled data in this program, ever).
"""
from __future__ import annotations

import argparse
import io
import json
import time
import urllib.request
import zipfile
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
SYMBOLS = ("BTCUSDT", "ETHUSDT")
ARCHIVE_FUNDING = ("https://data.binance.vision/data/futures/um/monthly/fundingRate/"
                   "{symbol}/{symbol}-fundingRate-{year}-{month:02d}.zip")
ARCHIVE_KLINES = ("https://data.binance.vision/data/futures/um/monthly/klines/"
                  "{symbol}/1h/{symbol}-1h-{year}-{month:02d}.zip")


def _get(url: str, timeout: int = 20) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _month_range(start: date, end: date):
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield y, m
        m += 1
        if m == 13:
            m, y = 1, y + 1


# Binance's archive is NOT internally consistent: monthly files from roughly 2024+ carry a
# header row; older months (2021-2023) do not — the first line is already data, in this fixed
# order. Discovered by actually running this against the full 2021-2026 range, not assumed.
KLINE_COLS = ["open_time", "open", "high", "low", "close", "volume", "close_time",
             "quote_volume", "count", "taker_buy_volume", "taker_buy_quote_volume", "ignore"]
FUNDING_COLS = ["calc_time", "funding_interval_hours", "last_funding_rate"]


def _fetch_zip_csv(url: str, headerless_cols: list[str] | None = None) -> pd.DataFrame | None:
    try:
        raw = _get(url)
    except Exception as e:
        print(f"    unavailable ({type(e).__name__})")
        return None
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            name = [n for n in zf.namelist() if n.endswith(".csv")][0]
            with zf.open(name) as fh:
                text = fh.read().decode("utf-8")
    except zipfile.BadZipFile:
        return None
    first_field = text.split(",", 1)[0].split("\n", 1)[0]
    has_header = not first_field.lstrip("-").replace(".", "", 1).isdigit()
    if has_header:
        return pd.read_csv(io.StringIO(text))
    return pd.read_csv(io.StringIO(text), header=None, names=headerless_cols)


def fetch_funding(symbol: str, months) -> pd.DataFrame:
    rows = []
    for y, m in months:
        print(f"  funding {symbol} {y}-{m:02d} ...", end=" ")
        df = _fetch_zip_csv(ARCHIVE_FUNDING.format(symbol=symbol, year=y, month=m), FUNDING_COLS)
        if df is None or df.empty:
            continue
        cols = {c.lower(): c for c in df.columns}
        t_col = cols.get("calc_time") or cols.get("fundingtime") or cols.get("time")
        r_col = cols.get("last_funding_rate") or cols.get("fundingrate") or cols.get("rate")
        sub = df[[t_col, r_col]].rename(columns={t_col: "ts_ms", r_col: "funding_rate"})
        sub["timestamp"] = pd.to_datetime(sub["ts_ms"].astype("int64"), unit="ms", utc=True)
        sub["funding_rate"] = sub["funding_rate"].astype(float)
        rows.append(sub[["timestamp", "funding_rate"]])
        print(f"{len(sub)} rows")
        time.sleep(0.2)
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(columns=["timestamp", "funding_rate"])


def fetch_price(symbol: str, months) -> pd.DataFrame:
    rows = []
    for y, m in months:
        print(f"  price   {symbol} {y}-{m:02d} ...", end=" ")
        df = _fetch_zip_csv(ARCHIVE_KLINES.format(symbol=symbol, year=y, month=m), KLINE_COLS)
        if df is None or df.empty:
            continue
        cols = {c.lower(): c for c in df.columns}
        sub = df[[cols["open_time"], cols["close"]]].rename(
            columns={cols["open_time"]: "ts_ms", cols["close"]: "close"})
        sub["ts_ms"] = pd.to_numeric(sub["ts_ms"], errors="coerce")
        sub = sub.dropna(subset=["ts_ms"])
        sub["timestamp"] = pd.to_datetime(sub["ts_ms"].astype("int64"), unit="ms", utc=True)
        sub["close"] = sub["close"].astype(float)
        rows.append(sub[["timestamp", "close"]])
        print(f"{len(sub)} rows")
        time.sleep(0.2)
    return pd.concat(rows, ignore_index=True) if rows else pd.DataFrame(columns=["timestamp", "close"])


def build_daily_panel(symbol: str, months) -> pd.DataFrame:
    print(f"\n=== {symbol} ===")
    funding = fetch_funding(symbol, months)
    price = fetch_price(symbol, months)
    if funding.empty or price.empty:
        print(f"  no data for {symbol} in this range")
        return pd.DataFrame(columns=["date", "symbol", "close", "daily_funding_sum", "n_settlements"])

    funding["date"] = funding["timestamp"].dt.date
    daily_funding = funding.groupby("date")["funding_rate"].agg(
        daily_funding_sum="sum", n_settlements="count").reset_index()
    price["date"] = price["timestamp"].dt.date
    daily_price = price.groupby("date")["close"].last().reset_index()

    daily = pd.merge(daily_price, daily_funding, on="date", how="inner").sort_values("date")
    daily["symbol"] = symbol
    return daily.reset_index(drop=True)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--start", default="2021-01", help="YYYY-MM, inclusive")
    ap.add_argument("--end", default=None, help="YYYY-MM, inclusive (default: last full month)")
    a = ap.parse_args(argv)

    sy, sm = (int(x) for x in a.start.split("-"))
    start = date(sy, sm, 1)
    if a.end:
        ey, em = (int(x) for x in a.end.split("-"))
        end = date(ey, em, 1)
    else:
        today = datetime.now(timezone.utc).date()
        end = date(today.year - (today.month == 1), today.month - 1 or 12, 1)
    months = list(_month_range(start, end))

    panels = [build_daily_panel(sym, months) for sym in SYMBOLS]
    panel = pd.concat(panels, ignore_index=True)
    if panel.empty:
        raise SystemExit("no data fetched — check network access to data.binance.vision")

    out_path = HERE / "funding_panel.parquet"
    panel.to_parquet(out_path, index=False)
    meta = {
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "symbols": list(SYMBOLS), "rows": len(panel),
        "date_min": str(panel["date"].min()), "date_max": str(panel["date"].max()),
        "source": "Binance public static archive (data.binance.vision) — free, no key, no ToS bypass",
        "caveat": "no separate spot-vs-perp price in this source -> basis risk cannot be measured "
                 "from this panel alone, only modeled as a disclosed assumption (see "
                 "verify_funding_carry.py)",
    }
    (HERE / "funding_panel_meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"\nwrote {out_path} ({len(panel)} rows, {meta['date_min']}..{meta['date_max']})")


if __name__ == "__main__":
    main()

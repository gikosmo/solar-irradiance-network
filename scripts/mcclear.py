r"""Download CAMS McClear clear-sky irradiance (1-min, UT) for the station -> data/mcclear/<YYYY>/<date>.csv.gz

CAMS McClear v3 (Lefèvre et al. 2013; Gschwind et al. 2019): physical clear-sky model driven by the
daily CAMS atmosphere (aerosols per type, water vapour, ozone). Broadband only (no spectrum).
Data come from SoDa (api.soda-solardata.com) through pvlib.iotools.get_cams:
  - free, needs the e-mail of a SoDa account:  SODA_EMAIL (settings_local.json or environment)
  - coverage 2004 -> two days ago;  max. 100 requests per day (one request covers up to 31 days)

Saved per UTC day, timestamps = END of each 1-min interval (same convention as the pyranometer frame):
  ghi_mc, dni_mc, dhi_mc   clear-sky irradiance, W/m2
  tco3_du                  total column ozone, Dobson units
  tcwv_cm                  total column water vapour, cm (= kg/m2 / 10)
  aod550                   total aerosol optical depth at 550 nm (sum of the species)
  aod_bc ... aod_so        AOD 550 nm per aerosol species (black carbon, dust, sea salt, organic,
                           sulphate, nitrate, ammonium, secondary organic)
  albedo                   ground albedo used by McClear
The atmosphere columns are kept for a later step (daily inputs for SPECTRL2).

Days already downloaded and complete are skipped. Days younger than 2 days are not yet available;
they are fetched automatically by a later run (the daily run always looks at the last 7 days).
Never stops the daily run: on any error it prints a message and exits 0.

  python scripts/mcclear.py [--days 7] [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--refresh]
"""
import argparse
import datetime as dt
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pvlib

from common import ROOT, load_config, parse_date

OUT = ROOT / "data" / "mcclear"
AOD_SPECIES = {"AOD BC": "aod_bc", "AOD DU": "aod_du", "AOD SS": "aod_ss", "AOD OR": "aod_or",
               "AOD SU": "aod_su", "AOD NI": "aod_ni", "AOD AM": "aod_am", "AOD SO": "aod_so"}


def day_file(d):
    return OUT / f"{d.year}" / f"{d.isoformat()}.csv.gz"


def load_mcclear(date):
    """McClear for one UTC day as a DataFrame on naive UTC end-of-interval minutes, or None."""
    p = day_file(date)
    if not p.exists():
        return None
    df = pd.read_csv(p, index_col=0, parse_dates=True)
    return df


def _complete(d):
    df = load_mcclear(d)
    return df is not None and len(df) >= 1440 and df["ghi_mc"].notna().all()


def _fetch(cfg, email, start, end):
    s = cfg["site"]
    res = pvlib.iotools.get_cams(latitude=s["latitude"], longitude=s["longitude"],
                                 start=pd.Timestamp(start), end=pd.Timestamp(end), email=email,
                                 identifier="mcclear", altitude=s.get("altitude_m"), time_step="1min",
                                 time_ref="UT", verbose=True, label="right", map_variables=True,
                                 timeout=180)
    data = res[0] if isinstance(res, tuple) else res
    out = pd.DataFrame(index=data.index.tz_convert("UTC").tz_localize(None))
    out["ghi_mc"] = data["ghi_clear"].values
    out["dni_mc"] = data["dni_clear"].values
    out["dhi_mc"] = data["dhi_clear"].values
    if "tco3" in data:
        out["tco3_du"] = data["tco3"].values
    if "tcwv" in data:
        out["tcwv_cm"] = data["tcwv"].values / 10.0
    sp = [c for c in AOD_SPECIES if c in data]
    if sp:
        out["aod550"] = data[sp].sum(axis=1).values
        for c in sp:
            out[AOD_SPECIES[c]] = data[c].values
    if "albedo" in data:
        out["albedo"] = data["albedo"].values
    return out


def _chunks(days, n=31):
    """Group days into runs of consecutive days, at most n days per request."""
    runs, cur = [], []
    for d in days:
        if cur and ((d - cur[-1]).days != 1 or len(cur) >= n):
            runs.append(cur)
            cur = []
        cur.append(d)
    if cur:
        runs.append(cur)
    return runs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    ap.add_argument("--refresh", action="store_true")
    a = ap.parse_args()
    email = os.environ.get("SODA_EMAIL", "").strip()
    if not email:
        print("mcclear: SODA_EMAIL not set - skipped")
        return 0
    cfg = load_config()
    end = parse_date(a.end)
    latest = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=2)).date()   # CAMS: up to two days ago
    end = min(end, latest)
    start = dt.date.fromisoformat(a.start) if a.start else end - dt.timedelta(days=a.days - 1)
    if end < start:
        print("mcclear: nothing available yet for this range")
        return 0
    days = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    todo = [d for d in days if a.refresh or not _complete(d)]
    print(f"mcclear: {start} -> {end}: {len(todo)} of {len(days)} day(s) to download")
    got = 0
    for run in _chunks(todo):
        try:
            df = _fetch(cfg, email, run[0], run[-1])
        except Exception as e:  # never break the daily run
            print(f"mcclear: download {run[0]} -> {run[-1]} failed ({str(e)[:300]})", file=sys.stderr)
            continue
        for d in run:
            lo = pd.Timestamp(d)
            part = df[(df.index > lo) & (df.index <= lo + pd.Timedelta(days=1))]
            if len(part) == 0:
                continue
            p = day_file(d)
            p.parent.mkdir(parents=True, exist_ok=True)
            part.round(4).to_csv(p, compression="gzip")
            got += 1
    print(f"mcclear: {got} day(s) saved in {OUT}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

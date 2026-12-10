"""Long-term view, one file per year -> site/data/longterm/<YYYY>.json
(the most recent year is also copied to site/data/longterm.json).

Builds the date × time-of-day heat maps used in the IEA PVPS T16 expert
visual inspection (Forstinger et al. 2021) and in the assessingsolar.org QC
notebook: GHI, DNI and the closure deviation (DNI·cosZ + DHI) ÷ GHI − 1,
with sunrise / sunset lines, plus the daily deviation of every instrument from
its normal ratio and the % of usable data.

A pattern that GROWS day after day = soiling / drift.
A pattern at the SAME time every day = shading, levelling, azimuth error.

Usage: python scripts/longterm.py [--year 2026 | --all]
"""
import argparse
import datetime as dt
import json

import numpy as np

from common import load_config, site_data_dir

BIN_MIN = 10
START_H, END_H = 4, 17  # UTC window shown (covers daylight at Patras all year)


def bin_day(ts, series, key):
    vals = series.get(key) or []
    nb = (END_H - START_H) * 60 // BIN_MIN
    sums, counts = np.zeros(nb), np.zeros(nb)
    for t, v in zip(ts, vals):
        if v is None:
            continue
        tt = dt.datetime.fromtimestamp(t, dt.timezone.utc) - dt.timedelta(minutes=2.5)
        m = (tt.hour - START_H) * 60 + tt.minute
        if 0 <= m < nb * BIN_MIN:
            sums[m // BIN_MIN] += v
            counts[m // BIN_MIN] += 1
    out = np.where(counts > 0, sums / np.maximum(counts, 1), np.nan)
    return [None if not np.isfinite(x) else round(float(x), 1) for x in out]


def sun_times(ts, zen):
    up = [t for t, z in zip(ts, zen or []) if z is not None and z < 90]
    if not up:
        return None, None
    f = lambda t: round((dt.datetime.fromtimestamp(t, dt.timezone.utc).hour * 60
                         + dt.datetime.fromtimestamp(t, dt.timezone.utc).minute - START_H * 60) / BIN_MIN, 2)
    return f(up[0]), f(up[-1])


def longterm(cfg, year=None):
    """Build the long-term file for one calendar year (default: the latest year with data).
    Every calendar day between the first and last day with data is a column;
    days without data stay empty (grey) so gaps are visible."""
    d = site_data_dir(cfg)
    have = sorted(p.stem for p in (d / "days").glob("*.json"))
    if not have:
        return None
    year = int(year or have[-1][:4])
    have = [x for x in have if x.startswith(f"{year}-")]
    if not have:
        return None
    d0, d1 = dt.date.fromisoformat(have[0]), dt.date.fromisoformat(have[-1])
    dates = [(d0 + dt.timedelta(days=i)).isoformat() for i in range((d1 - d0).days + 1)]
    have = set(have)
    ref = cfg["reference"]
    rows = {"GHI": [], "DNI": [], "closure": []}
    sunrise, sunset, usable, insts = [], [], [], {}
    nb = (END_H - START_H) * 60 // BIN_MIN
    for date in dates:
        if date not in have:
            for k in rows:
                rows[k].append([None] * nb)
            sunrise.append(None); sunset.append(None); usable.append(None)
            for e in insts.values():
                e["days"].append({"date": date, "status": "OFFLINE", "display_deviation_pct": None, "ratio_mode": None})
            continue
        day = json.load(open(d / "days" / f"{date}.json", encoding="utf-8"))
        ts, s = day["timeseries"]["t"], day["timeseries"]["series"]
        rows["GHI"].append(bin_day(ts, s, ref["ghi"]))
        rows["DNI"].append(bin_day(ts, s, ref["dni"]))
        rows["closure"].append(bin_day(ts, s, "closure_dev_pct"))
        a, b = sun_times(ts, s.get("zenith"))
        sunrise.append(a)
        sunset.append(b)
        u = (day.get("station") or {}).get("usability") or {}
        usable.append(u.get("usable_pct"))
        for x in day["instruments"]:
            if x["id"] not in insts:  # first appearance: back-fill earlier columns as no data
                insts[x["id"]] = {"name": x["name"], "compare_label": x.get("compare_label"),
                                  "days": [{"date": dd, "status": "OFFLINE", "display_deviation_pct": None, "ratio_mode": None}
                                           for dd in dates[:dates.index(date)]]}
            e = insts[x["id"]]
            m = x["metrics"]
            e["days"].append({"date": date, "status": x["status"], "display_deviation_pct": m.get("display_deviation_pct"),
                              "ratio_mode": m.get("ratio_mode")})
    out = {"year": year, "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
           "dates": dates, "bin_minutes": BIN_MIN, "start_hour_utc": START_H,
           "bins": [f"{START_H + (i * BIN_MIN) // 60:02d}:{(i * BIN_MIN) % 60:02d}" for i in range(nb)],
           "heatmaps": rows, "sunrise_bin": sunrise, "sunset_bin": sunset, "usable_pct": usable,
           "instruments": insts}
    (d / "longterm").mkdir(exist_ok=True)
    with open(d / "longterm" / f"{year}.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    latest_year = int(sorted(p.stem for p in (d / "days").glob("*.json"))[-1][:4])
    if year == latest_year:
        with open(d / "longterm.json", "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"  long-term {year}: {len(dates)} days ({dates[0]} → {dates[-1]}, {len(have)} with data)")
    return out


def all_years(cfg):
    d = site_data_dir(cfg)
    return sorted({p.stem[:4] for p in (d / "days").glob("*.json")})


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--year", type=int, default=None)
    ap.add_argument("--all", action="store_true", help="rebuild every year")
    a = ap.parse_args()
    cfg = load_config()
    for y in (all_years(cfg) if a.all else [a.year]):
        longterm(cfg, y)


if __name__ == "__main__":
    main()

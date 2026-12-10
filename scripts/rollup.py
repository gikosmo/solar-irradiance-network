"""Roll the daily JSONs up into a 7-day view -> site/data/last7.json

Adds the trend checks that a single day cannot do:
  * soiling: the instrument/reference ratio drifting down day after day
  * cleaning: a sudden step back up (useful to confirm the cleaning log)
  * persistence: how many of the last 7 days were WARNING / FAULTY
Usage: python scripts/rollup.py [--days 7] [--end YYYY-MM-DD]
"""
import argparse
import datetime as dt
import json

import numpy as np

from common import load_config, site_data_dir
from qc import LEVEL_RANK


def _ratio_series(days, iid):
    """Daily deviation (%) from baseline — CLEAR-SKY days only, so that weather
    does not masquerade as soiling or cleaning."""
    out = []
    for d in days:
        x = next((i for i in d["instruments"] if i["id"] == iid), None)
        ok = x is not None and x["metrics"].get("ratio_mode") == "clear-sky"
        out.append(x["metrics"].get("deviation_pct") if ok else None)
    return out


def trend_findings(cfg, dates, dev, tolerance="strict"):
    th = cfg["thresholds"]
    mult = {"strict": 1, "loose": 2, "rough": 4}.get(tolerance, 1)
    jump = th["cleaning_jump_pct"] * mult * 1.25
    pts = [(i, v) for i, v in enumerate(dev) if v is not None]
    res = {"slope_pct_per_day": None, "change_pct": None, "findings": []}
    if len(pts) >= 4:
        x = np.array([p[0] for p in pts], float)
        y = np.array([p[1] for p in pts], float)
        slope = float(np.polyfit(x, y, 1)[0])
        res["slope_pct_per_day"] = round(slope, 2)
        res["change_pct"] = round(slope * (x[-1] - x[0]), 2)
        if slope <= th["trend_soiling_pct_per_day"] * mult and -res["change_pct"] >= th["trend_min_total_drop_pct"] * mult:
            res["findings"].append({"level": "WARNING",
                                    "text": f"Instrument reading falling {slope:+.2f}%/day relative to its measured reference ({res['change_pct']:+.1f}% over the window, clear-sky days).",
                                    "action": "Typical soiling signature → clean the dome / window and note it in the log."})
    for (i0, v0), (i1, v1) in zip(pts, pts[1:]):
        if v1 - v0 >= jump and v0 < 0:
            res["findings"].append({"level": "INFO", "text": f"Step up of {v1 - v0:+.1f}% on {dates[i1]} — cleaning or maintenance?", "action": None})
    return res


def rollup(cfg, n_days=7, end=None):
    d = site_data_dir(cfg)
    all_dates = sorted(p.stem for p in (d / "days").glob("*.json"))
    end = end or (all_dates[-1] if all_dates else None)
    if end not in all_dates:
        print(f"No daily file for {end}.")
        return None
    start = (dt.date.fromisoformat(end) - dt.timedelta(days=n_days - 1)).isoformat()
    dates = [x for x in all_dates if start <= x <= end]   # calendar window; missing days are simply absent
    if not dates:
        print("No daily files yet.")
        return None
    days = [json.load(open(d / "days" / f"{x}.json", encoding="utf-8")) for x in dates]
    latest = days[-1]
    insts = []
    counts = {k: 0 for k in LEVEL_RANK}
    for inst in latest["instruments"]:
        iid = inst["id"]
        per_day = []
        for day in days:
            x = next((i for i in day["instruments"] if i["id"] == iid), None)
            m = x["metrics"] if x else {}
            per_day.append({
                "date": day["date"], "status": x["status"] if x else "OFFLINE",
                "deviation_pct": m.get("deviation_pct"), "display_deviation_pct": m.get("display_deviation_pct"),
                "display_ratio": m.get("display_ratio"), "ratio_mode": m.get("ratio_mode"),
                "ampm_pct": m.get("ampm_pct"), "night_mean_wm2": m.get("night_mean_wm2"),
                "completeness_pct": m.get("completeness_pct", 0), "r2": m.get("r2"),
                "rmse_wm2": m.get("rmse_wm2"), "daily_irradiation_kwh_m2": m.get("daily_irradiation_kwh_m2"),
                "n_reasons": len([r for r in (x["reasons"] if x else []) if r["level"] in ("WARNING", "FAULTY")]),
            })
        tol = next((i.get("tolerance", "strict") for i in cfg["instruments"] if i["id"] == iid), "strict")
        tr = trend_findings(cfg, dates, _ratio_series(days, iid), tol)
        tr["clear_days"] = sum(1 for v in _ratio_series(days, iid) if v is not None)
        n_bad = sum(1 for p in per_day if p["status"] in ("WARNING", "FAULTY"))
        n_off = sum(1 for p in per_day if p["status"] == "OFFLINE")
        reasons = list(tr["findings"])
        if n_bad >= 3:
            reasons.append({"level": "WARNING", "text": f"Flagged on {n_bad} of the last {len(days)} days.", "action": "Persistent problem — inspect on site."})
        if n_off >= 2:
            reasons.append({"level": "WARNING" if n_off < len(days) else "OFFLINE", "text": f"No data on {n_off} of the last {len(days)} days.", "action": "Check logger / export for this instrument."})
        status = "OK"
        for r in reasons:
            if r["level"] in LEVEL_RANK and LEVEL_RANK[r["level"]] > LEVEL_RANK[status]:
                status = r["level"]
        # last day's status counts too (a fault today is a fault this week)
        if LEVEL_RANK[per_day[-1]["status"]] > LEVEL_RANK[status]:
            status = per_day[-1]["status"]
        counts[status] += 1
        insts.append({"id": iid, "name": inst["name"], "model": inst.get("model"), "quantity": inst["quantity"],
                      "status": status, "reasons": reasons, "trend": tr, "days": per_day})

    station = []
    for day in days:
        st = day.get("station") or {}
        tests = {t["test"]: t["pct_fail"] for t in st.get("bsrn_tests", [])}
        ts = day["timeseries"]
        cd = ts["series"].get("closure_dev_pct", [])
        hours = {}
        for t, v in zip(ts["t"], cd):
            if v is None:
                continue
            h = dt.datetime.fromtimestamp(t, dt.timezone.utc).hour
            hours.setdefault(h, []).append(v)
        station.append({"date": day["date"], "sky": day["sky"], "closure": day["closure"], "tests": tests,
                        "usability": st.get("usability"),
                        "regression": st.get("closure_regression"), "diagnosis": st.get("closure_diagnosis"),
                        "closure_by_hour": {str(h): round(float(np.median(v)), 2) for h, v in sorted(hours.items())}})

    out = {"generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
           "window_start": start, "window_end": end, "days_included": dates,
           "site": cfg["site"], "counts": counts, "instruments": insts, "station": station}
    (d / "rollups").mkdir(exist_ok=True)
    with open(d / "rollups" / f"{end}.json", "w", encoding="utf-8") as fh:   # the 7 days ending on <end>
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    if end == all_dates[-1]:
        with open(d / "last7.json", "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    print(f"  rollup {dates[0]} → {dates[-1]}: " + ", ".join(f"{k}={v}" for k, v in counts.items() if v))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--end", default=None)
    ap.add_argument("--all", action="store_true", help="build the 7-day view ending on every day")
    a = ap.parse_args()
    cfg = load_config()
    if a.all:
        for x in sorted(p.stem for p in (site_data_dir(cfg) / "days").glob("*.json")):
            rollup(cfg, a.days, x)
    else:
        rollup(cfg, a.days, a.end or None)


if __name__ == "__main__":
    main()

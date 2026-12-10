"""Learn each instrument's NORMAL ratio to its reference (and normal AM/PM
asymmetry) from a period when the station is known to be clean and aligned.

Usage:
  python scripts/calibrate_baseline.py --start 2026-11-11 --end 2026-11-18
  python scripts/calibrate_baseline.py --start ... --end ... --only GTI GTISW

Raw files for the period must already be in data/raw (run fetch_data.py or
backfill.py first). Writes the result into config.json -> "baseline".
Re-run after cleaning + re-levelling, re-calibration or replacing a sensor.
"""
import argparse
import datetime as dt

import numpy as np

from common import load_config, save_config
from qc import closure_regression, closure_regression_ampm, instrument_metrics, load_day, pair_metrics


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--only", nargs="*", default=None)
    a = ap.parse_args()
    cfg = load_config()
    d0, d1 = dt.date.fromisoformat(a.start), dt.date.fromisoformat(a.end)
    ratios, ampms, clears, pairs, regs, regs_ampm, spec = {}, {}, {}, {}, [], [], {}
    d = d0
    while d <= d1:
        f, _ = load_day(cfg, d)
        for inst in cfg["instruments"]:
            if a.only and inst["id"] not in a.only:
                continue
            m = instrument_metrics(cfg, f, inst)
            if m["ratio"] is not None:
                ratios.setdefault(inst["id"], []).append(m["ratio"])
            if m.get("spectral"):
                spec.setdefault(inst["id"], []).append(m["spectral"])
            if m["ratio_clear"] is not None:
                clears.setdefault(inst["id"], []).append(m["ratio_clear"])
            if m["ampm_pct"] is not None:
                ampms.setdefault(inst["id"], []).append(m["ampm_pct"])
        reg = closure_regression(cfg, f)
        if reg and reg["condition"] <= 8:
            regs.append(reg)
        cfg["baseline"].pop("closure_regression_ampm", None) if d == d0 else None
        ra = closure_regression_ampm(cfg, f)
        if ra:
            regs_ampm.append(ra)
        for a_id, partners in cfg.get("cross_checks", {}).items():
            if a_id.startswith("_"):
                continue
            for pc in partners:
                p = pc["id"]
                pm = pair_metrics(cfg, f, a_id, p)
                if pm:
                    pairs.setdefault(f"{a_id}/{p}", []).append(pm)
        d += dt.timedelta(days=1)

    b = cfg["baseline"]
    for k, v in ratios.items():
        b["ratio"][k] = round(float(np.median(v)), 4)
    b.setdefault("ratio_clear", {})
    for k, v in clears.items():
        b["ratio_clear"][k] = round(float(np.median(v)), 4)
    for k, v in ampms.items():
        b["ampm"][k] = round(float(np.median(v)), 2)
    b["pairs"] = {}
    for k, v in pairs.items():
        am = [x["ampm"] for x in v if x["ampm"] is not None]
        b["pairs"][k] = {"ratio": round(float(np.median([x["ratio"] for x in v])), 4),
                         "ampm": round(float(np.median(am)), 2) if am else None, "days": len(v)}
    if regs:
        b["closure_regression"] = {"b_direct": round(float(np.median([r["b_direct"] for r in regs])), 4),
                                   "b_diffuse": round(float(np.median([r["b_diffuse"] for r in regs])), 4), "days": len(regs)}
    if regs_ampm:
        b["closure_regression_ampm"] = {"d_direct_pct": round(float(np.median([r["d_direct_pct"] for r in regs_ampm])), 2),
                                        "d_diffuse_pct": round(float(np.median([r["d_diffuse_pct"] for r in regs_ampm])), 2), "days": len(regs_ampm)}
    b["spectral"] = {}
    for k, lst in spec.items():
        keys = ("o2a_nm", "h2o_nm", "share_uv_ratio", "share_vis_ratio", "share_nir_ratio")
        b["spectral"][k] = {kk: round(float(np.median([s[kk] for s in lst if s.get(kk) is not None])), 4)
                            for kk in keys if any(s.get(kk) is not None for s in lst)}
        b["spectral"][k]["days"] = len(lst)
    b["period"] = f"{a.start} → {a.end}"
    full = load_config(include_disabled=True)  # keep disabled instruments in the file
    full["baseline"] = cfg["baseline"]
    save_config(full)
    print("Baseline written to config.json")
    for inst in cfg["instruments"]:
        i = inst["id"]
        print(f"  {i:12s} ratio={b['ratio'].get(i)}  clear={b['ratio_clear'].get(i)}  ampm={b['ampm'].get(i)}  (days: {len(ratios.get(i, []))} / {len(ampms.get(i, []))})")


if __name__ == "__main__":
    main()

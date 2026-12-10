"""Analyse one UTC day -> site/data/days/<date>.json (+ index.json, latest.json).

Usage: python scripts/analyze.py [YYYY-MM-DD]   (default: yesterday UTC)
"""
import argparse
import datetime as dt
import json

import numpy as np
import pandas as pd

from common import load_config, parse_date, site_data_dir
from qc import LEVEL_RANK, run_day


def _clean(v):
    if isinstance(v, (float, np.floating)):
        return None if not np.isfinite(v) else round(float(v), 1)
    return v


def build_timeseries(cfg, f, results):
    step = cfg["output"].get("timeseries_step_min", 5)
    cols = [r["id"] for r in results]
    refs = sorted({"ref_" + r["reference"] for r in results})
    keep = cols + refs + ["ghi_cs", "dni_cs", "ghi_mc", "dni_mc", "dhi_mc"]
    r = cfg["reference"]
    with np.errstate(divide="ignore", invalid="ignore"):
        f = f.copy()
        f["closure_dev_pct"] = (100 * (f["ref_ghi_composite"] / f[r["ghi"]] - 1)).where((f["zenith"] < 93) & (f[r["ghi"]] > 50))
        eth = f["dni_extra"] * f["cosz"]
        f["kt"] = (f[r["ghi"]] / eth).where((f[r["ghi"]] > 50) & (eth > 0))
        f["k"] = (f[r["dhi"]] / f[r["ghi"]]).where(f[r["ghi"]] > 50)
    keep += ["closure_dev_pct", "kt", "k", "zenith", "azimuth", "dhi_cs"]
    keep += [c for c in f.columns if c.endswith("__bb") or c.endswith("__band_uv") or c.endswith("__band_vis") or c.endswith("__band_nir")]
    keep = list(dict.fromkeys(keep))
    ts = f[keep].resample(f"{step}min", label="right", closed="right").mean()
    ts["clear_frac"] = f["clear"].astype(float).resample(f"{step}min", label="right", closed="right").mean()
    # drop deep night, except one point either side, to keep files small
    sunup = f["zenith"].resample(f"{step}min", label="right", closed="right").min() < 95
    sunup = sunup | sunup.shift(1, fill_value=False) | sunup.shift(-1, fill_value=False)
    ts = ts[sunup]
    return {
        "step_min": step,
        "t": [int(t.timestamp()) for t in ts.index.tz_localize("UTC")],
        "series": {c.replace("ref_", "ref:"): [_clean(v) if c not in ("kt", "k") else (None if not np.isfinite(v) else round(float(v), 3)) for v in ts[c].values] for c in ts.columns},
    }


def sky_summary(cfg, f):
    g = f[cfg["reference"]["ghi"]]
    day = f["zenith"] < 90
    return {
        "ghi_kwh_m2": round(float(g.clip(lower=0).sum() / 60000), 2) if g.notna().any() else None,
        "ghi_clear_kwh_m2": round(float(f["ghi_cs"].sum() / 60000), 2),
        "clearness_pct": round(100 * float(g.clip(lower=0).sum() / max(f["ghi_cs"].sum(), 1)), 0) if g.notna().any() else None,
        "clear_minutes": int(f["clear"].sum()),
        "daylight_minutes": int(day.sum()),
        "max_ghi_wm2": _clean(g.max()) if g.notna().any() else None,
        "max_dni_wm2": _clean(f[cfg["reference"]["dni"]].max()) if f[cfg["reference"]["dni"]].notna().any() else None,
    }


def closure(cfg, f):
    r = cfg["reference"]
    ok = (f["zenith"] < 75) & (f[r["ghi"]] > 50) & f["ref_ghi_composite"].notna()
    if ok.sum() < 60:
        return None
    bsrn = f.loc[ok, r["ghi"]] / f.loc[ok, "ref_ghi_composite"]      # BSRN definition (for the ±8 % test)
    meas_ref = f.loc[ok, "ref_ghi_composite"] / f.loc[ok, r["ghi"]]  # calculated ÷ measured GHI (display)
    within = (bsrn - 1).abs() <= 0.08
    return {"median_ratio": round(float(meas_ref.median()), 4), "median_ratio_bsrn": round(float(bsrn.median()), 4),
            "pct_within_8": round(100 * float(within.mean()), 1), "n": int(ok.sum())}


def add_model_spectra(cfg, f, extras):
    """SPECTRL2 clear-sky spectrum at the same minute as each peak spectrum (for overlay)."""
    import pvlib
    s = cfg.get("spectral_model", {})
    for key, ps in extras.get("peak_spectra", {}).items():
        t = pd.Timestamp(ps["time"]) + pd.Timedelta(minutes=1 if cfg["sources"][key].get("time_label") == "start" else 0)
        if t not in f.index:
            continue
        z = f.loc[[t], "zenith"]
        if float(z.iloc[0]) > 88:
            continue
        sp = pvlib.spectrum.spectrl2(z, z, 0, 0.2, pvlib.atmosphere.alt2pres(cfg["site"].get("altitude_m", 0)),
                                     pvlib.atmosphere.get_relative_airmass(z), s.get("precipitable_water_cm", 1.4),
                                     s.get("ozone_atm_cm", 0.31), s.get("aod_500nm", 0.1), dayofyear=z.index.dayofyear)
        comp = "dni" if "dni" in key else "poa_global"
        y = np.interp(ps["wavelength_nm"], sp["wavelength"], sp[comp][:, 0]) * 1000  # W/m2/nm -> W/m2/um
        ps["model_clear_sky_w_m2_um"] = np.round(y, 1).tolist()
        ps["clear_at_time"] = bool(f.loc[t, "clear"])


def spectral_products(cfg, f, extras):
    """Per-wavelength views of the MS-711 data for the dashboard (kept small)."""
    import pvlib
    s = cfg.get("spectral_model", {})
    out = {}
    specs = extras.get("spectra", {})
    insts = {i["source"]: i for i in cfg["instruments"] if i["quantity"].startswith("spectral")}
    pres = pvlib.atmosphere.alt2pres(cfg["site"].get("altitude_m", 0))
    for key, sp in specs.items():
        inst = insts.get(key)
        if inst is None or sp.empty:
            continue
        comp = "dni" if inst["quantity"] == "spectral_dni" else "poa_global"
        sp = sp[sp.index.isin(f.index)]
        day = sp[f.loc[sp.index, "zenith"] < 85]
        if day.empty:
            continue
        wl = [int(c) for c in day.columns]
        # SPECTRL2 clear-sky model for every daytime minute (interpolated to the 5-nm grid)
        z = f.loc[day.index, "zenith"]
        m = pvlib.spectrum.spectrl2(z, z, 0, 0.2, pres, pvlib.atmosphere.get_relative_airmass(z),
                                    s.get("precipitable_water_cm", 1.4), s.get("ozone_atm_cm", 0.31),
                                    s.get("aod_500nm", 0.1), dayofyear=z.index.dayofyear)
        model = np.array([np.interp(wl, m["wavelength"], m[comp][:, i]) for i in range(len(z))]) * 1000
        # 1) hourly spectra (minute nearest to hh:30) + model
        hourly = []
        for h in sorted(set(day.index.hour)):
            target = pd.Timestamp(day.index[0].date()) + pd.Timedelta(hours=h, minutes=30)
            i = int(np.argmin(np.abs((day.index - target).total_seconds())))
            if abs((day.index[i] - target).total_seconds()) > 900:
                continue
            hourly.append({"time": day.index[i].strftime("%H:%M"), "clear": bool(f.loc[day.index[i], "clear"]),
                           "zenith": round(float(z.iloc[i]), 1),
                           "measured": np.round(day.iloc[i].values, 1).tolist(),
                           "model": np.round(model[i], 1).tolist()})
        # 2) measured / model on clear minutes, per wavelength
        clear = f.loc[day.index, "clear"].values
        ratio = None
        if clear.sum() >= 10:
            with np.errstate(divide="ignore", invalid="ignore"):
                mm = np.where(model[clear] > 20, model[clear], np.nan)  # ignore deep UV / absorption cores
                rr = day.values[clear] / mm
            def _l(x):
                return [None if not np.isfinite(v) else round(float(v), 3) for v in x]
            with np.errstate(all="ignore"):
                import warnings
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore")
                    ratio = {"median": _l(np.nanmedian(rr, axis=0)), "p25": _l(np.nanpercentile(rr, 25, axis=0)),
                             "p75": _l(np.nanpercentile(rr, 75, axis=0)), "n": int(clear.sum())}
        # 3) time series at fixed wavelengths (5-min)
        fixed = [w for w in (340, 380, 440, 500, 675, 870, 1020) if w in wl]
        ts = day[fixed].resample("5min", label="right", closed="right").mean().dropna(how="all")
        # 4) heat map wavelength x time (10-min, 10 nm)
        hm = day[[w for w in wl if w % 10 == 0]].resample("10min", label="right", closed="right").mean().dropna(how="all")
        out[inst["id"]] = {
            "wavelength_nm": wl, "hourly": hourly, "clear_ratio": ratio,
            "fixed": {"t": [int(t.timestamp()) for t in ts.index.tz_localize("UTC")],
                      "series": {str(w): [None if not np.isfinite(v) else round(float(v), 1) for v in ts[w].values] for w in fixed}},
            "heatmap": {"t": [t.strftime("%H:%M") for t in hm.index], "wavelength_nm": [int(c) for c in hm.columns],
                        "values": np.round(hm.values, 0).astype(int).tolist()},
        }
    # 5) diffuse spectrum = global − direct·cosZ (both MS-711 at the same minute)
    g = next((i["id"] for i in cfg["instruments"] if i["quantity"] == "spectral_ghi"), None)
    d = next((i["id"] for i in cfg["instruments"] if i["quantity"] == "spectral_dni"), None)
    if g in out and d in out:
        gs, ds = specs[next(i["source"] for i in cfg["instruments"] if i["id"] == g)], specs[next(i["source"] for i in cfg["instruments"] if i["id"] == d)]
        hourly = []
        for hrec in out[g]["hourly"]:
            t = pd.Timestamp(f.index[0].date()).replace(hour=int(hrec["time"][:2]), minute=int(hrec["time"][3:]))
            if t in gs.index and t in ds.index and t in f.index:
                diff = gs.loc[t].values - ds.loc[t].values * f.loc[t, "cosz"]
                hourly.append({"time": hrec["time"], "clear": hrec["clear"], "zenith": hrec["zenith"],
                               "measured": np.round(diff, 1).tolist(), "model": None})
        out["DIFFUSE_SPECTRAL"] = {"wavelength_nm": out[g]["wavelength_nm"], "hourly": hourly, "clear_ratio": None,
                                   "fixed": None, "heatmap": None, "calculated_from": "MS-711 global − MS-711 DNI × cos zenith"}
    return out


def analyze_date(cfg, date):
    f, extras, results = run_day(cfg, date)
    add_model_spectra(cfg, f, extras)
    counts = {k: 0 for k in LEVEL_RANK}
    for r in results:
        counts[r["status"]] += 1
    out = {
        "date": date.isoformat(),
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
        "site": cfg["site"],
        "counts": counts,
        "sky": sky_summary(cfg, f),
        "closure": closure(cfg, f),
        "files": extras["files"],
        "battery": extras["battery"],
        "peak_spectra": extras["peak_spectra"],
        "spectral": spectral_products(cfg, f, extras),
        "station": extras.get("station"),
        "instruments": results,
        "timeseries": build_timeseries(cfg, f, results) if cfg["output"].get("publish_timeseries", True) else {"t": [], "series": {}},
    }
    d = site_data_dir(cfg)
    (d / "days").mkdir(parents=True, exist_ok=True)
    with open(d / "days" / f"{date.isoformat()}.json", "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    update_index(cfg)
    print(f"  {date}: " + ", ".join(f"{k}={v}" for k, v in counts.items() if v))
    return out


def update_index(cfg):
    d = site_data_dir(cfg)
    dates = sorted(p.stem for p in (d / "days").glob("*.json"))
    with open(d / "index.json", "w") as fh:
        json.dump({"dates": dates, "years": sorted({x[:4] for x in dates})}, fh)
    if dates:
        latest = json.load(open(d / "days" / f"{dates[-1]}.json", encoding="utf-8"))
        with open(d / "latest.json", "w", encoding="utf-8") as fh:
            json.dump(latest, fh, ensure_ascii=False, separators=(",", ":"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("date", nargs="?", default="")
    a = ap.parse_args()
    cfg = load_config()
    analyze_date(cfg, parse_date(a.date))


if __name__ == "__main__":
    main()

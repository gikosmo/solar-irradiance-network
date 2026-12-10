"""Quality-control checks for one UTC day.

The station has no "channel A / channel B" like PurpleAir, so every instrument
is checked against an independent reference built from the other instruments:

  ghi_composite      = DNI_MS57 * cos(Z) + DHI_MS80          (for GHI-type sensors)
  dni_from_ghi_dhi   = (GHI - DHI_MS80) / cos(Z)             (for the pyrheliometer)
  dhi_from_ghi_dni   = GHI - DNI_MS57 * cos(Z)               (for the shaded MS-80)
  dhi_ref / dni_ref  = DHI_MS80 / DNI_MS57                   (redundant sensors)
  poa_model          = Perez transposition of the tracker data to the tilt/azimuth
                       of each tilted sensor

Per instrument and day we compute:
  ratio      median(instrument / reference), daytime, compared with its baseline
             -> slow drop over days = soiling; sudden change = fault / cleaning
  ampm       ratio in the morning vs afternoon on CLEAR minutes
             -> levelling / azimuth / tracker pointing problems
  night      mean signal when the sun is >8° below the horizon -> thermal offset
  limits     % of daytime points outside the BSRN "extremely rare" limits
  lag        clock offset (minutes) vs the reference logger, by cross-correlation
  completeness, last record, logger battery, sensor temperature
"""
import datetime as dt

import numpy as np
import pandas as pd
import pvlib

from common import expected_filenames, raw_dir
from readers import load_source

LEVEL_RANK = {"OK": 0, "WARNING": 1, "FAULTY": 2, "OFFLINE": 3}


# --------------------------------------------------------------------------
# data assembly
# --------------------------------------------------------------------------
def load_day(cfg, date):
    """Return (frame, extras). frame: 1-min UTC index (end-of-interval) with
    every instrument column named by instrument id, plus solar geometry and
    references."""
    folder = raw_dir(cfg, date)
    sources, extras = {}, {"peak_spectra": {}, "battery": {}, "files": {}}
    for key, src in cfg["sources"].items():
        names = expected_filenames(src, date)
        files = [folder / key / n for n in names]
        present = [f for f in files if f.exists()]
        extras["files"][key] = {"found": len(present), "expected": len(names)}
        df = load_source(src, present)
        if df is not None and "spectra" in df.attrs:
            extras.setdefault("spectra", {})[key] = df.attrs["spectra"]
        if df is not None and "peak_spectrum" in df.attrs:
            extras["peak_spectra"][key] = df.attrs["peak_spectrum"]
        if df is not None and src.get("battery_column") in (df.columns if df is not None else []):
            b = df[src["battery_column"]]
            extras["battery"][key] = None if b.dropna().empty else round(float(b.min()), 2)
        sources[key] = df

    start = pd.Timestamp(date) + pd.Timedelta(minutes=1)
    idx = pd.date_range(start, periods=1440, freq="1min")
    frame = pd.DataFrame(index=idx)
    for inst in cfg["instruments"]:
        df = sources.get(inst["source"])
        frame[inst["id"]] = df[inst["column"]].reindex(idx) if df is not None and inst["column"] in df else np.nan
        if inst["quantity"].startswith("spectral") and df is not None:
            for extra in ("band_uv", "band_vis", "band_nir", "o2a_nm", "h2o_nm", "neg_frac", "exposure_ms"):
                if extra in df:
                    frame[inst["id"] + "__" + extra] = df[extra].reindex(idx)
        tcol = inst.get("temp_column")
        if tcol:
            frame[inst["id"] + "__temp"] = df[tcol].reindex(idx) if df is not None and tcol in df else np.nan

    site = cfg["site"]
    loc = pvlib.location.Location(site["latitude"], site["longitude"], altitude=site.get("altitude_m", 0))
    mid = idx.tz_localize("UTC") - pd.Timedelta(seconds=30)
    sp = loc.get_solarposition(mid)
    frame["zenith"] = sp["apparent_zenith"].values
    frame["azimuth"] = sp["azimuth"].values
    frame["cosz"] = np.cos(np.radians(frame["zenith"])).clip(lower=0)
    frame["dni_extra"] = pvlib.irradiance.get_extra_radiation(mid).values
    # clear-sky model: SPECTRL2 (Bird & Riordan 1984) integrated over its full range 300-4000 nm.
    # One model run gives both the broadband clear-sky GHI/DNI/DHI and the spectral references
    # for the MS-711 (300-1100 nm), with ONE set of atmosphere inputs (config "spectral_model").
    run_spectrl2(cfg, frame)
    # second, independent clear-sky reference: CAMS McClear (daily CAMS atmosphere), downloaded by mcclear.py
    add_mcclear(frame, date)

    add_references(cfg, frame)
    return frame, extras


def add_references(cfg, f):
    r = cfg["reference"]
    ghi, dni, dhi = f[r["ghi"]], f[r["dni"]], f[r["dhi"]]
    cz = f["cosz"]
    f["ref_ghi_composite"] = dni * cz + dhi
    with np.errstate(divide="ignore", invalid="ignore"):
        f["ref_dni_from_ghi_dhi"] = ((ghi - dhi) / cz).where(f["zenith"] < 80)
    f["ref_dhi_from_ghi_dni"] = ghi - dni * cz
    f["ref_dhi_ref"] = dhi
    f["ref_dni_ref"] = dni
    if any(i["check_against"].startswith("spectral_") for i in cfg["instruments"]):
        fg, fd = spectral_band_fractions(cfg, f)
        f["band_frac_ghi"], f["band_frac_dni"] = fg, fd
        f["ref_spectral_ghi"] = ghi * fg  # measured GHI pyranometer is the reference
        f["ref_spectral_dni"] = dni * fd
        for inst in cfg["instruments"]:
            if inst["quantity"] == "spectral_ghi":
                f[inst["id"] + "__bb"] = f[inst["id"]] / fg
            elif inst["quantity"] == "spectral_dni":
                f[inst["id"] + "__bb"] = f[inst["id"]] / fd
        for k, s in f.attrs.get("model_band_shares", {}).items():
            f["model_share_" + k] = s
    for inst in cfg["instruments"]:
        if inst["check_against"] == "poa_model":
            day = f["zenith"] < 89
            poa = pvlib.irradiance.get_total_irradiance(
                inst["tilt"], inst["azimuth"], f["zenith"], f["azimuth"],
                dni.clip(lower=0), ghi.clip(lower=0), dhi.clip(lower=0),
                dni_extra=f["dni_extra"], airmass=pvlib.atmosphere.get_relative_airmass(f["zenith"]),
                albedo=0.2, model="perez")
            f["ref_poa_" + inst["id"]] = poa["poa_global"].where(day)
    # clear-sky minutes from the tracker DNI: high and stable
    c = cfg["clear_sky_detection"]
    w = c["window_min"]
    roll = dni.rolling(w, center=True, min_periods=w)
    var = (roll.max() - roll.min()) / roll.mean()
    f["clear"] = (dni > c["dni_min_wm2"]) & (var < c["max_rel_variability"]) & (f["zenith"] < cfg["thresholds"]["ampm_zenith_max_deg"])


def add_mcclear(f, date):
    """ghi_mc / dni_mc / dhi_mc from data/mcclear (NaN when not downloaded yet: CAMS lags two days)."""
    for k in ("ghi_mc", "dni_mc", "dhi_mc"):
        f[k] = np.nan
    try:
        from mcclear import load_mcclear
        mc = load_mcclear(date)
    except Exception as e:
        print(f"  McClear not read ({e})")
        return
    if mc is None:
        return
    mc = mc.reindex(f.index)
    for k in ("ghi_mc", "dni_mc", "dhi_mc"):
        if k in mc:
            f[k] = mc[k].values


_SPECTRL2 = {"run": None}   # last SPECTRL2 run (kept out of DataFrame.attrs: pandas copies attrs on many operations)


def run_spectrl2(cfg, f):
    """SPECTRL2 clear-sky spectra for every daytime minute (horizontal surface).
    Writes ghi_cs / dni_cs / dhi_cs = spectra integrated over the full model range (300-4000 nm)
    and keeps the spectra in f.attrs for the spectroradiometer band checks."""
    s = cfg.get("spectral_model", {})
    for k in ("ghi_cs", "dni_cs", "dhi_cs"):
        f[k] = 0.0                                   # night: no clear-sky irradiance
    day = f["zenith"] < 90
    if day.sum() == 0:
        _SPECTRL2["run"] = None
        return
    z = f.loc[day, "zenith"]
    am = pvlib.atmosphere.get_relative_airmass(z)
    sp = pvlib.spectrum.spectrl2(z, z, 0, s.get("albedo", 0.2),
                                 pvlib.atmosphere.alt2pres(cfg["site"].get("altitude_m", 0)), am,
                                 s.get("precipitable_water_cm", 1.4), s.get("ozone_atm_cm", 0.31),
                                 s.get("aod_500nm", 0.1), alpha=s.get("angstrom_alpha", 1.14),
                                 dayofyear=z.index.dayofyear)
    wl = sp["wavelength"]
    integ = lambda x: np.nan_to_num(np.trapezoid(np.nan_to_num(x), wl, axis=0))
    f.loc[day, "ghi_cs"] = integ(sp["poa_global"])   # tilt 0 -> horizontal global
    f.loc[day, "dni_cs"] = integ(sp["dni"])
    f.loc[day, "dhi_cs"] = integ(sp["dhi"])
    _SPECTRL2["run"] = (f.index, day, sp)


def spectral_band_fractions(cfg, f):
    """Fraction of broadband GHI / DNI inside the spectroradiometer band (SPECTRL2, same run as the clear-sky curves)."""
    s = cfg.get("spectral_model", {})
    lo, hi = s.get("band_nm", [300, 1100])
    fg = pd.Series(np.nan, index=f.index)
    fd = pd.Series(np.nan, index=f.index)
    run = _SPECTRL2["run"]
    if not run or not run[0].equals(f.index):
        return fg, fd
    _, day0, sp0 = run
    keep = (f.loc[day0, "zenith"] < 85).values       # band checks only above 5 deg sun height (as before)
    day = day0.copy(); day[day0] = keep
    if day.sum() == 0:
        return fg, fd
    sp = {k: (v if k == "wavelength" else v[:, keep]) for k, v in sp0.items()}
    wl = sp["wavelength"]
    band = (wl >= lo) & (wl <= hi)

    def frac(x):
        return np.trapezoid(x[band], wl[band], axis=0) / np.trapezoid(x, wl, axis=0)

    fg[day] = frac(sp["poa_global"])
    fd[day] = frac(sp["dni"])
    shares = {}
    for comp, key in (("ghi", "poa_global"), ("dni", "dni")):
        tot = np.trapezoid(sp[key][band], wl[band], axis=0)
        for bname, a, b in (("uv", 300, 400), ("vis", 400, 700), ("nir", 700, 1100)):
            mm = (wl >= a) & (wl <= b)
            s = pd.Series(np.nan, index=f.index)
            s[day] = np.trapezoid(sp[key][mm], wl[mm], axis=0) / tot
            shares[f"{comp}_{bname}"] = s
    f.attrs["model_band_shares"] = shares
    return fg, fd


def ref_column(inst):
    return "ref_poa_" + inst["id"] if inst["check_against"] == "poa_model" else "ref_" + inst["check_against"]


# --------------------------------------------------------------------------
# metrics
# --------------------------------------------------------------------------
def _limits(f, x, kind):
    """BSRN extremely-rare limits (Long & Dutton 2010, V2.0). Returns % of daytime points violating."""
    sa, mu = f["dni_extra"], f["cosz"]
    if kind == "ghi":
        hi = sa * 1.2 * mu ** 1.2 + 50
    elif kind == "dhi":
        hi = sa * 0.75 * mu ** 1.2 + 30
    elif kind == "dni":
        hi = sa * 0.95 * mu ** 0.2 + 10
    else:
        return None
    day = (f["zenith"] < 90) & x.notna()
    if day.sum() == 0:
        return None
    bad = ((x < -2) | (x > hi)) & day
    return round(100.0 * bad.sum() / day.sum(), 2)


def _lag(x, ref, valid):
    """Best lag in minutes (positive = instrument late vs reference)."""
    if valid.sum() < 120 or ref[valid].diff().abs().mean() < 3:
        return None, None
    best, best_c, c0 = 0, -2, None
    for lag in range(-5, 6):
        s = x.shift(-lag)
        m = valid & s.notna()
        if m.sum() < 100:
            continue
        c = np.corrcoef(s[m], ref[m])[0, 1]
        if lag == 0:
            c0 = c
        if c > best_c:
            best, best_c = lag, c
    if c0 is None:
        return None, None
    return best, round(float(best_c - c0), 4)


def instrument_metrics(cfg, f, inst):
    th = cfg["thresholds"]
    x = f[inst["id"]]
    rc = ref_column(inst)
    ref = f[rc]
    m = {}
    n_all = int(x.notna().sum())
    if cfg["sources"][inst["source"]].get("daytime_only"):
        sun = f["zenith"] < 90  # instrument only logs in daylight
        m["completeness_pct"] = round(100.0 * int((x.notna() & sun).sum()) / max(int(sun.sum()), 1), 1)
    else:
        m["completeness_pct"] = round(100.0 * n_all / len(f), 1)
    m["last_record"] = x.dropna().index.max().isoformat() if n_all else None

    min_ref = th["min_reference_wm2"] if inst["quantity"] not in ("dhi",) else 20
    valid = (f["zenith"] < th["day_zenith_max_deg"]) & x.notna() & ref.notna() & (ref > min_ref) & (x > -50)
    m["n_day"] = int(valid.sum())
    if valid.sum() >= th["min_points_ratio"]:
        r = x[valid] / ref[valid]
        m["ratio"] = round(float(r.median()), 4)
        resid = x[valid] - ref[valid]
        m["bias_wm2"] = round(float(resid.mean()), 1)
        m["rmse_wm2"] = round(float(np.sqrt((resid ** 2).mean())), 1)
        cc = np.corrcoef(x[valid], ref[valid])[0, 1]
        m["r2"] = round(float(cc ** 2), 4)
    else:
        m["ratio"] = m["bias_wm2"] = m["rmse_wm2"] = m["r2"] = None

    clear = valid & f["clear"]
    am = clear & (f["azimuth"] < 180)
    pm = clear & (f["azimuth"] >= 180)
    m["clear_am"], m["clear_pm"] = int(am.sum()), int(pm.sum())
    if am.sum() >= th["min_clear_points_each_side"] and pm.sum() >= th["min_clear_points_each_side"]:
        ra = float((x[am] / ref[am]).median())
        rp = float((x[pm] / ref[pm]).median())
        m["ratio_am"], m["ratio_pm"] = round(ra, 4), round(rp, 4)
        m["ampm_pct"] = round(100.0 * (ra / rp - 1), 2)
    else:
        m["ratio_am"] = m["ratio_pm"] = m["ampm_pct"] = None
    m["n_clear"] = int(clear.sum())
    m["ratio_clear"] = round(float((x[clear] / ref[clear]).median()), 4) if clear.sum() >= th["min_clear_points_ratio"] else None

    night = (f["zenith"] > th["night_zenith_deg"]) & x.notna()
    if night.sum() >= 30:
        m["night_mean_wm2"] = round(float(x[night].mean()), 2)
        m["night_min_wm2"] = round(float(x[night].min()), 2)
    else:
        m["night_mean_wm2"] = m["night_min_wm2"] = None

    m["limit_violation_pct"] = _limits(f, x, inst.get("limits"))
    m["lag_min"], m["lag_corr_gain"] = _lag(x, ref, valid)

    tcol = inst["id"] + "__temp"
    if tcol in f and f[tcol].notna().any():
        t = f[tcol]
        m["temp_min_c"], m["temp_max_c"], m["temp_mean_c"] = (round(float(t.min()), 1), round(float(t.max()), 1), round(float(t.mean()), 1))
    m["daily_irradiation_kwh_m2"] = round(float(x.clip(lower=0).sum() / 60 / 1000), 3) if n_all else None
    if inst["quantity"].startswith("spectral") and n_all:
        m["spectral"] = spectral_metrics(cfg, f, inst)
    return m


def spectral_metrics(cfg, f, inst):
    """QC of the spectral measurement itself (not only its integral)."""
    iid = inst["id"]
    comp = "ghi" if inst["quantity"] == "spectral_ghi" else "dni"
    x = f[iid]
    th = cfg["thresholds"]
    out = {}
    day = (f["zenith"] < 80) & x.notna() & (x > 50)
    use = day & f["clear"] if (day & f["clear"]).sum() >= th["min_clear_points_ratio"] else day
    out["spectral_sample"] = "clear-sky" if use is not day and (day & f["clear"]).sum() >= th["min_clear_points_ratio"] else "all daytime"
    if use.sum() < 10:
        return out
    for b in ("uv", "vis", "nir"):
        meas = f.loc[use, f"{iid}__band_{b}"] / x[use]
        model = f.loc[use, f"model_share_{comp}_{b}"]
        out[f"share_{b}_meas"] = round(float(meas.median()), 4)
        out[f"share_{b}_model"] = round(float(model.median()), 4)
        out[f"share_{b}_ratio"] = round(float((meas / model).median()), 4)
    for line in ("o2a_nm", "h2o_nm"):
        v = f.loc[use, f"{iid}__{line}"]
        out[line] = round(float(v.median()), 2)
        out[line + "_iqr"] = round(float(v.quantile(.75) - v.quantile(.25)), 2)
    out["negative_pct"] = round(100 * float(f.loc[day, f"{iid}__neg_frac"].mean()), 2)
    night = (f["zenith"] > cfg["thresholds"]["night_zenith_deg"]) & x.notna()
    out["dark_mean_wm2"] = round(float(x[night].abs().mean()), 3) if night.sum() >= 10 else None
    # spectral closure: direct·cosZ must not exceed global in any band
    if comp == "ghi":
        dni_id = next((i["id"] for i in cfg["instruments"] if i["quantity"] == "spectral_dni"), None)
        if dni_id and f[dni_id].notna().any():
            both = day & f[dni_id].notna()
            viol = pd.Series(False, index=f.index)
            for b in ("uv", "vis", "nir"):
                viol |= f[f"{dni_id}__band_{b}"] * f["cosz"] > 1.05 * f[f"{iid}__band_{b}"]
            out["closure_violation_pct"] = round(100 * float(viol[both].mean()), 2) if both.sum() else None
    return out


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------
ACTIONS = {
    "low": {
        "ghi": "Reads LOW vs reference → inspect/clean the dome (dust, bird droppings, dew, frost).",
        "spectral_ghi": "Reads LOW vs reference → clean the diffuser/dome of the MS-711.",
        "gti": "Reads LOW vs model → clean the dome; check that tilt/azimuth have not moved.",
        "dni": "Reads LOW vs reference → clean the pyrheliometer window and check tracker pointing (sight).",
        "dni_calc": "Logger-calculated DNI is LOW vs MS-57 → the stand DHI reads high or GHI low (it is (GHI − DHI)/cosZ).",
        "spectral_dni": "Reads LOW vs reference → clean the collimator window, check tracker pointing.",
        "dhi": "Reads LOW vs reference → clean the dome; check that the shade is not too large/misplaced.",
    },
    "high": {
        "ghi": "Reads HIGH vs reference → check the reference DNI/DHI (dirty pyrheliometer?) and the calibration factor.",
        "spectral_ghi": "Reads HIGH vs reference → check reference instruments and spectroradiometer settings.",
        "gti": "Reads HIGH vs model → check tilt/azimuth and nearby reflections.",
        "dni": "Reads HIGH vs reference → the GHI or DHI used as reference may be low (dirty?).",
        "dni_calc": "Logger-calculated DNI is HIGH vs MS-57 → the stand DHI reads low (shadow-ring correction/adjustment) or GHI high.",
        "spectral_dni": "Reads HIGH vs reference → check the MS-57 (dirty window?) and calibration factor.",
        "dhi": "Reads HIGH vs reference → the shading ball/ring is NOT fully shading the sun: check tracker alignment / ring position.",
    },
    "ampm": {
        "ghi": "Morning ≠ afternoon response → check levelling (bubble) and dome/cosine response; look for shading on one side.",
        "spectral_ghi": "Morning ≠ afternoon response → check levelling of the MS-711 global.",
        "gti": "Morning ≠ afternoon response → check azimuth orientation of the tilted mount.",
        "dni": "Morning ≠ afternoon → tracker pointing drifts during the day: check tracker levelling, time and location settings.",
        "dni_calc": "Morning ≠ afternoon in the calculated DNI → shadow ring position / GHI levelling.",
        "spectral_dni": "Morning ≠ afternoon → tracker pointing drift; check tracker alignment.",
        "dhi": "Morning ≠ afternoon → shading ball misaligned part of the day: re-align the MD-81 / tracker.",
    },
}


def _q(inst):
    return inst["quantity"] if inst["quantity"] in ACTIONS["low"] else "ghi"


def classify(cfg, inst, m):
    th = cfg["thresholds"]
    tol = th[inst.get("tolerance", "strict")]
    base_r = cfg["baseline"]["ratio"].get(inst["id"])
    base_a = cfg["baseline"]["ampm"].get(inst["id"], 0.0) or 0.0
    reasons = []

    def add(level, text, action=None):
        reasons.append({"level": level, "text": text, "action": action})

    if m["completeness_pct"] == 0:
        add("OFFLINE", "No data for this day.", "Check the logger / instrument power and the FTP export for this folder.")
        return "OFFLINE", reasons, None

    if m["completeness_pct"] < th["completeness_fault_pct"]:
        add("FAULTY", f"Only {m['completeness_pct']}% of the day recorded.", "Check logger, cabling and the file export.")
    elif m["completeness_pct"] < th["completeness_warning_pct"]:
        add("WARNING", f"{m['completeness_pct']}% of the day recorded (gaps).", "Check for logger restarts or missing files.")

    dev = None
    base_c = cfg["baseline"].get("ratio_clear", {}).get(inst["id"])
    if m.get("ratio_clear") is not None and base_c:
        # clear-sky minutes: the most reliable comparison (soiling / calibration drift)
        mode, r_now, r_base, f_w, f_f, cap = "clear-sky", m["ratio_clear"], base_c, tol["ratio_warning_pct"], tol["ratio_fault_pct"], "FAULTY"
    elif m["ratio"] is not None and base_r:
        # cloudy day: whole-day ratio is weather dependent for some sensors -> wider band
        loose = inst.get("tolerance", "strict") != "strict"
        mode, r_now, r_base = "whole-day", m["ratio"], base_r
        if loose:  # only flag very large deviations on cloudy days
            f_w, f_f, cap = tol["ratio_fault_pct"] * 1.5, 999, "WARNING"
        else:
            f_w, f_f, cap = tol["ratio_warning_pct"], tol["ratio_fault_pct"], "FAULTY"
    else:
        mode = None
    num, den = inst.get("compare_label", ["instrument", "reference"])
    inv = inst.get("display_inverted", False)
    if mode:
        dev = 100.0 * (r_now / r_base - 1)  # instrument-relative (internal)
        m["ratio_mode"] = mode
        d_now, d_base = (1 / r_now, 1 / r_base) if inv else (r_now, r_base)
        m["display_ratio"], m["display_normal"] = round(d_now, 4), round(d_base, 4)
        m["display_deviation_pct"] = round(100.0 * (d_now / d_base - 1), 2)
        word = "low" if dev < 0 else "high"
        txt = (f"{mode.capitalize()} ratio {num} ÷ {den} = {d_now:.3f} "
               f"(normal {d_base:.3f}, {m['display_deviation_pct']:+.1f}%).")
        if abs(dev) >= f_f:
            add(cap, txt, ACTIONS[word][_q(inst)])
        elif abs(dev) >= f_w:
            add("WARNING", txt, ACTIONS[word][_q(inst)])
    elif m["ratio"] is None:
        add("INFO", "Not enough daytime reference data for the ratio check (night, clouds or reference missing).")
    elif not base_r:
        add("INFO", "No baseline yet — run scripts/calibrate_baseline.py.")

    if m["ampm_pct"] is not None:
        d = m["ampm_pct"] - base_a
        sa, sb = (-m["ampm_pct"], -base_a) if inv else (m["ampm_pct"], base_a)
        m["ampm_display_pct"] = round(sa, 2)
        txt = f"AM/PM asymmetry of {num} ÷ {den}: {sa:+.1f}% (normal {sb:+.1f}%)."
        if abs(d) >= tol["ampm_fault_pct"]:
            add("FAULTY", txt, ACTIONS["ampm"][_q(inst)])
        elif abs(d) >= tol["ampm_warning_pct"]:
            add("WARNING", txt, ACTIONS["ampm"][_q(inst)])
    else:
        add("INFO", f"AM/PM (levelling) check skipped: not enough clear-sky minutes (AM {m['clear_am']}, PM {m['clear_pm']}).")

    nm = m["night_mean_wm2"]
    if nm is not None and inst["quantity"] in ("ghi", "dhi", "dni", "gti") and not inst.get("derived"):
        if abs(nm) >= th["night_offset_fault_wm2"]:
            add("FAULTY", f"Night signal {nm:+.1f} W/m² (should be ≈0).", "Large zero offset → check wiring/grounding, ventilator, logger channel.")
        elif abs(nm) >= th["night_offset_warning_wm2"]:
            add("WARNING", f"Night signal {nm:+.1f} W/m² (should be ≈0).", "Zero offset → check ventilation/heating, dome condensation, wiring.")

    lv = m["limit_violation_pct"]
    if lv is not None:
        if lv >= th["limit_violation_fault_pct"]:
            add("FAULTY", f"{lv}% of daytime values outside physical (BSRN) limits.", "Values are physically impossible → check sensor, cable and calibration factor in the logger.")
        elif lv >= th["limit_violation_warning_pct"]:
            add("WARNING", f"{lv}% of daytime values outside physical (BSRN) limits.", "Spikes / impossible values → check cabling and logger program.")

    if m["lag_min"] and abs(m["lag_min"]) >= th["lag_warning_min"] and (m["lag_corr_gain"] or 0) > 0.005:
        add("WARNING", f"Clock offset ≈{m['lag_min']:+d} min vs the reference logger.", "Synchronise the logger / PC clock (NTP).")

    sm = m.get("spectral") or {}
    sb = cfg["baseline"].get("spectral", {}).get(inst["id"], {})
    for line, label in (("o2a_nm", "O₂-A absorption line"), ("h2o_nm", "H₂O 940 nm band")):
        if sm.get(line) is not None and sb.get(line) is not None:
            d = sm[line] - sb[line]
            txt = f"{label} found at {sm[line]:.2f} nm (normal {sb[line]:.2f} nm, shift {d:+.2f} nm)."
            act = "Wavelength scale has shifted → contact EKO / check the spectrometer temperature and firmware."
            if abs(d) >= th["spectral_line_shift_fault_pct" if False else "spectral_line_shift_fault_nm"]:
                add("FAULTY", txt, act)
            elif abs(d) >= th["spectral_line_shift_warning_nm"]:
                add("WARNING", txt, act)
    for b, label in (("uv", "UV 300–400 nm"), ("vis", "VIS 400–700 nm"), ("nir", "NIR 700–1100 nm")):
        k = f"share_{b}_ratio"
        if sm.get(k) is not None and sb.get(k):
            d = 100 * (sm[k] / sb[k] - 1)
            txt = f"{label} share of the spectrum {d:+.1f}% vs normal (measured/model {sm[k]:.3f}, normal {sb[k]:.3f})."
            act = ("Wavelength-dependent change → diffuser/window ageing or dirt (dirt reduces UV most); clean and compare." if b == "uv"
                   else "Spectral shape changed → check window/diffuser, stray light and temperature control.")
            if abs(d) >= th["spectral_band_fault_pct"] and sm.get("spectral_sample") == "clear-sky":
                add("FAULTY", txt, act)
            elif abs(d) >= th["spectral_band_warning_pct"] and sm.get("spectral_sample") == "clear-sky":
                add("WARNING", txt, act)
    if sm.get("negative_pct") is not None and sm["negative_pct"] >= th["spectral_negative_warning_pct"]:
        add("WARNING", f"{sm['negative_pct']}% of spectral values negative in daytime.", "Dark-current / stray-light problem → check exposure settings and dark correction.")
    if sm.get("closure_violation_pct") is not None and sm["closure_violation_pct"] >= th["spectral_closure_warning_pct"]:
        add("WARNING", f"Spectral DNI·cosZ exceeds spectral global in {sm['closure_violation_pct']}% of daytime minutes.", "One of the two MS-711 is mis-calibrated, tilted or mis-pointed.")
    if "temp_mean_c" in m and inst["quantity"].startswith("spectral"):
        sp = th["spectro_setpoint_c"]
        if abs(m["temp_max_c"] - sp) > th["sensor_temp_tolerance_c"] or abs(m["temp_min_c"] - sp) > th["sensor_temp_tolerance_c"]:
            add("WARNING", f"Sensor temperature {m['temp_min_c']}–{m['temp_max_c']} °C (setpoint {sp} °C).", "Temperature control of the MS-711 is not holding → check power and Peltier.")
    if "temp_mean_c" in m and inst["quantity"] in ("dhi", "ghi") and m["temp_max_c"] - m["temp_min_c"] < 3:
        add("INFO", f"Sensor temperature almost constant ({m['temp_min_c']}–{m['temp_max_c']} °C) — unusual for an outdoor sensor; check the temperature channel.")


    status = "OK"
    for r in reasons:
        if r["level"] in LEVEL_RANK and LEVEL_RANK[r["level"]] > LEVEL_RANK[status]:
            status = r["level"]
    return status, reasons, None if dev is None else round(dev, 2)


# --------------------------------------------------------------------------
def run_day(cfg, date):
    f, extras = load_day(cfg, date)
    th = cfg["thresholds"]
    out = []
    for inst in cfg["instruments"]:
        m = instrument_metrics(cfg, f, inst)
        status, reasons, dev = classify(cfg, inst, m)
        m["deviation_pct"] = dev
        bat = extras["battery"].get(inst["source"])
        m["logger_battery_v"] = bat
        if bat is not None and bat < th["battery_warning_v"]:
            reasons.append({"level": "WARNING", "text": f"Logger battery {bat} V.", "action": "Check logger power supply / battery."})
            if LEVEL_RANK[status] < 1:
                status = "WARNING"
        out.append({
            "id": inst["id"], "name": inst["name"], "model": inst.get("model"), "serial": inst.get("serial"),
            "quantity": inst["quantity"],
            "source": inst["source"], "reference": ref_column(inst).replace("ref_", ""), "tolerance": inst.get("tolerance", "strict"),
            "compare_label": inst.get("compare_label"), "display_inverted": inst.get("display_inverted", False),
            "baseline_ratio": cfg["baseline"]["ratio"].get(inst["id"]),
            "status": status, "reasons": reasons, "metrics": m,
        })
    station = {"bsrn_tests": bsrn_tests(cfg, f), "closure_regression": closure_regression(cfg, f),
               "usability": usability(cfg, f)}
    station["closure_diagnosis"] = diagnose_regression(cfg, station["closure_regression"])
    apply_station_tests(cfg, station, out)
    attribute(cfg, f, out)
    extras["station"] = station
    return f, extras, out


def apply_station_tests(cfg, station, results):
    t = {x["test"]: x for x in station["bsrn_tests"]}
    byid = {x["id"]: x for x in results}
    r = cfg["reference"]

    def bump(iid, level, text, action):
        x = byid.get(iid)
        if not x or x["status"] == "OFFLINE":
            return
        x["reasons"].append({"level": level, "text": text, "action": action})
        if LEVEL_RANK[level] > LEVEL_RANK[x["status"]]:
            x["status"] = level

    trk = t.get("Tracker-off")
    if trk and trk["pct_fail"] is not None and trk["n"] > 30:
        if trk["pct_fail"] >= 5:
            for iid in [r["dni"], r["dhi"]] + [i["id"] for i in cfg["instruments"] if i["quantity"] == "spectral_dni"]:
                bump(iid, "FAULTY", f"Tracker-off test failed for {trk['pct_fail']}% of the day (sunny but DNI ≈ 0).",
                     "Sun tracker is not pointing: check power, GPS/time, motors and alignment.")
        elif trk["pct_fail"] >= 1:
            for iid in [r["dni"], r["dhi"]]:
                bump(iid, "WARNING", f"Tracker-off test failed for {trk['pct_fail']}% of the day.", "Check the tracker log for stops/resets.")
    kk = t.get("K–Kt")
    if kk and kk["pct_fail"] is not None and kk["n"] > 30 and kk["pct_fail"] >= 2:
        bump(r["dhi"], "WARNING" if kk["pct_fail"] < 10 else "FAULTY",
             f"K–Kt test failed for {kk['pct_fail']}% of sunny minutes (diffuse ≈ global while sky is clear).",
             "The shading ball is not shading the MS-80 dome: re-align the MD-81 / tracker.")
    for name in ("Closure SZA<75",):
        c = t.get(name)
        if c and c["pct_fail"] is not None and c["n"] > 60 and c["pct_fail"] >= 5:
            for iid in (r["ghi"], r["dni"], r["dhi"]):
                bump(iid, "WARNING", f"BSRN closure test failed for {c['pct_fail']}% of the day (|GHI/(DNI·cosZ+DHI) − 1| > 8%).",
                     "One of GHI / DNI / DHI is wrong — see the root-cause note.")


# --------------------------------------------------------------------------
# attribution: which reference instrument is really wrong?
# --------------------------------------------------------------------------
def pair_metrics(cfg, f, a, b):
    """ratio a/b on clear minutes + AM/PM asymmetry of that ratio."""
    th = cfg["thresholds"]
    ok = f["clear"] & f[a].notna() & f[b].notna() & (f[b] > 20) & (f[a] > 20)
    if ok.sum() < th["min_clear_points_ratio"]:
        return None
    r = f.loc[ok, a] / f.loc[ok, b]
    out = {"ratio": float(r.median()), "ampm": None}
    am, pm = ok & (f["azimuth"] < 180), ok & (f["azimuth"] >= 180)
    if am.sum() >= th["min_clear_points_each_side"] and pm.sum() >= th["min_clear_points_each_side"]:
        out["ampm"] = 100 * (float((f.loc[am, a] / f.loc[am, b]).median()) / float((f.loc[pm, a] / f.loc[pm, b]).median()) - 1)
    return out


REF_DEPENDS = {  # which reference instruments each reference is built from
"spectral_ghi": {"GHI"}, "spectral_dni": {"DNI"}, "ghi_composite": {"DNI", "DHI"}, "dni_from_ghi_dhi": {"GHI", "DHI"}, "dhi_from_ghi_dni": {"GHI", "DNI"},
               "dhi_ref": {"DHI"}, "dni_ref": {"DNI"}}


def attribute(cfg, f, results):
    r = cfg["reference"]
    trio = {"GHI": r["ghi"], "DNI": r["dni"], "DHI": r["dhi"]}
    byid = {x["id"]: x for x in results}
    flag_words = ("ratio", "AM/PM")

    def flagged(x):
        return [z for z in x["reasons"] if z["level"] in ("WARNING", "FAULTY") and any(w in z["text"] for w in flag_words)]

    hit = [k for k, iid in trio.items() if iid in byid and flagged(byid[iid])]
    if len(hit) < 2:
        return
    ampm_flags = any("AM/PM" in z["text"] for k, iid in trio.items() if iid in byid for z in flagged(byid[iid]))
    if ampm_flags:
        ra = closure_regression_ampm(cfg, f)
        if ra and abs(ra["d_direct_pct"]) >= 4 and abs(ra["d_diffuse_pct"]) >= 4 and np.sign(ra["d_direct_pct"]) == np.sign(ra["d_diffuse_pct"]) \
                and abs(ra["d_direct_pct"] - ra["d_diffuse_pct"]) < 0.5 * max(abs(ra["d_direct_pct"]), abs(ra["d_diffuse_pct"])):
            _apply_suspect(cfg, results, trio, byid, flagged, "GHI",
                           f"Morning/afternoon regression: both coefficients change the same way (direct {ra['d_direct_pct']:+.1f}%, "
                           f"diffuse {ra['d_diffuse_pct']:+.1f}%) → the GHI pyranometer itself responds differently AM vs PM (levelling / dome).")
            return
    diag = None if ampm_flags else diagnose_regression(cfg, closure_regression(cfg, f))
    if diag and diag.get("suspect"):
        _apply_suspect(cfg, results, trio, byid, flagged, diag["suspect"],
                       f"Component regression GHI = b1·DNI·cosZ + b2·DHI: {diag['verdict']} "
                       f"(b1 {diag['d_direct_pct']:+.1f}%, b2 {diag['d_diffuse_pct']:+.1f}% vs baseline).")
        return
    base = cfg["baseline"].get("pairs", {})
    th = cfg["thresholds"]
    confirmed, cleared, evidence = [], [], {}
    for k, iid in trio.items():
        x = byid.get(iid)
        if x is None:
            continue
        m = x.get("metrics", {})
        own_r = m.get("deviation_pct") or 0.0
        own_a = (m.get("ampm_pct") - (cfg["baseline"]["ampm"].get(iid) or 0.0)) if m.get("ampm_pct") is not None else 0.0
        use_ampm = abs(own_a) / th["strict"]["ampm_warning_pct"] > abs(own_r) / th["strict"]["ratio_warning_pct"]
        own = own_a if use_ampm else own_r
        for pc in cfg.get("cross_checks", {}).get(iid, []):
            partner, quality = pc["id"], pc.get("quality", "weak")
            key = f"{iid}/{partner}"
            pm = pair_metrics(cfg, f, iid, partner)
            if pm is None or key not in base:
                continue
            if use_ampm:
                if pm["ampm"] is None or base[key].get("ampm") is None:
                    continue
                p = pm["ampm"] - base[key]["ampm"]
            else:
                p = 100 * (pm["ratio"] / base[key]["ratio"] - 1)
            same = np.sign(p) == np.sign(own)
            if quality == "strong":
                if abs(own) >= 1.5 and same and abs(p) >= 0.6 * abs(own):
                    confirmed.append(k)
                elif abs(p) <= 0.3 * abs(own):
                    cleared.append(k)
                else:
                    continue
            else:
                if abs(own) >= 10 and same and abs(p) >= 0.8 * abs(own):
                    confirmed.append(k)
                else:
                    continue
            evidence[k] = (partner, p, own, "AM/PM" if use_ampm else "ratio")
            break
    suspect = None
    if len(confirmed) == 1:
        suspect = confirmed[0]
    elif not confirmed and len(cleared) == 2:
        suspect = ({"GHI", "DNI", "DHI"} - set(cleared)).pop()
    if suspect is None:
        for k in hit:
            byid[trio[k]]["reasons"].append({"level": "INFO", "text": "Reference closure (GHI vs DNI·cosZ+DHI) is off, but the cross-checks could not tell which of GHI / DNI / DHI is wrong.", "action": None})
        return
    if suspect in evidence:
        partner, p, own, what = evidence[suspect]
        txt = f"Confirmed by the independent sensor {partner} ({what} {p:+.1f}% vs normal)."
    else:
        txt = "Identified by elimination: the other reference instruments agree with their independent partner sensors."
    _apply_suspect(cfg, results, trio, byid, flagged, suspect, txt)


def _apply_suspect(cfg, results, trio, byid, flagged, suspect, txt):
    s_id = trio[suspect]
    s_name = byid[s_id]["name"]
    byid[s_id]["reasons"].append({"level": "INFO", "text": "Most likely root cause of the reference disagreement. " + txt, "action": None})
    for x in results:
        if x["id"] == s_id:
            continue
        deps = REF_DEPENDS.get(x["reference"], {"GHI", "DNI", "DHI"} if x["reference"].startswith("poa") else set())
        if suspect not in deps:
            continue
        changed = False
        for z in flagged(x):
            z["level"] = "INFO"
            z["text"] += f" (probably a knock-on effect of {s_name}, which is used in this instrument's reference)"
            changed = True
        if changed:
            st = "OK"
            for z in x["reasons"]:
                if z["level"] in LEVEL_RANK and LEVEL_RANK[z["level"]] > LEVEL_RANK[st]:
                    st = z["level"]
            x["status"] = st


# --------------------------------------------------------------------------
# Station-level tests: BSRN (Long & Dutton 2010) + IEA PVPS T16 (Forstinger et al. 2021)
# --------------------------------------------------------------------------
def bsrn_tests(cfg, f, return_masks=False):
    r = cfg["reference"]
    ghi, dni, dhi = f[r["ghi"]], f[r["dni"]], f[r["dhi"]]
    z, mu, sa = f["zenith"], f["cosz"], f["dni_extra"]
    alt = cfg["site"].get("altitude_m", 0)
    eth = sa * mu
    sumsw = dni * mu + dhi
    kt = ghi / eth.where(eth > 0)
    kn = dni / sa
    k = dhi / ghi.where(ghi > 0)
    gc = 0.8 * eth
    dc = 0.165 * gc
    nc = (gc - dc) / mu.where(mu > 0)
    T = []
    failed_any = pd.Series(False, index=f.index)

    def test(name, group, desc, domain, ok):
        nonlocal failed_any
        domain = domain.fillna(False)
        n = int(domain.sum())
        fail = domain & ~ok.fillna(False)
        failed_any = failed_any | fail
        nf = int(fail.sum())
        T.append({"test": name, "group": group, "description": desc, "source": _test_source(name), "n": n, "n_fail": nf,
                  "pct_fail": round(100.0 * nf / n, 2) if n else None})

    allv = z.notna()
    for name, x, ppl, erl in [
        ("GHI", ghi, sa * 1.5 * mu ** 1.2 + 100, sa * 1.2 * mu ** 1.2 + 50),
        ("DHI", dhi, sa * 0.95 * mu ** 1.2 + 50, sa * 0.75 * mu ** 1.2 + 30),
        ("DNI", dni, sa, sa * 0.95 * mu ** 0.2 + 10),
    ]:
        test(f"PPL {name}", "Limits", f"Physically possible: −4 ≤ {name} ≤ BSRN max", allv & x.notna(), (x >= -4) & (x <= ppl))
        test(f"ERL {name}", "Limits", f"Extremely rare: −2 ≤ {name} ≤ BSRN max", allv & x.notna(), (x >= -2) & (x <= erl))
    test("Closure SZA<75", "Comparison", "|GHI / (DNI·cosZ + DHI) − 1| ≤ 8 %", (z < 75) & (sumsw > 50), ((ghi / sumsw) - 1).abs() <= 0.08)
    test("Closure 75–93", "Comparison", "|GHI / (DNI·cosZ + DHI) − 1| ≤ 15 %", (z >= 75) & (z < 93) & (sumsw > 50), ((ghi / sumsw) - 1).abs() <= 0.15)
    test("Diffuse ratio SZA<75", "Comparison", "DHI / GHI < 1.05", (z < 75) & (ghi > 50), k < 1.05)
    test("Diffuse ratio 75–93", "Comparison", "DHI / GHI < 1.10", (z >= 75) & (z < 93) & (ghi > 50), k < 1.10)
    test("Kn < Kt", "K-tests", "Beam clearness below global clearness", (ghi > 50) & (kn > 0) & (kt > 0), kn < kt)
    test("Kn max", "K-tests", "Kn < (1100 + 0.03·altitude) / ETN", (ghi > 50) & (kn > 0), kn < (1100 + 0.03 * alt) / sa)
    test("Kt max", "K-tests", "Kt < 1.35 (1-min data, cloud enhancement)", (ghi > 50) & (kt > 0), kt < 1.35)
    test("K–Kt", "K-tests", "DHI/GHI < 0.96 when Kt > 0.6 (shading-ball / ring failure)", (kt > 0.6) & (ghi > 150) & (z < 85), k < 0.96)
    trk_dom = (z < 85) & ghi.notna() & dni.notna()
    trk_off = (((gc - ghi) / (gc + ghi)) < 0.2) & (((nc - dni) / (nc + dni)) > 0.95)
    test("Tracker-off", "Tracker", "GHI near clear-sky but DNI ≈ 0 → tracker not pointing", trk_dom, ~trk_off)
    if return_masks:
        available = ghi.notna() & dni.notna() & dhi.notna()
        return T, failed_any, available
    return T


_BSRN = "BSRN QC V2.0 (Long & Dutton 2010)"
_IEA = "IEA PVPS T16 (Forstinger et al. 2021)"
_TEST_SOURCES = [("PPL", _BSRN), ("ERL", _BSRN), ("Closure", _BSRN), ("Diffuse ratio", _BSRN),
                 ("Kn < Kt", _IEA + ", after Geuder et al. 2015"), ("Kn max", _IEA + ", after Geuder et al. 2015"),
                 ("Kt max", _IEA + ", after Geuder et al. 2015"), ("K–Kt", _IEA), ("Tracker-off", _IEA)]


def _test_source(name):
    return next((s for k, s in _TEST_SOURCES if name.startswith(k)), "")


def usability(cfg, f):
    """IEA PVPS T16 usability rules (Forstinger et al. 2021, §2.9):
    a sun-up minute is usable if it passed every test (or a test could not be
    performed) while all three components were available; stretches of usable
    minutes shorter than 60 min between flagged minutes are excluded; if >= 30 %
    of the sun-up minutes of a day are flagged, the whole day is excluded."""
    _, failed, avail = bsrn_tests(cfg, f, return_masks=True)
    sun = f["zenith"] < 90
    usable = sun & avail & ~failed
    bad = sun & ~usable
    # 60-min rule on sun-up minutes only
    s = usable[sun].astype(int).to_numpy().copy()
    bad_s = bad[sun].values
    idx = np.where(sun.values)[0]
    i, n = 0, len(s)
    while i < n:
        if s[i] == 1:
            j = i
            while j < n and s[j] == 1:
                j += 1
            bounded = i > 0 and j < n and bad_s[i - 1] and bad_s[j]
            if bounded and (j - i) < 60:
                s[i:j] = 0
            i = j
        else:
            i += 1
    usable.iloc[idx] = s.astype(bool)
    n_sun = int(sun.sum())
    flagged_pct = 100.0 * int(bad.sum()) / max(n_sun, 1)
    day_excluded = flagged_pct >= 30
    if day_excluded:
        usable[:] = False
    return {"usable_pct": round(100.0 * int(usable.sum()) / max(n_sun, 1), 1),
            "flagged_pct": round(flagged_pct, 1), "day_excluded": bool(day_excluded),
            "sun_up_minutes": n_sun}


def closure_regression(cfg, f, select=None):
    """GHI = b1·DNI·cosZ + b2·DHI.  A scale error in one instrument shows up
    as a change of a specific coefficient vs its baseline:
      GHI reads x% low  -> b1 and b2 both drop x%
      DNI reads x% low  -> b1 rises ~x%, b2 unchanged
      DHI reads x% high -> b2 drops ~x%, b1 unchanged
    Needs a day with a range of diffuse fractions (condition number < 8)."""
    r = cfg["reference"]
    ok = (f["zenith"] < 75) & (f[r["ghi"]] > 50) & f[r["dni"]].notna() & f[r["dhi"]].notna() & (f[r["dhi"]] > 0)
    if select is not None:
        ok &= select
    if ok.sum() < (60 if select is not None else 120):
        return None
    X = np.c_[f.loc[ok, r["dni"]] * f.loc[ok, "cosz"], f.loc[ok, r["dhi"]]]
    y = f.loc[ok, r["ghi"]].values
    b, _, _, sv = np.linalg.lstsq(X, y, rcond=None)
    return {"b_direct": round(float(b[0]), 4), "b_diffuse": round(float(b[1]), 4),
            "condition": round(float(sv[0] / sv[1]), 2), "n": int(ok.sum())}


def closure_regression_ampm(cfg, f):
    """AM/PM change of the regression coefficients. A tilted (mis-levelled) GHI
    pyranometer changes BOTH coefficients the same way between morning and
    afternoon; tracker / shading problems change mainly one."""
    a = closure_regression(cfg, f, f["azimuth"] < 180)
    p = closure_regression(cfg, f, f["azimuth"] >= 180)
    if not a or not p or a["condition"] > 10 or p["condition"] > 10:
        return None
    base = cfg["baseline"].get("closure_regression_ampm", {"d_direct_pct": 0.0, "d_diffuse_pct": 0.0})
    d1 = 100 * (a["b_direct"] / p["b_direct"] - 1) - base["d_direct_pct"]
    d2 = 100 * (a["b_diffuse"] / p["b_diffuse"] - 1) - base["d_diffuse_pct"]
    return {"d_direct_pct": round(d1, 2), "d_diffuse_pct": round(d2, 2)}


def diagnose_regression(cfg, reg):
    base = cfg["baseline"].get("closure_regression")
    if not reg or not base or reg["condition"] > 8:
        return None
    d1 = 100 * (reg["b_direct"] / base["b_direct"] - 1)
    d2 = 100 * (reg["b_diffuse"] / base["b_diffuse"] - 1)
    out = {"d_direct_pct": round(d1, 2), "d_diffuse_pct": round(d2, 2), "suspect": None}
    t1, t2 = 2.5, 4.0
    if abs(d1) < t1 and abs(d2) < t2:
        out["verdict"] = "consistent"
    elif abs(d1) >= t1 and abs(d2) >= t1 and np.sign(d1) == np.sign(d2) and abs(d1 - d2) < 0.5 * max(abs(d1), abs(d2)):
        out.update(suspect="GHI", verdict=f"GHI reads ≈{-(d1 + d2) / 2:+.1f}% vs normal")
    elif abs(d1) >= t1 and abs(d2) < 0.4 * abs(d1):
        out.update(suspect="DNI", verdict=f"DNI reads ≈{-d1:+.1f}% vs normal")
    elif abs(d2) >= t2 and abs(d1) < 0.4 * abs(d2):
        out.update(suspect="DHI", verdict=f"DHI reads ≈{-d2:+.1f}% vs normal")
    else:
        out["verdict"] = "ambiguous"
    return out

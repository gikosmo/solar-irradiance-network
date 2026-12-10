"""Readers for the station's file formats -> one 1-minute UTC DataFrame per source.

Time convention used everywhere downstream: index = END of the 1-minute
interval (Campbell loggers label averages at the end of the interval). The
solar position is therefore computed at index - 30 s (interval midpoint).

* campbell : CSV with a header row and a Datetime_UTC column. 10-s data are
             averaged to 1 min (closed/labelled right, i.e. end-of-interval).
* eko_ms711: EKO MS-711 spectroradiometer export, one file per hour, transposed:
             header rows (Date, Time, Memo, Sensor, Exposure, Sensor Temp,
             Power, Wavelength) then one row per wavelength, one column per
             minute. Values are W/m2/um. We integrate 300-1100 nm -> W/m2.
"""
from pathlib import Path

import numpy as np
import pandas as pd


def read_campbell(files, src_cfg):
    frames = []
    for f in files:
        try:
            df = pd.read_csv(f)
        except Exception as e:  # corrupt / empty file
            print(f"  ! could not read {f.name}: {e}")
            continue
        tcol = src_cfg.get("time_column", "Datetime_UTC")
        df[tcol] = pd.to_datetime(df[tcol], errors="coerce")
        df = df.dropna(subset=[tcol]).set_index(tcol).sort_index()
        df = df[~df.index.duplicated()]
        frames.append(df.apply(pd.to_numeric, errors="coerce"))
    if not frames:
        return None
    df = pd.concat(frames).sort_index()
    if src_cfg.get("interval_s", 60) < 60:
        n = df.resample("1min", label="right", closed="right").count().iloc[:, 0]
        df = df.resample("1min", label="right", closed="right").mean()
        df["_samples"] = n
    return df


def _read_one_eko(path):
    raw = pd.read_csv(path, header=None, dtype=str, encoding_errors="replace")
    raw = raw.dropna(axis=1, how="all")
    head = raw.iloc[:8].set_index(0)
    head.index = head.index.str.strip()
    ts = pd.to_datetime(head.loc["Date"] + " " + head.loc["Time"], format="%Y/%m/%d %H:%M:%S", errors="coerce")
    wl = pd.to_numeric(raw.iloc[8:, 0], errors="coerce").values
    spec = raw.iloc[8:, 1:].apply(pd.to_numeric, errors="coerce").values.T  # (n_times, n_wl)
    ok = ~np.isnan(wl)
    wl, spec = wl[ok], spec[:, ok]

    def row(name):
        key = [k for k in head.index if k.lower().startswith(name)]
        return pd.to_numeric(head.loc[key[0]], errors="coerce").values if key else np.full(len(ts), np.nan)

    df = pd.DataFrame({
        "integrated": np.trapezoid(np.nan_to_num(spec), wl, axis=1) / 1000.0,
        "sensor_temp": row("sensor temp"),
        "exposure_ms": row("exposure"),
        "power_v": row("power"),
    }, index=pd.DatetimeIndex(ts))
    S = np.nan_to_num(spec)
    for name, lo, hi in (("band_uv", 300, 400), ("band_vis", 400, 700), ("band_nir", 700, 1100)):
        m = (wl >= lo) & (wl <= hi)
        df[name] = np.trapezoid(S[:, m], wl[m], axis=1) / 1000.0
    # wavelength-scale check: position of the O2-A (≈761 nm) and H2O (≈935 nm) absorption minima
    for name, lo, hi in (("o2a_nm", 750, 775), ("h2o_nm", 920, 955)):
        m = (wl >= lo) & (wl <= hi)
        seg, w = S[:, m], wl[m]
        idx = np.clip(np.argmin(seg, axis=1), 1, m.sum() - 2)
        rows = np.arange(len(seg))
        y0, y1, y2 = seg[rows, idx - 1], seg[rows, idx], seg[rows, idx + 1]
        den = (y0 - 2 * y1 + y2)
        with np.errstate(divide="ignore", invalid="ignore"):
            off = np.where(np.abs(den) > 1e-9, 0.5 * (y0 - y2) / den, 0.0)
        df[name] = w[idx] + np.clip(off, -1, 1) * (w[1] - w[0])
    df["neg_frac"] = (spec < -1.0).mean(axis=1)
    return df, wl, spec


def read_eko(files, src_cfg):
    frames, spectra = [], []
    for f in sorted(files):
        try:
            df, wl, spec = _read_one_eko(f)
        except Exception as e:
            print(f"  ! could not read {Path(f).name}: {e}")
            continue
        frames.append(df)
        spectra.append((df.index, wl, spec))
    if not frames:
        return None
    df = pd.concat(frames).sort_index()
    df = df[~df.index.duplicated()]
    # full spectra on a 5-nm grid (time x wavelength) for the spectral plots
    parts = []
    for idx, wl, spec in spectra:
        sel = (wl >= 300) & (wl <= 1100) & (np.mod(wl, 5) == 0)
        parts.append(pd.DataFrame(spec[:, sel], index=idx, columns=wl[sel].round(0).astype(int)))
    sp = pd.concat(parts).sort_index()
    df.attrs["spectra"] = sp[~sp.index.duplicated()]
    # keep the spectrum at the minute with the highest integrated irradiance (for the dashboard)
    best = df["integrated"].idxmax()
    for idx, wl, spec in spectra:
        if best in idx:
            i = list(idx).index(best)
            step = (wl >= 300) & (wl <= 1100) & (np.mod(wl, 5) == 0)
            df.attrs["peak_spectrum"] = {
                "time": best.isoformat(),
                "wavelength_nm": wl[step].round(0).tolist(),
                "irradiance_w_m2_um": np.round(spec[i][step], 2).tolist(),
            }
            break
    return df


READERS = {"campbell": read_campbell, "eko_ms711": read_eko}


def load_source(src_cfg, files):
    files = [Path(f) for f in files if Path(f).exists()]
    if not files:
        return None
    df = READERS[src_cfg["reader"]](files, src_cfg)
    if df is not None and src_cfg.get("time_label") == "start":
        shift = pd.Timedelta(seconds=src_cfg.get("interval_s", 60))
        attrs = dict(df.attrs)
        df.index = df.index + shift
        if "spectra" in attrs:
            attrs["spectra"].index = attrs["spectra"].index + shift
        df.attrs = attrs
    return df

"""Read the roof maintenance logbook (READ-ONLY) and write site/data/logbook.json.

The logbook is the shared LapUP_Roof_LogBook.xlsx that the staff fill in.
This script only ever DOWNLOADS a copy (one HTTP GET) or opens a local copy
in read-only mode. It has no code path that writes, uploads, renames or
deletes the original.

Source (first one found):
  1. --file PATH                      a local copy (e.g. for testing)
  1b. env LOGBOOK_FILE                the logbook as synced by OneDrive on this PC
                                      (opened read-only; if it fails, LOGBOOK_URL is tried)
  2. env LOGBOOK_URL                  a view/download link to the shared file
                                      (GitHub secret; OneDrive/SharePoint
                                      "anyone with the link can view", or a
                                      Google Sheets link)
  3. config.json logbook.local_path   a copy on a mounted drive

If the download fails, the previous logbook.json is kept unchanged.

  python scripts/logbook.py [--file LapUP_Roof_LogBook.xlsx]
"""
import argparse
import datetime as dt
import io
import json
import os
import re
import sys
import urllib.request

import openpyxl

from common import load_config, site_data_dir

TRACKER = ["DNI_MS57", "DHI_MS80"]
FIG_OF = {"GHI": "global", "EKO_GLOBAL": "global", "DHI_MS80": "diffuse", "DHI_RING": "diffuse",
          "DNI_MS57": "direct", "DIRECT_SS": "direct", "EKO_DNI": "direct"}

# "Cleaning" sheet, column Task
# The Cleaning tab is ONLY about the stand pyranometer with the shadow ring (DHI, not on the tracker).
# Irrad_Direct is calculated from it, so it is listed as affected too (detail panels), but the line
# is drawn only on the diffuse figure.
STAND = ["DHI_RING", "DIRECT_SS"]
CLEANING_TASKS = {   # activity written exactly as in the logbook
    "cleaning": ("cleaning", "Cleaning", STAND),
    "shadow ring alignment": ("ring", "Shadow ring alignment", STAND),
    "both": ("cleaning+ring", "Both", STAND),                      # cleaning + shadow ring alignment
}
# "Suntracker-EKO" sheet, column Instrument
TRACKER_INSTRUMENTS = {
    "sun tracker (str-22g)": TRACKER + ["EKO_DNI"],
    "eko ms-711 dni": ["EKO_DNI"],
    "eko ms-711": ["EKO_GLOBAL"],
    "ms-80 pyranometer (shaded)": ["DHI_MS80"],
    "ms-57 pyrheliometer": ["DNI_MS57"],
    "all": TRACKER + ["EKO_DNI", "EKO_GLOBAL"],
}
TRACKER_ACTIONS = {"fix": "fix", "report issue": "issue", "start measurements": "start",
                   "stop measurements": "stop", "relocation": "relocation"}


def _download_url(url):
    """Turn a share link into a direct-download link (read-only GET)."""
    m = re.search(r"docs\.google\.com/spreadsheets/d/([^/]+)", url)
    if m:
        return f"https://docs.google.com/spreadsheets/d/{m.group(1)}/export?format=xlsx"
    if ("sharepoint.com" in url or "1drv.ms" in url or "onedrive" in url) and "download=1" not in url:
        return url + ("&" if "?" in url else "?") + "download=1"
    return url


def fetch_bytes(url):
    req = urllib.request.Request(_download_url(url), method="GET", headers={"User-Agent": "irradiance-qc/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    if not data.startswith(b"PK"):  # xlsx is a zip file
        raise RuntimeError("The link did not return an .xlsx file (is it shared as 'anyone with the link can view'?)")
    return data


def _ts(v):
    if isinstance(v, dt.datetime):
        return v.replace(tzinfo=None)
    if isinstance(v, dt.date):
        return dt.datetime(v.year, v.month, v.day)
    if isinstance(v, str):
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%d/%m/%Y %H:%M", "%Y-%m-%d"):
            try:
                return dt.datetime.strptime(v.strip(), fmt)
            except ValueError:
                pass
    return None


def _clean(v):
    if v is None:
        return ""
    s = str(v).strip()
    return "" if s in ("-", "—", "None") else s


def _rows(ws):
    rows = ws.iter_rows(values_only=True)
    header = [(_clean(h) or "").lower() for h in next(rows, [])]
    for r in rows:
        yield {header[i]: r[i] for i in range(min(len(header), len(r))) if header[i]}


def initials(name):
    """'Giorgos Kosmopoulos' -> 'GiKo': first two letters of each name (any alphabet, also Greek).
    Two letters keep people apart who share plain initials (e.g. Nikos Kazantzidis / Nadia Kairaktidi)."""
    parts = re.split(r"[\s\-\.]+", str(name).strip())
    return "".join(p[0].upper() + p[1:2].lower() for p in parts if p and p[0].isalpha())


def parse(xlsx_bytes, cfg):
    lb = cfg.get("logbook", {})
    show_names = lb.get("show_names", False)
    name_format = lb.get("name_format", "initials")   # "initials" (public page) or "full"
    site_loc = lb.get("location", "LapUP roof").lower()
    known = {i["id"] for i in cfg["instruments"]}
    all_ids = sorted(known)
    wb = openpyxl.load_workbook(io.BytesIO(xlsx_bytes), read_only=True, data_only=True)
    ev = []

    def add(t, kind, title, ids, text, name, sheet, figures=None, **extra):
        ids = [i for i in (ids or all_ids) if i in known]
        figs = figures or sorted({FIG_OF[i] for i in ids if i in FIG_OF}) or ["global", "diffuse", "direct"]
        e = {"t": t.strftime("%Y-%m-%dT%H:%M:%SZ"), "date": t.date().isoformat(), "kind": kind,
             "title": title, "instruments": ids, "figures": figs, "text": text, "sheet": sheet, **extra}
        if show_names and name:
            e["by"] = name if name_format == "full" else initials(name)   # full names never reach the public files
        ev.append(e)

    if "Cleaning" in wb.sheetnames:
        for r in _rows(wb["Cleaning"]):
            t = _ts(r.get("datetime (utc)"))
            task = _clean(r.get("task")).lower()
            if not t:
                continue
            kind, title, ids = CLEANING_TASKS.get(task, ("note", "Logbook note", None))
            ring = _clean(r.get("shadow ring position (cm)"))
            parts = [f"ring {ring} cm" if ring and kind != "cleaning" else "", _clean(r.get("comments"))]
            if kind == "note" and not parts[1]:
                continue
            add(t, kind, title, ids, " · ".join(p for p in parts if p), _clean(r.get("name")), "Cleaning",
                figures=["diffuse"], task=title, ring_cm=ring if kind != "cleaning" else "")

    if "Suntracker-EKO" in wb.sheetnames:
        for r in _rows(wb["Suntracker-EKO"]):
            t = _ts(r.get("datetime (utc)"))
            loc = _clean(r.get("location")).lower()
            if not t or (loc and loc != site_loc):
                continue  # campaigns at other sites (Helmos, Epanomi) are not this station
            action = _clean(r.get("action")).lower()
            kind = TRACKER_ACTIONS.get(action, "note")
            inst = _clean(r.get("instrument")) or "sun tracker (STR-22G)"
            ids = TRACKER_INSTRUMENTS.get(inst.lower(), TRACKER)
            action = _clean(r.get("action")) or "Note"
            comment = _clean(r.get("comments"))
            # the activity is what the comment says (e.g. "Aligned", "Power off"); the action column is the type
            title = f"{inst}: {comment or action}" + (f" ({action.lower()})" if comment else "")
            add(t, kind, title, ids, "", _clean(r.get("name")), "Suntracker-EKO",
                instrument_name=inst, action=action, activity=comment or action)

    ev.sort(key=lambda e: e["t"])
    return ev


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", default=None)
    a = ap.parse_args()
    try:  # same settings as the daily run (LOGBOOK_FILE / LOGBOOK_URL from settings_local.json)
        from solar_daily import settings
        os.environ.update({k: v for k, v in settings().items() if v != "" and not os.environ.get(k)})
    except Exception:
        pass
    cfg = load_config()
    lb = cfg.get("logbook", {})
    out = site_data_dir(cfg) / "logbook.json"
    try:
        data = None
        lf = os.environ.get("LOGBOOK_FILE", "").strip().strip('"')
        if a.file:
            data, src = open(a.file, "rb").read(), "local file"
        elif lf:
            try:
                with open(lf, "rb") as fh_in:          # read-only, never written
                    data, src = fh_in.read(), "OneDrive file"
            except Exception as e:
                print(f"logbook: could not open LOGBOOK_FILE ({e}) — trying LOGBOOK_URL", file=sys.stderr)
        if data is not None:
            pass
        elif os.environ.get(lb.get("url_env", "LOGBOOK_URL")):
            data, src = fetch_bytes(os.environ[lb.get("url_env", "LOGBOOK_URL")]), "shared link"
        elif lb.get("local_path"):
            data, src = open(lb["local_path"], "rb").read(), "local_path"
        else:
            print("logbook: no source configured (set LOGBOOK_URL) — keeping previous logbook.json")
            return
        events = parse(data, cfg)
    except Exception as e:  # never break the daily run because of the logbook
        print(f"logbook: could not read ({e}) — keeping previous logbook.json", file=sys.stderr)
        return
    with open(out, "w", encoding="utf-8") as fh:
        json.dump({"generated_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "source": src,
                   "events": events}, fh, ensure_ascii=False, separators=(",", ":"))
    last = events[-1]["t"] if events else "—"
    print(f"logbook: {len(events)} events from {src}, last {last}")


if __name__ == "__main__":
    main()

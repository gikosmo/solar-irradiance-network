"""Shared helpers: config loading, paths, date handling."""
import json
import os
import datetime as dt
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_config(path=None, include_disabled=False):
    """Instruments with "enabled": false stay in config.json but are skipped
    everywhere (QC, plots, rollups) unless include_disabled=True."""
    with open(path or ROOT / "config.json", encoding="utf-8") as f:
        cfg = json.load(f)
    if not include_disabled:
        cfg["instruments"] = [i for i in cfg["instruments"] if i.get("enabled", True)]
    return cfg


def save_config(cfg, path=None):
    with open(path or ROOT / "config.json", "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)
        f.write("\n")


def parse_date(s):
    """'YYYY-MM-DD' -> date. Empty/None -> yesterday (UTC)."""
    if not s:
        return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=1)).date()
    return dt.date.fromisoformat(s)


def raw_dir(cfg, date):
    """Where downloaded raw files go. RAW_DIR (env) puts them in a local archive on the PC,
    e.g. D:\\Solar_Data_download_ftp\\raw, which is then kept (see backfill --keep-raw)."""
    base = Path(os.environ["RAW_DIR"]) if os.environ.get("RAW_DIR") else ROOT / cfg["output"]["raw_dir"]
    return base / date.isoformat()


def site_data_dir(cfg):
    return ROOT / cfg["output"]["site_data_dir"]


def expected_filenames(src_cfg, date):
    """All file names one source should have for one UTC day."""
    names = []
    for pattern in src_cfg["files"]:
        if "{hour" in pattern:
            names += [pattern.format(date=date, hour=h) for h in range(24)]
        else:
            names.append(pattern.format(date=date))
    return names

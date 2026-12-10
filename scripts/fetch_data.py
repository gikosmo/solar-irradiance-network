"""Download one UTC day of files for every source into data/raw/<date>/<source>/.

Usage:
  python scripts/fetch_data.py                 # yesterday (UTC), from the NAS
  python scripts/fetch_data.py 2026-11-15
  python scripts/fetch_data.py 2026-11-15 --local-dir "C:/path/to/copy"   # no FTP

data/raw is in .gitignore: raw files are never committed or published.
"""
import argparse

from common import load_config, parse_date, raw_dir, expected_filenames
from remote import LocalFolder, ReadOnlyRemote


_LISTING = {}  # folder listings cached for the whole run (backfills list each folder once)


def _listing(client, folder):
    key = (id(client), folder)
    if key not in _LISTING:
        _LISTING[key] = set(client.list_dir(folder))
    return _LISTING[key]


def source_folders(src, date):
    """Folders to look in for one day, in order. Each source may sit in year
    sub-folders (pyranometers/2026/...), year/month sub-folders (eko_global/2026/07/...)
    or directly in its folder; all work."""
    subs = src.get("subfolders", ["{date:%Y}/{date:%m}", "{date:%Y}", ""])
    out = []
    for sub in subs:
        f = "/".join(p for p in (src["folder"], sub.format(date=date)) if p)
        if f not in out:
            out.append(f)
    return out


def fetch_day(cfg, date, client):
    out = raw_dir(cfg, date)
    summary = {}
    for key, src in cfg["sources"].items():
        wanted = expected_filenames(src, date)
        folders = source_folders(src, date)
        got = 0
        for name in wanted:
            folder = next((f for f in folders if name in _listing(client, f)), None)
            if folder is None:
                continue
            if client.download(folder, name, out / key / name):
                got += 1
        summary[key] = (got, len(wanted))
        print(f"  {key:14s} {got}/{len(wanted)} files")
    return summary


def open_client(cfg, local_dir=None):
    if local_dir:
        return LocalFolder(local_dir)
    return ReadOnlyRemote(cfg["remote"].get("default_protocol"), cfg["remote"].get("timeout_s", 60))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("date", nargs="?", default="")
    ap.add_argument("--local-dir", default=None)
    a = ap.parse_args()
    cfg = load_config()
    date = parse_date(a.date)
    print(f"Fetching {date}")
    with open_client(cfg, a.local_dir) as c:
        fetch_day(cfg, date, c)


if __name__ == "__main__":
    main()

"""Fetch + analyse a range of days, then rebuild the 7-day views and the long-term files.

Daily GitHub run (default): the last 7 days — days that already have a result
are skipped unless --refresh (the most recent day is always redone).

Historical fill:   python scripts/backfill.py --start 2026-07-01 [--end 2026-12-03]

Raw files are deleted after each day is analysed (only the results are kept),
unless --keep-raw. Nothing is ever written to the NAS.

  python scripts/backfill.py [--days 7] [--start YYYY-MM-DD] [--end YYYY-MM-DD]
                             [--local-dir PATH] [--refresh] [--keep-raw]
"""
import argparse
import datetime as dt
import shutil

from analyze import analyze_date, update_index
from common import load_config, parse_date, raw_dir, site_data_dir
from fetch_data import fetch_day, open_client
from longterm import longterm
from rollup import rollup


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    ap.add_argument("--local-dir", default=None)
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--keep-raw", action="store_true")
    a = ap.parse_args()
    cfg = load_config()
    end = parse_date(a.end)
    start = dt.date.fromisoformat(a.start) if a.start else end - dt.timedelta(days=a.days - 1)
    dates = [start + dt.timedelta(days=i) for i in range((end - start).days + 1)]
    done = site_data_dir(cfg) / "days"
    todo = [d for d in dates if a.refresh or d == end or not (done / f"{d.isoformat()}.json").exists()]
    print(f"Range {start} → {end}: processing {len(todo)} of {len(dates)} day(s)")

    analysed = []
    with open_client(cfg, a.local_dir) as client:
        for i, d in enumerate(todo, 1):
            print(f"[{i}/{len(todo)}] {d}")
            got = fetch_day(cfg, d, client)
            if not any(n for n, _ in got.values()):
                print("  no files for any instrument — skipped")
            else:
                try:
                    analyze_date(cfg, d)
                    analysed.append(d)
                except Exception as e:  # one bad day must not stop a long backfill
                    print(f"  ! analysis failed: {e}")
            if not a.keep_raw:
                shutil.rmtree(raw_dir(cfg, d), ignore_errors=True)
    update_index(cfg)

    # 7-day views: every analysed day and the 6 days after it (their windows changed)
    have = sorted(p.stem for p in done.glob("*.json"))
    affected = sorted({(d + dt.timedelta(days=k)).isoformat() for d in analysed for k in range(7)} & set(have))
    for x in affected:
        rollup(cfg, 7, x)
    for y in sorted({d.year for d in analysed} or {end.year}):
        longterm(cfg, y)


if __name__ == "__main__":
    main()

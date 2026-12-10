"""Mirror new solar files from the NAS into the local archive (READ-ONLY on the NAS).

The archive (e.g. D:\\Solar_radiation_monitoring) gets exactly the NAS layout:
  <archive>/solar/2026/solar1min_20261207.csv
  <archive>/eko-ms711/2026/12/eko_ms711_2026120710.CSV   ... (whatever sub-folders the NAS uses)

A file is downloaded only if it is missing locally or its size differs from the NAS copy
(so a day that was still being written yesterday is completed today). Files are written
as .part and renamed, so the QC never reads a half file. Nothing is written to the NAS.

  python scripts/sync_archive.py --archive D:\\Solar_radiation_monitoring [--days 7 | --start YYYY-MM-DD]
"""
import argparse
import datetime as dt
from pathlib import Path

from common import expected_filenames, load_config, parse_date
from fetch_data import _listing, open_client, source_folders


def sync_day(cfg, date, client, archive):
    new = same = missing = 0
    for key, src in cfg["sources"].items():
        folders = source_folders(src, date)
        for name in expected_filenames(src, date):
            folder = next((f for f in folders if name in _listing(client, f)), None)
            if folder is None:
                missing += 1
                continue
            local = Path(archive) / folder / name
            if local.exists():
                rs = client.size(folder, name)
                if rs is None or rs == local.stat().st_size:
                    same += 1
                    continue
            if client.download(folder, name, local):
                new += 1
    print(f"  {date}: {new} downloaded, {same} already in the archive, {missing} not on the NAS (MS-711 night hours are normal)")
    return new


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--archive", required=True)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--start", default="")
    ap.add_argument("--end", default="")
    a = ap.parse_args()
    cfg = load_config()
    end = parse_date(a.end)
    start = dt.date.fromisoformat(a.start) if a.start else end - dt.timedelta(days=a.days - 1)
    print(f"Sync NAS -> {a.archive}  ({start} → {end}, read-only on the NAS)")
    with open_client(cfg, None) as client:
        for i in range((end - start).days + 1):
            sync_day(cfg, start + dt.timedelta(days=i), client, a.archive)


if __name__ == "__main__":
    main()

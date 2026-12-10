#!/usr/bin/env bash
# Alternative to GitHub Actions: run on a PC inside the network (cron).
#   17 5 * * *  FTP_HOST=... FTP_USER=... FTP_PASS=... FTP_PROTOCOL=ftps /path/run_daily.sh >> /path/logs/daily.log 2>&1
# or, with a local/mounted copy of the NAS folders:
#   LOCAL_DIR=/mnt/nas/solar /path/run_daily.sh
set -euo pipefail
cd "$(dirname "$0")"
# roof logbook (read-only): set LOGBOOK_URL, or logbook.local_path in config.json
python3 logbook.py || true
if [ -n "${LOCAL_DIR:-}" ]; then
  python3 backfill.py --days 7 --local-dir "$LOCAL_DIR"
else
  python3 backfill.py --days 7
fi

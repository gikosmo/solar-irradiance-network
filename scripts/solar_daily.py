r"""
solar_daily.py  -  Patras radiometric station: NAS (read-only) -> QC -> dashboard -> GitHub Pages

Runs ONCE A DAY on a PC INSIDE the University of Patras network (Windows Task Scheduler).
  1. Reads the roof logbook (SharePoint view-only link) -> maintenance lines.
  2. Mirrors new solar files from the NAS into the local archive ARCHIVE_DIR
     (D:\Solar_radiation_monitoring), same folders as on the NAS, skipping files already there
     - READ ONLY: the FTP code can only LIST and DOWNLOAD; STOR / DELE / RENAME / MKD are
     blocked before they are sent. Use the NAS account that has read-only rights.
  3. Runs the QC on the last 7 days from the archive (BSRN / IEA PVPS tests, instrument
     checks) and rebuilds the dashboard data.
  4. Commits site/data and pushes it to GitHub -> the public dashboard updates.
  If the NAS or the logbook is unreachable, the run logs it and the next day catches up
  (the last 7 days are always re-checked).

Settings: settings_local.json next to this repository's config.json (NOT in git),
or environment variables with the same names. Passwords never go in this file.

Requirements:  pip install -r requirements.txt     (pandas numpy pvlib paramiko openpyxl)
Run:           python scripts\solar_daily.py            (Task Scheduler: every day 07:30)
               python scripts\solar_daily.py --start 2026-01-01 --no-sync
                                                          (one-time history fill from the archive)
"""
import argparse
import datetime as dt
import json
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "scripts"
SETTINGS_FILE = ROOT / "settings_local.json"

# ============================ SETTINGS (defaults) ============================
DEFAULTS = {
    "FTP_HOST": "",                 # NAS address
    "FTP_PORT": "21",
    "FTP_USER": "",                 # READ-ONLY account
    "FTP_PASS": "",                 # better: set it as a Windows environment variable
    "FTP_PROTOCOL": "ftp",          # ftp | ftps | sftp
    "FTP_PASSIVE": "0",             # 0 = active mode (as the THERMI / seismic scripts), 1 = passive
    "FTP_BASE_DIR": "",             # NAS folder that contains solar/ suntracker/ eko-ms711/ eko-ms711-dni/
    "ARCHIVE_DIR": r"D:\Solar_radiation_monitoring",    # local archive: solar\ suntracker\ eko-ms711\ eko-ms711-dni\
    "LOGBOOK_URL": "",              # SharePoint view-only link of LapUP_Roof_LogBook.xlsx
    "LOGBOOK_FILE": "",             # the logbook as synced by OneDrive on this PC (preferred)
    "SODA_EMAIL": "",               # e-mail of the free SoDa account -> CAMS McClear clear-sky download
    "GIT_PUSH": "1",                # 1 = push the results to GitHub after each run
    "LOG_DIR": r"D:\Solar_radiation_monitoring\_qc_logs",
}
# ============================================================================


def settings():
    s = dict(DEFAULTS)
    if SETTINGS_FILE.exists():
        s.update({k: str(v) for k, v in json.load(open(SETTINGS_FILE, encoding="utf-8")).items()})
    for k in s:                                   # environment variables override the file
        if os.environ.get(k):
            s[k] = os.environ[k]
    return s


def log(msg, fh=None):
    line = f"{dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M:%S}Z  {msg}"
    print(line, flush=True)
    if fh:
        fh.write(line + "\n")
        fh.flush()


def run(cmd, env, fh):
    log("$ " + " ".join(str(c) for c in cmd), fh)
    p = subprocess.run(cmd, cwd=SCRIPTS, env=env, capture_output=True, text=True)
    for line in (p.stdout + p.stderr).splitlines():
        log("  " + line, fh)
    return p.returncode


def git(args, fh):
    return run(["git", "-C", str(ROOT)] + args, os.environ.copy(), fh)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="", help="first day to (re)process, e.g. 2026-01-01")
    ap.add_argument("--end", default="", help="last day (default: yesterday)")
    ap.add_argument("--no-sync", action="store_true", help="don't contact the NAS, only use what is in the archive")
    ap.add_argument("--no-push", action="store_true")
    a = ap.parse_args()

    s = settings()
    Path(s["LOG_DIR"]).mkdir(parents=True, exist_ok=True) if s["LOG_DIR"] else None
    fh = open(Path(s["LOG_DIR"]) / f"solar_daily_{dt.date.today():%Y%m}.log", "a", encoding="utf-8") if s["LOG_DIR"] else None
    env = os.environ.copy()
    env.update({k: v for k, v in s.items() if v != ""})
    py = sys.executable
    log(f"Solar QC daily run  (python {sys.version.split()[0]}, repo {ROOT})", fh)

    # 1. logbook (never stops the run)
    run([py, "logbook.py"], env, fh)

    rng = (["--start", a.start] if a.start else ["--days", "7"]) + (["--end", a.end] if a.end else [])

    # 2. NAS -> archive (read-only on the NAS)
    if not a.no_sync:
        if s["FTP_HOST"] and s["FTP_USER"] and s["FTP_PASS"]:
            if run([py, "sync_archive.py", "--archive", s["ARCHIVE_DIR"]] + rng, env, fh) != 0:
                log("NAS sync failed - continuing with what is already in the archive", fh)
        else:
            log("FTP_HOST / FTP_USER / FTP_PASS not set - skipping the NAS sync, using the archive only", fh)

    # 2b. CAMS McClear clear-sky (SoDa; never stops the run, days < 2 days old come later)
    run([py, "mcclear.py"] + rng, env, fh)

    # 3. QC from the archive + 7-day views + long-term
    rc = run([py, "backfill.py", "--local-dir", s["ARCHIVE_DIR"], "--refresh"] + rng, env, fh)
    if rc != 0:
        log(f"backfill ended with code {rc} - results so far are kept, will retry tomorrow", fh)

    # 4. publish
    if s["GIT_PUSH"] == "1" and not a.no_push:
        git(["add", "-A"], fh)   # results + any change to the page or code (.gitignore keeps raw data, settings, logs out)
        if git(["diff", "--cached", "--quiet"], fh) == 0:
            log("No dashboard changes to publish.", fh)
        else:
            git(["commit", "-m", f"Daily QC data {dt.date.today().isoformat()}"], fh)
            git(["pull", "--rebase", "--autostash"], fh)
            if git(["push"], fh) != 0:
                log("git push failed - will be pushed with the next run", fh)
    log("Done.", fh)
    return 0


if __name__ == "__main__":
    sys.exit(main())

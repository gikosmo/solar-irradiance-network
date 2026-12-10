# Patras radiometric station — solar irradiance instrument QC

Daily and 7-day health monitoring of the University of Patras solar radiation
station, built like the PM network dashboards (`patras-pm-network`): a GitHub
Action fetches yesterday's files, runs the QC, commits the **results only**, and
publishes a static dashboard on GitHub Pages.

The goal is operational: **tell the operator which instrument needs cleaning,
re-levelling, tracker alignment or repair** — not just flag bad data.

## Instruments

| ID | Instrument | Folder / column | Checked against |
|---|---|---|---|
| `GHI` | Global pyranometer (Kipp & Zonen, model to confirm) | `pyranometers/GHI_Avg` | DNI·cosZ + DHI (3-component closure) |
| `DNI_MS57` | EKO MS-57 pyrheliometer on STR tracker | `suntracker/DNI_MS57_Avg` (10 s → 1 min) | (GHI − DHI)/cosZ |
| `DHI_MS80` | EKO MS-80 under MD-81 shading ball | `suntracker/DHI_MS80_Avg` | GHI − DNI·cosZ |
| `DHI_RING` | Shaded pyranometer on the pyranometer stand | `pyranometers/DHI_Avg` | DHI MS-80 |
| `DIRECT_SS` | Direct / sunshine sensor | `pyranometers/Irrad_Direct_Avg` | DNI MS-57 |
| `GTI`, `GTISW` | Tilted pyranometers | `pyranometers/GTI_Avg`, `GTISW_Avg` | Perez transposition of tracker data — **disabled** (`"enabled": false`; not part of BSRN / IEA PVPS T16) |
| `EKO_GLOBAL` | EKO MS-711N spectroradiometer, global | `eko_global/*.CSV` (hourly, 300–1100 nm) | SPECTRL2 band fraction × (DNI·cosZ + DHI) |
| `EKO_DNI` | EKO MS-711N-DNI spectroradiometer | `eko_dni/*.CSV` | SPECTRL2 band fraction × DNI MS-57 |

Tilt/azimuth of the tilted sensors and the site coordinates were estimated from
the data — **edit `config.json` with the real values**.

## What is checked

**Station level (every minute, BSRN + IEA PVPS Task 16)**
- BSRN physically-possible and extremely-rare limits for GHI, DHI, DNI (Long & Dutton 2010, V2.0).
- BSRN comparison tests: closure |GHI/(DNI·cosZ+DHI) − 1| ≤ 8 % (SZA < 75°) / 15 % (75–93°); diffuse ratio < 1.05 / 1.10.
- K-tests of the IEA PVPS T16 harmonised procedure (Forstinger et al. 2021): Kn < Kt, Kn max, Kt < 1.35, K–Kt (shading-ball failure), and the tracker-off test.
- **Component regression** GHI = b₁·DNI·cosZ + b₂·DHI. A scale error in one instrument moves a specific coefficient: GHI low → both drop; DNI low → b₁ rises; DHI high → b₂ drops. This identifies *which* of the three reference instruments is wrong when the closure fails. A morning/afternoon version detects a mis-levelled GHI pyranometer.

**Per instrument (per day)**
- Ratio to its independent reference, compared with the instrument's own normal ratio (the *baseline*). Clear-sky minutes are used when available (most reliable); cloudy days use the whole-day ratio with wider tolerance.
- AM/PM asymmetry of that ratio on clear minutes → levelling, azimuth, tracker pointing, shading-ball alignment.
- Night offset (sun > 8° below horizon) → thermal offset, ventilation, wiring.
- % of daytime values outside BSRN limits, clock offset vs the reference logger (cross-correlation), data completeness, last record, logger battery, sensor temperature (MS-711 setpoint 25 °C).
- Root-cause attribution: knock-on flags caused by a faulty reference instrument are downgraded to INFO with an explanation.

**7-day trends** (clear-sky days only, so weather is not mistaken for dirt)
- Steady fall of the ratio → soiling → clean.
- Step back up → cleaning / maintenance event.
- Persistent flags, repeated missing days.

**Reference rule:** every comparison is shown as *X ÷ measured instrument* — the measured broadband radiometer of that component (GHI pyranometer, MS-57, MS-80, tilted pyranometer) is always the reference.

**Usability flag** (IEA PVPS T16, Forstinger et al. 2021 §2.9): a sun-up minute is usable if it passes every test with all three components available; usable stretches shorter than 60 min between flags are removed; a day with ≥ 30 % flagged minutes is excluded. Shown as % usable per day.

**Long-term tab**: 90-day date × time-of-day heat maps of GHI, DNI and the closure (DNI·cosZ + DHI) ÷ GHI − 1 with sunrise/sunset, daily deviation per instrument, usable % per day.

**Dashboard expert plots** (as in the IEA PVPS T16 visual inspection): closure deviation vs azimuth and vs zenith, K–Kt scatter, GHI morning vs afternoon at equal zenith, closure heat map (hour × day), spectrum at peak irradiance.

## Safety of the NAS data

- The NAS account is read-only, **and** `scripts/remote.py` only lists and downloads: every FTP command passes through an allow-list, so `STOR`, `DELE`, `RNFR`, `MKD`, `SITE`, … are refused before they are sent. For SFTP only list/stat/get are used.
- Credentials live only in GitHub encrypted secrets.
- Raw files go to `data/raw/` which is git-ignored: they are processed and discarded. Only QC results (and, unless `output.publish_timeseries` is `false`, 5-min curves for the charts) are published.

## Setup

1. **Secrets** (Repo → Settings → Secrets and variables → Actions):
   `FTP_HOST`, `FTP_USER`, `FTP_PASS`, `FTP_PROTOCOL` (`ftps` recommended, or `sftp` / `ftp`), optional `FTP_PORT`, `FTP_BASE_DIR` (folder that contains `solar/`, `suntracker/`, `eko-ms711/`, `eko-ms711-dni/`).
2. **Test**: Actions → *Test NAS connection* → Run. It logs in and lists the folders; nothing is downloaded.
3. **Pages**: Settings → Pages → Source: *GitHub Actions*.
4. **Run**: Actions → *Daily irradiance QC run* → Run workflow. Then it runs every day at 05:17 UTC. Dashboard: `https://gikosmo.github.io/solar-irradiance-network/`.

### Run locally
```bash
pip install -r requirements.txt
cd scripts
python backfill.py --days 7 --local-dir "C:/path/to/copy/of/nas"   # no FTP needed
python -m http.server 8000 --directory ../site
```

### Baseline (normal behaviour)
The baseline in `config.json` was learned from 11–18 Nov 2026. Re-learn it after
cleaning + re-levelling, a recalibration or replacing a sensor, using a period
you know was good:
```bash
python calibrate_baseline.py --start 2026-12-01 --end 2026-12-14
```
Two weeks with several clear days is the minimum; a month is better.

## References
- Long, C.N. & Dutton, E.G. (2010) *BSRN Global Network recommended QC tests, V2.0*.
- Long, C.N. & Shi, Y. (2008) An automated quality assessment and control algorithm for surface radiation measurements. *Open Atmos. Sci. J.* 2, 23–37.
- McArthur, L.J.B. (2005) *BSRN Operations Manual v2.1*, WCRP-121.
- Forstinger, A. et al. (2021) Expert quality control of solar radiation ground data sets. *ISES SWC 2021*, doi:10.18086/swc.2021.38.02 (code: github.com/AssessingSolar/solar_multiplot).
- IEA PVPS Task 16 (2023) *Worldwide benchmark of modelled solar irradiance data*, IEA-PVPS T16-05:2023.
- WMO (2018/2021) *Guide to Instruments and Methods of Observation* (WMO-No. 8), Vol. I ch. 7.
- Marzo, A. et al. (2021) Field quality control of spectral solar irradiance measurements by comparison with broadband measurements. *Sustainability* 13, 10585.
- García-Cabrera, R.D. et al. (2020) Aerosol retrievals from the EKO MS-711 spectral direct irradiance measurements. *AMT* 13, 2601–2621.
- Bird, R. & Riordan, C. (1984) Simple solar spectral model (SPECTRL2), NREL TR-215-2436.
- LeBaron, B.A., Michalsky, J.J. & Perez, R. (1990) A simple procedure for correcting shadowband data for all sky conditions. *Solar Energy* 44, 249–256.

## Roof logbook (maintenance markers)

`scripts/logbook.py` reads the shared **LapUP_Roof_LogBook.xlsx** and writes
`site/data/logbook.json`. The dashboard draws every logged action as a
**vertical dashed line** (C = cleaning, R = shadow-ring alignment, C+R = both,
F = fix/alignment, ! = issue) in the component figures, the instrument detail
charts, the 7-day and long-term deviation charts, and marks the day in the
closure heat map.

* **Read-only:** the script performs a single HTTP GET of a *view* link (or opens
  a local copy read-only). It cannot write, rename or delete the original.
* Add the link as the GitHub secret `LOGBOOK_URL` (OneDrive/SharePoint
  "Anyone with the link → can view", or a Google Sheets view link).
* Sheets used: `Cleaning` (all rows; refers only to the **stand DHI pyranometer with the shadow ring**, drawn on the diffuse figure) and `Suntracker-EKO` (rows with
  Location = LapUP roof). Names of the staff are shown on the lines (`logbook.show_names: true`; set false to hide them).
* If the download fails, the previous `logbook.json` is kept and the daily run continues.

## Running on the lab PC (recommended set-up)

The PC inside the university network does everything; GitHub only hosts the website.

```
NAS --(read-only FTP)--> D:\Solar_radiation_monitoring (archive, same folders as the NAS)
    --> scripts/solar_daily.py QC --(git push site/data)--> GitHub --> Pages
```
NAS / archive folders: `solar` (pyranometers), `suntracker`, `eko-ms711` (MS-711 global),
`eko-ms711-dni` (MS-711 DNI). `scripts/sync_archive.py` downloads only files that are missing
or have changed size.

1. `git clone` the repository on the PC, then `pip install -r requirements.txt`.
2. Copy `settings_local.example.json` to `settings_local.json` and fill in the NAS host,
   the **read-only** user, the folder and the logbook link. Put the password in the Windows
   environment variable `FTP_PASS` (not in the file). `settings_local.json` is never committed.
3. Test: `python scripts\test_connection.py` (lists the NAS folders only).
4. One-time history fill from the archive (no NAS needed):
   `python scripts\solar_daily.py --start 2026-01-01 --no-sync`
5. Task Scheduler → daily 07:30 → `run_solar_daily.bat`.

Files may sit in `instrument/`, `instrument/YYYY/` or `instrument/YYYY/MM/` — all are found.
`.github/workflows/pages.yml` publishes every push; `cloud_daily_optional.yml` is a manual
fallback that runs the QC in GitHub's cloud if the NAS is ever reachable from the internet.

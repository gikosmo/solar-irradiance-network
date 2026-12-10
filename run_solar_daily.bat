@echo off
REM Daily solar QC run - started by Windows Task Scheduler (task "Solar QC daily").
REM Reads the logbook link, downloads new data from the NAS (read-only), runs the QC
REM and updates the dashboard. Log: D:\solar-irradiance-network\logs\
cd /d "%~dp0"
set PYTHONUTF8=1
python scripts\solar_daily.py %*

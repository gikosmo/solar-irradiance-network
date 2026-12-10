@echo off
REM Double-click once: creates the Windows task that runs the solar QC every day at 04:00 local time.
REM Runs while this user is logged in. To change the time, edit 04:00 below and run again.
set TASK=Solar QC daily
schtasks /Create /TN "%TASK%" /TR "\"%~dp0run_solar_daily.bat\"" /SC DAILY /ST 04:00 /F
if errorlevel 1 (
  echo.
  echo Could not create the task. Send a screenshot of this window to Claude.
) else (
  echo.
  echo OK - "%TASK%" will run every day at 04:00.
  echo To check it: open Task Scheduler and look for "%TASK%".
  echo To remove it: schtasks /Delete /TN "%TASK%" /F
)
echo.
pause

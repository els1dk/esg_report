@echo off
REM ============================================================
REM  Installs the ESG pipeline worker as a background task:
REM   - starts automatically when you log in to Windows
REM   - a watchdog re-starts it every 15 minutes if it ever stopped
REM     (only one worker can run at a time, extra starts exit at once)
REM  No window is shown. Progress: the Batch pipeline page of the platform,
REM  or "python pipeline_worker.py status". Log: fetch_work\pipeline_worker.log
REM ============================================================
cd /d "%~dp0"
if not exist ".venv\Scripts\pythonw.exe" (
  echo ERROR: .venv\Scripts\pythonw.exe not found in %~dp0
  echo Create the virtual environment first ^(the one run_extraction.bat uses^).
  pause
  exit /b 1
)
set "PYW=%~dp0.venv\Scripts\pythonw.exe"
set "WORKER=%~dp0pipeline_worker.py"
schtasks /Create /F /SC ONLOGON /TN "ESG Pipeline Worker" /TR "\"%PYW%\" \"%WORKER%\" run --auto" >nul
if errorlevel 1 goto :failed
schtasks /Create /F /SC MINUTE /MO 15 /TN "ESG Pipeline Worker (watchdog)" /TR "\"%PYW%\" \"%WORKER%\" run --auto" >nul
if errorlevel 1 goto :failed
"%~dp0.venv\Scripts\python.exe" "%WORKER%" resume >nul
schtasks /Run /TN "ESG Pipeline Worker" >nul
echo.
echo Installed and started. The worker now runs in the background and after every login.
echo Tip: Windows Settings ^> System ^> Power: set "When plugged in, put my device to sleep" to Never
echo      (the worker also asks Windows not to sleep while it has work).
pause
exit /b 0
:failed
echo ERROR: could not create the scheduled task (see the message above).
pause
exit /b 1

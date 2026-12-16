@echo off
REM Removes the background tasks and asks a running worker to stop (finished work is kept).
cd /d "%~dp0"
schtasks /Delete /F /TN "ESG Pipeline Worker (watchdog)" >nul 2>nul
schtasks /Delete /F /TN "ESG Pipeline Worker" >nul 2>nul
call .venv\Scripts\activate.bat
python pipeline_worker.py stop
echo Background tasks removed. The worker stops after its current step.
pause

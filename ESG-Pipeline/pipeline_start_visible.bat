@echo off
REM Runs the pipeline worker in this window (useful to watch it the first time).
REM Close the window or press Ctrl+C to stop; it resumes where it stopped next time.
cd /d "%~dp0"
call .venv\Scripts\activate.bat
python pipeline_worker.py run
pause

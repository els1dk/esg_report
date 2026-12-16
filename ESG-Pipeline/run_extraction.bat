@echo off
cd /d "%~dp0"
call .venv\Scripts\activate.bat
echo Running ESG extraction (resumes where it stopped)...
python extract.py
echo.
echo Extraction finished. You can close this window.
pause

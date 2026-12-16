@echo off
REM ONE TIME ONLY: registers everything done before (archive_links.xlsx, the fetch journal and all
REM extracted checkpoints) in the pipeline database, so those companies and PDFs are never repeated.
REM Takes a few minutes (it fingerprints older PDFs). Safe to run again.
cd /d "%~dp0"
call .venv\Scripts\activate.bat
python pipeline_worker.py bootstrap
python pipeline_worker.py status
pause

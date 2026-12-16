@echo off
REM ============================================================
REM  Switch Agent 2 (extraction) to Google Gemini - free API key:
REM  https://aistudio.google.com/apikey
REM  PDFs already extracted with GPT-4.1 stay valid and are NOT redone.
REM ============================================================
cd /d "%~dp0"
call .venv\Scripts\activate.bat
echo Installing the Gemini library into .venv ...
python -m pip install -q --disable-pip-version-check google-genai
if errorlevel 1 (
  echo ERROR: could not install google-genai - check the internet connection.
  pause
  exit /b 1
)
echo.>> .env
findstr /b /c:"EXTRACT_PROVIDER=" .env >nul || echo EXTRACT_PROVIDER=gemini>> .env
findstr /b /c:"GEMINI_API_KEY=" .env >nul || echo GEMINI_API_KEY=PASTE_YOUR_KEY_HERE>> .env
findstr /b /c:"GEMINI_MODEL=" .env >nul || echo GEMINI_MODEL=gemini-3.5-flash-lite>> .env
findstr /b /c:"GEMINI_RPM=" .env >nul || echo GEMINI_RPM=10>> .env
echo.
echo Notepad opens now:
echo   1. paste your Gemini key after GEMINI_API_KEY=
echo   2. make sure the line says EXTRACT_PROVIDER=gemini
echo   3. save and close Notepad
notepad .env
echo.
echo Done. Recommended next: pipeline_gemini_model_test.bat (checks accuracy on 15 PDFs).
echo If the worker is already running: press Stop, then Start, on the Batch Pipeline page.
pause

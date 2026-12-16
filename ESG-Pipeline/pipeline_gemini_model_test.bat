@echo off
REM Re-extracts 15 PDFs that GPT-4.1 already did, with two Gemini models, and scores all three
REM against the validated database (outputs\Validated_Database*.xlsx). Saves nothing else.
REM Uses 30 free Gemini requests. Result: outputs\model_test_<date>.xlsx
cd /d "%~dp0"
call .venv\Scripts\activate.bat
python pipeline_worker.py model-test --models gemini-3.8-flash gemini-3.5-flash-lite --sample 15
pause

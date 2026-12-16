# Automated ESG pipeline (Agent 1 + Agent 2 in the background)

```
company list (Excel) ─► SQLite registry ─► Agent 1 fetch_reports.py ─► Agent 2 extract.py ─► final Excel
                         (skips anything                  (same prompt + model, same checkpoints)
                          done before)
```

* **No repeated work.** Every company (normalised name: "A2A S.p.A." = "A2A SpA") and every PDF (SHA-256)
  is stored in `fetch_work/pipeline.sqlite`. Uploading a company that is done is skipped; uploading it with a
  *new* archive link only crawls/extracts what is new.
* **Both agents run at the same time.** While Agent 1 crawls the next companies, Agent 2 already extracts
  the PDFs that were kept.
* **Runs in the background** (Windows Task Scheduler, no window), survives closing the browser, restarts
  after login, keeps the PC awake while it has work, and resumes after any stop or crash.
* **Out of OpenAI credits** = pause + automatic retry every 15 min. Nothing is marked failed any more
  (in the last run 761 of the 793 "failed reports" were really "credit balance exhausted").

## One-time setup

1. Copy these files into `C:\Users\User\Desktop\Esg` (already done if you see this file there).
2. Double-click **`pipeline_first_time_setup.bat`** - registers everything done so far
   (archive_links.xlsx, the fetch journal and the 1,670 extracted checkpoints) so it is never repeated.
3. Double-click **`pipeline_install_background.bat`** - the worker now runs in the background.
4. Platform: copy `platform_pages\2_Batch_Pipeline.py` into the platform's `pages\` folder (create it next to
   `app.py`) and add this line to the platform's `.env`:
   `ESG_PIPELINE_DIR=C:\Users\User\Desktop\Esg`
   Start the platform as usual (`run_app.bat`) → page **Batch Pipeline** in the sidebar.

## Daily use

* Platform → **Batch Pipeline → Add companies**: upload the Excel (columns `company`, `archive_url`,
  optional `direct_pdf_links`, `notes`; every sheet is read). You see immediately how many are new,
  done before (skipped), duplicates, or without a link.
* **Progress** tab: live progress bars for both agents, PDFs/hour, time left, what is running now, log,
  failures (+ "Retry everything that failed").
* **Results & accuracy**: one Excel with *Final data* (one value per company/year/metric, units standardised,
  Validated_Database layout), *Review queue*, *All candidates*, *Companies*, *PDF problems*. Upload a validated
  file to measure accuracy after any change.

Without the platform: `python pipeline_worker.py import list.xlsx`, `... status`, `... pause|resume|stop`,
`... retry-failed`, `python pipeline_results.py export`.

## Using Gemini (free) instead of OpenAI for Agent 2

1. Free key: <https://aistudio.google.com/apikey>
2. Double-click **`pipeline_use_gemini.bat`** - installs the library and opens `.env`: paste the key after
   `GEMINI_API_KEY=` and check `EXTRACT_PROVIDER=gemini`. (Switch back any time with `EXTRACT_PROVIDER=openai`.)
3. Double-click **`pipeline_gemini_model_test.bat`** - re-extracts 15 PDFs GPT-4.1 already did, with
   `gemini-3.5-flash-lite` and `gemini-3.8-flash`, and scores all three against the validated database on the
   same PDFs. Put the more accurate Gemini model in `GEMINI_MODEL=` in `.env`.
4. Start the worker as usual.

* The 1,670 PDFs done by GPT-4.1 stay valid; only the waiting PDFs go to Gemini. The final Excel has an
  *Extracted by* column, and the accuracy check can be limited to one model.
* Free-tier limits are per Google project and change - see AI Studio. Set `GEMINI_RPM=` to your
  requests-per-minute limit (calls are spaced out automatically). When the **daily** limit is reached the
  worker pauses and continues by itself after the reset (midnight US Pacific, about 09:00 in Albania).
* Free-tier prompts may be used by Google to improve its products - fine for public reports, not for
  confidential files.

## Speed settings (Batch Pipeline → Speed settings)

| Setting | Default | Notes |
|---|---|---|
| Companies crawled in parallel | 10 (was 5) | per-website delay is kept, so this is polite |
| PDFs extracted in parallel | 4 (was 2) | raise while the log shows no `429` rate-limit retries |
| Companies per fetch round | 25 | |

Measured on your last runs: Agent 1 ≈ 34 companies/hour with 5 workers; ~6.9 kept PDFs per company;
Agent 2 ≈ 260 PDFs/hour with 2 workers. 1,000 companies ≈ 6,900 PDFs ≈ 1–1.5 days of background work.

## Files

| File | Purpose |
|---|---|
| `pipeline_worker.py` | the background worker (both agents) |
| `pipeline_db.py` | SQLite registry, Excel import and de-duplication |
| `pipeline_results.py` | final table, unit standardisation, review flags, Excel export, accuracy benchmark |
| `extract.py` | unchanged prompt/model; now importable, stops on exhausted credits, rebuilds its Excel every 5 min instead of after every PDF. `run_extraction.bat` still works. Old version: `extract_before_pipeline.py` |
| `fetch_work/pipeline_worker.log` | worker log; `pipeline_fetch_output.log` = output of fetch_reports.py |

Note: when the worker runs Agent 1, `fetch_summary.json` / `company_coverage.csv` describe the latest
round of companies only - the full status is in the database (Companies tab).

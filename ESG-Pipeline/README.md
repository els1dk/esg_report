# ESG Extraction Agent

**Automated ESG data pipeline:** upload a list of companies, and the pipeline finds their sustainability and annual reports, reads them with AI, and delivers one checked Excel file with the ESG values.

*Elsa Shyti · Final internship project · ConsciESG · September – November 2026*

```
Company list (Excel)
      │
      ▼
SQLite registry ── skips every company and PDF already done
      │
      ├──► Agent 1 · fetch_reports.py ── finds, downloads and screens report PDFs (no AI, free)
      │
      ├──► Agent 2 · extract.py ──────── AI (OpenAI GPT-4.1 or Google Gemini) extracts 17 ESG metrics
      │
      ▼
pipeline_results.py ── one value per company / year / metric, units standardised, review flags
      │
      ▼
Final Excel + live dashboard
```

---

## Goal of this pipeline

ConsciESG needs ESG data for **300–1,000 companies per week**. Doing this by hand means finding every report, reading 100+ pages and typing the values into a spreadsheet, which takes hours per company. This pipeline does the whole job automatically:

- **find** each company's sustainability and annual reports on its website;
- **extract** the 17 ConsciESG metrics from them with AI, for every year from 2018 to 2025;
- **check** the values and decide which one is final;
- **deliver** one Excel file in the same layout as ConsciESG's validated database, with the uncertain values flagged for a human to review.

It has to stay **accurate** (every change is measured against hand-validated data), **cheap** (no company or PDF is ever processed twice) and **hands-off** (it runs in the background and recovers from crashes, restarts and empty AI credits).

---

## How it works, step by step

### 1. Upload the company list → `pipeline_db.py`
You upload an Excel or CSV file with two columns: `company` (the name) and `archive_url` (the page where the company publishes its reports). The pipeline then:
- normalises each name (so "Adidas AG" and "adidas" count as the same company) and saves it in the SQLite database `fetch_work/pipeline.sqlite`;
- **skips** companies that are already done, and processes only the **new** PDFs when a company gets a new link;
- marks companies without a link as *needs URL*.

### 2. Agent 1 finds the reports → `fetch_reports.py` (no AI, free)
For each company, Agent 1:
1. opens the reports page (a real Chromium browser is used for websites built with JavaScript) and collects every PDF link;
2. downloads each PDF and computes a **SHA-256 fingerprint**, so the same file found under two links is kept only once;
3. **screens** the PDF and keeps it only if it names the company, contains ESG terms (emissions, water, waste, diversity…) and covers a year from 2018 to 2025;
4. writes each decision to a journal (`fetch_work/fetch_log.jsonl`). The worker reads it live, so every kept PDF goes to Agent 2 straight away.

### 3. Agent 2 extracts the metrics → `extract.py` (AI)
For each kept PDF:
1. the PDF is sent to the AI model, either **OpenAI GPT-4.1** or **Google Gemini**, chosen in `.env`;
2. a fixed prompt describes the 17 metrics and their rules (for example: separate every year, ignore targets and forecasts, keep Scope 2 market- and location-based apart);
3. the model must answer in a **strict JSON schema**: for every metric and year it gives the value, unit, source page, confidence (high/medium/low) and notes, for example when it calculated a value itself;
4. the answer is saved as a checkpoint, so a finished PDF is never sent to the AI again, even after switching model.

### 4. Both agents run at the same time → `pipeline_worker.py`
The background worker runs Agent 1 (10 companies in parallel) and Agent 2 (4 PDFs in parallel) **simultaneously**, so extraction starts while reports are still being found. It:
- **resumes** where it stopped after a crash, a restart or Ctrl+C;
- keeps Windows awake while working, and only one worker can run at a time;
- **pauses** instead of failing when OpenAI credits or the Gemini daily quota run out, then retries every 15 minutes;
- can be paused, resumed or stopped from the dashboard or the command line.

### 5. One final value per metric → `pipeline_results.py`
A company usually publishes several reports that repeat the same numbers, sometimes with corrections. For each company, year and metric:
1. **the newest report wins** (later reports contain restated, corrected figures);
2. values the AI **calculated** itself are ranked below values written in the report;
3. units are **standardised** to t CO₂e, t, m³ and % (for example kt → t, megalitres → m³, "thousand" multipliers resolved);
4. a value is **flagged for review** when other reports give a different value, the AI calculated it, the unit was unclear, the confidence is low or the Scope 2 method is not specified.

These rules raised accuracy from 66% to **80%** on 1,701 hand-validated values.

### 6. Results and dashboard → `platform_pages/2_Batch_Pipeline.py`
The Streamlit dashboard lets you upload the company list, follow **live progress bars** for both agents (with speed and time left), see failures, build the final Excel and run the accuracy check against a validated file.

---

## What it does

| | |
|---|---|
| **Finds the reports** | Crawls each company's report pages (with a browser for JavaScript sites) and keeps a PDF only if it names the company, contains ESG content and covers 2018–2025. Duplicate files are detected by fingerprint (SHA-256). |
| **Extracts 17 ESG metrics** | Scope 1/2/3 emissions, waste diverted, water discharge and consumption, maternity/paternity leave, women on board/in leadership/in management, women-to-men pay ratios, supplier forced/child labour violations – every year separately, with source page and confidence. Targets and forecasts are ignored. |
| **Checks the result** | When several reports give a value for the same year, the newest report wins; values the AI calculated itself come last. Units are standardised (t CO2e, t, m³, %). Uncertain values are flagged for review. |
| **Never repeats work** | Every company and PDF is remembered in `fetch_work/pipeline.sqlite`. Uploading the same list again costs nothing; a new report link processes only the new PDFs. |
| **Runs on its own** | Both agents run at the same time in a background worker that resumes after any stop, keeps the PC awake while working, and pauses (instead of failing) when the AI credits or the daily quota run out. |
| **Live dashboard** | Upload the Excel, follow the progress bars, see failures, build the final Excel and measure accuracy. |

### Measured results

Compared with 1,701 hand-validated values for 77 companies (`Validated_Database_New300`):

| | Before (raw AI output) | After (pipeline) |
|---|---|---|
| Correct when a value was found | 65.6% | **79.9%** |
| Correct out of all validated values | 55.1% | **67.1%** |

- 84% of the validated values were found.
- Unflagged values are 87% correct and flagged ones 64%, so reviewers only need to check the flagged rows (about 44%).
- On the 300-company list, Agent 1 screened 36,195 links and kept 2,060 report PDFs (about 6.9 per company).

---

## Quick start (VS Code)

1. Install **Python 3.11+** (tick *Add python.exe to PATH*) and **VS Code** with the **Python** extension.
2. Open this folder in VS Code. Press `Ctrl+Shift+P` → **Python: Create Environment** → **Venv** → tick `requirements.txt`.
   Or in a terminal:
   ```
   python -m venv .venv
   .venv\Scripts\python -m pip install -r requirements.txt
   .venv\Scripts\python -m playwright install chromium      (optional: browser for JavaScript sites)
   ```
3. Copy `.env.example` to `.env` and add your key (see [AI provider](#ai-provider)). Never commit `.env`.
4. **First time on this computer only** (registers the work already done, so it is never repeated):
   ```
   .venv\Scripts\python pipeline_worker.py bootstrap
   ```
5. Start the dashboard: **Run and Debug** (`Ctrl+Shift+D`) → **1. Dashboard** → `F5`, or
   ```
   .venv\Scripts\python -m streamlit run platform_pages/2_Batch_Pipeline.py
   ```
   It opens at <http://localhost:8501>.

## Daily use

1. **Add companies** tab → upload an Excel/CSV with the columns `company` and `archive_url` (the company's reports page). `direct_pdf_links` and `notes` are optional; every sheet is read. Keep your company lists on your own computer: they are not uploaded to GitHub.
2. The worker starts by itself. Follow it in the **Progress** tab.
3. **Results & accuracy** → **Build the Excel file** → download (also saved in `outputs/`).
4. Upload a hand-validated file in the same tab to measure accuracy after any change of prompt or model.

The Excel file has the sheets **Final data** (same layout as the validated database), **Review queue**, **All candidates**, **Companies** and **PDF problems**.

### Command line

| Command | What it does |
|---|---|
| `python pipeline_worker.py run` | start the worker (Ctrl+C stops it; it resumes next time) |
| `python pipeline_worker.py import my_list.xlsx` | add a company list |
| `python pipeline_worker.py status` | progress in the terminal |
| `python pipeline_worker.py pause` / `resume` / `stop` | control a running worker |
| `python pipeline_worker.py retry-failed` | try failed PDFs and companies again |
| `python pipeline_worker.py model-test --models gemini-3.8-flash --sample 15` | compare a Gemini model with GPT-4.1 on the same PDFs |
| `python pipeline_results.py export` | write the final Excel |
| `python fetch_reports.py --help` | run Agent 1 on its own |
| `python extract.py` | run Agent 2 on its own (all PDFs in `reports/`) |

### Windows shortcuts (double-click)

| File | Purpose |
|---|---|
| `pipeline_first_time_setup.bat` | the one-time bootstrap (step 4 above) |
| `pipeline_start_visible.bat` | run the worker in a visible window |
| `pipeline_install_background.bat` | run the worker in the background at every login (Task Scheduler + 15-minute watchdog) |
| `pipeline_uninstall_background.bat` | remove the background task |
| `pipeline_use_gemini.bat` | install the Gemini library and open `.env` |
| `pipeline_gemini_model_test.bat` | accuracy test of Gemini against GPT-4.1 |
| `run_extraction.bat` | run Agent 2 alone (old workflow) |

---

## AI provider

Set in `.env` (see `.env.example`):

```
EXTRACT_PROVIDER=openai        # or gemini
OPENAI_API_KEY=...             # https://platform.openai.com/api-keys
GEMINI_API_KEY=...             # https://aistudio.google.com/apikey
GEMINI_MODEL=gemini-3.8-flash
GEMINI_RPM=10                  # requests per minute allowed by your Gemini project
```

- PDFs already extracted with one model stay valid when you switch – nothing is redone.
- The final Excel has an *Extracted by* column; the accuracy check can be limited to one model.
- When the credits (OpenAI) or the daily limit (Gemini free tier) run out, the worker pauses and retries every 15 minutes. Nothing is marked as failed.

**Speed and cost (measured / estimated):** Agent 1 ≈ 34 companies/hour with 5 workers (default now 10) and costs nothing. Agent 2 with GPT-4.1 ≈ 260 PDFs/hour with 2 workers (default now 4) and roughly $0.15–0.25 per PDF, i.e. about $300–500 for 300 companies – check the exact cost per PDF on the OpenAI usage page.

---

## Project structure

| Path | Purpose |
|---|---|
| `fetch_reports.py` | Agent 1 – finds, downloads and screens report PDFs |
| `extract.py` | Agent 2 – AI extraction of the 17 ConsciESG metrics (OpenAI or Gemini) |
| `pipeline_worker.py` | background worker that runs both agents, resumable |
| `pipeline_db.py` | SQLite registry, Excel import, de-duplication, progress |
| `pipeline_results.py` | final table, unit standardisation, review flags, Excel export, accuracy benchmark |
| `platform_pages/2_Batch_Pipeline.py` | Streamlit dashboard (also a page of the ESG Report Intelligence app) |
| `PIPELINE_README.md` | short operating guide |
| `.vscode/launch.json` | VS Code Run and Debug buttons (1. Dashboard, 2. Worker, …) |

Created automatically and **not** in Git (see `.gitignore`):

| Folder | Contents |
|---|---|
| `reports/` | PDFs kept by Agent 1 |
| `fetch_work/` | crawl journal, `pipeline.sqlite`, logs (`pipeline_worker.log`, `pipeline_fetch_output.log`) |
| `outputs/` | extraction checkpoints and exported Excel files |
| `.env`, `.venv/` | API keys and the Python environment |
| `archive_links.xlsx` | your company list (kept private) |

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `OPENAI_API_KEY was not found` | The file must be called exactly `.env` and contain the key (or set `EXTRACT_PROVIDER=gemini`). |
| Worker stays *Not running* | Read the last lines of `fetch_work/pipeline_worker.log`. |
| *Paused – credits exhausted* | Add OpenAI credits; it continues by itself within 15 minutes. |
| Gemini *503 high demand* | Google is busy; the worker waits and retries. |
| Company shows *needs URL* | Add its report page in `archive_url` and upload the row again. |
| *Another pipeline worker is already running* | One is already working in the background – nothing to do. |

## Next steps

- OpenAI **Batch API** – same model and prompt at about half the price.
- Send only the **relevant pages** to the AI – faster and cheaper, after a benchmark.
- A third agent that **finds missing report links**.
- A **review workflow** in the dashboard for flagged values.

Rule for every change: test it against the hand-validated data first and keep it only if accuracy stays the same or improves.

---

*Elsa Shyti – ConsciESG internship, September – November 2026.*

# ESG Report Intelligence

**Turning company sustainability reports into structured, verified ESG data with Generative AI.**

*Elsa Shyti · Final internship project · ConsciESG · September – November 2026*

---

## The problem

ConsciESG rates companies on their environmental, social and governance (ESG) performance. The numbers it needs, such as CO₂ emissions, water use, waste, women in leadership and pay gaps, are published in each company's sustainability and annual reports. Those reports are:

- **long**: a typical report has about 120 pages, and a company publishes several per year;
- **inconsistent**: every company uses its own layout, units, wording and reporting year;
- **hard to find**: they are spread across many different investor-relations websites.

Until now an analyst had to find every report, read it and type the values into a spreadsheet by hand. One company takes hours, so covering hundreds of companies per week is not possible manually.

## Goal

Build an AI system that **finds** the reports, **reads** them and **extracts** the ESG values automatically, at the scale of **300–1,000 companies per week**, without losing accuracy, and shows clearly which values a human still needs to check.

## Objectives

| # | Objective | How it is met |
|---|---|---|
| 1 | **Automate report collection** | Agent 1 crawls each company's report page and keeps only real ESG/annual reports from 2018–2025. |
| 2 | **Automate data extraction** | Agent 2 uses an AI model (OpenAI GPT-4.1 or Google Gemini) to extract 17 ConsciESG metrics per year, with source page and confidence. |
| 3 | **Keep accuracy high and measurable** | Every change is benchmarked against 1,701 hand-validated values. Accuracy rose from 66% to **80%**. |
| 4 | **Never do the same work twice** | A SQLite database remembers every company and PDF, so repeats cost no time and no AI credits. |
| 5 | **Run without supervision** | A background worker runs both agents at once, resumes after any stop and pauses when AI credits run out. |
| 6 | **Make it easy to use** | Upload an Excel file, follow live progress bars and download one checked Excel file. |
| 7 | **Support human review** | Uncertain values are flagged, so analysts check about 44% of values instead of 100%. |

---

## What is in this repository

| Folder | What it is |
|---|---|
| [`ESG-Pipeline/`](ESG-Pipeline/) | **Automated batch pipeline** for hundreds of companies at once. Upload a company list and get one checked Excel file. See its [README](ESG-Pipeline/README.md). |
| [`ESG-Report-Intelligence/`](ESG-Report-Intelligence/) | **Report analyzer app** (Streamlit) for one report in depth: metric extraction, evidence with the highlighted PDF page, rule checks, AI verification, analyst summary, Prompt Lab and history. |

The two tools work together. The pipeline handles **volume** (many companies, automatically), and the analyzer handles **depth** (one report, with evidence and verification). The pipeline's dashboard is also available as a page inside the analyzer app.

---

## How it works

```
 1. INPUT            Excel list of companies + link to each company's reports page
        │
        ▼
 2. REGISTRY         SQLite database: skips every company and PDF already processed
        │
        ▼
 3. AGENT 1          Finds report PDFs on the website, downloads them and keeps
    (find)           only ESG/annual reports of 2018–2025         (no AI, free)
        │
        ▼
 4. AGENT 2          AI reads each PDF and returns the 17 ESG metrics per year,
    (extract)        with page number, unit and confidence
        │
        ▼
 5. RESOLVE          One value per company / year / metric: newest report wins,
    & CHECK          units standardised, uncertain values flagged
        │
        ▼
 6. OUTPUT           Final Excel (same layout as ConsciESG's validated database)
                     + live dashboard + accuracy report
```

1. **Input.** The analyst uploads an Excel file with each company's name and the web page where it publishes its reports.
2. **Registry.** Each company and each PDF gets a fingerprint in a SQLite database. Anything already done is skipped, so uploading the same list twice costs nothing.
3. **Agent 1 (find).** The agent visits the reports page and collects the PDF links, using a real browser for JavaScript websites. It downloads each PDF and keeps it only if it names the company, contains ESG content and covers 2018–2025.
4. **Agent 2 (extract).** The AI reads each kept PDF and fills a strict data template with the 17 metrics for every year it reports. Targets and forecasts are ignored.
5. **Resolve and check.** Several reports often give a value for the same year, so the pipeline keeps the value from the newest report. Values the AI calculated itself are ranked last, and all units are converted to t CO₂e, t, m³ or %. Values that look uncertain are flagged for review.
6. **Output.** The result is one Excel file with the final data, a review queue and full traceability to the source PDF and page. The dashboard shows live progress and can measure accuracy against validated data.

**The 17 metrics:** Scope 1, 2 (market- and location-based) and 3 emissions · waste diverted · water discharge and consumption · maternity and paternity leave · women on the board, in leadership and in management · women-to-men pay ratios · supplier forced and child labour violations.

---

## Results

| | Before (raw AI output) | After (pipeline) |
|---|---|---|
| Correct when a value was found | 65.6% | **79.9%** |
| Correct out of all validated values | 55.1% | **67.1%** |

- The validation set has 1,701 hand-checked values for 77 companies, and 84% of them were found.
- Unflagged values are 87% correct, so reviewers only need to check the flagged ~44%.
- On a 300-company list, Agent 1 screened 36,195 links and kept 2,060 report PDFs.
- Speed: about 34 companies/hour for Agent 1 and about 260 PDFs/hour for Agent 2 (GPT-4.1), running at the same time.

---

## Quick start

```
cd ESG-Pipeline
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env          (then add your OpenAI or Gemini key)
.venv\Scripts\python -m streamlit run platform_pages/2_Batch_Pipeline.py
```

The full step-by-step guide is in [`ESG-Pipeline/README.md`](ESG-Pipeline/README.md).

API keys belong in `.env`, which is never committed. Company lists stay on your own computer.

---

## Tech stack

Python · Streamlit · SQLite · OpenAI GPT-4.1 / Google Gemini (structured outputs) · Playwright · PyMuPDF · pandas / openpyxl · Windows Task Scheduler

---

*Elsa Shyti · ConsciESG internship, September – November 2026*

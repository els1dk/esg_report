# ESG Report Intelligence

Generative-AI tools that turn company sustainability / ESG reports into structured, verified ESG data.

*Elsa Shyti · Final internship project · ConsciESG · September – November 2026*

| Folder | What it is |
|---|---|
| [`ESG-Pipeline/`](ESG-Pipeline/) | **Automated batch pipeline.** Upload a list of companies: Agent 1 finds their report PDFs, Agent 2 extracts 17 ESG metrics with AI (OpenAI or Gemini), and the pipeline delivers one checked Excel file. Runs in the background, never processes a company or PDF twice, live dashboard. See its [README](ESG-Pipeline/README.md). |
| [`ESG-Report-Intelligence/`](ESG-Report-Intelligence/) | **Report analyzer app** (Streamlit). Analyse one report in depth: metric extraction, evidence with the highlighted PDF page, rule checks and AI verification, analyst summary, Prompt Lab and history. |

### Results in short

- On 300 companies, Agent 1 screened 36,195 links and kept 2,060 report PDFs.
- Accuracy against 1,701 hand-validated values (77 companies) rose from **66% to 80%** correct with the pipeline's resolution and unit rules.
- Reviewers only need to check the flagged ~44% of values (unflagged values are 87% correct).

### Quick start

```
cd ESG-Pipeline
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
copy .env.example .env          (then add your OpenAI or Gemini key)
.venv\Scripts\python -m streamlit run platform_pages/2_Batch_Pipeline.py
```

API keys belong in `.env`, which is never committed.

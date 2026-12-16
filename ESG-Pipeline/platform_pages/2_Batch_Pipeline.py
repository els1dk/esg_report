"""
Batch pipeline page for ESG Report Intelligence.

Upload the company list (Excel/CSV) -> the background worker in the Esg folder
finds the report PDFs (fetch_reports.py), extracts them (extract.py) and
stores everything in SQLite. Companies finished before are skipped.
The worker keeps running when this browser tab is closed.

The page talks to the Esg folder through its SQLite file only; set the folder
with ESG_PIPELINE_DIR in .env. Without it, the folder above platform_pages/ is used,
so `streamlit run platform_pages/2_Batch_Pipeline.py` works straight from the Esg folder.
"""

from __future__ import annotations

import importlib
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import pandas as pd
import streamlit as st

st.set_page_config(page_title="Batch pipeline", page_icon="🏭", layout="wide")

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
except Exception:
    pass

_HERE_PARENT = Path(__file__).resolve().parents[1]   # works when this file sits in <Esg>/platform_pages
DEFAULT_DIR = os.environ.get("ESG_PIPELINE_DIR") or (
    str(_HERE_PARENT) if (_HERE_PARENT / "pipeline_db.py").exists() else r"C:\Users\User\Desktop\Esg")
STATE_LABEL = {
    "working": ("🟢", "Working"), "idle": ("🟢", "Idle - waiting for new companies"),
    "paused": ("🟡", "Paused"), "paused_no_credits": ("🟠", "Paused - OpenAI credits exhausted"),
    "stopping": ("🟡", "Stopping after the current step"), "stopped": ("⚪", "Not running"),
}
OUTCOME_LABEL = {
    "new": "New - queued", "already_done": "Done before - skipped", "already_queued": "Already in the queue",
    "requeued": "Re-queued (new links / re-run)", "duplicate_in_file": "Duplicate row in this file",
    "missing_url": "No archive link - needs URL",
}

# ------------------------------------------------------------------
# Connect to the Esg folder
# ------------------------------------------------------------------
with st.sidebar:
    st.header("Pipeline folder")
    esg_dir = Path(st.text_input("Esg folder (fetch_reports.py, extract.py)",
                                 st.session_state.get("esg_dir", DEFAULT_DIR)))
    st.session_state["esg_dir"] = str(esg_dir)

if not (esg_dir / "pipeline_db.py").exists():
    st.error(f"pipeline_db.py was not found in {esg_dir}. Set the correct folder in the sidebar "
             "(or ESG_PIPELINE_DIR in .env).")
    st.stop()

if str(esg_dir) not in sys.path:
    sys.path.insert(0, str(esg_dir))
pdb = importlib.import_module("pipeline_db")
results = importlib.import_module("pipeline_results")


@st.cache_resource
def get_con(path: str):
    return pdb.connect(Path(path) / "fetch_work" / "pipeline.sqlite")


con = get_con(str(esg_dir))


def worker_python() -> list[str]:
    venv = esg_dir / ".venv" / "Scripts"
    for exe in (venv / "pythonw.exe", venv / "python.exe", esg_dir / ".venv" / "bin" / "python"):
        if exe.exists():
            return [str(exe)]
    return [sys.executable]


def start_worker() -> None:
    pdb.set_control(con, "command", "run")
    pdb.set_control(con, "user_stopped", False)
    env = {**os.environ, "ESG_WORKER_LOG_TO_FILE": "1", "PYTHONIOENCODING": "utf-8"}
    flags = 0
    if os.name == "nt":
        flags = 0x00000008 | 0x00000200      # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(worker_python() + [str(esg_dir / "pipeline_worker.py"), "run"], cwd=esg_dir, env=env,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                     creationflags=flags, close_fds=True, start_new_session=os.name != "nt")


def fmt_hours(h):
    if h is None:
        return "-"
    if h == 0:
        return "Finished"
    if h < 1:
        return f"{h * 60:.0f} min"
    if h < 48:
        return f"{h:.1f} h"
    return f"{h / 24:.1f} days"


# ------------------------------------------------------------------
# Header + worker controls
# ------------------------------------------------------------------
st.title("🏭 Batch pipeline")
st.caption("Upload a company list → Agent 1 finds the report PDFs → Agent 2 extracts the ESG values. "
           "Every company and PDF is remembered in SQLite, so nothing is processed twice. "
           "The worker keeps running in the background when you close this page.")

snap = pdb.snapshot(con)
c1, c2, c3, c4, c5 = st.columns([3, 1, 1, 1, 1])


@st.fragment(run_every="3s")
def worker_status():
    """Refreshes on its own, so the status never shows an old state."""
    now = pdb.snapshot(con)
    icon, label = STATE_LABEL.get(now["state"] if now["worker_alive"] else "stopped", ("⚪", now["state"]))
    st.markdown(f"### {icon} Worker: {label}")
    active_model = pdb.get_control(con, "active_model")
    if active_model:
        st.caption(f"Agent 2 extracts with **{active_model}** (EXTRACT_PROVIDER / GEMINI_MODEL in the Esg .env; "
                   "restart the worker after changing it)")


with c1:
    worker_status()
if c2.button("▶ Start", disabled=snap["worker_alive"], width="stretch"):
    start_worker()
    with st.spinner("Starting the worker ..."):
        for _ in range(20):
            time.sleep(1)
            if pdb.snapshot(con)["worker_alive"]:
                break
    st.rerun()
if c3.button("⏸ Pause", disabled=not snap["worker_alive"] or snap["command"] == "pause", width="stretch"):
    pdb.set_control(con, "command", "pause")
    st.rerun()
if c4.button("⏵ Resume", disabled=snap["command"] != "pause", width="stretch"):
    pdb.set_control(con, "command", "run")
    st.rerun()
if c5.button("⏹ Stop", disabled=not snap["worker_alive"], width="stretch"):
    pdb.set_control(con, "command", "stop")
    pdb.set_control(con, "user_stopped", True)
    st.rerun()

with st.expander("⚙️ Speed settings (applied while running)"):
    settings = pdb.get_settings(con)
    s1, s2, s3 = st.columns(3)
    fw = s1.slider("Companies crawled in parallel (Agent 1)", 1, 20, int(settings["fetch_workers"]),
                   help="Requests to the same website are still spaced out, so more workers are safe.")
    ew = s2.slider("PDFs extracted in parallel (Agent 2)", 1, 16, int(settings["extract_workers"]),
                   help="Limited by your OpenAI rate limit (tokens per minute). If the log shows many "
                        "'temporary error ... 429' lines, lower this.")
    ch = s3.slider("Companies per fetch round", 5, 100, int(settings["fetch_chunk"]))
    browser = st.checkbox("Use the browser fallback for JavaScript archive pages", bool(settings["use_browser"]))
    if st.button("Save settings"):
        pdb.save_settings(con, {"fetch_workers": fw, "extract_workers": ew, "fetch_chunk": ch,
                                "use_browser": browser})
        st.success("Saved - the worker picks them up within a few seconds (fetch settings from the next round).")

tab_upload, tab_progress, tab_results, tab_companies = st.tabs(
    ["📤 Add companies", "📈 Progress", "📊 Results & accuracy", "🏢 Companies"])

# ------------------------------------------------------------------
# Upload
# ------------------------------------------------------------------
with tab_upload:
    st.subheader("Add a company list")
    st.write("Excel or CSV with a **company** column and an **archive_url** column (optional: "
             "**direct_pdf_links**, **notes**) - the same format as `archive_links.xlsx`. "
             "All sheets of the workbook are read.")
    files = st.file_uploader("Company list(s)", type=["xlsx", "xlsm", "csv"], accept_multiple_files=True)
    force = st.checkbox("Re-run companies that are already done (normally they are skipped)")
    if files:
        parsed = []
        for f in files:
            rows, problems = pdb.read_company_rows(f.getvalue(), f.name)
            for p in problems:
                st.warning(f"{f.name}: {p}")
            parsed.append((f.name, rows))
        total = sum(len(r) for _, r in parsed)
        known = {r["key"]: r["status"] for r in con.execute("SELECT key, status FROM companies")}
        keys = [pdb.company_key(r["company"]) for _, rows in parsed for r in rows]
        done_before = sum(1 for k in set(keys) if known.get(k) == pdb.DONE)
        p1, p2, p3 = st.columns(3)
        p1.metric("Rows read", total)
        p2.metric("Done before (will be skipped)", 0 if force else done_before)
        p3.metric("Different companies", len(set(keys)))
        if st.button(f"➕ Add {total} rows to the queue", type="primary"):
            for name, rows in parsed:
                outcome = pdb.import_companies(con, rows, name, force_rerun=force)
                st.session_state["last_import"] = outcome
            if not pdb.snapshot(con)["worker_alive"]:
                start_worker()
            st.rerun()
    last = st.session_state.get("last_import")
    if last:
        st.success(f"Batch #{last['batch_id']} added.")
        cols = st.columns(6)
        for col, key in zip(cols, OUTCOME_LABEL):
            col.metric(OUTCOME_LABEL[key], last[key])
        detail = pd.read_sql_query("SELECT company Company, outcome Outcome, detail 'Sheet!row' FROM batch_rows "
                                   "WHERE batch_id=?", con, params=(last["batch_id"],))
        detail["Outcome"] = detail["Outcome"].map(OUTCOME_LABEL).fillna(detail["Outcome"])
        st.dataframe(detail, width="stretch", hide_index=True)

    st.divider()
    st.caption("Earlier uploads")
    st.dataframe(pd.read_sql_query(
        "SELECT id '#', created_at Uploaded, source_file File, rows_read Rows, new New, already_done "
        "'Skipped (done before)', requeued Requeued, duplicates_in_file Duplicates, missing_url 'No URL' "
        "FROM batches ORDER BY id DESC LIMIT 50", con), width="stretch", hide_index=True)


# ------------------------------------------------------------------
# Live progress (refreshes every 3 seconds without reloading the page)
# ------------------------------------------------------------------
@st.fragment(run_every="3s")
def live_progress():
    s = pdb.snapshot(con)
    comp, docs = s["companies"], s["documents"]
    total_c = max(s["companies_total"], 1)
    st.markdown(f"**Overall: {s['companies_done']:,} of {s['companies_total']:,} companies finished**")
    st.progress(min(s["companies_done"] / total_c, 1.0))

    a, b = st.columns(2)
    with a:
        st.markdown(f"**Agent 1 - finding reports:** {s['companies_fetched']:,} / {s['companies_total']:,} "
                    "companies crawled")
        st.progress(min(s["companies_fetched"] / total_c, 1.0))
        st.caption(f"{comp.get('queued', 0):,} waiting · {comp.get('fetching', 0)} crawling now · "
                   f"{comp.get('failed', 0)} failed · {comp.get('needs_url', 0)} without link · "
                   f"{s['companies_per_hour']:.0f} companies per hour")
    with b:
        dt = max(s["docs_total"], 1)
        st.markdown(f"**Agent 2 - extracting values:** {s['docs_finished']:,} / {s['docs_total']:,} PDFs")
        st.progress(min(s["docs_finished"] / dt, 1.0))
        st.caption(f"{docs.get('queued', 0):,} waiting · {docs.get('running', 0)} running · "
                   f"{docs.get('done', 0):,} done · {docs.get('failed', 0)} failed · "
                   f"{docs.get('oversized', 0) + docs.get('context_exceeded', 0)} too large · "
                   f"{s['docs_per_hour']:.0f} PDFs per hour")

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Estimated time left", fmt_hours(s["eta_hours"]))
    m2.metric("PDFs per hour", f"{s['docs_per_hour']:.0f}")
    m3.metric("Avg PDFs per company", f"{s['avg_docs_per_company']:.1f}" if s["avg_docs_per_company"] else "-")
    m4.metric("Values extracted", f"{s['metrics_rows']:,}")

    if s["worker_alive"] and s["state"] == "paused_no_credits" and s["quota_until"]:
        wait = max(0, s["quota_until"] - time.time())
        st.warning(f"OpenAI credits are exhausted. Extraction is paused (crawling continues) and is "
                   f"re-tried automatically in {wait / 60:.0f} min. Nothing is marked as failed. "
                   "Add credits at platform.openai.com → Settings → Billing.")
    if not s["worker_alive"] and (comp.get("queued", 0) or docs.get("queued", 0)):
        st.info("There is work in the queue but the worker is not running - press ▶ Start.")

    l, r = st.columns(2)
    with l:
        st.markdown("**Crawling now**")
        st.write(", ".join(s["fetching_companies"]) or "-")
    with r:
        st.markdown("**Extracting now**")
        if s["running_docs"]:
            run = pd.DataFrame(s["running_docs"])
            run["running for"] = run.started_at.map(
                lambda t: f"{(datetime.now() - datetime.strptime(t, '%Y-%m-%d %H:%M:%S')).seconds}s" if t else "")
            st.dataframe(run[["company", "filename", "running for", "attempts"]], hide_index=True,
                         width="stretch")
        else:
            st.write("-")
    st.markdown("**Activity log**")
    st.dataframe(pd.DataFrame(pdb.recent_events(con, 25)), hide_index=True, width="stretch", height=300)


with tab_progress:
    live_progress()
    st.divider()
    st.subheader("Problems")
    failed_docs = pd.read_sql_query(
        "SELECT c.name Company, d.filename File, d.status Status, d.attempts Attempts, d.error Error FROM documents d "
        "JOIN companies c ON c.id=d.company_id WHERE d.status IN ('failed','oversized','context_exceeded') "
        "ORDER BY d.finished_at DESC", con)
    failed_c = pd.read_sql_query("SELECT name Company, status Status, last_error Error FROM companies "
                                 "WHERE status IN ('failed','needs_url') ORDER BY name", con)
    st.write(f"{len(failed_docs)} PDFs and {len(failed_c)} companies need attention.")
    if st.button("🔁 Retry everything that failed"):
        d, c = pdb.retry_failed(con)
        st.success(f"Re-queued {d} PDFs and {c} companies.")
    st.dataframe(failed_c, hide_index=True, width="stretch")
    st.dataframe(failed_docs, hide_index=True, width="stretch")

# ------------------------------------------------------------------
# Results
# ------------------------------------------------------------------
with tab_results:
    st.subheader("Final data - one value per company / year / metric")
    st.write("When several reports give the same year, the **newest report wins** and values the model "
             "**calculated** itself come last. Units are standardised (t CO2e, t, m³, %). Rows a person should "
             "check are flagged and collected in the *Review queue* sheet.")
    if st.button("Build the Excel file", type="primary"):
        with st.spinner("Building ..."):
            out = esg_dir / "outputs" / f"pipeline_results_{datetime.now():%Y-%m-%d_%H%M}.xlsx"
            results.export_excel(out, con)
            st.session_state["export"] = str(out)
    if st.session_state.get("export"):
        path = Path(st.session_state["export"])
        st.download_button("⬇ Download " + path.name, path.read_bytes(), file_name=path.name,
                           mime="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        st.caption(f"Also saved in {path}")

    st.divider()
    st.subheader("Accuracy check against human-validated data")
    st.write("Upload a validated file (e.g. *Validated_Database_New300*). Only companies the pipeline has "
             "processed are compared. Run this after every change of prompt, model or settings.")
    vfile = st.file_uploader("Validated database (.xlsx)", type=["xlsx"], key="validated")
    model_options = ["All models"] + sorted(set(results.model_labels(con).values()))
    model_choice = st.selectbox("Only values extracted by", model_options,
                                help="Compare e.g. Gemini against GPT-4.1. For a fair test on the SAME PDFs run "
                                     "pipeline_gemini_model_test.bat.")
    if vfile is not None:
        with st.spinner("Comparing ..."):
            final, _ = results.build_final(results.candidates_from_db(
                con, None if model_choice == "All models" else model_choice))
            if final.empty:
                st.info("No extracted data yet (for this model).")
            else:
                res = results.benchmark(final, pd.read_excel(vfile))
                t = res["total"]
                if t["validated"]:
                    k1, k2, k3, k4 = st.columns(4)
                    k1.metric("Companies compared", res["companies_compared"])
                    k2.metric("Validated values found", f"{t['found'] / t['validated']:.0%}")
                    k3.metric("Correct when found", f"{t['correct'] / max(t['found'], 1):.0%}")
                    k4.metric("Correct overall", f"{t['correct'] / t['validated']:.0%}")
                    st.dataframe(results.benchmark_table(res), hide_index=True, width="stretch")
                else:
                    st.info("None of the validated companies has been processed yet.")

# ------------------------------------------------------------------
# Companies
# ------------------------------------------------------------------
with tab_companies:
    status = st.multiselect("Status", ["queued", "fetching", "extracting", "done", "failed", "needs_url"])
    q = st.text_input("Search company")
    df = pd.read_sql_query(
        "SELECT c.name Company, c.status Status, "
        "(SELECT COUNT(*) FROM documents d WHERE d.company_id=c.id) PDFs, "
        "(SELECT COUNT(*) FROM documents d WHERE d.company_id=c.id AND d.status='done') Extracted, "
        "(SELECT COUNT(*) FROM metrics m WHERE m.company_id=c.id) 'Values', "
        "c.fetched_at Crawled, c.done_at Finished, c.last_error Note FROM companies c ORDER BY c.name", con)
    if status:
        df = df[df.Status.isin(status)]
    if q:
        df = df[df.Company.str.contains(q, case=False, regex=False)]
    st.write(f"{len(df):,} companies")
    st.dataframe(df, hide_index=True, width="stretch", height=600)

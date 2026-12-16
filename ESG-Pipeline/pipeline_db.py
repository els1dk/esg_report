"""
pipeline_db.py - the SQLite job registry for the automated ESG pipeline.

One database file (fetch_work/pipeline.sqlite) remembers every company and
every PDF the pipeline has ever seen, so uploading the same company twice
never repeats work:

    companies   one row per company (normalised name = identity)
    documents   one row per kept PDF (SHA-256 = identity), with its status
    metrics     every value extracted from a document
    batches     every uploaded Excel and what happened to its rows
    events      a short activity log for the dashboard
    control     worker heartbeat, pause/stop commands and settings

This module has no heavy dependencies (stdlib + openpyxl for reading Excel)
so the Streamlit dashboard can import it without the OpenAI key.
"""

from __future__ import annotations

import csv
import io
import json
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_PATH = BASE_DIR / "fetch_work" / "pipeline.sqlite"

# Company statuses
QUEUED, FETCHING, EXTRACTING, DONE, FAILED, NEEDS_URL = (
    "queued", "fetching", "extracting", "done", "failed", "needs_url")
# Document statuses
D_QUEUED, D_RUNNING, D_DONE, D_OVERSIZED, D_CONTEXT, D_FAILED = (
    "queued", "running", "done", "oversized", "context_exceeded", "failed")
DOC_TERMINAL = (D_DONE, D_OVERSIZED, D_CONTEXT, D_FAILED)

DEFAULT_SETTINGS = {
    "fetch_workers": 10,        # companies crawled in parallel (fetch_reports.py --max-workers)
    "fetch_chunk": 25,          # companies per fetch_reports.py run
    "extract_workers": 4,       # PDFs sent to OpenAI in parallel
    "max_doc_attempts": 3,      # a PDF that fails this often is marked failed
    "max_fetch_attempts": 2,
    "quota_retry_minutes": 15,  # when credits run out, probe again after this
    "use_browser": True,        # Playwright fallback in fetch_reports.py
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    archive_urls TEXT NOT NULL DEFAULT '[]',
    direct_pdf_links TEXT NOT NULL DEFAULT '[]',
    notes TEXT,
    status TEXT NOT NULL,
    fetch_attempts INTEGER NOT NULL DEFAULT 0,
    fetch_result TEXT,
    last_error TEXT,
    first_batch_id INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    fetched_at TEXT,
    done_at TEXT
);
CREATE INDEX IF NOT EXISTS idx_companies_status ON companies(status);

CREATE TABLE IF NOT EXISTS documents (
    id INTEGER PRIMARY KEY,
    company_id INTEGER NOT NULL REFERENCES companies(id),
    sha256 TEXT NOT NULL,
    filename TEXT NOT NULL,
    local_path TEXT NOT NULL,
    report_type TEXT,
    period_years TEXT,
    publication_year INTEGER,
    page_count INTEGER,
    status TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    rows INTEGER,
    error TEXT,
    fingerprint TEXT,
    queued_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    seconds REAL,
    UNIQUE (company_id, sha256)
);
CREATE INDEX IF NOT EXISTS idx_documents_status ON documents(status);
CREATE INDEX IF NOT EXISTS idx_documents_sha ON documents(sha256);

CREATE TABLE IF NOT EXISTS metrics (
    id INTEGER PRIMARY KEY,
    document_id INTEGER NOT NULL REFERENCES documents(id),
    company_id INTEGER NOT NULL REFERENCES companies(id),
    source_file TEXT, company_name TEXT, company_ref TEXT, industry TEXT,
    year TEXT, theme_id TEXT, metric TEXT, value TEXT, unit TEXT,
    source_page TEXT, confidence TEXT, notes TEXT
);
CREATE INDEX IF NOT EXISTS idx_metrics_doc ON metrics(document_id);
CREATE INDEX IF NOT EXISTS idx_metrics_company ON metrics(company_id);

CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY,
    source_file TEXT, created_at TEXT NOT NULL,
    rows_read INTEGER, new INTEGER, already_done INTEGER, already_queued INTEGER,
    requeued INTEGER, duplicates_in_file INTEGER, missing_url INTEGER
);
CREATE TABLE IF NOT EXISTS batch_rows (
    batch_id INTEGER NOT NULL, company_id INTEGER, company TEXT, outcome TEXT, detail TEXT
);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS control (key TEXT PRIMARY KEY, value TEXT);
"""


def now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ------------------------------------------------------------------
# Connection
# ------------------------------------------------------------------
def connect(db_path: Path | None = None) -> sqlite3.Connection:
    path = Path(db_path or DB_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, timeout=30, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")      # dashboard reads while the worker writes
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA foreign_keys=ON")
    con.executescript(SCHEMA)
    return con


@contextmanager
def tx(con: sqlite3.Connection):
    """BEGIN IMMEDIATE ... COMMIT, so concurrent writers queue instead of failing."""
    con.execute("BEGIN IMMEDIATE")
    try:
        yield con
    except BaseException:
        con.execute("ROLLBACK")
        raise
    con.execute("COMMIT")


# ------------------------------------------------------------------
# Company identity
# ------------------------------------------------------------------
_LEGAL = re.compile(
    r"\b(oyj|abp|spa|s p a|ag|se|sa|plc|inc|corp|corporation|ltd|limited|llc|lp|group|holding|holdings|"
    r"nv|bv|asa|ab|publ|oy|as|a s|gmbh|kgaa|co|company|the|and|sas|srl|kk)\b")


def company_key(name: str) -> str:
    """'A2A S.p.A.' and 'A2A SpA' -> 'a2a'. Used to recognise a company seen before."""
    text = unicodedata.normalize("NFKD", str(name or "")).encode("ascii", "ignore").decode().lower()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9 ]", " ", text)
    stripped = " ".join(_LEGAL.sub(" ", text).split())
    return stripped or " ".join(text.split())


# ------------------------------------------------------------------
# Settings / control
# ------------------------------------------------------------------
def get_control(con, key: str, default=None):
    row = con.execute("SELECT value FROM control WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def set_control(con, key: str, value) -> None:
    con.execute("INSERT INTO control(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, json.dumps(value)))


def get_settings(con) -> dict:
    return {**DEFAULT_SETTINGS, **(get_control(con, "settings", {}) or {})}


def save_settings(con, settings: dict) -> None:
    clean = {k: settings[k] for k in DEFAULT_SETTINGS if k in settings}
    set_control(con, "settings", {**get_settings(con), **clean})


def log(con, message: str, level: str = "info") -> None:
    con.execute("INSERT INTO events(ts,level,message) VALUES(?,?,?)", (now(), level, message[:2000]))


# ------------------------------------------------------------------
# Reading the uploaded company list
# ------------------------------------------------------------------
HEADER_ALIASES = {   # same column names fetch_reports.py accepts
    "company": {"company", "company_name", "companyname", "name"},
    "archive_url": {"archive_url", "archive_urls", "archive", "archive_link", "archive_links",
                    "report_archive", "url", "urls"},
    "direct_pdf_links": {"direct_pdf_links", "direct_pdf_link", "direct_pdf_url", "direct_pdf_urls",
                         "pdf_url", "pdf_urls", "pdf_links", "pdf_link", "direct_links"},
    "notes": {"notes", "note", "comments", "comment"},
}
_URL_RE = re.compile(r"https?://[^\s,;<>\"']+", re.IGNORECASE)


def _norm_header(value) -> str:
    return re.sub(r"[\s\-]+", "_", str(value or "").strip().lower())


def _urls(text) -> list[str]:
    return [u.rstrip(").]") for u in _URL_RE.findall(str(text or ""))]


def read_company_rows(data: bytes, filename: str) -> tuple[list[dict], list[str]]:
    """
    Read every sheet of an .xlsx (or a .csv) and return rows
    {company, archive_urls, direct_pdf_links, notes, sheet, row}. Sheets without
    a recognisable 'company' header are skipped and reported.
    """
    rows, problems = [], []

    def consume(sheet: str, matrix: list[list], links: dict | None = None):
        header_index = None
        for i, row in enumerate(matrix[:10]):        # header may not be on row 1
            if any(_norm_header(c) in HEADER_ALIASES["company"] for c in row):
                header_index = i
                break
        if header_index is None:
            problems.append(f"Sheet '{sheet}': no 'company' column found - skipped.")
            return
        columns = {}
        for j, cell in enumerate(matrix[header_index]):
            key = _norm_header(cell)
            for canonical, aliases in HEADER_ALIASES.items():
                if key in aliases and canonical not in columns:
                    columns[canonical] = j
        for i, row in enumerate(matrix[header_index + 1:], start=header_index + 2):
            def cell(name):
                j = columns.get(name)
                return row[j] if j is not None and j < len(row) else None

            company = str(cell("company") or "").strip()
            if not company:
                continue
            archive = _urls(cell("archive_url"))
            direct = _urls(cell("direct_pdf_links"))
            if links:   # hyperlinked cells whose text is not the URL
                for name, target in (("archive_url", archive), ("direct_pdf_links", direct)):
                    j = columns.get(name)
                    if j is not None and not target and (i, j) in links:
                        target.extend(_urls(links[(i, j)]))
            rows.append({"company": company, "archive_urls": archive, "direct_pdf_links": direct,
                         "notes": str(cell("notes") or "").strip() or None, "sheet": sheet, "row": i})

    if filename.lower().endswith((".csv", ".txt")):
        text = data.decode("utf-8-sig", errors="replace")
        try:
            dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
        except csv.Error:
            dialect = csv.excel
        consume("csv", [r for r in csv.reader(io.StringIO(text), dialect)])
    else:
        from openpyxl import load_workbook
        workbook = load_workbook(io.BytesIO(data), read_only=False, data_only=True)
        for ws in workbook.worksheets:
            matrix, links = [], {}
            for r_i, row in enumerate(ws.iter_rows(), start=1):
                values = []
                for c_i, c in enumerate(row):
                    values.append(c.value)
                    if c.hyperlink is not None and c.hyperlink.target:
                        links[(r_i, c_i)] = c.hyperlink.target
                matrix.append(values)
            consume(ws.title, matrix, links)
    return rows, problems


def import_companies(con, rows: list[dict], source_file: str = "", force_rerun: bool = False) -> dict:
    """
    Register uploaded companies. Outcome per row:
      new               - never seen before -> queued
      already_done      - finished earlier, no new links -> skipped (no repeated work)
      already_queued    - waiting or running already -> left alone
      requeued          - finished/failed earlier but the row brings new links, or force_rerun
      duplicate_in_file - same company appears twice in this upload (links merged)
      missing_url       - no archive or PDF link -> stored as needs_url
    """
    t = now()
    counts = {k: 0 for k in ("new", "already_done", "already_queued", "requeued",
                             "duplicate_in_file", "missing_url")}
    details = []
    seen_in_file: dict[str, int] = {}
    with tx(con):
        cur = con.execute("INSERT INTO batches(source_file,created_at,rows_read) VALUES(?,?,?)",
                          (source_file, t, len(rows)))
        batch_id = cur.lastrowid
        for row in rows:
            key = company_key(row["company"])
            if not key:
                continue
            urls, pdfs = row["archive_urls"], row["direct_pdf_links"]
            existing = con.execute("SELECT * FROM companies WHERE key=?", (key,)).fetchone()

            if key in seen_in_file:
                counts["duplicate_in_file"] += 1
                outcome = "duplicate_in_file"
                if existing is not None and (urls or pdfs):     # merge the extra links into the first row
                    old_urls = json.loads(existing["archive_urls"])
                    old_pdfs = json.loads(existing["direct_pdf_links"])
                    con.execute("UPDATE companies SET archive_urls=?, direct_pdf_links=?, "
                                "status=CASE WHEN status=? THEN ? ELSE status END WHERE id=?",
                                (json.dumps(old_urls + [u for u in urls if u not in old_urls]),
                                 json.dumps(old_pdfs + [u for u in pdfs if u not in old_pdfs]),
                                 NEEDS_URL, QUEUED, existing["id"]))
            elif existing is None:
                status = QUEUED if (urls or pdfs) else NEEDS_URL
                cur = con.execute(
                    "INSERT INTO companies(key,name,archive_urls,direct_pdf_links,notes,status,first_batch_id,"
                    "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    (key, row["company"], json.dumps(urls), json.dumps(pdfs), row["notes"], status, batch_id, t, t))
                outcome = "new" if status == QUEUED else "missing_url"
                counts[outcome] += 1
                existing = con.execute("SELECT * FROM companies WHERE id=?", (cur.lastrowid,)).fetchone()
            else:
                old_urls, old_pdfs = json.loads(existing["archive_urls"]), json.loads(existing["direct_pdf_links"])
                fresh = [u for u in urls if u not in old_urls] + [u for u in pdfs if u not in old_pdfs]
                merged_urls = old_urls + [u for u in urls if u not in old_urls]
                merged_pdfs = old_pdfs + [u for u in pdfs if u not in old_pdfs]
                has_links = bool(merged_urls or merged_pdfs)
                st = existing["status"]
                if st in (QUEUED, FETCHING, EXTRACTING) and not fresh:
                    outcome = "already_queued"
                elif st == DONE and not fresh and not force_rerun:
                    outcome = "already_done"
                elif st == NEEDS_URL and not has_links:
                    outcome = "missing_url"
                else:
                    outcome = "requeued"
                counts[outcome] += 1
                if outcome == "requeued" or fresh:
                    new_status = QUEUED if st != FETCHING and has_links else st
                    con.execute("UPDATE companies SET archive_urls=?, direct_pdf_links=?, status=?, "
                                "fetch_attempts=0, last_error=NULL, updated_at=? WHERE id=?",
                                (json.dumps(merged_urls), json.dumps(merged_pdfs), new_status, t, existing["id"]))
                    if outcome == "requeued":   # failed PDFs get another chance
                        con.execute("UPDATE documents SET status=?, attempts=0, error=NULL "
                                    "WHERE company_id=? AND status=?", (D_QUEUED, existing["id"], D_FAILED))
            seen_in_file.setdefault(key, existing["id"] if existing is not None else None)
            details.append((batch_id, existing["id"] if existing is not None else None, row["company"], outcome,
                            f"{row.get('sheet')}!{row.get('row')}"))
        con.executemany("INSERT INTO batch_rows(batch_id,company_id,company,outcome,detail) VALUES(?,?,?,?,?)",
                        details)
        con.execute("UPDATE batches SET new=?,already_done=?,already_queued=?,requeued=?,duplicates_in_file=?,"
                    "missing_url=? WHERE id=?",
                    (counts["new"], counts["already_done"], counts["already_queued"], counts["requeued"],
                     counts["duplicate_in_file"], counts["missing_url"], batch_id))
        log(con, f"Upload '{source_file}': {len(rows)} rows -> " +
            ", ".join(f"{v} {k.replace('_', ' ')}" for k, v in counts.items() if v))
    return {"batch_id": batch_id, "rows": len(rows), **counts}


# ------------------------------------------------------------------
# Progress snapshot for the dashboard / CLI
# ------------------------------------------------------------------
def snapshot(con) -> dict:
    c = {r["status"]: r["n"] for r in con.execute("SELECT status, COUNT(*) n FROM companies GROUP BY status")}
    d = {r["status"]: r["n"] for r in con.execute("SELECT status, COUNT(*) n FROM documents GROUP BY status")}
    since = datetime.fromtimestamp(time.time() - 3600).strftime("%Y-%m-%d %H:%M:%S")
    docs_last_hour = con.execute("SELECT COUNT(*) FROM documents WHERE finished_at>=? AND status IN (?,?,?)",
                                 (since, D_DONE, D_OVERSIZED, D_CONTEXT)).fetchone()[0]
    companies_last_hour = con.execute("SELECT COUNT(*) FROM companies WHERE fetched_at>=?", (since,)).fetchone()[0]
    fetched = con.execute("SELECT COUNT(*) FROM companies WHERE fetched_at IS NOT NULL").fetchone()[0]
    avg_docs = con.execute("SELECT AVG(n) FROM (SELECT COUNT(d.id) n FROM companies c LEFT JOIN documents d "
                           "ON d.company_id=c.id WHERE c.fetched_at IS NOT NULL GROUP BY c.id)").fetchone()[0]
    running = [dict(r) for r in con.execute(
        "SELECT d.filename, c.name company, d.started_at, d.attempts FROM documents d JOIN companies c "
        "ON c.id=d.company_id WHERE d.status=? ORDER BY d.started_at", (D_RUNNING,))]
    fetching = [r["name"] for r in con.execute("SELECT name FROM companies WHERE status=? ORDER BY id",
                                               (FETCHING,))]
    heartbeat = get_control(con, "heartbeat")
    alive = bool(heartbeat and time.time() - heartbeat.get("t", 0) < 45)

    total_c = sum(c.values()) - c.get(NEEDS_URL, 0)
    pending_c = c.get(QUEUED, 0) + c.get(FETCHING, 0)
    remaining_docs = d.get(D_QUEUED, 0) + d.get(D_RUNNING, 0) + pending_c * (avg_docs or 7)

    def per_hour(count: int, column: str, table: str, extra: str = "") -> float:
        """Speed over the last hour, or since work started if that was less than an hour ago."""
        if not count:
            return 0.0
        first = con.execute(f"SELECT MIN({column}) FROM {table} WHERE {column}>=? {extra}", (since,)).fetchone()[0]
        try:
            elapsed_h = (time.time() - datetime.strptime(first, "%Y-%m-%d %H:%M:%S").timestamp()) / 3600
        except (TypeError, ValueError):
            elapsed_h = 1.0
        return count / min(1.0, max(elapsed_h, 5 / 60))

    docs_per_hour = per_hour(docs_last_hour, "finished_at", "documents",
                             f"AND status IN ('{D_DONE}','{D_OVERSIZED}','{D_CONTEXT}')")
    companies_per_hour = per_hour(companies_last_hour, "fetched_at", "companies")
    eta_h = None
    if remaining_docs == 0 and pending_c == 0:
        eta_h = 0.0                                  # nothing left to do
    elif alive and docs_per_hour:
        eta_h = remaining_docs / docs_per_hour
        if companies_per_hour and pending_c:
            eta_h = max(eta_h, pending_c / companies_per_hour)
    return {
        "companies": c, "documents": d, "companies_total": total_c,
        "companies_done": c.get(DONE, 0), "companies_fetched": fetched,
        "docs_total": sum(d.values()), "docs_finished": sum(d.get(s, 0) for s in DOC_TERMINAL),
        "docs_last_hour": docs_last_hour, "companies_fetched_last_hour": companies_last_hour,
        "docs_per_hour": docs_per_hour, "companies_per_hour": companies_per_hour,
        "avg_docs_per_company": avg_docs, "eta_hours": eta_h,
        "running_docs": running, "fetching_companies": fetching,
        "worker_alive": alive, "heartbeat": heartbeat,
        "state": get_control(con, "state", "stopped"), "command": get_control(con, "command", "run"),
        "quota_until": get_control(con, "quota_until"),
        "metrics_rows": con.execute("SELECT COUNT(*) FROM metrics").fetchone()[0],
    }


def recent_events(con, limit: int = 30) -> list[dict]:
    return [dict(r) for r in con.execute("SELECT ts, level, message FROM events ORDER BY id DESC LIMIT ?",
                                         (limit,))]


def retry_failed(con) -> tuple[int, int]:
    """Give failed PDFs and failed companies another chance."""
    with tx(con):
        docs = con.execute("UPDATE documents SET status=?, attempts=0, error=NULL WHERE status=?",
                           (D_QUEUED, D_FAILED)).rowcount
        comps = con.execute("UPDATE companies SET status=?, fetch_attempts=0, last_error=NULL, updated_at=? "
                            "WHERE status=?", (QUEUED, now(), FAILED)).rowcount
        con.execute("UPDATE companies SET status=?, done_at=NULL, updated_at=? WHERE status=? AND id IN "
                    "(SELECT company_id FROM documents WHERE status=?)", (EXTRACTING, now(), DONE, D_QUEUED))
        log(con, f"Retry requested: {docs} failed PDFs and {comps} failed companies re-queued.")
    return docs, comps

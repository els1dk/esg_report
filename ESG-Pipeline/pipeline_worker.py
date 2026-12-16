"""
pipeline_worker.py - runs the whole ESG pipeline in the background.

    uploaded company list (Excel) ─► SQLite registry (skips companies done before)
        ─► Agent 1: fetch_reports.py  (finds + downloads + screens report PDFs)
        ─► Agent 2: extract.py        (sends each new PDF to OpenAI, same prompt/model)
        ─► metrics in SQLite ─► final Excel (pipeline_results.py)

Both stages run at the same time: while fetch_reports.py crawls the next
companies, the PDFs it has already kept are being extracted. Every PDF is
identified by its SHA-256, so the same file is never sent to OpenAI twice,
and every finished step is stored immediately, so the worker can be stopped,
the PC restarted or the credits topped up at any time - it resumes.

Commands
    python pipeline_worker.py run [--exit-when-idle]   start the worker (stays on, waits for uploads)
    python pipeline_worker.py import companies.xlsx    add a company list (same as uploading it)
    python pipeline_worker.py bootstrap                register work done before this tool existed
    python pipeline_worker.py status                   print progress
    python pipeline_worker.py retry-failed             re-queue failed PDFs / companies
    python pipeline_worker.py pause | resume | stop    control a running worker
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import traceback
from datetime import datetime
from pathlib import Path

import pipeline_db as pdb

BASE_DIR = pdb.BASE_DIR
FETCH_SCRIPT = BASE_DIR / "fetch_reports.py"
FETCH_LOG = BASE_DIR / "fetch_work" / "fetch_log.jsonl"
CHUNK_DIR = BASE_DIR / "fetch_work" / "pipeline_chunks"
LOG_FILE = BASE_DIR / "fetch_work" / "pipeline_worker.log"
FETCH_OUTPUT_LOG = BASE_DIR / "fetch_work" / "pipeline_fetch_output.log"
LOCK_FILE = BASE_DIR / "fetch_work" / "pipeline_worker.lock"
REPORTS_DIR = BASE_DIR / "reports"
JSON_DIR = BASE_DIR / "outputs" / "completed_reports"

HOLDS_FILE = {"kept", "skipped-already-downloaded"}      # fetch_reports.py statuses with a usable PDF
REVIEW = "needs-review"
UNREACHABLE = {"archive-unreachable", "access-restricted"}
MAX_EXTRACT_THREADS = 16                                  # upper bound for the settings slider

_local = threading.local()
_stop_all = threading.Event()
_claim_lock = threading.Lock()


def db():
    """One SQLite connection per thread (connections must not share transactions)."""
    con = getattr(_local, "con", None)
    if con is None:
        con = _local.con = pdb.connect()
    return con


def say(message: str, level: str = "info") -> None:
    line = f"{pdb.now()} [{level}] {message}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        pdb.log(db(), message, level)
    except Exception:
        pass


# ------------------------------------------------------------------
# Agent 2 (extract.py) - imported lazily, it needs OPENAI_API_KEY
# ------------------------------------------------------------------
_extract = None


def get_extract():
    global _extract
    if _extract is None:
        sys.path.insert(0, str(BASE_DIR))
        import extract  # noqa: E402  (refactored so importing does not start a run)
        _extract = extract
    return _extract


# ------------------------------------------------------------------
# Single instance + keep Windows awake while working
# ------------------------------------------------------------------
class InstanceLock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def acquire(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.handle.close()
            self.handle = None
            return False
        return True


def keep_awake(active: bool) -> None:
    """Stop Windows from sleeping while there is work (screen may still turn off)."""
    if os.name != "nt":
        return
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | (ES_SYSTEM_REQUIRED if active else 0))
    except Exception:
        pass


def command() -> str:
    return pdb.get_control(db(), "command", "run")


def set_state(state: str) -> None:
    pdb.set_control(db(), "state", state)


# ------------------------------------------------------------------
# Reading fetch_reports.py's journal
# ------------------------------------------------------------------
class JournalTail:
    """Reads only the lines appended to fetch_log.jsonl since the last call."""

    def __init__(self, path: Path, offset: int | None = None):
        self.path = path
        self.offset = path.stat().st_size if offset is None and path.exists() else (offset or 0)
        self._partial = b""

    def read(self) -> list[dict]:
        if not self.path.exists():
            return []
        records = []
        with self.path.open("rb") as handle:
            handle.seek(self.offset)
            data = handle.read()
        self.offset += len(data)
        data = self._partial + data
        lines = data.split(b"\n")
        self._partial = lines.pop()          # incomplete last line, finish next time
        for line in lines:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line.decode("utf-8", errors="replace"))
            except json.JSONDecodeError:
                continue
            if isinstance(record, dict):
                records.append(record)
        return records


def first_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def register_document(con, company_id: int, record: dict) -> bool:
    """Queue a kept PDF reported by fetch_reports.py. Returns True when it is new."""
    path = record.get("local_path")
    sha = record.get("sha256")
    if not path or not sha or record.get("file_role", "reports") != "reports":
        return False
    cur = con.execute(
        "INSERT OR IGNORE INTO documents(company_id,sha256,filename,local_path,report_type,period_years,"
        "publication_year,page_count,status,queued_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (company_id, sha, re.split(r"[\\/]", path)[-1], path,
         record.get("report_type"), json.dumps(record.get("reporting_period_years") or []),
         first_int(record.get("publication_year")), first_int(record.get("page_count")), pdb.D_QUEUED, pdb.now()))
    return cur.rowcount == 1


# ------------------------------------------------------------------
# Stage 1: fetch (Agent 1) in chunks, as a child process
# ------------------------------------------------------------------
class Fetcher(threading.Thread):
    def __init__(self):
        super().__init__(name="fetch", daemon=True)
        self.proc: subprocess.Popen | None = None
        self.busy = False

    def run(self):
        while not _stop_all.is_set():
            try:
                if command() != "run":
                    time.sleep(3)
                    continue
                chunk = self.claim_chunk()
                if not chunk:
                    time.sleep(10)
                    continue
                self.busy = True
                self.fetch_chunk(chunk)
            except Exception as error:
                say(f"Fetch stage error: {error}\n{traceback.format_exc()[-1500:]}", "error")
                time.sleep(30)
            finally:
                self.busy = False

    def claim_chunk(self) -> list:
        con = db()
        settings = pdb.get_settings(con)
        with pdb.tx(con):
            rows = con.execute("SELECT * FROM companies WHERE status=? ORDER BY updated_at, id LIMIT ?",
                               (pdb.QUEUED, int(settings["fetch_chunk"]))).fetchall()
            for r in rows:
                con.execute("UPDATE companies SET status=?, fetch_attempts=fetch_attempts+1, updated_at=? "
                            "WHERE id=?", (pdb.FETCHING, pdb.now(), r["id"]))
        return rows

    def fetch_chunk(self, companies: list) -> None:
        con = db()
        settings = pdb.get_settings(con)
        CHUNK_DIR.mkdir(parents=True, exist_ok=True)
        chunk_file = CHUNK_DIR / f"chunk_{datetime.now():%Y%m%d_%H%M%S}.csv"
        with chunk_file.open("w", newline="", encoding="utf-8") as handle:
            writer = csv.writer(handle)
            writer.writerow(["company", "archive_url", "direct_pdf_links", "notes"])
            for c in companies:
                writer.writerow([c["name"], " ".join(json.loads(c["archive_urls"])),
                                 " ".join(json.loads(c["direct_pdf_links"])), c["notes"] or ""])
        by_name = {c["name"]: c for c in companies}
        per_company = {c["id"]: {"new": 0, "kept": 0, "already": 0, "review": 0, "failed_docs": 0,
                                 "unreachable_sources": 0, "sources": 0} for c in companies}

        python = sys.executable
        cmd = [python, str(FETCH_SCRIPT), "--links", str(chunk_file), "--retry-failed",
               "--max-workers", str(int(settings["fetch_workers"]))]
        if not settings.get("use_browser", True):
            cmd.append("--no-browser")
        say(f"Agent 1 (fetch) started for {len(companies)} companies: "
            + ", ".join(c["name"] for c in companies[:6]) + (" ..." if len(companies) > 6 else ""))
        tail = JournalTail(FETCH_LOG)
        flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        with FETCH_OUTPUT_LOG.open("a", encoding="utf-8", errors="replace") as out:
            out.write(f"\n===== {pdb.now()} {' '.join(cmd)}\n")
            out.flush()
            self.proc = subprocess.Popen(cmd, cwd=BASE_DIR, stdin=subprocess.DEVNULL, stdout=out,
                                         stderr=subprocess.STDOUT, creationflags=flags)
            interrupted = False
            while True:
                try:
                    code = self.proc.wait(timeout=5)
                    break
                except subprocess.TimeoutExpired:
                    pass
                self.apply_records(tail.read(), by_name, per_company)
                if command() == "stop" and not interrupted:
                    interrupted = True
                    say("Stop requested: interrupting fetch_reports.py (finished documents are kept).")
                    self.interrupt()
            self.apply_records(tail.read(), by_name, per_company)
            self.proc = None

        finished_ok = code == 0
        with pdb.tx(con):
            for c in companies:
                info = per_company[c["id"]]
                docs = info["kept"] + info["already"]
                if not finished_ok:
                    give_up = c["fetch_attempts"] + 1 >= int(settings["max_fetch_attempts"]) and not interrupted
                    con.execute("UPDATE companies SET status=?, last_error=?, updated_at=? WHERE id=?",
                                (pdb.FAILED if give_up else pdb.QUEUED,
                                 f"fetch_reports.py exited with code {code}", pdb.now(), c["id"]))
                    continue
                if docs == 0 and info["unreachable_sources"] and info["unreachable_sources"] >= info["sources"]:
                    con.execute("UPDATE companies SET status=?, fetch_result=?, last_error=?, fetched_at=?, "
                                "updated_at=? WHERE id=?",
                                (pdb.FAILED, json.dumps(info), "archive unreachable / access restricted",
                                 pdb.now(), pdb.now(), c["id"]))
                    continue
                con.execute("UPDATE companies SET status=?, fetch_result=?, last_error=NULL, fetched_at=?, "
                            "updated_at=? WHERE id=?",
                            (pdb.EXTRACTING, json.dumps(info), pdb.now(), pdb.now(), c["id"]))
                finish_company_if_complete(con, c["id"])
        total = sum(v["kept"] + v["already"] for v in per_company.values())
        new = sum(v["new"] for v in per_company.values())
        say(f"Agent 1 (fetch) finished {len(companies)} companies (exit code {code}): {total} report PDFs found, "
            f"{new} new ones queued for extraction, {sum(v['review'] for v in per_company.values())} "
            "sent to needs_review.",
            "info" if finished_ok else "warning")

    def apply_records(self, records: list[dict], by_name: dict, per_company: dict) -> None:
        if not records:
            return
        con = db()
        new_docs = 0
        with pdb.tx(con):
            for rec in records:
                company = by_name.get(rec.get("company"))
                if company is None:
                    continue
                info = per_company[company["id"]]
                kind, status = rec.get("record_type"), rec.get("status")
                if kind == "source":
                    info["sources"] += 1
                    if status in UNREACHABLE:
                        info["unreachable_sources"] += 1
                elif kind == "document":
                    if status in HOLDS_FILE and rec.get("file_role", "reports") == "reports":
                        info["kept" if status == "kept" else "already"] += 1
                        is_new = register_document(con, company["id"], rec)
                        info["new"] += is_new
                        new_docs += is_new
                    elif status == REVIEW:
                        info["review"] += 1
                    elif status in ("download-failed", "access-restricted", "oversized"):
                        info["failed_docs"] += 1
        if new_docs:
            say(f"{new_docs} new report PDF(s) queued for extraction.")

    def interrupt(self):
        if self.proc is None:
            return
        try:
            if os.name == "nt":
                self.proc.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                self.proc.send_signal(signal.SIGINT)
        except Exception:
            self.proc.terminate()


def finish_company_if_complete(con, company_id: int) -> None:
    """A company is done when it has been fetched and none of its PDFs is still waiting or running."""
    cur = con.execute(
        "UPDATE companies SET status=?, done_at=?, updated_at=? WHERE id=? AND status=? AND NOT EXISTS "
        "(SELECT 1 FROM documents WHERE company_id=? AND status IN (?,?))",
        (pdb.DONE, pdb.now(), pdb.now(), company_id, pdb.EXTRACTING, company_id, pdb.D_QUEUED, pdb.D_RUNNING))
    if cur.rowcount:
        bad, total = con.execute("SELECT SUM(status<>?), COUNT(*) FROM documents WHERE company_id=?",
                                 (pdb.D_DONE, company_id)).fetchone()
        con.execute("UPDATE companies SET last_error=? WHERE id=?",
                    (f"{bad} of {total} PDFs could not be extracted (see PDF problems)" if bad else None,
                     company_id))


# ------------------------------------------------------------------
# Stage 2: extraction (Agent 2) - a pool of threads
# ------------------------------------------------------------------
class QuotaState:
    """When OpenAI credits run out: pause extraction, then let ONE PDF probe the account later."""

    def __init__(self):
        self.lock = threading.Lock()
        self.prober = None          # thread id of the thread allowed to test the account

    def may_claim(self) -> bool:
        until = pdb.get_control(db(), "quota_until")
        if not until:
            return True
        if time.time() < until:
            return False
        with self.lock:
            if self.prober not in (None, threading.get_ident()):
                return False
            self.prober = threading.get_ident()
            return True

    def exhausted(self, minutes: float) -> None:
        with self.lock:
            self.prober = None
        pdb.set_control(db(), "quota_until", time.time() + minutes * 60)
        set_state("paused_no_credits")

    def release(self) -> None:
        """The probing thread finished without hitting the quota (or found nothing to do)."""
        with self.lock:
            if self.prober == threading.get_ident():
                self.prober = None

    def ok(self) -> None:
        """Called after a successful API call; only the probing call lifts the pause."""
        with self.lock:
            was = self.prober == threading.get_ident()
            if was:
                self.prober = None
        if was and pdb.get_control(db(), "quota_until"):
            pdb.set_control(db(), "quota_until", None)
            say("AI quota available again - extraction resumed.")


quota = QuotaState()


def claim_document():
    con = db()
    with _claim_lock, pdb.tx(con):
        row = con.execute("SELECT * FROM documents WHERE status=? ORDER BY queued_at, id LIMIT 1",
                          (pdb.D_QUEUED,)).fetchone()
        if row is None:
            return None
        con.execute("UPDATE documents SET status=?, started_at=?, attempts=attempts+1 WHERE id=?",
                    (pdb.D_RUNNING, pdb.now(), row["id"]))
    return row


def store_rows(con, doc, rows: list[dict], status: str = pdb.D_DONE, error: str | None = None,
               fingerprint: str | None = None, started: float | None = None,
               finished_at: str | None = None) -> None:
    with pdb.tx(con):
        con.execute("DELETE FROM metrics WHERE document_id=?", (doc["id"],))
        con.executemany(
            "INSERT INTO metrics(document_id,company_id,source_file,company_name,company_ref,industry,year,"
            "theme_id,metric,value,unit,source_page,confidence,notes) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            [(doc["id"], doc["company_id"], r.get("source_file") or doc["filename"], str(r.get("company_name")),
              str(r.get("company_id")), str(r.get("industry")), str(r.get("year")), str(r.get("theme_id")),
              str(r.get("metric")), str(r.get("value")), str(r.get("unit")), str(r.get("source_page")),
              str(r.get("confidence")), str(r.get("notes"))) for r in rows])
        con.execute("UPDATE documents SET status=?, rows=?, error=?, fingerprint=?, finished_at=?, seconds=? "
                    "WHERE id=?", (status, len(rows), error, fingerprint, finished_at or pdb.now(),
                                   (time.time() - started) if started else None, doc["id"]))
        finish_company_if_complete(con, doc["company_id"])


def set_doc(con, doc, status: str, error: str | None = None, requeue_at_end: bool = False,
            undo_attempt: bool = False) -> None:
    with pdb.tx(con):
        con.execute("UPDATE documents SET status=?, error=?, finished_at=?, attempts=attempts-? "
                    + (", queued_at=?" if requeue_at_end else "") + " WHERE id=?",
                    (status, error, pdb.now() if status in pdb.DOC_TERMINAL else None, 1 if undo_attempt else 0)
                    + ((pdb.now(),) if requeue_at_end else ()) + (doc["id"],))
        if status in pdb.DOC_TERMINAL:
            finish_company_if_complete(con, doc["company_id"])


def checkpoint_fingerprint(ex, pdf: Path) -> str | None:
    """Which model configuration produced an existing checkpoint (OpenAI or Gemini)."""
    try:
        with ex.json_path_for_pdf(pdf).open("r", encoding="utf-8") as handle:
            return json.load(handle).get("config_fingerprint")
    except Exception:
        return ex.CONFIG_FINGERPRINT


def extract_one(doc) -> None:
    con = db()
    ex = get_extract()
    settings = pdb.get_settings(con)
    pdf = Path(doc["local_path"])
    started = time.time()

    # 1. Already extracted (by extract.py or an earlier worker run, with either configured model)?
    if pdf.exists():
        cached = ex.load_completed_json(ex.json_path_for_pdf(pdf))
        if cached:
            store_rows(con, doc, cached, fingerprint=checkpoint_fingerprint(ex, pdf), started=started)
            return
    # 2. The identical file (same SHA-256) was already extracted for another company / under another name?
    accepted = sorted(ex.ACCEPTED_FINGERPRINTS)
    twin = con.execute("SELECT id, fingerprint FROM documents WHERE sha256=? AND status=? AND id<>? AND fingerprint "
                       f"IN ({','.join('?' * len(accepted))}) LIMIT 1",
                       (doc["sha256"], pdb.D_DONE, doc["id"], *accepted)).fetchone()
    if twin:
        rows = [dict(r) | {"company_id": r["company_ref"]} for r in
                con.execute("SELECT * FROM metrics WHERE document_id=?", (twin["id"],))]
        store_rows(con, doc, rows, fingerprint=twin["fingerprint"], started=started)
        return
    if not pdf.exists():
        set_doc(con, doc, pdb.D_FAILED, f"PDF not found: {pdf}")
        return

    # 3. New PDF -> OpenAI or Gemini (EXTRACT_PROVIDER in .env; same prompt and checks as extract.py)
    try:
        with ex.prepare_pdf_for_upload(pdf) as size_check:
            if size_check.get("oversized"):
                set_doc(con, doc, pdb.D_OVERSIZED, size_check.get("reason"))
                return
            rows = ex.call_openai_with_retries(pdf, size_check["upload_path"])
        ex.save_json_safely(ex.json_path_for_pdf(pdf), rows)    # same checkpoint extract.py uses
        store_rows(con, doc, rows, fingerprint=ex.CONFIG_FINGERPRINT, started=started)
        quota.ok()
        say(f"Extracted {pdf.name}: {len(rows)} rows in {time.time() - started:.0f}s")
    except ex.QuotaExhaustedError as error:
        ex.quota_stop.clear()
        minutes = float(settings["quota_retry_minutes"])
        quota.exhausted(minutes)
        set_doc(con, doc, pdb.D_QUEUED, None, undo_attempt=True)
        hint = ("Gemini free daily limit reached (resets at midnight US Pacific time, about 09:00 in Albania) "
                "or a key/model problem" if ex.EXTRACT_PROVIDER == "gemini" else
                "OpenAI credits exhausted - add credits at platform.openai.com/settings/organization/billing")
        say(f"{hint}. Extraction paused; trying again in {minutes:.0f} min. Nothing is marked failed. "
            f"Details: {str(error)[:300]}", "warning")
    except getattr(ex, "GeminiOverloadedError", ()) as error:
        # Google's model is busy (503) - not this PDF's fault: put it back and pause extraction a while.
        quota.exhausted(10)
        set_doc(con, doc, pdb.D_QUEUED, None, undo_attempt=True)
        say(f"{error}. Extraction paused for 10 min, nothing is marked failed.", "warning")
    except ex.ContextLengthExceededError as error:
        set_doc(con, doc, pdb.D_CONTEXT, str(error))
    except Exception as error:
        attempts = doc["attempts"] + 1
        final = attempts >= int(settings["max_doc_attempts"])
        set_doc(con, doc, pdb.D_FAILED if final else pdb.D_QUEUED, f"{type(error).__name__}: {error}"[:1500],
                requeue_at_end=not final)
        say(f"{'FAILED' if final else 'Will retry'} {pdf.name} (attempt {attempts}): {error}"[:600],
            "error" if final else "warning")


class Extractor(threading.Thread):
    def __init__(self, index: int):
        super().__init__(name=f"extract-{index}", daemon=True)
        self.index = index
        self.busy = False

    def run(self):
        while not _stop_all.is_set():
            try:
                settings = pdb.get_settings(db())
                if (self.index >= int(settings["extract_workers"]) or command() != "run"
                        or not quota.may_claim()):
                    time.sleep(3)
                    continue
                doc = claim_document()
                if doc is None:
                    quota.release()
                    time.sleep(5)
                    continue
                self.busy = True
                extract_one(doc)
                quota.release()
            except Exception as error:
                say(f"Extraction thread error: {error}\n{traceback.format_exc()[-1500:]}", "error")
                time.sleep(10)
            finally:
                self.busy = False


# ------------------------------------------------------------------
# Bootstrap: register what was done before this tool existed
# ------------------------------------------------------------------
def bootstrap(links_file: Path) -> None:
    con = db()
    ex = get_extract()
    if links_file.exists():
        rows, problems = pdb.read_company_rows(links_file.read_bytes(), links_file.name)
        result = pdb.import_companies(con, rows, f"bootstrap: {links_file.name}")
        print(f"Registered from {links_file.name}: {result}")
    names = {r["name"]: r["id"] for r in con.execute("SELECT id, name FROM companies")}
    keys = {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM companies")}

    # Latest journal record per (company, url), exactly like fetch_reports.py's FetchState.
    docs, sources = {}, {}
    if FETCH_LOG.exists():
        for rec in JournalTail(FETCH_LOG, offset=0).read():
            if rec.get("record_type") == "document":
                docs[(rec.get("company"), rec.get("original_pdf_url"))] = rec
            elif rec.get("record_type") == "source":
                sources[(rec.get("company"), rec.get("input_url"))] = rec
    fetched = {c for c, _ in sources}
    known_paths = set()
    with pdb.tx(con):
        for (company, _), rec in docs.items():
            cid = names.get(company) or keys.get(pdb.company_key(company or ""))
            if cid and rec.get("status") in HOLDS_FILE and rec.get("local_path") and Path(rec["local_path"]).exists():
                register_document(con, cid, rec)
                known_paths.add(Path(rec["local_path"]).name)
        for company in fetched:
            cid = names.get(company) or keys.get(pdb.company_key(company or ""))
            if cid:
                con.execute("UPDATE companies SET status=?, fetched_at=COALESCE(fetched_at,?), updated_at=? "
                            "WHERE id=? AND status IN (?,?)",
                            (pdb.EXTRACTING, pdb.now(), pdb.now(), cid, pdb.QUEUED, pdb.FAILED))

    # PDFs in reports/ that the journal does not know (collected before fetch_reports.py):
    # attach them to the company the model named, so they count as done too.
    legacy = [p for p in REPORTS_DIR.glob("*.pdf") if p.name not in known_paths] if REPORTS_DIR.exists() else []
    print(f"Hashing {len(legacy)} older PDFs that are not in the fetch journal ...")
    for i, pdf in enumerate(legacy, 1):
        cached = ex.load_completed_json(ex.json_path_for_pdf(pdf)) or []
        names_in_rows = [str(r.get("company_name")) for r in cached if str(r.get("company_name")) != "Not found"]
        name = max(set(names_in_rows), key=names_in_rows.count) if names_in_rows else "Unassigned earlier reports"
        key = pdb.company_key(name)
        with pdb.tx(con):
            row = con.execute("SELECT id FROM companies WHERE key=?", (key,)).fetchone()
            if row is None:
                cur = con.execute("INSERT INTO companies(key,name,status,notes,created_at,updated_at,fetched_at) "
                                  "VALUES(?,?,?,?,?,?,?)", (key, name, pdb.EXTRACTING,
                                  "imported from an earlier run (no archive link yet)", pdb.now(), pdb.now(), pdb.now()))
                cid = cur.lastrowid
            else:
                cid = row["id"]
            digest = hashlib.sha256()
            with pdf.open("rb") as handle:
                for block in iter(lambda: handle.read(1 << 20), b""):
                    digest.update(block)
            sha = digest.hexdigest()
            register_document(con, cid, {"local_path": str(pdf), "sha256": sha, "file_role": "reports"})
            if not cached:
                # Not extracted yet and not linked to any company in a list: do not spend API
                # credits on it automatically ("Retry everything that failed" sends it anyway).
                con.execute("UPDATE documents SET status=?, error=?, finished_at=? WHERE company_id=? AND sha256=? "
                            "AND status=?", (pdb.D_FAILED, "older PDF not linked to a company in the list - "
                                             "not extracted automatically", pdb.now(), cid, sha, pdb.D_QUEUED))
        if i % 100 == 0:
            print(f"  {i}/{len(legacy)}")

    # Mark every document that already has a valid checkpoint as done (no API call).
    pending = con.execute("SELECT * FROM documents WHERE status=?", (pdb.D_QUEUED,)).fetchall()
    done = 0
    for doc in pending:
        pdf = Path(doc["local_path"])
        cached = ex.load_completed_json(ex.json_path_for_pdf(pdf)) if pdf.exists() else None
        if cached:
            checkpoint = ex.json_path_for_pdf(pdf)
            when = datetime.fromtimestamp(checkpoint.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            store_rows(con, doc, cached, fingerprint=checkpoint_fingerprint(ex, pdf), finished_at=when)
            done += 1
    for r in con.execute("SELECT id FROM companies WHERE status=?", (pdb.EXTRACTING,)).fetchall():
        finish_company_if_complete(con, r["id"])
    snap = pdb.snapshot(con)
    pdb.log(con, f"Bootstrap: {done} PDFs already extracted were registered; "
                 f"{snap['documents'].get('queued', 0)} PDFs still need extraction.")
    print(json.dumps({"companies": snap["companies"], "documents": snap["documents"]}, indent=2))


# ------------------------------------------------------------------
# Main loop
# ------------------------------------------------------------------
def publish_model_labels(con, ex) -> None:
    labels = pdb.get_control(con, "fingerprint_labels", {}) or {}
    labels.update(ex.FINGERPRINT_LABELS)
    pdb.set_control(con, "fingerprint_labels", labels)
    pdb.set_control(con, "active_model", ex.ACTIVE_MODEL_LABEL)


def redirect_output_when_windowless() -> None:
    """pythonw.exe has no console: send prints to the log file instead of crashing."""
    if sys.stdout is None or sys.stderr is None or os.environ.get("ESG_WORKER_LOG_TO_FILE"):
        LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
        stream = open(LOG_FILE, "a", encoding="utf-8", errors="replace", buffering=1)
        sys.stdout = sys.stderr = stream


def run(exit_when_idle: bool = False, auto: bool = False) -> int:
    redirect_output_when_windowless()
    con = db()
    if auto and pdb.get_control(con, "user_stopped", False):
        return 0            # started by the scheduled task, but a person pressed Stop: stay off
    lock = InstanceLock(LOCK_FILE)
    if not lock.acquire():
        if not auto:
            print("Another pipeline worker is already running - nothing to do.")
        return 0
    pdb.set_control(con, "user_stopped", False)
    try:
        ex = get_extract()      # fail early with a clear message if the API key is missing
    except Exception as error:
        say(f"Cannot start Agent 2 (extract.py): {error}", "error")
        raise
    publish_model_labels(con, ex)
    say(f"Agent 2 extracts with {ex.ACTIVE_MODEL_LABEL}.")

    # Crash recovery: work that was in flight when the worker last stopped.
    with pdb.tx(con):
        con.execute("UPDATE documents SET status=?, attempts=MAX(attempts-1,0) WHERE status=?",
                    (pdb.D_QUEUED, pdb.D_RUNNING))
        con.execute("UPDATE companies SET status=?, fetch_attempts=MAX(fetch_attempts-1,0) WHERE status=?",
                    (pdb.QUEUED, pdb.FETCHING))
    if command() == "stop":
        pdb.set_control(con, "command", "run")
    say(f"Pipeline worker started (pid {os.getpid()}).")

    fetcher = Fetcher()
    extractors = [Extractor(i) for i in range(MAX_EXTRACT_THREADS)]
    fetcher.start()
    for e in extractors:
        e.start()

    idle_since = None
    try:
        while True:
            snap = pdb.snapshot(con)
            busy = fetcher.busy or any(e.busy for e in extractors)
            pending = (snap["companies"].get(pdb.QUEUED, 0) + snap["documents"].get(pdb.D_QUEUED, 0)) > 0
            cmd = command()
            if cmd == "stop" and not busy:
                pdb.set_control(con, "user_stopped", True)   # the watchdog task will not restart it
                break
            until = pdb.get_control(con, "quota_until")
            state = ("stopping" if cmd == "stop" else "paused" if cmd == "pause"
                     else "paused_no_credits" if until and time.time() < until
                     else "working" if busy or pending else "idle")
            set_state(state)
            keep_awake(state in ("working", "paused_no_credits", "stopping"))
            pdb.set_control(con, "heartbeat", {"t": time.time(), "pid": os.getpid(), "state": state})
            if state == "idle":
                idle_since = idle_since or time.time()
                if exit_when_idle and time.time() - idle_since > 20:
                    break
            else:
                idle_since = None
            time.sleep(5)
    except KeyboardInterrupt:
        pdb.set_control(con, "command", "stop")
        fetcher.interrupt()
    finally:
        _stop_all.set()
        for e in extractors:
            e.join(timeout=5)
        set_state("stopped")
        pdb.set_control(con, "heartbeat", {"t": 0, "pid": None, "state": "stopped"})
        if command() == "stop":
            pdb.set_control(con, "command", "run")
        keep_awake(False)
        say("Pipeline worker stopped.")
    return 0


# ------------------------------------------------------------------
# Model test: is Gemini as accurate as GPT-4.1 on YOUR reports?
# ------------------------------------------------------------------
def model_test(models: list[str], sample: int, validated: Path | None, max_mb: float = 18.0) -> int:
    """
    Re-extract a random sample of PDFs that GPT-4.1 already did, with each Gemini model, and score all
    of them against the human-validated database on exactly the same PDFs. Nothing is saved to the
    pipeline database or the checkpoints - this only costs `sample x models` Gemini requests.
    """
    import random
    import pandas as pd
    import pipeline_results as pr

    ex = get_extract()
    if not ex.GEMINI_API_KEY:
        print("Add GEMINI_API_KEY=... to the .env file first.")
        return 1
    if validated is None:
        found = sorted((BASE_DIR / "outputs").glob("Validated_Database*.xlsx"), key=lambda p: p.stat().st_mtime)
        if not found:
            print("No outputs/Validated_Database*.xlsx found - pass --validated path\\to\\file.xlsx")
            return 1
        validated = found[-1]
    va = pd.read_excel(validated)
    validated_keys = {pdb.company_key(c) for c in va["Company"].dropna()}
    con = db()
    docs = [d for d in con.execute(
        "SELECT d.*, c.name company, c.key ckey FROM documents d JOIN companies c ON c.id=d.company_id "
        "WHERE d.status=? AND d.fingerprint=?", (pdb.D_DONE, ex.OPENAI_FINGERPRINT))
        if d["ckey"] in validated_keys and Path(d["local_path"]).exists()
        and Path(d["local_path"]).stat().st_size <= max_mb * 1_000_000]
    if not docs:
        print("No PDFs extracted by GPT-4.1 belong to companies in the validated file.")
        return 1
    pick = random.Random(42).sample(docs, min(sample, len(docs)))
    print(f"Validated file: {validated.name}")
    print(f"Testing {len(pick)} PDFs (already extracted by GPT-4.1) with: {', '.join(models)}")
    print(f"This uses {len(pick) * len(models)} Gemini requests.\n")

    base_label = f"openai:{ex.MODEL} (existing)"
    rows_by_model: dict[str, dict[int, list[dict]]] = {base_label: {}}
    seconds: dict[str, list[float]] = {base_label: []}
    for d in pick:
        rows_by_model[base_label][d["id"]] = [
            dict(r) for r in con.execute("SELECT * FROM metrics WHERE document_id=?", (d["id"],))]
    for model in models:
        label = f"gemini:{model}"
        rows_by_model[label], seconds[label] = {}, []
        for i, d in enumerate(pick, 1):
            pdf = Path(d["local_path"])
            started = time.time()
            try:
                rows = ex.call_gemini_with_retries(pdf, pdf, model=model, max_attempts=3)
            except ex.QuotaExhaustedError as error:
                print(f"  {label}: stopped - {str(error)[:200]}")
                ex.quota_stop.clear()
                break
            except ex.GeminiOverloadedError as error:
                print(f"  {label}: SKIPPED - {error}")
                break
            except Exception as error:
                print(f"  [{i}/{len(pick)}] {label} FAILED on {pdf.name}: {str(error)[:200]}")
                continue
            seconds[label].append(time.time() - started)
            rows_by_model[label][d["id"]] = [dict(r, company_ref=r.get("company_id")) for r in rows]
            print(f"  [{i}/{len(pick)}] {label}: {pdf.name} -> {len(rows)} rows in {seconds[label][-1]:.0f}s")

    meta = {d["id"]: d for d in pick}

    def score(label: str, doc_ids: set):
        records = []
        for doc_id in doc_ids:
            d = meta[doc_id]
            years = json.loads(d["period_years"] or "[]")
            for r in rows_by_model[label][doc_id]:
                records.append({
                    "company": d["company"], "company_key": d["ckey"], "source_file": d["filename"],
                    "company_ref": r.get("company_ref"), "industry": r.get("industry"), "year": r.get("year"),
                    "theme_id": r.get("theme_id"), "metric": r.get("metric"), "value": r.get("value"),
                    "unit": r.get("unit"), "source_page": r.get("source_page"), "confidence": r.get("confidence"),
                    "notes": r.get("notes"), "report_type": d["report_type"],
                    "period_max": max(years) if years else 0, "publication_year": d["publication_year"] or 0})
        final, _ = pr.build_final(pd.DataFrame(records)) if records else (pd.DataFrame(), None)
        if final.empty:
            return 0, {"total": {"validated": 0, "found": 0, "correct": 0, "correct_scale_tolerant": 0},
                       "per_metric": {}}
        return len(final), pr.benchmark(final, va)

    # Each Gemini model is compared with GPT-4.1 on exactly the PDFs that model finished.
    summary, per_metric = [], []
    for label in [m for m in rows_by_model if m != base_label]:
        done_ids = set(rows_by_model[label])
        if not done_ids:
            summary.append({"Model": label, "PDFs compared": 0, "Note": "no PDF finished (overloaded / quota)"})
            continue
        for name in (base_label, label):
            n_values, res = score(name, done_ids)
            t = res["total"]
            secs = seconds.get(name) or []
            summary.append({"Model": name if name != base_label else f"{base_label} on the same PDFs",
                            "PDFs compared": len(done_ids), "Values extracted": n_values,
                            "Validated values (these companies)": t["validated"], "Correct values": t["correct"],
                            "Correct when found": f"{t['correct'] / t['found']:.0%}" if t["found"] else "-",
                            "Seconds per PDF": f"{sum(secs) / len(secs):.0f}" if secs else "-"})
            table = pr.benchmark_table(res)
            table.insert(0, "Model", name)
            table.insert(1, "Compared with", label)
            per_metric.append(table)
    if not per_metric:
        print("\nNo Gemini model finished any PDF - nothing to compare. Try again later.")
        return 1

    out = pd.DataFrame(summary).fillna("")
    print("\nEach Gemini model next to GPT-4.1 on exactly the same PDFs (compare each pair):")
    print(out.to_string(index=False))
    path = BASE_DIR / "outputs" / f"model_test_{datetime.now():%Y-%m-%d_%H%M}.xlsx"
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        out.to_excel(writer, sheet_name="Summary", index=False)
        pd.concat(per_metric).to_excel(writer, sheet_name="Per metric", index=False)
    print(f"\nSaved: {path}")
    return 0


def print_status() -> None:
    snap = pdb.snapshot(db())
    eta = f"{snap['eta_hours']:.1f} h" if snap["eta_hours"] else "-"
    print(f"Worker: {'running' if snap['worker_alive'] else 'not running'} ({snap['state']})")
    print(f"Companies: {snap['companies_done']}/{snap['companies_total']} done  {snap['companies']}")
    print(f"PDFs: {snap['docs_finished']}/{snap['docs_total']} finished  {snap['documents']}")
    print(f"Last hour: {snap['docs_last_hour']} PDFs, {snap['companies_fetched_last_hour']} companies fetched. ETA {eta}")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run")
    p_run.add_argument("--exit-when-idle", action="store_true")
    p_run.add_argument("--auto", action="store_true", help="started by the scheduled task (respects Stop)")
    p_imp = sub.add_parser("import")
    p_imp.add_argument("files", nargs="+", type=Path)
    p_imp.add_argument("--force-rerun", action="store_true")
    p_boot = sub.add_parser("bootstrap")
    p_boot.add_argument("--links", type=Path, default=BASE_DIR / "archive_links.xlsx")
    for name in ("status", "retry-failed", "pause", "resume", "stop"):
        sub.add_parser(name)
    p_test = sub.add_parser("model-test", help="compare Gemini models with GPT-4.1 on validated companies")
    p_test.add_argument("--models", nargs="+", default=None,
                        help="Gemini model IDs (default: GEMINI_MODEL from .env)")
    p_test.add_argument("--sample", type=int, default=15)
    p_test.add_argument("--validated", type=Path, default=None)
    args = parser.parse_args(argv)

    if args.cmd == "run":
        return run(args.exit_when_idle, args.auto)
    if args.cmd == "model-test":
        return model_test(args.models or [get_extract().GEMINI_MODEL], args.sample, args.validated)
    con = db()
    if args.cmd == "import":
        for f in args.files:
            rows, problems = pdb.read_company_rows(f.read_bytes(), f.name)
            for p in problems:
                print("WARNING:", p)
            print(f.name, pdb.import_companies(con, rows, f.name, args.force_rerun))
    elif args.cmd == "bootstrap":
        bootstrap(args.links)
    elif args.cmd == "status":
        print_status()
    elif args.cmd == "retry-failed":
        print("Re-queued (PDFs, companies):", pdb.retry_failed(con))
    elif args.cmd in ("pause", "resume", "stop"):
        pdb.set_control(con, "command", {"pause": "pause", "resume": "run", "stop": "stop"}[args.cmd])
        pdb.set_control(con, "user_stopped", args.cmd == "stop")
        print(f"Sent '{args.cmd}' to the worker.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""
fetch_reports.py - discover, download and screen company ESG report PDFs.

Reads company report-library links from a spreadsheet (archive_links.xlsx by
default), discovers candidate report PDFs on those pages, downloads each
candidate to a temporary folder, inspects it with PyMuPDF to identify the
reporting period and explicitly dated ESG data years, and moves suitable PDFs
into REPORTS_DIR - the folder extract.py reads.

Independence from extract.py:
  * extract.py is never imported or run. Importing it would create folders,
    require OPENAI_API_KEY, scan reports/ and start extraction, because its
    pipeline runs at module level. The few conventions reused here (paths
    resolved from this file's folder, filename sanitising, atomic
    temp-then-replace writes, bounded backoff with jitter, PyMuPDF in a
    child process) are reproduced locally.
  * No OpenAI or other API calls are made.

Screening limits:
  * "kept" means the document passed automated screening (company-level ESG
    content, requested company named, reporting period or dated ESG data in
    YEAR_MIN..YEAR_MAX). It does NOT mean every requested metric is present.
    Metric-level extraction and validation remain extract.py's job.
  * "coverage not yet verified" for a year means no kept document has been
    verified for it yet. It is not evidence that the company did not report.
  * Webpage and PDF content is treated as data only. Nothing found in a page
    or PDF is executed or followed as an instruction.

Run `python fetch_reports.py --help` for options.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import queue
import random
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import unicodedata
import uuid
from collections import Counter, defaultdict, deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, unquote, urljoin, urlsplit, urlunsplit

try:
    import requests
    from bs4 import BeautifulSoup
    MISSING_DEPENDENCY = None
except ImportError as import_error:  # reported by main(); the PDF child needs neither
    requests = None
    BeautifulSoup = None
    MISSING_DEPENDENCY = import_error


# ============================================================
# 1. SETTINGS
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

LINKS_FILE = BASE_DIR / "archive_links.xlsx"

# Target ESG data years (inclusive). Publication year is recorded separately:
# a report published in 2026 whose ESG reporting period is 2025 is in range.
YEAR_MIN = 2018
YEAR_MAX = 2025

# The folder extract.py reads. extract.py scans only the top level of this
# folder (REPORTS_DIR.iterdir()), so kept PDFs are saved directly inside it.
REPORTS_DIR = BASE_DIR / "reports"

# Everything else this script writes lives under FETCH_DIR, which is outside
# REPORTS_DIR, so extract.py never sees temporary or review files.
FETCH_DIR = BASE_DIR / "fetch_work"
FETCH_LOG = FETCH_DIR / "fetch_log.jsonl"            # append-only journal
FETCH_SUMMARY = FETCH_DIR / "fetch_summary.json"     # regenerated from journal
COVERAGE_CSV = FETCH_DIR / "company_coverage.csv"    # one row per company
NEEDS_REVIEW_DIR = FETCH_DIR / "needs_review"
TEMP_DOWNLOAD_DIR = FETCH_DIR / "tmp"
DRY_RUN_DIR = FETCH_DIR / "dry_runs"
HASH_CACHE_FILE = FETCH_DIR / "hash_cache.json"

# Companies processed simultaneously. Requests to the same domain are still
# spaced by DOMAIN_DELAY_SECONDS across all workers.
MAX_WORKERS = 5

# Retries after the first attempt, for transient errors only (timeouts,
# connection resets, temporary DNS failures, HTTP 408/425/429/5xx).
MAX_RETRIES = 3
CONNECT_TIMEOUT_SECONDS = 15
READ_TIMEOUT_SECONDS = 60
RETRY_BASE_DELAY_SECONDS = 5      # 5s, 10s, 20s ...
RETRY_MAX_DELAY_SECONDS = 60
RETRY_JITTER_SECONDS = 1.5
MAX_RETRY_AFTER_SECONDS = 180     # longer Retry-After values are not waited for

# Minimum gap between requests to the same registrable domain (for example
# all *.q4cdn.com hosts share one slot), shared by every worker thread.
DOMAIN_DELAY_SECONDS = 2.0

# Discovery bounds, per company (shared by all of a company's sources).
MAX_ARCHIVE_PAGES_PER_COMPANY = 40
MAX_CRAWL_DEPTH = 2               # 0 = the supplied page only
MAX_BROWSER_PAGES_PER_COMPANY = 6
MAX_CANDIDATES_PER_COMPANY = 80   # documents downloaded and screened

# Matches extract.py's MAX_COMPRESSION_INPUT_MB: extract.py skips PDFs of
# this size or larger, so larger files are logged as "oversized" instead.
MAX_PDF_SIZE_MB = 100
MAX_HTML_BYTES = 5_000_000

USE_HEAD_REQUESTS = True          # optional size/type pre-check; GET decides
USE_BROWSER_FALLBACK = True       # Playwright, for JavaScript-driven archives
BROWSER_NAV_TIMEOUT_MS = 45_000
BROWSER_TASK_TIMEOUT_SECONDS = 300
BROWSER_MAX_EXPAND_CLICKS = 20

# PDF inspection runs in separate child processes (never in threads).
PDF_ANALYSIS_PROCESSES = 2
PDF_ANALYSIS_TIMEOUT_SECONDS = 300
PDF_OPENING_PAGES = 8
PDF_MAX_PAGES_SCANNED = 600

# Links whose own label/filename only names years before this are skipped
# without downloading (e.g. "Annual Report 2012"). Content decides otherwise.
LABEL_YEAR_SKIP_BEFORE = YEAR_MIN - 1

# Also treat URLs found in the optional "notes" column as extra sources.
USE_NOTES_URLS = True

# Skip pages and files that a site's robots.txt disallows for crawlers
# (recorded as access-restricted). An unreachable robots.txt allows all.
RESPECT_ROBOTS_TXT = True

PROGRESS_INTERVAL_SECONDS = 60

# Some sites (for example sec.gov) require a contact address in the
# User-Agent. Set CONTACT_EMAIL to your own address if you crawl them.
CONTACT_EMAIL = ""
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36 ESG-research-fetcher/1.0"
)


# ============================================================
# 2. STATUSES AND CLASSIFICATION PATTERNS
# ============================================================

STATUS_KEPT = "kept"
STATUS_ALREADY = "skipped-already-downloaded"
STATUS_DUPLICATE = "skipped-duplicate"
STATUS_OUT_OF_RANGE = "skipped-out-of-range"
STATUS_NOT_RELEVANT = "skipped-not-relevant"
STATUS_REVIEW = "needs-review"
STATUS_DOWNLOAD_FAILED = "download-failed"
STATUS_ACCESS = "access-restricted"
STATUS_OVERSIZED = "oversized"
STATUS_ARCHIVE_UNREACHABLE = "archive-unreachable"
STATUS_INVALID_INPUT = "invalid-input"
STATUS_INPUT_WARNING = "input-warning"
STATUS_DRY_RUN = "dry-run-would-download"
SOURCE_COMPLETE = "discovery-complete"
SOURCE_LIMITED = "discovery-limited"

# Document statuses whose record points at a file on disk.
HOLDS_FILE = {STATUS_KEPT, STATUS_REVIEW, STATUS_ALREADY}
# Statuses retried only with --retry-failed.
RETRYABLE_DOC = {STATUS_DOWNLOAD_FAILED, STATUS_ACCESS, STATUS_OVERSIZED}
RETRYABLE_SOURCE = {STATUS_ARCHIVE_UNREACHABLE, STATUS_ACCESS}
# Settled outcomes that are never re-evaluated automatically.
SETTLED_DOC = {STATUS_OUT_OF_RANGE, STATUS_NOT_RELEVANT}

# All patterns below run on fold()ed text: lower case, accents removed.
ESG_TERMS_RE = re.compile(
    r"sustainab|\besg\b|\bcsr\b|responsib|corporate citizenship|\bimpact\b"
    r"|integrated (?:annual )?report|non[- ]?financial|\bclimate\b|\btcfd\b"
    r"|\bgri\b|\bsasb\b|\bcdp\b|carbon|environmental|social report|diversity"
    r"|data ?book|esg data|performance data|fact ?sheet|tear ?sheet|\bcsrd\b"
    r"|\besrs\b|stewardship|modern slavery|human rights report"
    r"|vastuullisuu|yritysvastuu|kestav|hallbarhet|baerekraft|baredygtig"
    r"|baeredygtig|nachhaltig|duurzaam|durabilit|developpement durable"
    r"|responsabilit|\brse\b|sostenib|\brsc\b|sustentab|zrownowa|odpowiedzial"
    r"|\bdnf\b|\beinf\b|informacion no financiera|non finanziaria"
)
ANNUAL_TERMS_RE = re.compile(
    r"annual (?:report|review|accounts|financial report)|\b10[- ]?k\b|\b20[- ]?f\b"
    r"|registration document|document de reference|report and accounts"
    r"|year in review|vuosikertomus|toimintakertomus|vuosiraportti"
    r"|tilinpaatos|geschaftsbericht|jahresbericht|jahresfinanzbericht"
    r"|arsredovisning|arsrapport|aarsrapport|arsberetning|jaarverslag"
    r"|jaarrapport|rapport annuel|rapport financier annuel|informe anual"
    r"|memoria anual|informe integrado|cuentas anuales|relazione annuale"
    r"|relazione finanziaria annuale|bilancio|relatorio anual"
    r"|relatorio e contas|relatorio integrado|raport roczny"
)
# Excluded even when an ESG word is present ("ESG presentation", "policy").
STRONG_EXCLUDE_RE = re.compile(
    r"presentation|webcast|transcript|\bproxy\b|def ?14a|invitation|notice of"
    r"|general meeting|\bagm\b|hauptversammlung|yhtiokokous|prospectus"
    r"|\bpolicy\b|policies|code of conduct|certificate|financing framework"
    r"|bond framework|articles of association|bylaws|\bminutes\b"
)
# Excluded unless an ESG word is also present.
WEAK_EXCLUDE_RE = re.compile(
    r"interim|quarter|\bq[1-4]\b|half[- ]?year|\bh[12]\b|semi[- ]?annual"
    r"|six months|nine months|three months|osavuosikatsaus|puolivuosikatsaus"
    r"|liiketoimintakatsaus|zwischenbericht|quartal|halbjahr|delarsrapport"
    r"|kvartal|halvar|semestr|trimestr|earnings|results? (?:release|announcement)"
    r"|dividend|press release|pressemitteilung|tiedote|\b8[- ]?k\b|\b10[- ]?q\b"
    r"|\b6[- ]?k\b|remuneration|compensation|verguetung|palkitsemis"
    r"|financial calendar|governance statement"
)
# Unambiguous fund/stewardship-level documents (company-level ESG reports
# that merely mention stewardship are judged on content instead).
FUND_LINK_RE = re.compile(
    r"\bsfdr\b|principal adverse|\bpai\b|\bfunds?\b|proxy voting"
    r"|voting (?:record|report)|pri (?:transparency|assessment)"
    r"|portfolio (?:esg|carbon|climate)|investment stewardship|stewardship code"
)
FOLLOW_RE = re.compile(
    r"report|publication|library|archive|download|document|investor|financial"
    r"|raportit|julkaisu|bericht|publikation|rapport|informe|publicacion"
    r"|relatorio|pubblicazion|documenti|documentos|sijoittaj|\bir\b"
)
AVOID_RE = re.compile(
    r"career|\bjobs?\b|vacanc|recruit|\bnews\b|press|\bmedia\b|\bblog|\bevents?\b"
    r"|webcast|contact|login|log-in|sign-?in|register|subscribe|newsletter"
    r"|cookie|privacy|legal|\bterms\b|disclaimer|sitemap|search|\bcart\b|basket"
    r"|\bshop|\bstore\b|product|\bbrands?\b|\bfaq|share-?price|stock|quote"
    r"|calculator|alert|calendar|\bagm\b|general-meeting|board-of|management-team"
    r"|\bhistory\b|locations|podcast|video"
)
LOAD_MORE_RE = re.compile(
    r"^(?:load|show|view|see|display) (?:more|all|older|previous)"
    r"|more reports|older reports|previous reports|report archive"
    r"|nayta lisaa|lataa lisaa|mehr (?:anzeigen|laden)|alle anzeigen|voir plus"
    r"|afficher plus|ver mas|mostrar mas|cargar mas|mostra (?:altro|di piu)"
    r"|visa (?:fler|mer|alla)|vis (?:flere|mer|alle)|toon meer|meer laden"
    r"|ver mais|carregar mais|pokaz wiecej|^more$|^\+$"
)
NEXT_RE = re.compile(
    r"^(?:next|next page|older|older posts|›|»|>|>>|seuraava|weiter|nachste"
    r"|suivant|siguiente|successivo|successiva|nasta|neste|volgende|proxima"
    r"|nastepna)$"
)
CHALLENGE_RE = re.compile(
    r"cf-challenge|challenge-platform|cf_chl_|verify you are human"
    r"|are you a robot|i am not a robot|complete the security check"
    r"|captcha-delivery|px-captcha|incapsula incident|request unsuccessful"
    r"|attention required|access denied"
)
NON_HTML_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico", ".bmp", ".tif",
    ".tiff", ".mp4", ".mov", ".avi", ".mp3", ".wav", ".zip", ".rar", ".7z",
    ".gz", ".xls", ".xlsx", ".xlsm", ".csv", ".doc", ".docx", ".ppt", ".pptx",
    ".css", ".js", ".json", ".xml", ".rss", ".ics", ".txt", ".exe", ".msi",
}
DATA_FILE_EXTENSIONS = {".xls", ".xlsx", ".xlsm", ".csv", ".doc", ".docx", ".zip"}
DOWNLOAD_HINT_RE = re.compile(
    r"/download|download=|[?&](?:file|doc|document|attachment|asset|filename"
    r"|fileid|docid)=|getfile|get_file|getdocument|/document/load"
    r"|/doc_downloads/|/attachment|/blob|/content/dam/|/fileadmin/"
    r"|/wp-content/uploads/|/sites/default/files/|\.ashx|/static-files/"
    r"|/dam/|/files/",
    re.IGNORECASE,
)


# ============================================================
# 3. SMALL HELPERS
# ============================================================

print_lock = threading.Lock()


def say(message: str) -> None:
    with print_lock:
        print(message, flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


_FOLD_TABLE = str.maketrans({"ß": "ss", "æ": "ae", "Æ": "ae", "ø": "o", "Ø": "o",
                             "œ": "oe", "Œ": "oe", "ł": "l", "Ł": "l", "đ": "d"})


def fold(text) -> str:
    """Lower-case, accent-free text for keyword matching."""
    if not text:
        return ""
    text = str(text).translate(_FOLD_TABLE)
    text = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in text if not unicodedata.combining(ch)).lower()


def squash(text, limit: int = 300) -> str:
    """Collapse whitespace and cap length, for evidence excerpts and labels."""
    return re.sub(r"\s+", " ", str(text or "")).strip()[:limit]


def safe_name_part(text: str, max_length: int) -> str:
    """
    Windows-safe filename fragment. Same idea as extract.py's safe_filename
    (letters, digits, "-", "_" and "." only) but ASCII-folded, with repeated
    separators collapsed and a length cap so paths stay short.
    """
    ascii_text = unicodedata.normalize("NFKD", str(text).translate(_FOLD_TABLE))
    ascii_text = ascii_text.encode("ascii", "ignore").decode("ascii")
    cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in ascii_text)
    cleaned = re.sub(r"_+", "_", cleaned)
    cleaned = re.sub(r"\.{2,}", ".", cleaned).strip("._-")
    return cleaned[:max_length].rstrip("._-")


_MULTI_PART_SUFFIXES = {
    "co.uk", "org.uk", "ac.uk", "gov.uk", "plc.uk", "com.au", "net.au",
    "org.au", "co.nz", "co.jp", "or.jp", "ne.jp", "co.za", "co.ke", "com.br",
    "com.mx", "com.cn", "com.hk", "com.sg", "co.in", "co.il", "com.tr",
    "com.ng", "co.kr", "com.my", "com.ar", "com.co", "com.pe", "co.th",
    "com.tw", "com.ph", "com.eg", "com.sa", "com.mt", "com.cy", "co.ma",
    "com.gh", "co.tz", "co.ug", "co.zw", "com.pk", "com.vn", "com.pl",
    "co.mu", "com.mu", "co.id", "com.qa", "com.kw", "co.bw", "com.na",
}


def registrable_domain(host: str | None) -> str:
    """Approximate eTLD+1, used for same-site checks and shared throttling."""
    host = (host or "").lower().strip(".")
    if not host or re.fullmatch(r"[\d.]+|\[[0-9a-f:]+\]", host) or "." not in host:
        return host
    labels = host.split(".")
    if len(labels) >= 3 and ".".join(labels[-2:]) in _MULTI_PART_SUFFIXES:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def strip_fragment(url: str) -> str:
    """Drop only the #fragment (never sent to servers). Queries are kept."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def url_extension(url: str) -> str:
    path = unquote(urlsplit(url).path).lower().rstrip("/")
    name = path.rsplit("/", 1)[-1].split(";", 1)[0]
    return os.path.splitext(name)[1]


def url_filename(url: str) -> str:
    path = unquote(urlsplit(url).path).rstrip("/")
    return path.rsplit("/", 1)[-1]


def pdf_hint(url: str, link_text: str = "", type_attr: str = "",
             has_download_attr: bool = False) -> str | None:
    """
    How strongly a link looks like a PDF. URLs need not end in .pdf: query
    strings and download endpoints are common. None means "treat as a page".
    """
    extension = url_extension(url)
    if extension == ".pdf":
        return "pdf-extension"
    for _, value in parse_qsl(urlsplit(url).query, keep_blank_values=True):
        if value.lower().split("?")[0].endswith(".pdf"):
            return "pdf-in-query"
    if extension in NON_HTML_EXTENSIONS:
        return None
    if "pdf" in (type_attr or "").lower() or re.search(r"\bpdf\b", fold(link_text)):
        return "link-says-pdf"
    if DOWNLOAD_HINT_RE.search(url):
        return "download-endpoint"
    if has_download_attr:
        return "download-attribute"
    return None


_YEAR_LABEL_RE = re.compile(
    r"(?<![\d])(?:fy\s?)?((?:19[89]|20[0-4])\d)(?:\s*[/\-–]\s*((?:19|20)?\d{2}))?(?![\d])"
)
_FY_SHORT_RE = re.compile(r"\bfy\s?'?(\d{2})(?:\s*[/\-–]\s*(\d{2}))?\b")


def label_years(*texts: str) -> list[int]:
    """Years named in a link label or filename - a pre-download hint only."""
    years = set()
    for text in texts:
        folded = fold(text)
        for match in _YEAR_LABEL_RE.finditer(folded):
            first = int(match.group(1))
            years.add(first)
            if match.group(2):
                second = match.group(2)
                second_year = int(second) if len(second) == 4 else (first // 100) * 100 + int(second)
                if 0 < second_year - first <= 1:
                    years.add(second_year)
        for match in _FY_SHORT_RE.finditer(folded):
            if int(match.group(1)) < 50:
                years.add(2000 + int(match.group(1)))
            if match.group(2) and int(match.group(2)) < 50:
                years.add(2000 + int(match.group(2)))
    return sorted(years)


# ============================================================
# 4. SPREADSHEET INPUT
# ============================================================

HEADER_ALIASES = {
    "company": {"company", "company_name", "companyname", "name"},
    "archive_url": {"archive_url", "archive_urls", "archive", "archive_link",
                    "archive_links", "report_archive", "url", "urls"},
    "direct_pdf_links": {"direct_pdf_links", "direct_pdf_link", "direct_pdf_url",
                         "direct_pdf_urls", "pdf_url", "pdf_urls", "pdf_links",
                         "pdf_link", "direct_links"},
    "notes": {"notes", "note", "comments", "comment"},
}
_HYPERLINK_FORMULA_RE = re.compile(r'^=\s*HYPERLINK\(\s*"([^"]+)"', re.IGNORECASE)


class InputError(Exception):
    """The links file cannot be used at all (missing, unreadable, no headers)."""


@dataclass(frozen=True)
class Source:
    company: str
    url: str
    kind: str          # "archive", "direct-pdf" or "notes-link"
    row: int
    column: str


def normalise_header(value) -> str:
    return re.sub(r"[\s\-]+", "_", str(value or "").strip().lower())


def map_headers(headers: list) -> dict[str, int]:
    found: dict[str, int] = {}
    for index, header in enumerate(headers):
        key = normalise_header(header)
        for canonical, aliases in HEADER_ALIASES.items():
            if key in aliases:
                if canonical in found:
                    raise InputError(
                        f"Ambiguous headers: both column {found[canonical] + 1} and "
                        f"column {index + 1} look like '{canonical}'."
                    )
                found[canonical] = index
    missing = [name for name in ("company", "archive_url") if name not in found]
    if missing:
        raise InputError(
            f"Required column(s) missing: {', '.join(missing)}. "
            f"Headers found: {[str(h) for h in headers if h is not None]}"
        )
    return found


def split_urls(text: str) -> list[str]:
    """Split a cell holding one or several URLs (';', '|', newlines, spaces)."""
    tokens = []
    for token in re.split(r"[\s;|]+", str(text).strip()):
        tokens.extend(re.split(r",(?=\s*(?:https?://|www\.))", token))
    return [t.strip().strip("'\"<>").rstrip(",") for t in tokens if t.strip().strip("'\"<>")]


def normalise_input_url(text: str) -> tuple[str | None, str | None]:
    """Return (url, problem). The URL is otherwise kept exactly as supplied."""
    url = text.strip()
    note = None
    if url.lower().startswith("www."):
        url = "https://" + url
        note = f"no scheme given; using {url}"
    parts = urlsplit(url)
    host = parts.hostname or ""
    if parts.scheme.lower() not in ("http", "https"):
        return None, f"not an http(s) URL: {text!r}"
    if not host or (" " in url) or not ("." in host or host == "localhost"):
        return None, f"invalid URL: {text!r}"
    return url, note


@dataclass
class CellReading:
    urls: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    error: str | None = None


def read_cell_urls(display, link_target: str | None, formula: str | None = None) -> CellReading:
    """
    Turn one cell into URLs. Uses the real hyperlink target when the cell
    shows a friendly label, and reports cells that are ambiguous or of an
    unsupported type instead of guessing silently.
    """
    reading = CellReading()
    if formula:
        match = _HYPERLINK_FORMULA_RE.match(formula)
        if match:
            link_target = link_target or match.group(1)
        elif display is None:
            reading.error = f"formula without a cached URL value: {formula[:80]!r}"
            return reading
    if display is not None and not isinstance(display, str):
        if not link_target:
            reading.error = f"unsupported cell value of type {type(display).__name__}: {display!r}"
            return reading
        display = str(display)
    text_urls = [u for u in split_urls(display) if re.match(r"(?i)https?://|www\.", u)] if display else []
    if display and display.strip() and not text_urls and not link_target:
        if re.match(r"\s*[a-z][a-z0-9+.-]*://", display, re.IGNORECASE):
            reading.error = f"not an http(s) URL: {squash(display, 80)!r}"
        else:
            reading.error = f"cell text is not a URL: {squash(display, 80)!r}"
        return reading
    if link_target:
        target_urls = [u for u in split_urls(link_target) if re.match(r"(?i)https?://|www\.", u)]
        if not target_urls:
            reading.warnings.append(f"hyperlink target is not a web URL: {link_target[:80]!r}")
        elif not text_urls:
            reading.warnings.append(
                f"used hyperlink target behind label {squash(display, 60)!r}" if display else
                "used hyperlink target of an empty-looking cell"
            )
            text_urls = target_urls
        elif not set(target_urls) <= set(text_urls):
            reading.warnings.append(
                "ambiguous cell: displayed URL differs from hyperlink target "
                f"({target_urls[0][:120]}); using the displayed URL"
            )
    reading.urls = text_urls
    return reading


def _iter_excel_rows(path: Path):
    from openpyxl import load_workbook

    try:
        formulas = load_workbook(path, data_only=False)
        values = load_workbook(path, data_only=True)
    except Exception as error:
        raise InputError(f"Cannot open {path}: {type(error).__name__}: {error}") from error

    for sheet_f, sheet_v in zip(formulas.worksheets, values.worksheets):
        headers = [cell.value for cell in next(sheet_f.iter_rows(min_row=1, max_row=1), [])]
        try:
            columns = map_headers(headers)
        except InputError:
            continue
        for row_f, row_v in zip(sheet_f.iter_rows(min_row=2), sheet_v.iter_rows(min_row=2)):
            cells = {}
            for name, index in columns.items():
                if index >= len(row_f):
                    cells[name] = (None, None, None)
                    continue
                cell_f, cell_v = row_f[index], row_v[index]
                raw = cell_f.value
                formula = raw if isinstance(raw, str) and raw.startswith("=") else None
                display = cell_v.value if formula else raw
                target = None
                if cell_f.hyperlink is not None:
                    target = cell_f.hyperlink.target or None
                    if not target and cell_f.hyperlink.location:
                        target = f"#internal:{cell_f.hyperlink.location}"
                cells[name] = (display, target, formula)
            yield row_f[0].row, cells
        return
    raise InputError(
        f"No sheet in {path.name} has the required 'company' and 'archive_url' headers."
    )


def _iter_csv_rows(path: Path):
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise InputError(f"Cannot decode {path.name} as UTF-8 or Windows-1252.")
    try:
        dialect = csv.Sniffer().sniff(text[:4096], delimiters=",;\t")
    except csv.Error:
        dialect = csv.excel
    rows = list(csv.reader(text.splitlines(), dialect))
    if not rows:
        raise InputError(f"{path.name} is empty.")
    columns = map_headers(rows[0])
    for number, row in enumerate(rows[1:], start=2):
        cells = {}
        for name, index in columns.items():
            value = row[index] if index < len(row) else None
            value = value if value not in ("",) else None
            formula = value if isinstance(value, str) and value.startswith("=") else None
            cells[name] = (None if formula else value, None, formula)
        yield number, cells


def read_links_file(path: Path) -> tuple[dict[str, list[Source]], list[dict]]:
    """
    Return ({company: [Source, ...]}, issue records). Company names are kept
    as supplied (surrounding whitespace trimmed). Repeated company+URL pairs
    are merged; distinct URLs for the same company are all kept.
    """
    if not path.exists():
        raise InputError(f"Links file not found: {path}")
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        rows = _iter_excel_rows(path)
    elif suffix in (".csv", ".txt"):
        rows = _iter_csv_rows(path)
    else:
        raise InputError(f"Unsupported links file type {suffix!r}; use .xlsx, .xlsm or .csv")

    companies: dict[str, list[Source]] = {}
    seen: set[tuple[str, str]] = set()
    issues: list[dict] = []
    duplicates = 0

    def issue(status, row, column, value, reason, company=None):
        issues.append({"record_type": "input", "status": status, "row": row,
                       "column": column, "company": company,
                       "value": squash(value, 200), "reason": reason})

    for row_number, cells in rows:
        company_raw = cells.get("company", (None, None, None))[0]
        company = squash(company_raw, 300) if company_raw is not None else ""
        readings = []
        for column, kind in (("archive_url", "archive"), ("direct_pdf_links", "direct-pdf")):
            if column not in cells:
                continue
            display, target, formula = cells[column]
            if display is None and target is None and formula is None:
                continue
            reading = read_cell_urls(display, target, formula)
            readings.append((column, kind, display if display is not None else target, reading))
        if USE_NOTES_URLS and "notes" in cells and isinstance(cells["notes"][0], str):
            note_urls = re.findall(r"https?://[^\s;|,)\]]+", cells["notes"][0])
            if note_urls:
                readings.append(("notes", "notes-link", cells["notes"][0],
                                 CellReading(urls=[u.rstrip(".") for u in note_urls])))

        has_any_value = any(r[3].urls or r[3].error for r in readings)
        if not company and not has_any_value:
            continue  # blank row
        if not company:
            issue(STATUS_INVALID_INPUT, row_number, "company", "",
                  "missing company name; row skipped")
            continue

        accepted = 0
        for column, kind, raw_value, reading in readings:
            if reading.error:
                issue(STATUS_INVALID_INPUT, row_number, column, raw_value, reading.error, company)
            for warning in reading.warnings:
                issue(STATUS_INPUT_WARNING, row_number, column, raw_value, warning, company)
            for candidate in reading.urls:
                url, problem = normalise_input_url(candidate)
                if url is None:
                    issue(STATUS_INVALID_INPUT, row_number, column, candidate, problem, company)
                    continue
                if problem:
                    issue(STATUS_INPUT_WARNING, row_number, column, candidate, problem, company)
                key = (company, url)
                if key in seen:
                    duplicates += 1
                    continue
                seen.add(key)
                companies.setdefault(company, []).append(
                    Source(company=company, url=url, kind=kind, row=row_number, column=column))
                accepted += 1
        if accepted == 0 and not has_any_value:
            issue(STATUS_INVALID_INPUT, row_number, "archive_url", "",
                  "missing URL; row skipped", company)

    if duplicates:
        issues.append({"record_type": "input", "status": STATUS_INPUT_WARNING,
                       "reason": f"{duplicates} repeated company+URL pair(s) merged"})
    return companies, issues


# ============================================================
# 5. JOURNAL, STATE AND FILE INDEX
# ============================================================

_STOP_SENTINEL = object()


def atomic_write_text(path: Path, text: str) -> None:
    """Write a temporary file next to the target, then replace the target."""
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex[:8]}.tmp")
    with temporary.open("w", encoding="utf-8", newline="") as handle:
        handle.write(text)
    os.replace(temporary, path)


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


class Journal:
    """
    Append-only JSON-lines journal owned by one writer thread. Workers only
    enqueue records, so concurrent updates can never interleave or overwrite
    each other. Every batch is flushed and fsynced before the next one.
    """

    def __init__(self, path: Path):
        self.path = path
        self.queue: queue.Queue = queue.Queue()
        self.error: Exception | None = None
        self.written = 0
        self.thread = threading.Thread(target=self._run, name="journal-writer", daemon=True)
        self.thread.start()

    def write(self, record: dict) -> None:
        record.setdefault("timestamp", now_iso())
        self.queue.put(record)

    def _run(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8", newline="\n") as handle:
                stopping = False
                while not stopping:
                    batch = [self.queue.get()]
                    while True:
                        try:
                            batch.append(self.queue.get_nowait())
                        except queue.Empty:
                            break
                    for item in batch:
                        if item is _STOP_SENTINEL:
                            stopping = True
                            continue
                        handle.write(json.dumps(item, ensure_ascii=False, default=str) + "\n")
                        self.written += 1
                    handle.flush()
                    os.fsync(handle.fileno())
        except Exception as error:  # surfaced in the final summary
            self.error = error
            say(f"JOURNAL WRITE ERROR ({self.path}): {type(error).__name__}: {error}")

    def close(self) -> None:
        self.queue.put(_STOP_SENTINEL)
        self.thread.join(timeout=60)


class FetchState:
    """Latest known record per document, source and candidate, from the journal."""

    def __init__(self):
        self.lock = threading.RLock()
        self.docs: dict[tuple[str, str], dict] = {}
        self.sources: dict[tuple[str, str], dict] = {}
        self.candidates: dict[tuple[str, str], dict[str, dict]] = defaultdict(dict)
        self.by_hash: dict[str, dict] = {}
        self.url_holder: dict[str, dict] = {}
        self.bad_lines = 0

    @classmethod
    def load(cls, path: Path) -> "FetchState":
        state = cls()
        if path.exists():
            with path.open("r", encoding="utf-8", errors="replace") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        state.bad_lines += 1   # e.g. a line cut off by a crash
                        continue
                    if isinstance(record, dict):
                        state.apply(record)
        return state

    def apply(self, record: dict) -> None:
        kind = record.get("record_type")
        with self.lock:
            if kind == "document":
                url = record.get("original_pdf_url")
                self.docs[(record.get("company"), url)] = record
                if record.get("status") in HOLDS_FILE and record.get("local_path"):
                    if record.get("sha256"):
                        self.by_hash[record["sha256"]] = record
                    self.url_holder[url] = record
            elif kind == "source":
                self.sources[(record.get("company"), record.get("input_url"))] = record
            elif kind == "candidate":
                key = (record.get("company"), record.get("input_url"))
                self.candidates[key][record.get("url")] = record

    @staticmethod
    def _file_exists(record: dict | None) -> bool:
        return bool(record and record.get("local_path") and Path(record["local_path"]).is_file())

    def holder_for_url(self, url: str) -> dict | None:
        with self.lock:
            record = self.url_holder.get(url)
        return record if self._file_exists(record) else None

    def holder_for_hash(self, sha: str) -> dict | None:
        with self.lock:
            record = self.by_hash.get(sha)
        return record if self._file_exists(record) else None

    def kept_records(self, company: str) -> list[dict]:
        with self.lock:
            return [r for (c, _), r in self.docs.items()
                    if c == company and r.get("file_role") == "reports"
                    and r.get("status") in HOLDS_FILE]


class FileIndex:
    """SHA-256 of PDFs already in REPORTS_DIR (top level) and NEEDS_REVIEW_DIR."""

    def __init__(self):
        self.lock = threading.Lock()
        self.by_hash: dict[str, Path] = {}

    def build(self, folders: list[Path], cache_path: Path, write_cache: bool) -> int:
        try:
            cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
        except (OSError, json.JSONDecodeError):
            cache = {}
        fresh = {}
        for folder in folders:
            if not folder.is_dir():
                continue
            for path in folder.iterdir():
                if not (path.is_file() and path.suffix.lower() == ".pdf"):
                    continue
                stat = path.stat()
                cached = cache.get(str(path))
                if cached and cached[0] == stat.st_size and cached[1] == stat.st_mtime_ns:
                    sha = cached[2]
                else:
                    try:
                        sha = sha256_file(path)
                    except OSError:
                        continue
                fresh[str(path)] = [stat.st_size, stat.st_mtime_ns, sha]
                self.by_hash.setdefault(sha, path)
        if write_cache:
            try:
                atomic_write_text(cache_path, json.dumps(fresh))
            except OSError:
                pass
        return len(fresh)

    def find(self, sha: str) -> Path | None:
        with self.lock:
            path = self.by_hash.get(sha)
        return path if path and path.is_file() else None

    def add(self, sha: str, path: Path) -> None:
        with self.lock:
            self.by_hash.setdefault(sha, path)


class Stats:
    """Thread-safe counters for the periodic progress line."""

    def __init__(self, total_companies: int):
        self.lock = threading.Lock()
        self.counts: Counter = Counter()
        self.total_companies = total_companies

    def add(self, key: str, amount: int = 1) -> None:
        with self.lock:
            self.counts[key] += amount

    def line(self) -> str:
        with self.lock:
            c = Counter(self.counts)
        return (
            f"companies {c['companies_done']}/{self.total_companies} | "
            f"links discovered {c['candidates']} | kept {c[STATUS_KEPT]} | "
            f"already had {c[STATUS_ALREADY]} | duplicates {c[STATUS_DUPLICATE]} | "
            f"needs review {c[STATUS_REVIEW]} | access issues {c['access_issues']} | "
            f"download failures {c[STATUS_DOWNLOAD_FAILED]} | oversized {c[STATUS_OVERSIZED]} | "
            f"out of range {c[STATUS_OUT_OF_RANGE]} | not relevant {c[STATUS_NOT_RELEVANT]}"
            + (f" | dry-run candidates {c[STATUS_DRY_RUN]}" if c[STATUS_DRY_RUN] else "")
        )


# ============================================================
# 6. NETWORK: THROTTLING, RETRIES AND ERROR CLASSIFICATION
# ============================================================

class StopRequested(Exception):
    """Ctrl+C was pressed: unwind without recording a result for the item."""


class FetchError(Exception):
    """A request failed. `kind` drives the logged status."""

    def __init__(self, kind: str, message: str, *, status: int | None = None,
                 attempts: int = 0, final_url: str | None = None, size: int | None = None):
        super().__init__(message)
        self.kind = kind
        self.status = status
        self.attempts = attempts
        self.final_url = final_url
        self.size = size


TRANSIENT_HTTP = {408, 425, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 529}
ACCESS_HTTP = {401, 403, 407, 451}
GONE_HTTP = {404, 410}


class DomainThrottle:
    """
    Reserves request slots per registrable domain, shared by every thread
    (including the browser thread), so parallel workers never hammer one
    site or one shared document host.
    """

    def __init__(self, delay_seconds: float):
        self.delay = delay_seconds
        self.next_slot: dict[str, float] = {}
        self.lock = threading.Lock()

    @staticmethod
    def key(url: str) -> str:
        return registrable_domain(urlsplit(url).hostname)

    def wait(self, url: str, stop_event: threading.Event) -> None:
        key = self.key(url)
        with self.lock:
            now = time.monotonic()
            slot = max(now, self.next_slot.get(key, 0.0))
            self.next_slot[key] = slot + self.delay
        if slot > now and stop_event.wait(slot - now):
            raise StopRequested()

    def penalise(self, url: str, seconds: float) -> None:
        """Honour Retry-After for every worker using this domain."""
        key = self.key(url)
        with self.lock:
            self.next_slot[key] = max(self.next_slot.get(key, 0.0), time.monotonic() + seconds)


_PERMANENT_DNS_ERRNOS = {getattr(socket, "EAI_NONAME", -2), 11001, 11004, -2, -5}
_TEMPORARY_DNS_ERRNOS = {getattr(socket, "EAI_AGAIN", -3), 11002, -3}
_resolver_check = {"checked_at": -1e9, "ok": True}
_resolver_lock = threading.Lock()


def resolver_working() -> bool:
    """
    Whether DNS works at all. A "host not found" while a well-known name
    also fails to resolve is a local network problem, not a dead hostname.
    """
    with _resolver_lock:
        if time.monotonic() - _resolver_check["checked_at"] < 30:
            return _resolver_check["ok"]
    try:
        socket.getaddrinfo("example.com", 443)
        ok = True
    except OSError:
        ok = False
    with _resolver_lock:
        _resolver_check.update(checked_at=time.monotonic(), ok=ok)
    return ok


def classify_dns_error(error: BaseException) -> str | None:
    """Return "dns-permanent", "dns-temporary" or None (not a DNS error)."""
    seen, stack = set(), [error]
    while stack:
        current = stack.pop()
        if current is None or id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, socket.gaierror):
            if current.errno in _TEMPORARY_DNS_ERRNOS:
                return "dns-temporary"
            if current.errno in _PERMANENT_DNS_ERRNOS:
                return "dns-permanent"
            return "dns-temporary"
        stack.extend([getattr(current, "__cause__", None), getattr(current, "__context__", None)])
        reason = getattr(current, "reason", None)
        if isinstance(reason, BaseException):
            stack.append(reason)
        stack.extend(arg for arg in getattr(current, "args", ()) if isinstance(arg, BaseException))
    text = str(error)
    if re.search(r"Errno 1100[14]\]|Errno -[25]\]|Name or service not known|nodename nor servname", text):
        return "dns-permanent"
    if re.search(r"Errno 11002\]|Errno -3\]|Temporary failure in name resolution|getaddrinfo failed"
                 r"|NameResolutionError|Failed to resolve", text):
        return "dns-temporary"
    return None


def parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        from email.utils import parsedate_to_datetime
        moment = parsedate_to_datetime(value)
        return max(0.0, (moment - datetime.now(moment.tzinfo or timezone.utc)).total_seconds())
    except (TypeError, ValueError, IndexError):
        return None


def short_error(error: BaseException, limit: int = 200) -> str:
    return squash(f"{type(error).__name__}: {error}", limit)


_thread_local = threading.local()


def get_session():
    """One requests.Session per thread (Sessions are not guaranteed thread-safe)."""
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        agent = USER_AGENT + (f" (contact: {CONTACT_EMAIL})" if CONTACT_EMAIL else "")
        session.headers.update({
            "User-Agent": agent,
            "Accept": "text/html,application/xhtml+xml,application/pdf;q=0.9,*/*;q=0.8",
            "Accept-Language": "en;q=1.0, *;q=0.5",
        })
        _thread_local.session = session
    return session


class Net:
    """HTTP requests with throttling, bounded retries and error classification."""

    def __init__(self, throttle: DomainThrottle, stop_event: threading.Event):
        self.throttle = throttle
        self.stop = stop_event
        self.robots: dict[str, object] = {}
        self.robots_lock = threading.Lock()

    def check_robots(self, url: str) -> None:
        """Raise FetchError if robots.txt disallows this URL for crawlers."""
        if not RESPECT_ROBOTS_TXT:
            return
        from urllib.robotparser import RobotFileParser

        parts = urlsplit(url)
        root = f"{parts.scheme}://{parts.netloc}"
        with self.robots_lock:
            parser = self.robots.get(root)
        if parser is None:
            parser = RobotFileParser()
            try:
                response, _ = self.request("GET", root + "/robots.txt", retries=1)
                try:
                    parser.parse(response.text[:500_000].splitlines())
                finally:
                    response.close()
            except FetchError as error:
                if error.status in (401, 403):
                    parser.disallow_all = True
                else:
                    parser.allow_all = True   # missing or unreachable robots.txt
            except Exception:
                parser.allow_all = True
            with self.robots_lock:
                parser = self.robots.setdefault(root, parser)
        if not parser.can_fetch("ESG-research-fetcher", url):
            raise FetchError("access-restricted", "disallowed by the site's robots.txt (not fetched)")

    def request(self, method: str, url: str, *, stream: bool = False,
                retries: int = MAX_RETRIES):
        """Return (response, attempts) for status < 400, else raise FetchError."""
        attempts = 0
        last_kind, last_message, last_status = "connection", "no attempt made", None
        host = urlsplit(url).hostname or url
        for attempt in range(1, retries + 2):
            if self.stop.is_set():
                raise StopRequested()
            self.throttle.wait(url, self.stop)
            attempts += 1
            try:
                response = get_session().request(
                    method, url, stream=stream, allow_redirects=True,
                    timeout=(CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS))
            except requests.exceptions.SSLError as error:
                raise FetchError("ssl", f"TLS/SSL error (not retried): {short_error(error)}",
                                 attempts=attempts) from None
            except requests.exceptions.TooManyRedirects:
                raise FetchError("redirects", "too many redirects (not retried)",
                                 attempts=attempts) from None
            except (requests.exceptions.InvalidURL, requests.exceptions.MissingSchema,
                    requests.exceptions.InvalidSchema) as error:
                raise FetchError("invalid-url", short_error(error), attempts=attempts) from None
            except requests.exceptions.ConnectionError as error:
                dns = classify_dns_error(error)
                if dns == "dns-permanent" and resolver_working():
                    raise FetchError("dns-permanent",
                                     f"hostname does not resolve: {host} (permanent DNS failure)",
                                     attempts=attempts) from None
                if dns:
                    last_kind, last_message = "dns-temporary", f"temporary DNS failure for {host}"
                elif isinstance(error, requests.exceptions.ConnectTimeout):
                    last_kind, last_message = "timeout", f"connect timeout ({CONNECT_TIMEOUT_SECONDS}s)"
                else:
                    last_kind, last_message = "connection", f"connection error: {short_error(error)}"
            except requests.exceptions.Timeout:
                last_kind, last_message = "timeout", f"read timeout ({READ_TIMEOUT_SECONDS}s)"
            except requests.exceptions.RequestException as error:
                last_kind, last_message = "connection", short_error(error)
            else:
                status = response.status_code
                if status < 400:
                    return response, attempts
                final_url = response.url
                retry_after = parse_retry_after(response.headers.get("Retry-After"))
                response.close()
                if status in ACCESS_HTTP:
                    raise FetchError("access-restricted",
                                     f"HTTP {status}: access restricted (not retried)",
                                     status=status, attempts=attempts, final_url=final_url)
                if status in GONE_HTTP:
                    raise FetchError("not-found", f"HTTP {status} (permanent; not retried)",
                                     status=status, attempts=attempts, final_url=final_url)
                if status not in TRANSIENT_HTTP:
                    raise FetchError("http-permanent", f"HTTP {status} (not retried)",
                                     status=status, attempts=attempts, final_url=final_url)
                last_kind, last_message, last_status = "http-transient", f"HTTP {status}", status
                if retry_after is not None:
                    if retry_after > MAX_RETRY_AFTER_SECONDS:
                        raise FetchError(
                            "http-transient",
                            f"HTTP {status} with Retry-After {retry_after:.0f}s, above the "
                            f"{MAX_RETRY_AFTER_SECONDS}s limit; not waited for",
                            status=status, attempts=attempts, final_url=final_url)
                    self.throttle.penalise(url, retry_after)
            if attempt > retries:
                break
            delay = min(RETRY_MAX_DELAY_SECONDS, RETRY_BASE_DELAY_SECONDS * 2 ** (attempt - 1))
            if self.stop.wait(delay + random.uniform(0, RETRY_JITTER_SECONDS)):
                raise StopRequested()
        raise FetchError(last_kind, f"{last_message}; gave up after {attempts} attempt(s)",
                         status=last_status, attempts=attempts)


@dataclass
class PageFetch:
    kind: str                 # "html", "pdf" or "other"
    url: str
    final_url: str
    status: int
    content_type: str
    attempts: int
    body: bytes = b""


def fetch_page(net: Net, url: str) -> PageFetch:
    """
    GET a page. PDFs (by magic bytes or Content-Type) are detected from the
    first bytes and the body is not read, so a direct PDF input is never
    parsed as HTML.
    """
    net.check_robots(url)
    response, attempts = net.request("GET", url, stream=True)
    try:
        content_type = response.headers.get("Content-Type", "").lower()
        chunks = response.iter_content(65536)
        first = b""
        for chunk in chunks:
            first += chunk
            if len(first) >= 1024:
                break
        result = PageFetch("other", url, response.url, response.status_code, content_type, attempts)
        starts_like_markup = first.lstrip()[:1] == b"<"
        if b"%PDF-" in first[:1024] or ("application/pdf" in content_type and not starts_like_markup):
            result.kind = "pdf"
            return result
        if not ("html" in content_type or "xml" in content_type or starts_like_markup):
            return result
        body = bytearray(first)
        for chunk in chunks:
            if net.stop.is_set():
                raise StopRequested()
            body.extend(chunk)
            if len(body) > MAX_HTML_BYTES:
                break
        result.kind, result.body = "html", bytes(body)
        return result
    except requests.exceptions.RequestException as error:
        raise FetchError("connection", f"error while reading page: {short_error(error)}",
                         attempts=attempts) from None
    finally:
        response.close()


# ============================================================
# 7. DISCOVERY: LINK CLASSIFICATION AND STATIC CRAWLING
# ============================================================

DOWNLOAD_CLASSES = {"esg", "annual", "esg-page", "direct-input"}
STRONG_SIGNALS = {"javascript-rendered", "year-filter", "load-more", "js-pagination", "no-report-links"}
_YEAR_ONLY_RE = re.compile(r"(?:fy\s?)?(?:19|20)\d{2}(?:\s*[/\-–]\s*\d{2,4})?")
_SCRIPT_PDF_RE = re.compile(
    r"""(?:https?:)?//[^\s"'<>\\]+?\.pdf(?:\?[^\s"'<>\\]*)?(?=["'\s<>\\)]|$)"""
    r"""|(?<=["'])/[^\s"'<>\\]+?\.pdf(?:\?[^\s"'<>\\]*)?(?=["'])""",
    re.IGNORECASE,
)
_JS_APP_RE = re.compile(r'id="(?:root|app|__next)"\s*>\s*</div>|__next_data__|ng-version|data-reactroot|__nuxt')


@dataclass
class LinkInfo:
    url: str
    text: str = ""
    context: str = ""
    type_attr: str = ""
    download_attr: bool = False
    method: str = "static-html"
    is_pagination: bool = False


@dataclass
class PageInfo:
    title: str
    links: list[LinkInfo]
    signals: list[str]
    access_issue: str | None
    visible_text_length: int


@dataclass
class Candidate:
    company: str
    input_url: str
    source_kind: str
    url: str
    discovery_page_url: str | None
    discovery_method: str
    link_text: str = ""
    context: str = ""
    pdf_hint: str | None = None
    link_class: str = "unknown"
    class_reason: str = ""
    label_years: list[int] = field(default_factory=list)


def _link_blob(*parts: str) -> str:
    return re.sub(r"[_\-+]+", " ", fold(" ".join(p for p in parts if p)))


def classify_link(text: str, url: str, context: str = "", page_is_esg: bool = False) -> tuple[str, str]:
    """
    Pre-download classification from the link label, filename and nearby
    text. Returns (class, reason). Only DOWNLOAD_CLASSES are downloaded.
    """
    def check(blob: str):
        esg = ESG_TERMS_RE.search(blob)
        strong = STRONG_EXCLUDE_RE.search(blob)
        if strong:
            return "excluded-type", f"document type looks out of scope ({strong.group(0)!r})"
        fund = FUND_LINK_RE.search(blob)
        if fund:
            return "fund-level", f"fund/stewardship-level document ({fund.group(0)!r}), not company-level"
        weak = WEAK_EXCLUDE_RE.search(blob)
        if weak and not esg:
            return "excluded-type", f"financial/interim document type ({weak.group(0)!r})"
        if esg:
            return "esg", f"ESG term {esg.group(0)!r}"
        annual = ANNUAL_TERMS_RE.search(blob)
        if annual:
            return "annual", f"annual-report term {annual.group(0)!r}"
        return None

    result = check(_link_blob(text, url_filename(url)))
    if result:
        return result
    if context:
        result = check(_link_blob(context))
        if result:
            return result[0], result[1] + " (from surrounding text)"
    if page_is_esg:
        return "esg-page", "unlabelled document link on an ESG/sustainability page"
    return "unknown", "link not identified as an ESG or annual report by the automated link check"


def parse_page(body: bytes, base_url: str) -> PageInfo:
    soup = BeautifulSoup(body, "html.parser")
    base_tag = soup.find("base", href=True)
    base = urljoin(base_url, base_tag["href"]) if base_tag else base_url
    title = squash(soup.title.get_text(" ") if soup.title else "", 200)
    links: dict[str, LinkInfo] = {}

    def add(raw_url, text="", context="", method="static-html", type_attr="",
            download=False, pagination=False):
        if not raw_url or not isinstance(raw_url, str):
            return
        raw_url = raw_url.strip()
        if raw_url.lower().startswith(("mailto:", "tel:", "javascript:", "data:", "#")):
            return
        absolute = strip_fragment(urljoin(base, raw_url))
        if not absolute.lower().startswith(("http://", "https://")):
            return
        text, context = squash(text, 300), squash(context, 300)
        existing = links.get(absolute)
        if existing:
            if text and text not in existing.text:
                existing.text = squash(f"{existing.text} {text}", 300)
            existing.is_pagination = existing.is_pagination or pagination
            return
        links[absolute] = LinkInfo(absolute, text, context, type_attr or "", download, method, pagination)

    heading = ""
    for element in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "a"]):
        if element.name != "a":
            heading = squash(element.get_text(" ", strip=True), 150)
            continue
        if not element.get("href"):
            continue
        text = element.get_text(" ", strip=True) or element.get("title") or element.get("aria-label") or ""
        if not text:
            image = element.find("img")
            text = image.get("alt", "") if image else ""
        # A table row (not just the link's own cell) usually carries the report label.
        parent = element.find_parent(["li", "tr", "article", "p"]) or element.parent
        parent_text = ""
        if parent is not None and len(parent.contents) < 40:
            parent_text = squash(parent.get_text(" ", strip=True), 300)
        folded_text = fold(text).strip()
        query = urlsplit(element["href"]).query.lower()
        pagination = bool(
            "next" in (element.get("rel") or [])
            or NEXT_RE.match(folded_text)
            or LOAD_MORE_RE.search(folded_text)
            or (folded_text.isdigit() and len(folded_text) <= 3
                and re.search(r"(?:^|&)(?:page|p|paged|pg|start|offset)=", query))
        )
        add(element["href"], text, f"{heading} | {parent_text}" if heading else parent_text,
            type_attr=element.get("type", ""), download=element.has_attr("download"),
            pagination=pagination)

    for element in soup.find_all(True):
        for attr in ("data-href", "data-url", "data-file", "data-download", "data-pdf", "data-src"):
            value = element.get(attr)
            if isinstance(value, str) and value and value[0] not in "{[" and pdf_hint(urljoin(base, value)):
                add(value, element.get_text(" ", strip=True)[:200], heading, method="static-data-attribute")
        if element.name in ("iframe", "embed") and element.get("src"):
            add(element["src"], element.get("title", ""), "", method="static-embed")
        elif element.name == "object" and element.get("data"):
            add(element["data"], element.get("title", ""), "", method="static-embed")
        elif element.name == "meta" and str(element.get("http-equiv", "")).lower() == "refresh":
            match = re.search(r"url\s*=\s*['\"]?([^'\";]+)", str(element.get("content", "")), re.I)
            if match:
                add(match.group(1), "meta refresh", "", method="static-meta-refresh")

    raw = body.decode("utf-8", errors="ignore")
    raw = raw.replace("\\/", "/").replace("\\u002F", "/").replace("\\u002f", "/").replace("&amp;", "&")
    for match in _SCRIPT_PDF_RE.finditer(raw):
        add(match.group(0), url_filename(match.group(0)), "", method="static-script-scan")

    # Signals that the static HTML shows only part of the archive.
    folded_html = fold(raw[:300_000])
    signals = []
    year_option_selects = 0
    for select in soup.find_all("select"):
        options = [fold(o.get_text(" ", strip=True)) for o in select.find_all("option")]
        if sum(1 for o in options if _YEAR_ONLY_RE.fullmatch(o)) >= 2:
            year_option_selects += 1
    clickable = soup.select("button, [role=tab], [role=button], a[href='#'], "
                            "a[href^='javascript'], a:not([href]), [data-year], [onclick]")
    clickable_texts = [fold(el.get_text(" ", strip=True)) for el in clickable[:500]]
    if year_option_selects or sum(1 for t in clickable_texts if _YEAR_ONLY_RE.fullmatch(t)) >= 2:
        signals.append("year-filter")
    if any(LOAD_MORE_RE.search(t) for t in clickable_texts):
        signals.append("load-more")
    for pager in soup.select("[class*=pagination], [class*=pager]"):
        if pager.select("button, a:not([href]), a[href='#'], a[href^='javascript']"):
            signals.append("js-pagination")
            break
    script_count = len(soup.find_all("script"))
    noscript_js = any("javascript" in fold(n.get_text(" ")) for n in soup.find_all("noscript"))
    for tag in soup(["script", "style", "noscript", "template"]):
        tag.decompose()
    visible_length = len(soup.get_text(" ", strip=True))
    if (visible_length < 600 and script_count >= 3) or (noscript_js and visible_length < 2500) \
            or (_JS_APP_RE.search(folded_html) and visible_length < 1500):
        signals.append("javascript-rendered")

    access_issue = None
    if CHALLENGE_RE.search(folded_html) and visible_length < 2500:
        access_issue = "bot check or CAPTCHA page (not bypassed)"
    elif soup.find("input", attrs={"type": "password"}) and visible_length < 3000 and len(links) < 25:
        access_issue = "login page (authentication required; not attempted)"
    return PageInfo(title, list(links.values()), signals, access_issue, visible_length)


def follow_decision(link: LinkInfo, allowed_domains: set[str], depth: int) -> str:
    """'follow', 'depth' (relevant but beyond MAX_CRAWL_DEPTH) or 'no'."""
    parts = urlsplit(link.url)
    if registrable_domain(parts.hostname) not in allowed_domains:
        return "no"     # external pages are not crawled (external PDFs are allowed)
    if url_extension(link.url) in NON_HTML_EXTENSIONS:
        return "no"
    if pdf_hint(link.url) in ("pdf-extension", "pdf-in-query"):
        return "no"     # a document, not a page
    if parts.path in ("", "/") and not parts.query:
        return "no"
    if link.is_pagination:
        return "follow"
    blob = _link_blob(link.text, unquote(parts.path), parts.query)
    report_words = ESG_TERMS_RE.search(blob) or ANNUAL_TERMS_RE.search(blob)
    if not report_words and (AVOID_RE.search(blob) or STRONG_EXCLUDE_RE.search(blob)
                             or WEAK_EXCLUDE_RE.search(blob)):
        return "no"
    if not (report_words or FOLLOW_RE.search(blob)):
        return "no"
    return "depth" if depth >= MAX_CRAWL_DEPTH else "follow"


@dataclass
class DiscoveryBudget:
    pages: int = 0
    browser_pages: int = 0
    visited: set = field(default_factory=set)


@dataclass
class DiscoveryResult:
    status: str = SOURCE_COMPLETE
    reason: str = ""
    candidates: list = field(default_factory=list)
    pages_fetched: int = 0
    browser_pages: int = 0
    attempts: int = 0
    depth_skipped: int = 0
    limits: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    access_issues: list = field(default_factory=list)
    page_errors: list = field(default_factory=list)


def discover_source(src: Source, ctx, budget: DiscoveryBudget) -> DiscoveryResult:
    """Find candidate documents for one supplied URL, within the company budget."""
    result = DiscoveryResult()
    found: dict[str, Candidate] = {}

    def add_candidate(link: LinkInfo, page_url, page_is_esg, method, direct=False,
                      sniffed=False) -> bool:
        if link.url in found:
            return False
        hint = "content-sniffed" if sniffed else pdf_hint(link.url, link.text, link.type_attr,
                                                          link.download_attr)
        extension = url_extension(link.url)
        if direct:
            link_class, reason = "direct-input", f"supplied URL ({src.column}) serves a PDF"
        elif hint is None:
            if extension not in DATA_FILE_EXTENSIONS:
                return False
            if not ESG_TERMS_RE.search(_link_blob(link.text, url_filename(link.url), link.context)):
                return False
            link_class, reason = "non-pdf-file", f"{extension} file (not a PDF); noted for manual handling"
        else:
            link_class, reason = classify_link(link.text, link.url, link.context, page_is_esg)
            weak_hint = hint not in ("pdf-extension", "pdf-in-query", "content-sniffed")
            if weak_hint and link_class not in DOWNLOAD_CLASSES:
                return False   # an unlabelled download endpoint is too vague to log
        found[link.url] = Candidate(
            company=src.company, input_url=src.url, source_kind=src.kind, url=link.url,
            discovery_page_url=page_url, discovery_method=method, link_text=link.text,
            context=link.context, pdf_hint=hint or extension, link_class=link_class,
            class_reason=reason, label_years=label_years(link.text, url_filename(link.url)))
        return link_class in DOWNLOAD_CLASSES

    if src.kind == "direct-pdf" or pdf_hint(src.url) in ("pdf-extension", "pdf-in-query"):
        found[src.url] = Candidate(
            company=src.company, input_url=src.url, source_kind=src.kind, url=src.url,
            discovery_page_url=None, discovery_method="direct-input", link_class="direct-input",
            class_reason=f"supplied as a PDF link ({src.column})", pdf_hint=pdf_hint(src.url),
            label_years=label_years(url_filename(src.url)))
        result.candidates = list(found.values())
        result.reason = "direct PDF input; no page parsing needed"
        return result

    allowed = {registrable_domain(urlsplit(src.url).hostname)}
    queued: set[str] = set()
    link_meta: dict[str, tuple[LinkInfo, str]] = {}   # queued url -> (link, page it was on)

    def crawl(pending: deque, allow_browser: bool) -> list:
        wanted = []
        while pending:
            if ctx.stop.is_set():
                raise StopRequested()
            url, depth = pending.popleft()
            if url in budget.visited and url != src.url:   # supplied start URLs are always fetched
                continue
            if budget.pages >= MAX_ARCHIVE_PAGES_PER_COMPANY:
                result.limits.append(f"page limit ({MAX_ARCHIVE_PAGES_PER_COMPANY} per company) reached; "
                                     f"{len(pending) + 1} queued page(s) not fetched")
                break
            budget.visited.add(url)
            budget.pages += 1
            result.pages_fetched += 1
            try:
                page = fetch_page(ctx.net, url)
            except FetchError as error:
                result.attempts += error.attempts
                if error.kind == "access-restricted":
                    result.access_issues.append(f"{url}: {error}")
                if url == src.url:
                    result.status = STATUS_ACCESS if error.kind == "access-restricted" else STATUS_ARCHIVE_UNREACHABLE
                    result.reason = f"{error} (attempts: {error.attempts})"
                    return []
                result.page_errors.append(f"{url}: {error}")
                continue
            result.attempts += page.attempts
            if url == src.url:
                allowed.add(registrable_domain(urlsplit(page.final_url).hostname))
            if page.kind == "pdf":
                if url == src.url:
                    add_candidate(LinkInfo(url, url_filename(url)), None, False,
                                  "direct-input (detected from content)", direct=True)
                else:
                    link, from_page = link_meta.get(url, (LinkInfo(url, url_filename(url)), None))
                    add_candidate(link, from_page, False, f"{link.method} (content-sniffed PDF)",
                                  sniffed=True)
                continue
            if page.kind != "html":
                result.notes.append(f"{url}: not an HTML page ({page.content_type or 'unknown type'})")
                continue
            info = parse_page(page.body, page.final_url)
            if info.access_issue:
                result.access_issues.append(f"{url}: {info.access_issue}")
                if url == src.url:
                    result.status, result.reason = STATUS_ACCESS, info.access_issue
                    return []
                continue
            page_is_esg = bool(ESG_TERMS_RE.search(_link_blob(page.final_url, info.title)))
            relevant = 0
            for link in info.links:
                if add_candidate(link, page.final_url, page_is_esg, link.method):
                    relevant += 1
                    continue
                if link.url in found or link.url in queued or link.url in budget.visited:
                    continue
                decision = follow_decision(link, allowed, depth)
                if decision == "follow":
                    queued.add(link.url)
                    link_meta[link.url] = (link, page.final_url)
                    pending.append((link.url, depth if link.is_pagination else depth + 1))
                elif decision == "depth":
                    result.depth_skipped += 1
            signals = [s for s in info.signals if s in STRONG_SIGNALS]
            if url == src.url and relevant == 0:
                signals.append("no-report-links")
            if signals and (url == src.url or page_is_esg):
                if allow_browser:
                    wanted.append((page.final_url, signals, depth))
                else:
                    result.limits.append(f"unresolved navigation at {page.final_url} ({', '.join(signals)})")
        return wanted

    browser_wanted = crawl(deque([(src.url, 0)]), allow_browser=True)
    if result.status in (STATUS_ACCESS, STATUS_ARCHIVE_UNREACHABLE):
        return result

    revealed = deque()
    for page_url, signals, depth in browser_wanted:
        if ctx.stop.is_set():
            raise StopRequested()
        label = ", ".join(signals)
        if not ctx.use_browser:
            result.limits.append(f"unresolved navigation at {page_url} ({label}): browser fallback disabled")
            continue
        if budget.browser_pages >= MAX_BROWSER_PAGES_PER_COMPANY:
            result.limits.append(f"browser page limit ({MAX_BROWSER_PAGES_PER_COMPANY}) reached; "
                                 f"{page_url} not expanded ({label})")
            continue
        budget.browser_pages += 1
        try:
            outcome = ctx.browser.explore(page_url)
        except BrowserUnavailable as error:
            result.limits.append(f"unresolved navigation at {page_url} ({label}): browser unavailable - {error}")
            continue
        except StopRequested:
            raise
        except Exception as error:
            result.limits.append(f"browser error at {page_url}: {short_error(error)}")
            continue
        result.browser_pages += 1
        if outcome.access_issue:
            result.access_issues.append(f"{page_url}: {outcome.access_issue} (browser)")
            continue
        page_is_esg = bool(ESG_TERMS_RE.search(_link_blob(page_url, outcome.title)))
        new_relevant = 0
        for link in outcome.links:
            if link.url in found:
                continue
            if add_candidate(link, page_url, page_is_esg, link.method):
                new_relevant += 1
            elif link.url not in found and link.url not in budget.visited and link.url not in queued \
                    and follow_decision(link, allowed, depth) == "follow":
                queued.add(link.url)
                link_meta[link.url] = (link, page_url)
                revealed.append((link.url, depth + 1))
        result.notes.append(f"browser fallback at {page_url} ({label}): {len(outcome.links)} links, "
                            f"{new_relevant} new report candidate(s); {'; '.join(outcome.actions) or 'no expansions'}")
    if revealed:
        crawl(revealed, allow_browser=False)

    result.candidates = list(found.values())
    if result.depth_skipped:
        result.notes.append(f"{result.depth_skipped} relevant-looking link(s) beyond crawl depth "
                            f"{MAX_CRAWL_DEPTH} not followed")
    if result.limits:
        result.status = SOURCE_LIMITED
        result.reason = "; ".join(dict.fromkeys(result.limits))[:1500]
    else:
        result.reason = (f"{result.pages_fetched} page(s) fetched, {result.browser_pages} via browser, "
                         f"{len(result.candidates)} candidate link(s)")
    return result


# ============================================================
# 8. BROWSER FALLBACK (ONE PLAYWRIGHT THREAD)
# ============================================================

class BrowserUnavailable(Exception):
    """Playwright/Chromium is missing, failed to start, or is disabled."""


@dataclass
class BrowserOutcome:
    final_url: str
    title: str = ""
    links: list = field(default_factory=list)
    actions: list = field(default_factory=list)
    access_issue: str | None = None


_COLLECT_LINKS_JS = r"""
() => {
  const out = [];
  const ctxOf = (el) => {
    const c = el.closest('li, tr, article, p, div');
    return ((c ? c.textContent : '') || '').replace(/\s+/g, ' ').slice(0, 300);
  };
  const textOf = (el) => {
    const img = el.querySelector('img');
    return (el.innerText || el.getAttribute('title') || el.getAttribute('aria-label')
            || (img ? img.alt : '') || '').slice(0, 300);
  };
  for (const a of document.querySelectorAll('a[href]')) {
    if (/^https?:/i.test(a.href)) out.push([a.href, textOf(a), ctxOf(a), 'browser']);
  }
  const attrs = ['data-href', 'data-url', 'data-file', 'data-download', 'data-pdf'];
  for (const el of document.querySelectorAll(attrs.map(a => '[' + a + ']').join(','))) {
    for (const attr of attrs) {
      const v = el.getAttribute(attr);
      if (v && !/^(javascript|\{|\[)/i.test(v)) {
        try { out.push([new URL(v, document.baseURI).href, textOf(el), ctxOf(el), 'browser-data-attribute']); }
        catch (e) {}
      }
    }
  }
  for (const el of document.querySelectorAll('iframe[src], embed[src], object[data]')) {
    const v = el.src || el.data;
    if (v) out.push([v, el.title || '', '', 'browser-embed']);
  }
  return out.slice(0, 5000);
}
"""

# Only non-navigating controls are clicked; real links are crawled statically.
_CLICKABLE_SELECTOR = ("button, [role=button], [role=tab], a:not([href]), a[href='#'], "
                       "a[href^='javascript'], [onclick], [data-year]")
_MARK_CLICKABLES_JS = r"""
(sel) => Array.from(document.querySelectorAll(sel)).slice(0, 400).map((el, i) => {
  el.setAttribute('data-esg-fetch-idx', String(i));
  const r = el.getBoundingClientRect();
  return [i, (el.innerText || el.value || el.getAttribute('aria-label') || '').trim().slice(0, 80),
          r.width > 0 && r.height > 0];
})
"""
_ALL_OPTION_TEXTS = {"all", "all years", "show all", "kaikki", "alle", "tous", "todos", "tutti", "alla"}


class BrowserWorker:
    """
    Owns the only Playwright instance on one dedicated thread. Worker threads
    submit page URLs through a queue and wait for the result, so no
    Playwright object is ever shared across threads. Started on first use.
    """

    def __init__(self, throttle: DomainThrottle, stop_event: threading.Event, enabled: bool):
        self.throttle = throttle
        self.stop = stop_event
        self.enabled = enabled
        self.tasks: queue.Queue = queue.Queue()
        self.thread: threading.Thread | None = None
        self.ready = threading.Event()
        self.available = False
        self.error: str | None = None
        self.start_lock = threading.Lock()

    # ---- called from worker threads ----
    def explore(self, url: str) -> BrowserOutcome:
        if not self.enabled:
            raise BrowserUnavailable("disabled by settings or --no-browser")
        with self.start_lock:
            if self.thread is None:
                self.thread = threading.Thread(target=self._run, name="browser", daemon=True)
                self.thread.start()
        if not self.ready.wait(120):
            raise BrowserUnavailable("browser did not start within 120s")
        if not self.available:
            raise BrowserUnavailable(self.error or "browser unavailable")
        future: Future = Future()
        self.tasks.put((url, future))
        deadline = time.monotonic() + BROWSER_TASK_TIMEOUT_SECONDS
        while True:
            try:
                return future.result(timeout=1.0)
            except TimeoutError:
                if self.stop.is_set():
                    future.cancel()
                    raise StopRequested() from None
                if not self.thread.is_alive():
                    raise BrowserUnavailable(self.error or "browser thread stopped") from None
                if time.monotonic() > deadline:
                    future.cancel()
                    raise RuntimeError(f"browser task exceeded {BROWSER_TASK_TIMEOUT_SECONDS}s") from None

    def close(self) -> None:
        if self.thread is not None and self.thread.is_alive():
            self.tasks.put(None)
            self.thread.join(timeout=30)

    # ---- browser thread only ----
    def _fail_pending(self) -> None:
        while True:
            try:
                item = self.tasks.get_nowait()
            except queue.Empty:
                return
            if item is not None and not item[1].done():
                item[1].set_exception(BrowserUnavailable(self.error or "browser stopped"))

    def _run(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.error = ("Playwright is not installed (pip install playwright, "
                          "then: python -m playwright install chromium)")
            self.ready.set()
            return
        try:
            with sync_playwright() as playwright:
                try:
                    browser = playwright.chromium.launch(headless=True)
                except Exception as error:
                    self.error = (f"Chromium could not start ({short_error(error, 150)}); "
                                  "run: python -m playwright install chromium")
                    return
                self.available = True
                self.ready.set()
                try:
                    while True:
                        item = self.tasks.get()
                        if item is None:
                            break
                        url, future = item
                        if not future.set_running_or_notify_cancel():
                            continue
                        try:
                            future.set_result(self._explore(browser, url))
                        except BaseException as error:
                            future.set_exception(error)
                finally:
                    try:
                        browser.close()
                    except Exception:
                        pass
        except Exception as error:
            self.error = f"browser thread failed: {short_error(error)}"
        finally:
            self.available = False
            self.ready.set()
            self._fail_pending()

    def _check_stop(self) -> None:
        if self.stop.is_set():
            raise StopRequested()

    @staticmethod
    def _settle(page) -> None:
        try:
            page.wait_for_load_state("networkidle", timeout=8000)
        except Exception:
            pass
        page.wait_for_timeout(400)

    def _explore(self, browser, url: str) -> BrowserOutcome:
        outcome = BrowserOutcome(final_url=url)
        agent = USER_AGENT + (f" (contact: {CONTACT_EMAIL})" if CONTACT_EMAIL else "")
        context = browser.new_context(user_agent=agent, accept_downloads=False, locale="en-US")
        context.set_default_timeout(15_000)
        context.set_default_navigation_timeout(BROWSER_NAV_TIMEOUT_MS)
        found: dict[str, LinkInfo] = {}
        popups: list = []

        def remember(link_url, text="", context_text="", method="browser"):
            if not isinstance(link_url, str) or not link_url.lower().startswith(("http://", "https://")):
                return
            link_url = strip_fragment(link_url)
            existing = found.get(link_url)
            if existing:
                if text and text.strip() and text.strip() not in existing.text:
                    existing.text = squash(f"{existing.text} {text}", 300)
                return
            found[link_url] = LinkInfo(link_url, squash(text, 300), squash(context_text, 300), method=method)

        def collect(page) -> None:
            try:
                for link_url, text, context_text, method in page.evaluate(_COLLECT_LINKS_JS):
                    remember(link_url, text, context_text, method)
            except Exception:
                pass

        def on_response(response):
            try:
                if "application/pdf" in (response.headers or {}).get("content-type", "").lower():
                    remember(response.url, url_filename(response.url), "", "browser-network")
            except Exception:
                pass

        def find_clickable(page, predicate, skip):
            try:
                items = page.evaluate(_MARK_CLICKABLES_JS, _CLICKABLE_SELECTOR)
            except Exception:
                return None, None
            for index, text, visible in items:
                folded = fold(text).strip()
                if visible and folded and folded not in skip and predicate(folded):
                    return page.locator(f'[data-esg-fetch-idx="{index}"]').first, folded
            return None, None

        def click(page, locator) -> bool:
            try:
                locator.scroll_into_view_if_needed(timeout=3000)
                locator.click(timeout=5000)
            except Exception:
                return False
            self._settle(page)
            for popup in popups:
                try:
                    popup.wait_for_load_state("commit", timeout=5000)
                    remember(popup.url, "", "", "browser-popup")
                    popup.close()
                except Exception:
                    pass
            popups.clear()
            if strip_fragment(page.url) != strip_fragment(outcome.final_url):
                remember(page.url, "", "", "browser-navigation")
                self.throttle.wait(outcome.final_url, self.stop)
                page.goto(outcome.final_url, wait_until="domcontentloaded")
                self._settle(page)
            return True

        try:
            page = context.new_page()
            page.on("response", on_response)
            page.on("download", lambda d: remember(d.url, d.suggested_filename, "", "browser-download"))
            context.on("page", lambda p: popups.append(p))
            self._check_stop()
            self.throttle.wait(url, self.stop)
            response = page.goto(url, wait_until="domcontentloaded")
            status = response.status if response else None
            if status in ACCESS_HTTP:
                outcome.access_issue = f"HTTP {status} in browser (not bypassed)"
                return outcome
            self._settle(page)
            outcome.final_url, outcome.title = page.url, page.title()
            html = fold(page.content()[:300_000])
            try:
                visible = len(page.inner_text("body", timeout=5000))
            except Exception:
                visible = 0
            if CHALLENGE_RE.search(html) and visible < 2500:
                outcome.access_issue = "bot check or CAPTCHA in browser (not bypassed)"
                return outcome
            if page.locator("input[type=password]").count() and visible < 3000:
                outcome.access_issue = "login required (authentication not attempted)"
                return outcome
            collect(page)

            # 1) "Load more" / "Show all" style buttons, until nothing new appears.
            exhausted, clicks = set(), 0
            while clicks < BROWSER_MAX_EXPAND_CLICKS:
                self._check_stop()
                locator, text = find_clickable(page, LOAD_MORE_RE.search, exhausted)
                if locator is None:
                    break
                before = len(found)
                if not click(page, locator):
                    exhausted.add(text)
                    continue
                clicks += 1
                collect(page)
                if len(found) == before:
                    exhausted.add(text)
            if clicks:
                outcome.actions.append(f"{clicks} expand click(s)")

            # 2) Year / document-type drop-downs.
            selections = 0
            selects = page.locator("select")
            for index in range(min(selects.count(), 6)):
                select = selects.nth(index)
                try:
                    options = select.evaluate("s => Array.from(s.options).map(o => [o.value, (o.text || '').trim()])")
                except Exception:
                    continue
                all_values, type_values, year_values = [], [], []
                for value, text in options:
                    folded = fold(text).strip()
                    if _YEAR_ONLY_RE.fullmatch(folded):
                        if int(re.search(r"(?:19|20)\d{2}", folded).group(0)) >= YEAR_MIN - 1:
                            year_values.append(value)
                    elif folded in _ALL_OPTION_TEXTS:
                        all_values.append(value)
                    elif ESG_TERMS_RE.search(folded) or ANNUAL_TERMS_RE.search(folded):
                        type_values.append(value)
                if not (all_values or type_values or len(year_values) >= 2):
                    continue
                for value in all_values + type_values + year_values[:12]:
                    self._check_stop()
                    try:
                        select.select_option(value=value, timeout=5000)
                    except Exception:
                        continue
                    self._settle(page)
                    collect(page)
                    selections += 1
            if selections:
                outcome.actions.append(f"{selections} drop-down selection(s)")

            # 3) Year tabs/buttons.
            is_year = lambda t: bool(_YEAR_ONLY_RE.fullmatch(t)) and \
                int(re.search(r"(?:19|20)\d{2}", t).group(0)) >= YEAR_MIN - 1
            seen_years, year_clicks = set(), 0
            while year_clicks < 12:
                self._check_stop()
                locator, text = find_clickable(page, is_year, seen_years)
                if locator is None:
                    break
                seen_years.add(text)
                if click(page, locator):
                    year_clicks += 1
                    collect(page)
            if year_clicks:
                outcome.actions.append(f"{year_clicks} year tab click(s)")

            # 4) Script-driven "next page" controls.
            next_clicks = 0
            while next_clicks < 10:
                self._check_stop()
                locator, _ = find_clickable(page, NEXT_RE.match, set())
                if locator is None:
                    break
                before = len(found)
                if not click(page, locator):
                    break
                next_clicks += 1
                collect(page)
                if len(found) == before:
                    break
            if next_clicks:
                outcome.actions.append(f"{next_clicks} next-page click(s)")
            outcome.links = list(found.values())
        finally:
            try:
                context.close()
            except Exception:
                pass
        return outcome


# ============================================================
# 9. DOWNLOADING
# ============================================================

@dataclass
class DownloadResult:
    temp_path: Path
    sha256: str
    size: int
    final_url: str
    content_type: str
    attempts: int
    redirects: list
    head: dict


class _IncompleteDownload(Exception):
    pass


def head_check(net: Net, url: str) -> dict:
    """Optional preliminary HEAD. Failures are recorded, never fatal."""
    try:
        net.check_robots(url)
        response, attempts = net.request("HEAD", url, retries=0)
    except FetchError as error:
        return {"error": str(error), "status": error.status, "attempts": error.attempts}
    length = response.headers.get("Content-Length", "")
    info = {
        "status": response.status_code,
        "content_type": response.headers.get("Content-Type"),
        "content_length": int(length) if length.isdigit() else None,
        "final_url": response.url,
        "attempts": attempts,
    }
    response.close()
    return info


def _verify_pdf_start(first: bytes, content_type: str, final_url: str) -> None:
    if b"%PDF-" in first[:1024]:
        return
    sample = first[:512].lstrip().lower()
    if sample.startswith(b"<") or b"<html" in sample or b"<!doctype" in sample:
        raise FetchError("not-pdf", "server returned an HTML page instead of a PDF "
                         f"(Content-Type: {content_type or 'missing'}); likely an error, login "
                         "or landing page - not saved", final_url=final_url)
    raise FetchError("not-pdf", f"content is not a PDF (first bytes {first[:8]!r}, "
                     f"Content-Type: {content_type or 'missing'}) - not saved", final_url=final_url)


def download_pdf(net: Net, url: str, head: dict) -> DownloadResult:
    """
    Stream a candidate into TEMP_DOWNLOAD_DIR as a .part file. Content-Type
    is informational only: the bytes must start like a PDF. Interrupted or
    short transfers are retried with backoff and never kept.
    """
    max_bytes = int(MAX_PDF_SIZE_MB * 1_000_000)
    total_attempts = head.get("attempts", 0) or 0
    head_type = (head.get("content_type") or "").lower()
    if head.get("status") == 200 and (head.get("content_length") or 0) > max_bytes and "html" not in head_type:
        size = head["content_length"]
        raise FetchError("oversized", f"HEAD reports {size / 1e6:.1f} MB, above MAX_PDF_SIZE_MB "
                         f"({MAX_PDF_SIZE_MB}); not downloaded", size=size, attempts=total_attempts)
    net.check_robots(url)
    TEMP_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    last_problem = "no attempt made"
    for attempt in range(1, MAX_RETRIES + 2):
        response, attempts = net.request("GET", url, stream=True)
        total_attempts += attempts
        part = TEMP_DOWNLOAD_DIR / f"{uuid.uuid4().hex}.pdf.part"
        try:
            content_type = response.headers.get("Content-Type", "")
            encoding = response.headers.get("Content-Encoding", "").lower()
            length = response.headers.get("Content-Length", "")
            expected = int(length) if length.isdigit() and encoding in ("", "identity") else None
            if expected is not None and expected > max_bytes:
                raise FetchError("oversized", f"Content-Length {expected / 1e6:.1f} MB is above "
                                 f"MAX_PDF_SIZE_MB ({MAX_PDF_SIZE_MB}); not downloaded",
                                 size=expected, final_url=response.url, attempts=total_attempts)
            digest, size, first, checked = hashlib.sha256(), 0, b"", False
            with part.open("wb") as handle:
                for chunk in response.iter_content(1 << 16):
                    if net.stop.is_set():
                        raise StopRequested()
                    if not chunk:
                        continue
                    if not checked:
                        first += chunk
                        if len(first) >= 1024:
                            _verify_pdf_start(first, content_type, response.url)
                            checked = True
                    size += len(chunk)
                    if size > max_bytes:
                        raise FetchError("oversized", f"download passed MAX_PDF_SIZE_MB ({MAX_PDF_SIZE_MB}) "
                                         "without a reliable Content-Length; stopped",
                                         size=size, final_url=response.url, attempts=total_attempts)
                    digest.update(chunk)
                    handle.write(chunk)
            if not checked:
                if not first:
                    raise FetchError("not-pdf", "empty response body", final_url=response.url)
                _verify_pdf_start(first, content_type, response.url)
            if expected is not None and size != expected:
                raise _IncompleteDownload(f"received {size} of {expected} bytes")
            return DownloadResult(part, digest.hexdigest(), size, response.url, content_type,
                                  total_attempts, [r.url for r in response.history], head)
        except FetchError as error:
            part.unlink(missing_ok=True)
            error.attempts = total_attempts
            raise
        except (_IncompleteDownload, requests.exceptions.RequestException) as error:
            part.unlink(missing_ok=True)
            last_problem = f"interrupted download ({short_error(error)})"
        except BaseException:
            part.unlink(missing_ok=True)
            raise
        finally:
            response.close()
        if attempt > MAX_RETRIES:
            break
        delay = min(RETRY_MAX_DELAY_SECONDS, RETRY_BASE_DELAY_SECONDS * 2 ** (attempt - 1))
        if net.stop.wait(delay + random.uniform(0, RETRY_JITTER_SECONDS)):
            raise StopRequested()
    raise FetchError("interrupted", f"{last_problem}; gave up after {MAX_RETRIES + 1} download attempt(s)",
                     attempts=total_attempts)


# ============================================================
# 10. PDF INSPECTION PATTERNS (used inside the child process)
# ============================================================
# Text is fold()ed and whitespace-collapsed before matching. A year is
# never taken from a bare four-digit number: it must sit in a reporting
# period statement, a date range, a "year ended" phrase, a financial-year
# label, a report title, an ESG table header or a dated ESG sentence.

MONTH_NUMBERS = {
    "january": 1, "jan": 1, "february": 2, "feb": 2, "march": 3, "mar": 3,
    "april": 4, "apr": 4, "may": 5, "june": 6, "jun": 6, "july": 7, "jul": 7,
    "august": 8, "aug": 8, "september": 9, "sept": 9, "sep": 9, "october": 10,
    "oct": 10, "november": 11, "nov": 11, "december": 12, "dec": 12,
}
_MONTH = (r"(?:january|february|march|april|may|june|july|august|september|october"
          r"|november|december|jan|feb|mar|apr|jun|jul|aug|sept|sep|oct|nov|dec)")
_DATE = (rf"(?:\d{{1,2}}(?:st|nd|rd|th)?\.?\s+{_MONTH}\.?,?\s+(?:19|20)\d{{2}}"
         rf"|{_MONTH}\.?\s+\d{{1,2}}(?:st|nd|rd|th)?,?\s+(?:19|20)\d{{2}}"
         rf"|\d{{1,2}}[./]\d{{1,2}}[./](?:19|20)\d{{2}}"
         rf"|(?:19|20)\d{{2}}-\d{{2}}-\d{{2}})")
_SEP = r"\s*(?:-|–|—|to|until|through|till|thru|and)\s*"
RANGE_FULL_RE = re.compile(rf"(?:from\s+|between\s+)?({_DATE}){_SEP}({_DATE})")
RANGE_DM_RE = re.compile(rf"(\d{{1,2}})(?:st|nd|rd|th)?\.?\s+({_MONTH})\.?{_SEP}(\d{{1,2}})"
                         rf"(?:st|nd|rd|th)?\.?\s+({_MONTH})\.?,?\s+((?:19|20)\d{{2}})")
RANGE_MD_RE = re.compile(rf"({_MONTH})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?{_SEP}({_MONTH})\.?\s+"
                         rf"(\d{{1,2}})(?:st|nd|rd|th)?,?\s+((?:19|20)\d{{2}})")
RANGE_M_RE = re.compile(rf"\b({_MONTH}){_SEP}({_MONTH})\s+((?:19|20)\d{{2}})")
YEAR_ENDED_RE = re.compile(rf"(?:financial |fiscal |reporting )?(?:year|period|twelve months|12 months)"
                           rf"\s+end(?:ed|ing)\s+(?:on\s+)?({_DATE})")
FY_RE = re.compile(r"\b(?:fy|f\.y\.|fiscal year|fiscal|financial year)\s*'?((?:19|20)\d{2}|\d{2})"
                   r"(?:\s*[/–-]\s*((?:19|20)?\d{2}))?\b")
COVERS_RE = re.compile(
    r"(?:this|the|our)\s+(?:[a-z\-]+\s+){0,4}?(?:report|statement|review|disclosures?|data|information)\s+"
    r"(?:covers|relates to|refers to|presents|describes|reports on|includes data for|is for|covering"
    r"|contains information (?:for|on)|provides information (?:for|on))\s+([^.;]{0,90})")
REPORTING_PERIOD_RE = re.compile(
    r"(?:reporting|report) (?:period|year|cycle)\s*(?:is|was|:|-|–|covers|covered|of|for|from|runs from)?"
    r"\s*([^.;]{0,90})")
_PLAIN_YEAR_RE = re.compile(r"(?<![\d.,/])((?:19|20)\d{2})(?:\s*[/–-]\s*((?:19|20)?\d{2}))?(?![\d])")

_TYPE_WORDS = (r"(?:sustainability|esg|corporate (?:social )?responsibility|responsibility|responsible business"
               r"|csr|impact|integrated|annual|non[- ]financial|climate|environmental|tcfd|gri|purpose"
               r"|stewardship|citizenship|diversity)")
_REPORT_WORDS = (r"(?:report|review|statement|data ?book|data supplement|fact ?sheet|tear ?sheet|supplement"
                 r"|index|update|performance data|disclosures?)")
_COMPOUND_TITLES = (r"(?:vuosikertomus|vastuullisuusraportti|vastuullisuuskatsaus|yritysvastuuraportti"
                    r"|nachhaltigkeitsbericht|geschaftsbericht|jahresbericht|hallbarhetsredovisning"
                    r"|hallbarhetsrapport|arsredovisning|arsrapport|aarsrapport|baeredygtighedsrapport"
                    r"|baerekraftsrapport|jaarverslag|duurzaamheidsverslag|rapport annuel"
                    r"|rapport de developpement durable|informe anual|informe de sostenibilidad"
                    r"|memoria de sostenibilidad|informe integrado|bilancio di sostenibilita|relazione annuale"
                    r"|relatorio de sustentabilidade|relatorio anual|raport zrownowazonego rozwoju)")
_YEAR_FY = r"(?:fy\s?)?(?P<y1>(?:19|20)\d{2})(?:\s*[/–-]\s*(?P<y2>(?:19|20)?\d{2}))?"
TITLE_RES = [
    re.compile(rf"\b{_TYPE_WORDS}(?:[\w,&\- ]{{0,30}}?)\s{_REPORT_WORDS}\s*(?:for\s+|of\s+)?"
               rf"(?:the\s+(?:financial\s+|fiscal\s+)?year\s+)?{_YEAR_FY}(?![\d])"),
    re.compile(rf"(?<![\d.,/]){_YEAR_FY}\s+{_TYPE_WORDS}(?:[\w,&\- ]{{0,30}}?)\s?{_REPORT_WORDS}\b"),
    re.compile(rf"\b{_COMPOUND_TITLES}\s*{_YEAR_FY}(?![\d])"),
    re.compile(rf"(?<![\d.,/]){_YEAR_FY}\s+{_COMPOUND_TITLES}\b"),
]
PERIOD_CONTEXT_RE = re.compile(r"report|period|covers|covering|fiscal|financial year|reporting|data|from"
                               r"|between|relates|calendar year|year")
TARGET_NEAR_RE = re.compile(r"target|goal|ambition|by (?:the end of )?(?:19|20)\d{2}|commit|pledge|\bplan"
                            r"|forecast|outlook|guidance|roadmap|vision|strategy|net[- ]zero")
TARGET_WORDS_RE = re.compile(
    r"target|goal|ambition|aim(?:s|ing|ed)? to|commit|pledge|roadmap|by (?:the end of )?(?:19|20)\d{2}"
    r"|until|net[- ]zero|carbon neutral|plan(?:s|ned)? to|strategy|vision|forecast|outlook|expect"
    r"|estimate|projected|scenario|baseline|base year|compared (?:to|with)|versus|\bvs\b|since"
    r"|founded|established|incorporated|copyright|all rights reserved|history|heritage|anniversary")
PUBLISHED_RE = re.compile(
    rf"(?:published|publication date|date of publication|issued|release date|report date|date of issue)"
    rf"\s*(?:in|on|:|-|–)?\s*(?:({_DATE})|({_MONTH})\s+((?:19|20)\d{{2}})|((?:19|20)\d{{2}}))")

ESG_TOPIC_PATTERNS = {
    "emissions": r"scope\s*[123]\b|\bghg\b|greenhouse gas|\bco2|co₂|carbon emission|tco2|emission"
                 r"|paasto|kasvihuonekaasu|treibhausgas|utslapp|udledning|utslipp|uitstoot|emisiones"
                 r"|emissioni|emissoes",
    "waste": r"\bwaste\b|recycl|landfill|\bjate|abfall|dechets|residuos|rifiuti|\bavfall|\bafval",
    "water": r"water (?:withdrawal|consumption|discharge|use|usage|intensity|recycled|reused)|wasser"
             r"|\bagua\b|\bacqua\b|\bvatten|\bveden\b|megalit|m3 of water|cubic met",
    "parental_leave": r"parental leave|maternity|paternity|elternzeit|vanhempainvapa|conge parental"
                      r"|conge de (?:maternite|paternite)|permiso (?:parental|de maternidad|de paternidad)"
                      r"|congedo",
    "gender_representation": r"\bwomen\b|\bfemale\b|gender (?:diversity|balance|split|distribution)"
                             r"|board diversity|\bnaiset|\bnaisten|\bfrauen|\bfemmes\b|\bmujeres\b"
                             r"|\bdonne\b|\bkvinnor|\bkvinder|\bvrouwen|\bmulheres",
    "gender_pay": r"gender pay|pay gap|pay ratio|equal pay|pay equity|remuneration ratio|salary ratio"
                  r"|ratio of (?:basic )?salary|entgeltgleichheit|ecart de remuneration|brecha salarial"
                  r"|palkkaero|loneskillnad",
    "supplier_labour": r"forced labou?r|child labou?r|modern slavery|supplier (?:audit|assessment|code|screening)"
                       r"|human rights due diligence|supply chain due diligence|lieferkette",
    "energy": r"energy consumption|\bmwh\b|\bgwh\b|\bgj\b|renewable (?:energy|electricity)"
              r"|energiankulutus|energieverbrauch",
    "health_safety": r"\bltifr?\b|\btrifr?\b|lost[- ]time injur|recordable injur|fatalit"
                     r"|occupational (?:health|safety)",
}
ESG_TOPIC_RES = {name: re.compile(pattern) for name, pattern in ESG_TOPIC_PATTERNS.items()}
ESG_METRIC_RE = re.compile("|".join(f"(?:{p})" for p in ESG_TOPIC_PATTERNS.values()))
FINANCIAL_RE = re.compile(
    r"revenue|net sales|turnover|ebitda?\b|operating (?:profit|income|result)|earnings per share|\beps\b"
    r"|dividend|cash flow|net (?:income|profit|debt)|equity ratio|gearing|liikevaihto|liikevoitto"
    r"|umsatz|chiffre d'affaires|ingresos|ricavi|omsattning")
FUND_CONTENT_RE = re.compile(
    r"assets under management|investee compan|portfolio compan|proxy voting|voting record"
    r"|financed emissions|weighted average carbon intensity|\bsfdr\b|principal adverse impact"
    r"|stewardship code|our funds|fund manager")
CORPORATE_OPS_RE = re.compile(
    r"scope 1|our (?:own )?operations|our employees|our workforce|our people|our sites|our facilities"
    r"|our offices|direct emissions|parental leave|employee turnover|water withdrawal|waste generated")
ENTITY_AMBIGUITY_RE = re.compile(
    r"formerly (?:known as|named|called)|changed (?:its|our) name|(?:was|been) renamed|spin[- ]?off"
    r"|spun off|demerg|(?:is a|wholly[- ]owned|majority[- ]owned) subsidiary of"
    r"|a member of the \w+ group|part of the \w+ group")
_CELL_YEAR_RE = re.compile(r"^\(?(?:fy\s?)?'?((?:19|20)\d{2})(?:\s*[/–-]\s*((?:19|20)?\d{2}))?\)?[*¹²³⁴†‡]*$")
_CELL_FY2_RE = re.compile(r"^\(?fy'?(\d{2})(?:[/–-](\d{2}))?\)?[*¹²³⁴†‡]*$")
_NUMBER_RE = re.compile(r"^[<>~≈≤≥]?[-–(]?\d[\d,.  ]*\)?%?[*¹²³]*$")
_CELL_TARGET_RE = re.compile(r"target|goal|ambition|forecast|\bplan|budget|estimate|outlook|commitment|\bby\b")
_CELL_BASELINE_RE = re.compile(r"baseline|base year|\bbase\b|reference year")
_STATEMENT_YEAR_RE = re.compile(
    r"\b(?:in|for|during|of|year|fy|fiscal|financial year)\s+(?:the\s+)?(?:year\s+|fiscal\s+"
    r"|financial\s+year\s+)?((?:19|20)\d{2})\b|\b((?:19|20)\d{2}):")
_VALUE_UNIT_RE = re.compile(
    r"\d[\d,.]*\s*(?:%|percent|per cent|t\b|tonnes?|tons?|tco2e?|kt\b|mt\b|mwh|gwh|kwh|gj\b|tj\b|m3|m³"
    r"|megalit|ml\b|litres?|liters?|kg\b|employees|women|men\b|hours|days|weeks|cases|incidents"
    r"|suppliers|audits|violations)")
LEGAL_WORDS = {
    "inc", "incorporated", "corp", "corporation", "co", "company", "companies", "ltd", "limited",
    "plc", "llc", "lp", "llp", "ag", "se", "sa", "nv", "bv", "ab", "asa", "as", "oyj", "oy", "abp",
    "spa", "srl", "gmbh", "kgaa", "holding", "holdings", "group", "the", "sab", "cv", "bhd",
    "berhad", "tbk", "pjsc", "jsc", "kk", "ltda", "sl", "publ",
}


def normalise_entity_text(text: str) -> str:
    """Fold, drop dots (U.S. -> us), '&' -> 'and', other punctuation -> space."""
    text = fold(text).replace("&", " and ")
    text = re.sub(r"(?<=\w)\.(?=\w)", "", text).replace(".", " ")
    return " " + re.sub(r"[^a-z0-9]+", " ", text).strip() + " "


def entity_variants(company: str) -> list[list[str]]:
    """Token lists to look for: the full name minus legal words, and its base part."""
    names = [company]
    base = re.split(r"\s+[-–—|]\s+|\s*\(", company)[0]
    if base and base != company:
        names.append(base)
    variants = []
    for name in names:
        tokens = normalise_entity_text(name).split()
        core = [t for t in tokens if t not in LEGAL_WORDS]
        for candidate in (core, tokens):
            if candidate and candidate not in variants:
                variants.append(candidate)
    return variants


def _years_from(first: str | int, second: str | None) -> list[int]:
    first = int(first)
    if not second:
        return [first]
    second_year = int(second) if len(second) == 4 else (first // 100) * 100 + int(second)
    return [first, second_year] if 0 < second_year - first <= 1 else [first]


def parse_date_text(text: str) -> date | None:
    text = text.strip().rstrip(".,")
    match = re.fullmatch(rf"(\d{{1,2}})(?:st|nd|rd|th)?\.?\s+({_MONTH})\.?,?\s+((?:19|20)\d{{2}})", text)
    if match:
        day, month, year = int(match.group(1)), MONTH_NUMBERS[match.group(2)], int(match.group(3))
    else:
        match = re.fullmatch(rf"({_MONTH})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+((?:19|20)\d{{2}})", text)
        if match:
            day, month, year = int(match.group(2)), MONTH_NUMBERS[match.group(1)], int(match.group(3))
        else:
            match = re.fullmatch(r"((?:19|20)\d{2})-(\d{2})-(\d{2})", text)
            if match:
                year, month, day = (int(g) for g in match.groups())
            else:
                match = re.fullmatch(r"(\d{1,2})([./])(\d{1,2})[./]((?:19|20)\d{2})", text)
                if not match:
                    return None
                first, separator, second, year = match.groups()
                first, second, year = int(first), int(second), int(year)
                if separator == "." or first > 12:
                    day, month = first, second        # European day.month.year
                elif second > 12:
                    month, day = first, second        # US month/day/year
                else:
                    return None                        # ambiguous d/m: not converted
    try:
        return date(year, month, day)
    except ValueError:
        return None


# ============================================================
# 11. PDF INSPECTION (CHILD PROCESS ONLY)
# ============================================================

def _excerpt(text: str, start: int, end: int, width: int = 90) -> str:
    return squash(text[max(0, start - width): end + width], 260)


def _year_label(years: list[int]) -> str:
    return str(years[0]) if len(years) == 1 else f"{years[0]}/{years[1] % 100:02d}"


def _range_dates(regex, match) -> tuple[date | None, date | None]:
    from calendar import monthrange
    try:
        if regex is RANGE_FULL_RE:
            return parse_date_text(match.group(1)), parse_date_text(match.group(2))
        if regex in (RANGE_DM_RE, RANGE_MD_RE):
            if regex is RANGE_DM_RE:
                d1, m1, d2, m2, year = match.groups()
            else:
                m1, d1, m2, d2, year = match.groups()
            m1, m2, year = MONTH_NUMBERS[m1], MONTH_NUMBERS[m2], int(year)
            end = date(year, m2, int(d2))
            return date(year if m1 <= m2 else year - 1, m1, int(d1)), end
        m1, m2, year = MONTH_NUMBERS[match.group(1)], MONTH_NUMBERS[match.group(2)], int(match.group(3))
        start_year = year if m1 <= m2 else year - 1
        return date(start_year, m1, 1), date(year, m2, monthrange(year, m2)[1])
    except (ValueError, KeyError):
        return None, None


def _range_period(start: date, end: date) -> tuple[str, list[int], str | None]:
    days = (end - start).days
    is_calendar = (start.month, start.day, end.month, end.day) == (1, 1, 12, 31) and start.year == end.year
    years = [start.year] if is_calendar else sorted({start.year, end.year})
    label = str(start.year) if is_calendar else f"{start.isoformat()} to {end.isoformat()}"
    note = None if 300 <= days <= 400 else f"period of {days + 1} days (not a standard 12-month period)"
    return label, years, note


def _parse_period_tail(tail: str):
    """Parse the words after 'this report covers' / 'reporting period'."""
    for regex in (RANGE_FULL_RE, RANGE_DM_RE, RANGE_MD_RE, RANGE_M_RE):
        match = regex.search(tail)
        if match:
            start, end = _range_dates(regex, match)
            if start and end and end > start:
                label, years, note = _range_period(start, end)
                return label, years, start.isoformat(), end.isoformat(), note
    match = re.search(rf"end(?:ed|ing)\s+(?:on\s+)?({_DATE})", tail)
    if match and parse_date_text(match.group(1)):
        end = parse_date_text(match.group(1))
        if (end.month, end.day) == (12, 31):
            return f"year ended {end.isoformat()}", [end.year], None, end.isoformat(), None
        return (f"year ended {end.isoformat()}", [end.year - 1, end.year], None, end.isoformat(),
                "calendar years overlapped, assuming a 12-month financial year")
    match = FY_RE.search(tail)
    if match:
        first = match.group(1)
        first = int(first) if len(first) == 4 else (2000 + int(first) if int(first) < 50 else None)
        if first:
            years = _years_from(first, match.group(2))
            return ("FY" + _year_label(years), years, None, None,
                    "financial-year label; boundaries not stated in this text")
    match = _PLAIN_YEAR_RE.search(tail)
    if match:
        years = _years_from(match.group(1), match.group(2))
        return _year_label(years), years, None, None, None
    return None


def _period_candidates(pages: list[str], opening_n: int, extra_titles: list[tuple[str, str]],
                       current_year: int) -> list[dict]:
    found: list[dict] = []

    def add(label, years, basis, score, page, excerpt, start=None, end=None, note=None):
        if not years or max(years) > current_year + 1 or min(years) < 1990:
            return
        found.append({"label": label, "years": years, "basis": basis, "score": score, "page": page,
                      "excerpt": excerpt, "start": start, "end": end, "note": note})

    for index, text in enumerate(pages):
        page_no, opening = index + 1, index < opening_n
        for regex, basis in ((COVERS_RE, "report-covers-statement"),
                             (REPORTING_PERIOD_RE, "reporting-period-statement")):
            for match in regex.finditer(text):
                tail = match.group(1)
                if TARGET_WORDS_RE.search(tail):
                    continue
                parsed = _parse_period_tail(tail)
                if parsed:
                    label, years, start, end, note = parsed
                    add(label, years, basis, 7 if opening else 5, page_no,
                        _excerpt(text, match.start(), match.end(), 40), start, end, note)
        for regex in (RANGE_FULL_RE, RANGE_DM_RE, RANGE_MD_RE, RANGE_M_RE):
            for match in regex.finditer(text):
                if not PERIOD_CONTEXT_RE.search(text[max(0, match.start() - 160): match.start()]):
                    continue
                if TARGET_NEAR_RE.search(text[max(0, match.start() - 60): match.end() + 30]):
                    continue
                start, end = _range_dates(regex, match)
                if not (start and end and end > start) or not 300 <= (end - start).days <= 400:
                    continue
                label, years, note = _range_period(start, end)
                add(label, years, "explicit-date-range", 6 if opening else 4, page_no,
                    _excerpt(text, match.start(), match.end()), start.isoformat(), end.isoformat(), note)
        for match in YEAR_ENDED_RE.finditer(text):
            end = parse_date_text(match.group(1))
            if not end or TARGET_NEAR_RE.search(text[max(0, match.start() - 40): match.end() + 20]):
                continue
            if (end.month, end.day) == (12, 31):
                years, note = [end.year], None
            else:
                years, note = [end.year - 1, end.year], "calendar years overlapped, assuming a 12-month financial year"
            add(f"year ended {end.isoformat()}", years, "year-ended", 5 if opening else 3, page_no,
                _excerpt(text, match.start(), match.end()), None, end.isoformat(), note)
        if opening:
            for match in FY_RE.finditer(text):
                if TARGET_NEAR_RE.search(text[max(0, match.start() - 40): match.end() + 25]):
                    continue
                first = match.group(1)
                first = int(first) if len(first) == 4 else (2000 + int(first) if int(first) < 50 else None)
                if not first:
                    continue
                years = _years_from(first, match.group(2))
                add("FY" + _year_label(years), years, "financial-year-label", 3, page_no,
                    _excerpt(text, match.start(), match.end()),
                    note="financial-year label; boundaries not stated in this text")
        if index < 3:
            for regex in TITLE_RES:
                for match in regex.finditer(text):
                    if TARGET_NEAR_RE.search(text[max(0, match.start() - 25): match.end() + 15]):
                        continue
                    years = _years_from(match.group("y1"), match.group("y2"))
                    add(_year_label(years), years, "title", 2.5 if index == 0 else 2, page_no,
                        _excerpt(text, match.start(), match.end(), 30))
    for source_name, title_text in extra_titles:
        folded = squash(fold(title_text), 300)
        for regex in TITLE_RES:
            for match in regex.finditer(folded):
                years = _years_from(match.group("y1"), match.group("y2"))
                add(_year_label(years), years, f"title ({source_name})", 2, None, folded[:200])
    return found


def _choose_period(candidates: list[dict]) -> tuple[dict | None, list[str]]:
    if not candidates:
        return None, []
    ranked = sorted(candidates, key=lambda c: (-c["score"], c["page"] or 0))
    best, conflicts = ranked[0], []
    for other in ranked[1:]:
        if other["score"] >= best["score"] - 1 and not set(other["years"]) & set(best["years"]):
            conflicts.append(f"{other['basis']} on page {other['page']} says {other['label']} "
                             f"(chosen: {best['label']} from {best['basis']})")
    return best, list(dict.fromkeys(conflicts))[:5]


def _cell_year(token: str):
    folded = fold(token).strip().rstrip(":")
    match = _CELL_YEAR_RE.match(folded)
    if match:
        return _years_from(match.group(1), match.group(2))
    match = _CELL_FY2_RE.match(folded)
    if match and int(match.group(1)) < 50:
        first = 2000 + int(match.group(1))
        return _years_from(first, match.group(2))
    return None


def _group_rows(words: list) -> list[list]:
    rows, current, current_y = [], [], None
    for word in sorted(words, key=lambda w: ((w[1] + w[3]) / 2, w[0])):
        centre = (word[1] + word[3]) / 2
        if current and abs(centre - current_y) > 3:
            rows.append(sorted(current, key=lambda w: w[0]))
            current = []
        if not current:
            current_y = centre
        current.append(word)
    if current:
        rows.append(sorted(current, key=lambda w: w[0]))
    return rows


def _overlapping_text(row: list, x0: float, x1: float) -> str:
    return fold(" ".join(w[4] for w in row if w[2] >= x0 - 5 and w[0] <= x1 + 5))


def _table_year_evidence(words: list, page_no: int, current_year: int):
    """Years in ESG table headers (and year-labelled ESG rows) on one page."""
    evidence, baselines, targets = [], set(), set()
    rows = _group_rows(words)
    for i, row in enumerate(rows):
        tokens = [w[4] for w in row]
        cells = [(j, _cell_year(t)) for j, t in enumerate(tokens)]
        year_cells = [(j, years) for j, years in cells if years]
        others = len(tokens) - len(year_cells)
        if len({tuple(y) for _, y in year_cells}) < 2 or others > 8:
            continue
        region = []
        for next_row in rows[i + 1:i + 40]:
            if next_row[0][1] - row[0][3] > 450:
                break
            if sum(1 for w in next_row if _cell_year(w[4])) >= 2:
                break
            region.append(next_row)
        esg_rows, financial_rows = [], 0
        for region_row in region:
            text = fold(" ".join(w[4] for w in region_row))
            if not any(_NUMBER_RE.match(w[4]) and not _cell_year(w[4]) for w in region_row):
                continue
            if ESG_METRIC_RE.search(text):
                esg_rows.append(squash(" ".join(w[4] for w in region_row), 120))
            elif FINANCIAL_RE.search(text):
                financial_rows += 1
        if not esg_rows or financial_rows > len(esg_rows):
            continue
        # Attach "target"/"baseline" labels to the year they describe.
        labels: dict[int, str] = {}
        folded_tokens = [fold(t) for t in tokens]
        for j, token in enumerate(folded_tokens):
            joined = f"{token} {folded_tokens[j + 1]}" if j + 1 < len(tokens) else token
            kind = ("target" if _CELL_TARGET_RE.search(token) else
                    "baseline" if _CELL_BASELINE_RE.search(joined) else None)
            if not kind or cells[j][1]:
                continue
            span = 2 if kind == "baseline" and re.search(r"base year|reference year", joined) else 1
            if token.startswith("(") and j > 0 and cells[j - 1][1]:
                labels[j - 1] = kind
            elif j + span < len(tokens) and cells[j + span][1]:
                labels[j + span] = kind
            elif j > 0 and cells[j - 1][1]:
                labels[j - 1] = kind
        for j, years in year_cells:
            word = row[j]
            around = (_overlapping_text(rows[i - 1], word[0], word[2]) if i > 0 else "") + " " + \
                     (_overlapping_text(rows[i + 1], word[0], word[2]) if i + 1 < len(rows) else "")
            kind = labels.get(j)
            if not kind and _CELL_TARGET_RE.search(around):
                kind = "target"
            if not kind and _CELL_BASELINE_RE.search(around):
                kind = "baseline"
            if max(years) > current_year:
                kind = "target"
            if kind == "target":
                targets.update(years)
            elif kind == "baseline":
                baselines.update(years)
            else:
                evidence.append({"label": squash(tokens[j], 20), "years": years, "basis": "dated-esg-table",
                                 "page": page_no,
                                 "excerpt": squash(" ".join(tokens), 120) + " | " + esg_rows[0]})
    # Vertical tables: consecutive rows that start with a year and hold numbers.
    i = 0
    while i < len(rows):
        run = []
        while i < len(rows) and _cell_year(rows[i][0][4]) and len(rows[i]) >= 2 and \
                any(_NUMBER_RE.match(w[4]) and not _cell_year(w[4]) for w in rows[i][1:]):
            run.append(rows[i])
            i += 1
        if len(run) >= 2:
            first_index = i - len(run)
            header = " ".join(" ".join(w[4] for w in r) for r in rows[max(0, first_index - 6):first_index])
            if ESG_METRIC_RE.search(fold(header)) and not TARGET_NEAR_RE.search(fold(header)):
                for r in run:
                    years = _cell_year(r[0][4])
                    if max(years) <= current_year:
                        evidence.append({"label": squash(r[0][4], 20), "years": years,
                                         "basis": "dated-esg-table (years as rows)", "page": page_no,
                                         "excerpt": squash(header, 100) + " | " + squash(" ".join(w[4] for w in r), 80)})
        i += 1 if not run else 0
    return evidence, baselines, targets


def _statement_year_evidence(text: str, page_no: int, current_year: int) -> list[dict]:
    """Years in single sentences that state a dated ESG value (no targets)."""
    evidence = []
    for sentence in re.split(r"(?<=[.!?])\s+", text):
        sentence = sentence[:400]
        if not ESG_METRIC_RE.search(sentence) or not _VALUE_UNIT_RE.search(sentence):
            continue
        if TARGET_WORDS_RE.search(sentence):
            continue
        for match in _STATEMENT_YEAR_RE.finditer(sentence):
            year = int(match.group(1) or match.group(2))
            if year <= current_year:
                evidence.append({"label": str(year), "years": [year], "basis": "dated-esg-statement",
                                 "page": page_no, "excerpt": squash(sentence, 220)})
    return evidence


def _first_page_title(document) -> str:
    try:
        data = document[0].get_text("dict")
    except Exception:
        return ""
    lines = []
    for block in data.get("blocks", []):
        for line in block.get("lines", []):
            spans = [s for s in line.get("spans", []) if s.get("text", "").strip()]
            text = "".join(s["text"] for s in spans).strip()
            if spans and len(text) >= 3:
                lines.append((max(s.get("size", 0) for s in spans), text))
    if not lines:
        return ""
    biggest = max(size for size, _ in lines)
    return squash(" ".join(text for size, text in lines if size >= biggest * 0.8), 200)


def _report_type(title_blob: str, opening_blob: str, fund_pages: int, corporate_pages: int) -> str:
    for blob in (title_blob, opening_blob):
        if not blob:
            continue
        if FUND_LINK_RE.search(blob) and corporate_pages == 0:
            return "fund-or-stewardship"
        if re.search(r"data ?book|esg data|performance data|data supplement|data appendix"
                     r"|kpi (?:book|supplement|appendix)|fact ?sheet|tear ?sheet", blob):
            return "esg-data"
        if re.search(r"\b(?:gri|sasb|esrs|tcfd)(?: content)? index", blob):
            return "esg-index"
        if re.search(r"integrated (?:annual )?report|informe integrado|relatorio integrado", blob):
            return "integrated"
        sustainability = re.search(r"sustainab|\besg\b|non[- ]?financial|vastuullisuu|nachhaltig|hallbarhet"
                                   r"|sostenib|durabl|duurzaam|baerekraft|baredygtig|sustentab", blob)
        annual = ANNUAL_TERMS_RE.search(blob)
        if sustainability and annual:
            return "annual-sustainability"
        if sustainability:
            return "sustainability"
        if re.search(r"\btcfd\b|climate (?:report|disclosure|risk)|\bcdp\b|carbon disclosure", blob):
            return "climate"
        if re.search(r"responsib|\bcsr\b|citizenship|purpose|stewardship", blob):
            return "responsibility"
        if re.search(r"\bimpact\b", blob):
            return "impact"
        if re.search(r"\b10[- ]?k\b|form 10", blob):
            return "annual-10k"
        if annual:
            return "annual"
        if WEAK_EXCLUDE_RE.search(blob):
            return "interim-or-financial"
    return "other"


def analyse_pdf(path: Path, company: str, link_text: str, url: str,
                year_min: int, year_max: int) -> dict:
    import pymupdf

    current_year = date.today().year
    try:
        document = pymupdf.open(path)
    except Exception as error:
        return {"ok": False, "unreadable": f"PyMuPDF cannot open the file: {short_error(error)}"}
    with document:
        if not document.is_pdf:
            return {"ok": False, "unreadable": "file is not a PDF document"}
        if document.needs_pass and not document.authenticate(""):
            return {"ok": True, "encrypted": True, "page_count": document.page_count}
        page_count = document.page_count
        if page_count == 0:
            return {"ok": False, "unreadable": "PDF has no pages"}
        metadata = document.metadata or {}
        limit = min(page_count, PDF_MAX_PAGES_SCANNED)
        raw_pages, image_only, scan_window = [], 0, min(page_count, 10)
        for index in range(limit):
            try:
                page = document[index]
                text = page.get_text("text")
                if index < scan_window and len(text.strip()) < 50 and page.get_images(full=False):
                    image_only += 1
            except Exception:
                text = ""
            raw_pages.append(text)
        text_chars = sum(len(t.strip()) for t in raw_pages)
        low_text_pages = sum(1 for t in raw_pages if len(t.strip()) < 50)
        result = {"ok": True, "encrypted": False, "page_count": page_count, "pages_scanned": limit,
                  "truncated": page_count > limit, "text_chars": text_chars, "ambiguities": []}
        meta_title = squash(metadata.get("title"), 200)
        if len(meta_title) < 6 or re.fullmatch(r"(?i)untitled.*|document\d*|microsoft (?:word|powerpoint).*"
                                               r"|.*\.(?:docx?|pptx?|indd|pdf|qxp)", meta_title):
            meta_title = ""
        result["metadata_title"] = meta_title
        result["title"] = _first_page_title(document) or meta_title
        if text_chars < 200 or low_text_pages >= 0.8 * limit:
            result["scanned"] = (f"almost no extractable text ({text_chars} characters; {low_text_pages} of "
                                 f"{limit} pages nearly empty); likely scanned or image-only - OCR not performed")
            return result
        if image_only >= max(2, int(0.7 * scan_window)):
            result["scanned"] = (f"{image_only} of the first {scan_window} pages are image-only; "
                                 "likely scanned - OCR not performed")
            return result
        if result["truncated"]:
            result["ambiguities"].append(f"only the first {limit} of {page_count} pages were inspected")

        pages = [re.sub(r"\s+", " ", fold(t)) for t in raw_pages]
        opening_n = min(PDF_OPENING_PAGES, len(pages))
        topics = {name: [i + 1 for i, t in enumerate(pages) if regex.search(t)]
                  for name, regex in ESG_TOPIC_RES.items()}
        esg_pages = sorted(set().union(*topics.values()))
        result["esg_topics"] = {name: found[:15] for name, found in topics.items() if found}
        result["esg_page_count"] = len(esg_pages)
        result["financial_pages"] = sum(1 for t in pages if FINANCIAL_RE.search(t))
        fund_pages = sum(1 for t in pages if FUND_CONTENT_RE.search(t))
        corporate_pages = sum(1 for t in pages if CORPORATE_OPS_RE.search(t))
        result["fund_pages"], result["corporate_ops_pages"] = fund_pages, corporate_pages

        # Dated ESG data: table headers first, then explicit sentences.
        evidence, baselines, targets = [], set(), set()
        for page_no in esg_pages[:250]:
            try:
                words = document[page_no - 1].get_text("words")
            except Exception:
                continue
            table_evidence, page_baselines, page_targets = _table_year_evidence(words, page_no, current_year)
            evidence.extend(table_evidence)
            baselines |= page_baselines
            targets |= page_targets
            evidence.extend(_statement_year_evidence(pages[page_no - 1], page_no, current_year))
        strong_topics = [name for name, found in topics.items() if len(found) >= 2]
        result["has_esg"] = len(strong_topics) >= 2 or bool(evidence)

        candidates = _period_candidates(pages, opening_n, [("pdf metadata", meta_title)] if meta_title else [],
                                        current_year)
        primary, conflicts = _choose_period(candidates)
        result["primary_period"] = primary
        result["period_candidates"] = sorted(candidates, key=lambda c: (-c["score"], c["page"] or 0))[:6]
        result["ambiguities"].extend(conflicts)
        if primary and primary["basis"].startswith("title"):
            result["ambiguities"].append("reporting period taken from the document title only; a title year "
                                         "can be the publication year rather than the data year")
        if primary and primary.get("note"):
            result["ambiguities"].append(f"reporting period: {primary['note']}")

        by_year: dict[int, list[dict]] = defaultdict(list)
        for item in evidence:
            for year in item["years"]:
                if len(by_year[year]) < 3:
                    by_year[year].append(item)
        if primary and result["has_esg"] and not primary["basis"].startswith("title"):
            for year in primary["years"]:
                by_year[year].insert(0, {"label": primary["label"], "years": primary["years"],
                                         "basis": "primary-reporting-period (ESG content present)",
                                         "page": primary["page"], "excerpt": primary["excerpt"]})
        result["verified_years"] = sorted(y for y in by_year if year_min <= y <= year_max)
        result["verified_year_evidence"] = [item for y in result["verified_years"] for item in by_year[y][:3]]
        result["other_dated_esg_years"] = sorted(y for y in by_year if not year_min <= y <= year_max)
        result["baseline_only_years"] = sorted(baselines - set(by_year))
        result["target_years"] = sorted(targets - set(by_year))

        publication = None
        for index in list(range(opening_n)) + list(range(max(opening_n, len(pages) - 3), len(pages))):
            match = PUBLISHED_RE.search(pages[index])
            if match:
                year_text = match.group(3) or match.group(4)
                if match.group(1):
                    parsed = parse_date_text(match.group(1))
                    year_text = str(parsed.year) if parsed else re.search(r"(?:19|20)\d{2}", match.group(1)).group(0)
                publication = {"year": int(year_text), "basis": "publication statement", "page": index + 1,
                               "excerpt": _excerpt(pages[index], match.start(), match.end(), 40)}
                break
        if not publication:
            created = re.match(r"D:((?:19|20)\d{2})", metadata.get("creationDate") or "")
            if created:
                publication = {"year": int(created.group(1)), "basis": "PDF creation date (weak)",
                               "page": None, "excerpt": metadata.get("creationDate")}
        result["publication_year"] = publication

        title_blob = re.sub(r"[_\-+]+", " ", fold(" ".join([result["title"], meta_title, link_text,
                                                            url_filename(url)])))
        result["report_type"] = _report_type(title_blob, " ".join(pages[:2]), fund_pages, corporate_pages)

        variants = entity_variants(company)
        opening_norm = normalise_entity_text(" ".join([result["title"], meta_title] + raw_pages[:opening_n]))
        full_norm = normalise_entity_text(" ".join(raw_pages))
        entity = {"match": "not-found", "matched": None}
        for tokens in variants:
            if f" {' '.join(tokens)} " in opening_norm:
                entity = {"match": "name-in-opening-pages", "matched": " ".join(tokens)}
                break
        else:
            for tokens in variants:
                if f" {' '.join(tokens)} " in full_norm:
                    entity = {"match": "name-later-in-document", "matched": " ".join(tokens)}
                    break
            else:
                core = variants[0] if variants else []
                significant = [t for t in core if len(t) >= 3]
                longest = max(core, key=len) if core else ""
                if significant and all(f" {t} " in opening_norm for t in significant):
                    entity = {"match": "all-name-words-in-opening-pages", "matched": " ".join(significant)}
                elif len(longest) >= 4 and full_norm.count(f" {longest} ") >= 3:
                    entity = {"match": "partial-name", "matched": longest}
        opening_text = " ".join(pages[:opening_n])
        entity["ambiguity"] = [_excerpt(opening_text, m.start(), m.end(), 70)
                               for m in ENTITY_AMBIGUITY_RE.finditer(opening_text)][:3]
        result["entity"] = entity
        return result


def run_pdf_child() -> int:
    """Entry point for `fetch_reports.py --analyse-pdf` (reads JSON on stdin)."""
    try:
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8"))
        result = analyse_pdf(Path(payload["path"]), payload["company"], payload.get("link_text", ""),
                             payload.get("url", ""), int(payload["year_min"]), int(payload["year_max"]))
    except Exception as error:
        result = {"ok": False, "unreadable": f"analysis error: {short_error(error, 300)}"}
    sys.stdout.buffer.write(json.dumps(result, ensure_ascii=False, default=str).encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


# ============================================================
# 12. SCREENING DECISION AND FILE PLACEMENT
# ============================================================

REPORT_TYPE_SLUGS = {
    "sustainability": "sustainability", "annual-sustainability": "annual-sustainability",
    "integrated": "integrated", "responsibility": "responsibility", "impact": "impact",
    "esg-data": "esg-data", "esg-index": "esg-index", "climate": "climate", "annual": "annual",
    "annual-10k": "10-K", "interim-or-financial": "financial", "fund-or-stewardship": "fund",
    "other": "report",
}
ESG_REPORT_TYPES = {"sustainability", "annual-sustainability", "integrated", "responsibility",
                    "impact", "esg-data", "esg-index", "climate"}


def decide(analysis: dict, year_min: int = YEAR_MIN, year_max: int = YEAR_MAX) -> tuple[str, str, str]:
    """(status, reason, classification) for an inspected PDF. Pure function."""
    if not analysis.get("ok"):
        return STATUS_REVIEW, f"unreadable PDF: {analysis.get('unreadable', 'unknown error')}", "unreadable"
    if analysis.get("encrypted"):
        return STATUS_REVIEW, "encrypted PDF (password required); contents not inspected", "encrypted"
    if analysis.get("scanned"):
        return STATUS_REVIEW, analysis["scanned"], "scanned-or-image-only"
    report_type = analysis.get("report_type", "other")
    fund, corporate = analysis.get("fund_pages", 0), analysis.get("corporate_ops_pages", 0)
    if (report_type == "fund-or-stewardship" or fund >= 3) and corporate == 0:
        return (STATUS_NOT_RELEVANT,
                f"fund/stewardship-level document ({fund} page(s) with fund or portfolio terms and no "
                "company-operations ESG terms); not substituted for company-level disclosures", "fund-level")
    if fund >= 3 and corporate * 3 <= fund:
        return (STATUS_REVIEW, f"possibly fund/portfolio-level ESG content ({fund} fund/portfolio pages vs "
                f"{corporate} company-operations pages)", "possible-fund-level")
    if not analysis.get("has_esg"):
        if report_type in ESG_REPORT_TYPES:
            return (STATUS_REVIEW, "titled as an ESG document, but the automated check found too few ESG "
                    "terms (possibly non-English, image-based tables or unusual layout)", "esg-title-no-esg-terms")
        return (STATUS_NOT_RELEVANT, "no ESG disclosures found by the automated keyword/table check, so "
                "classified as financial-only or irrelevant; this is not confirmation that the document or "
                "company lacks ESG information", "financial-only (automated check)")
    entity = analysis.get("entity") or {}
    if entity.get("match") == "not-found":
        return (STATUS_REVIEW, "requested company name not found in the document text (possible parent, "
                "subsidiary, renamed or different entity)", "entity-not-confirmed")
    if entity.get("ambiguity"):
        return (STATUS_REVIEW, "document mentions a name change, spin-off or parent/subsidiary relationship: "
                + entity["ambiguity"][0][:200], "entity-ambiguous")
    verified = analysis.get("verified_years") or []
    if verified:
        return (STATUS_KEPT, f"ESG data years verified in {year_min}-{year_max}: "
                f"{', '.join(map(str, verified))}. Availability of specific metrics is not checked here.",
                report_type)
    primary = analysis.get("primary_period")
    if primary:
        years = primary.get("years") or []
        in_range = [y for y in years if year_min <= y <= year_max]
        if primary["basis"].startswith("title"):
            if in_range:
                return (STATUS_KEPT, f"ESG content present; reporting year {primary['label']} comes from the "
                        "title only (not independently verified)", report_type)
            if years and max(years) < year_min:
                return (STATUS_OUT_OF_RANGE, f"title period {primary['label']} is before {year_min} and no "
                        "dated ESG data in range was found", report_type)
            return (STATUS_REVIEW, f"title year {primary['label']} is after {year_max}; it may be the "
                    "publication year, and the ESG reporting period could not be confirmed", "period-unconfirmed")
        if not in_range:
            return (STATUS_OUT_OF_RANGE, f"reporting period {primary['label']} ({primary['basis']}, page "
                    f"{primary['page']}) is outside {year_min}-{year_max} and no dated ESG data in range "
                    "was found", report_type)
    return (STATUS_REVIEW, "ESG content present, but the reporting period could not be determined "
            "automatically", "period-unknown")


def period_slug(analysis: dict) -> str:
    primary = analysis.get("primary_period") or {}
    years = primary.get("years") or []
    label = primary.get("label") or ""
    if years:
        if label.startswith("year ended") and len(years) == 2 and primary.get("end"):
            return f"FYE{primary['end'][:7]}"
        if label.startswith("FY"):
            return "FY" + "-".join(str(y) if i == 0 else f"{y % 100:02d}" for i, y in enumerate(years))
        if len(years) == 2:
            return f"FY{years[0]}-{years[1] % 100:02d}"
        return str(years[0])
    verified = analysis.get("verified_years") or []
    if verified:
        return f"data{verified[0]}" + (f"-{verified[-1]}" if len(verified) > 1 else "")
    return "period-unknown"


def build_filename(company: str, report_type: str, period: str, sha: str) -> str:
    """company_report-type_reporting-period_short-hash.pdf (Windows-safe, short)."""
    company_part = safe_name_part(company, 50) or "company-" + hashlib.sha256(company.encode()).hexdigest()[:6]
    type_part = safe_name_part(REPORT_TYPE_SLUGS.get(report_type, "report"), 24)
    period_part = safe_name_part(period, 24) or "period-unknown"
    return f"{company_part}_{type_part}_{period_part}_{sha[:10]}.pdf"


_place_lock = threading.Lock()


def place_file(temp_path: Path, folder: Path, filename: str, sha: str) -> tuple[Path, bool]:
    """Move a validated temp file into folder without ever overwriting."""
    folder.mkdir(parents=True, exist_ok=True)
    stem = filename[:-4]
    with _place_lock:
        for number in range(1, 100):
            target = folder / (filename if number == 1 else f"{stem}_{number}.pdf")
            if target.exists():
                try:
                    if target.stat().st_size == temp_path.stat().st_size and sha256_file(target) == sha:
                        temp_path.unlink(missing_ok=True)
                        return target, True
                except OSError:
                    pass
                continue
            try:
                os.rename(temp_path, target)   # Windows refuses to overwrite; checked above anyway
            except OSError:
                partial = target.with_name(target.name + ".part")   # not *.pdf, so extract.py ignores it
                shutil.copyfile(temp_path, partial)
                os.rename(partial, target)
                temp_path.unlink(missing_ok=True)
            return target, False
    raise RuntimeError(f"no free filename for {filename}")


def file_role(path: Path) -> str:
    return "reports" if path.resolve().parent == REPORTS_DIR.resolve() else "needs-review"


class PdfAnalyser:
    """
    Runs PyMuPDF in child processes - never in worker threads - with at most
    PDF_ANALYSIS_PROCESSES at once. Each child opens exactly one document.
    """

    def __init__(self, stop_event: threading.Event):
        self.semaphore = threading.Semaphore(PDF_ANALYSIS_PROCESSES)
        self.stop = stop_event
        self.processes: set = set()
        self.lock = threading.Lock()

    def analyse(self, path: Path, company: str, link_text: str, url: str) -> dict:
        payload = json.dumps({"path": str(path), "company": company, "link_text": link_text,
                              "url": url, "year_min": YEAR_MIN, "year_max": YEAR_MAX}).encode("utf-8")
        with self.semaphore:
            if self.stop.is_set():
                raise StopRequested()
            process = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "--analyse-pdf"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            with self.lock:
                self.processes.add(process)
            try:
                output, errors = process.communicate(payload, timeout=PDF_ANALYSIS_TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                return {"ok": False, "unreadable": f"PDF inspection exceeded {PDF_ANALYSIS_TIMEOUT_SECONDS}s "
                        "(very large or complex file)"}
            finally:
                with self.lock:
                    self.processes.discard(process)
        if self.stop.is_set():
            raise StopRequested()
        if process.returncode != 0:
            detail = errors.decode("utf-8", errors="replace")[-300:].strip()
            return {"ok": False, "unreadable": f"inspection process failed: {detail or 'no detail'}"}
        try:
            return json.loads(output.decode("utf-8"))
        except ValueError:
            return {"ok": False, "unreadable": "inspection process returned invalid output"}

    def kill_all(self) -> None:
        with self.lock:
            for process in list(self.processes):
                try:
                    process.kill()
                except OSError:
                    pass


# ============================================================
# 13. PER-COMPANY AND PER-DOCUMENT PIPELINE
# ============================================================

RUN_ID = datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:4]


@dataclass
class RunContext:
    net: Net
    browser: BrowserWorker
    state: FetchState
    journal: Journal
    files: FileIndex
    stats: Stats
    analyser: PdfAnalyser
    stop: threading.Event
    dry_run: bool
    use_browser: bool
    retry_failed: bool
    refresh: bool

    def record(self, record: dict) -> dict:
        record["timestamp"] = now_iso()
        record["run_id"] = RUN_ID
        if not self.dry_run:
            self.state.apply(record)
        self.journal.write(record)
        return record


def base_record(candidate: Candidate) -> dict:
    return {
        "record_type": "document", "company": candidate.company, "input_url": candidate.input_url,
        "source_kind": candidate.source_kind, "discovery_page_url": candidate.discovery_page_url,
        "discovery_method": candidate.discovery_method, "link_text": candidate.link_text,
        "link_class": candidate.link_class, "link_class_reason": candidate.class_reason,
        "label_years": candidate.label_years, "original_pdf_url": candidate.url,
    }


def analysis_fields(analysis: dict) -> dict:
    primary = analysis.get("primary_period") or {}
    publication = analysis.get("publication_year") or {}
    return {
        "report_title": analysis.get("title"), "report_type": analysis.get("report_type"),
        "page_count": analysis.get("page_count"),
        "publication_year": publication.get("year"), "publication_year_basis": publication.get("basis"),
        "publication_year_evidence": publication.get("excerpt"),
        "reporting_period_label": primary.get("label"), "reporting_period_start": primary.get("start"),
        "reporting_period_end": primary.get("end"), "reporting_period_years": primary.get("years"),
        "reporting_period_basis": primary.get("basis"), "reporting_period_page": primary.get("page"),
        "reporting_period_excerpt": primary.get("excerpt"),
        "verified_esg_data_years": analysis.get("verified_years") or [],
        "evidence": [{k: item.get(k) for k in ("label", "basis", "page", "excerpt")}
                     for item in (analysis.get("verified_year_evidence") or [])[:15]],
        "other_dated_esg_years": analysis.get("other_dated_esg_years") or [],
        "baseline_only_years": analysis.get("baseline_only_years") or [],
        "target_years": analysis.get("target_years") or [],
        "esg_topics_found": analysis.get("esg_topics") or {},
        "entity_check": analysis.get("entity"),
        "ambiguities": list(analysis.get("ambiguities") or []),
        "period_candidates": [{k: c.get(k) for k in ("label", "basis", "page")}
                              for c in (analysis.get("period_candidates") or [])],
    }


CANDIDATE_FIELDS = [f.name for f in Candidate.__dataclass_fields__.values()]


def candidate_from_record(record: dict) -> Candidate:
    candidate = Candidate(**{name: record.get(name) for name in CANDIDATE_FIELDS})
    candidate.label_years = candidate.label_years or []
    if candidate.link_class not in ("direct-input", "non-pdf-file"):
        link_class, reason = classify_link(candidate.link_text or "", candidate.url, candidate.context or "")
        if not (link_class == "unknown" and candidate.link_class == "esg-page"):
            candidate.link_class, candidate.class_reason = link_class, reason
    return candidate


def needs_work(candidate: Candidate, ctx: RunContext) -> bool:
    with ctx.state.lock:
        previous = ctx.state.docs.get((candidate.company, candidate.url))
    if not previous:
        return True
    status = previous.get("status")
    if status in HOLDS_FILE:
        return not FetchState._file_exists(previous)
    if status in RETRYABLE_DOC:
        return ctx.retry_failed
    return False


def obtain_candidates(src: Source, ctx: RunContext, budget: DiscoveryBudget) -> list[Candidate]:
    key = (src.company, src.url)
    with ctx.state.lock:
        previous = ctx.state.sources.get(key)
        recorded = dict(ctx.state.candidates.get(key, {}))
    previous_status = previous.get("status") if previous else None
    known = [candidate_from_record(r) for r in recorded.values()]
    if not ctx.dry_run and not ctx.refresh:
        if previous_status in RETRYABLE_SOURCE and not ctx.retry_failed:
            ctx.stats.add("sources_previously_failed")
            return known
        if previous_status in (SOURCE_COMPLETE, SOURCE_LIMITED):
            ctx.stats.add("sources_reused")
            return known
    result = discover_source(src, ctx, budget)
    for candidate in result.candidates:
        if candidate.url not in recorded:
            ctx.record({"record_type": "candidate", **asdict(candidate)})
    ctx.stats.add("candidates", len(result.candidates))
    if result.status == STATUS_ACCESS or result.access_issues:
        ctx.stats.add("access_issues", max(1, len(result.access_issues)))
    if result.status == STATUS_ARCHIVE_UNREACHABLE:
        ctx.stats.add(STATUS_ARCHIVE_UNREACHABLE)
    ctx.record({
        "record_type": "source", "company": src.company, "input_url": src.url, "source_kind": src.kind,
        "row": src.row, "column": src.column, "status": result.status, "reason": result.reason,
        "pages_fetched": result.pages_fetched, "browser_pages": result.browser_pages,
        "request_attempts": result.attempts, "candidates_found": len(result.candidates),
        "limits": result.limits, "notes": result.notes[:20], "access_issues": result.access_issues[:20],
        "page_errors": result.page_errors[:20],
    })
    marker = "" if result.status == SOURCE_COMPLETE else f" [{result.status}: {squash(result.reason, 160)}]"
    say(f"[{src.company}] discovery: {len(result.candidates)} candidate(s) from {src.url}{marker}")
    merged = {c.url: c for c in known}
    merged.update({c.url: c for c in result.candidates})
    return list(merged.values())


def _priority(candidate: Candidate):
    order = {"direct-input": 0, "esg": 1, "esg-page": 2, "annual": 3}
    in_range = [y for y in candidate.label_years if y <= YEAR_MAX + 1]
    return order.get(candidate.link_class, 9), -(max(in_range) if in_range else 0)


def process_company(company: str, sources: list[Source], ctx: RunContext) -> None:
    budget = DiscoveryBudget()
    candidates: dict[str, Candidate] = {}
    for src in sources:
        if ctx.stop.is_set():
            raise StopRequested()
        try:
            for candidate in obtain_candidates(src, ctx, budget):
                candidates.setdefault(candidate.url, candidate)
        except StopRequested:
            raise
        except Exception as error:   # one broken source must not stop the company or the run
            ctx.record({"record_type": "source", "company": company, "input_url": src.url,
                        "source_kind": src.kind, "status": STATUS_ARCHIVE_UNREACHABLE,
                        "reason": f"unexpected discovery error: {short_error(error, 300)}"})
            ctx.stats.add(STATUS_ARCHIVE_UNREACHABLE)
    ordered = sorted(candidates.values(), key=_priority)
    pending = [c for c in ordered if c.link_class in DOWNLOAD_CLASSES and needs_work(c, ctx)]
    if len(pending) > MAX_CANDIDATES_PER_COMPANY:
        deferred = {c.url for c in pending[MAX_CANDIDATES_PER_COMPANY:]}
        ctx.record({"record_type": "company-note", "company": company,
                    "reason": f"candidate limit ({MAX_CANDIDATES_PER_COMPANY}) reached; {len(deferred)} "
                              "lower-priority candidate(s) left for the next run", "urls": sorted(deferred)[:50]})
        ordered = [c for c in ordered if c.url not in deferred]
    for candidate in ordered:
        if ctx.stop.is_set():
            raise StopRequested()
        try:
            process_candidate(candidate, ctx)
        except StopRequested:
            raise
        except Exception as error:   # one bad document must not stop the company
            ctx.record({**base_record(candidate), "status": STATUS_DOWNLOAD_FAILED,
                        "reason": f"unexpected error: {short_error(error, 300)}"})
            ctx.stats.add(STATUS_DOWNLOAD_FAILED)
    ctx.stats.add("companies_done")


def process_candidate(candidate: Candidate, ctx: RunContext) -> str:
    record = base_record(candidate)
    key = (candidate.company, candidate.url)

    def finish(status: str, reason: str, **fields) -> str:
        record.update(fields)
        record["status"], record["reason"] = status, reason
        ctx.record(record)
        ctx.stats.add(status)
        if status in (STATUS_KEPT, STATUS_REVIEW, STATUS_DOWNLOAD_FAILED, STATUS_ACCESS, STATUS_OVERSIZED):
            where = Path(record["local_path"]).name if record.get("local_path") else candidate.url
            say(f"[{candidate.company}] {status}: {where} - {squash(reason, 140)}")
        return status

    with ctx.state.lock:
        previous = ctx.state.docs.get(key)
    if previous:
        status = previous.get("status")
        if status in HOLDS_FILE:
            if FetchState._file_exists(previous):
                ctx.stats.add(STATUS_ALREADY)
                if not ctx.dry_run:
                    ctx.record({**previous, "status": STATUS_ALREADY, "previous_status": status,
                                "reason": "recorded file still present; not downloaded again"})
                return STATUS_ALREADY
            moved = ctx.files.find(previous["sha256"]) if previous.get("sha256") else None
            if moved:
                carried = {k: v for k, v in previous.items()
                           if k not in record and k not in ("status", "reason", "timestamp", "run_id")}
                carried.update(local_path=str(moved), file_role=file_role(moved), previous_status=status)
                return finish(STATUS_ALREADY, "recorded file was moved or renamed; identical file found by "
                              "SHA-256", **carried)
            record["note"] = f"previously recorded file is missing ({previous.get('local_path')}); downloading again"
        elif status == STATUS_DUPLICATE and previous.get("duplicate_of") and Path(previous["duplicate_of"]).is_file():
            ctx.stats.add("previously_settled")
            return status
        elif status in SETTLED_DOC:
            ctx.stats.add("previously_settled")
            return status
        elif status in RETRYABLE_DOC and not ctx.retry_failed:
            ctx.stats.add("previous_failures_not_retried")
            return status

    if candidate.link_class not in DOWNLOAD_CLASSES:
        return finish(STATUS_NOT_RELEVANT, f"{candidate.class_reason}; not downloaded", classification=candidate.link_class)
    if (candidate.link_class != "direct-input" and candidate.label_years
            and max(candidate.label_years) < LABEL_YEAR_SKIP_BEFORE):
        return finish(STATUS_OUT_OF_RANGE, f"link label/filename names only {candidate.label_years} (before "
                      f"{LABEL_YEAR_SKIP_BEFORE}); not downloaded - label-based pre-filter, contents not inspected",
                      classification="label-year-pre-filter")
    holder = ctx.state.holder_for_url(candidate.url)
    if holder and holder.get("company") != candidate.company:
        return finish(STATUS_DUPLICATE, f"same URL already saved for company {holder['company']!r}",
                      duplicate_of=holder.get("local_path"),
                      ambiguities=[f"identical source URL recorded for {holder['company']!r}; check the entity relationship"])

    head = head_check(ctx.net, candidate.url) if USE_HEAD_REQUESTS else {}
    if ctx.dry_run:
        return finish(STATUS_DRY_RUN, "dry run: would download and inspect; document body not downloaded", head=head)
    try:
        download = download_pdf(ctx.net, candidate.url, head)
    except FetchError as error:
        status = {"access-restricted": STATUS_ACCESS, "oversized": STATUS_OVERSIZED}.get(error.kind, STATUS_DOWNLOAD_FAILED)
        if status == STATUS_ACCESS:
            ctx.stats.add("access_issues")
        return finish(status, str(error), error_kind=error.kind, http_status=error.status,
                      attempts=error.attempts, retries=max(0, error.attempts - 1),
                      final_pdf_url=error.final_url, file_size=error.size, head=head)
    record.update(final_pdf_url=download.final_url, redirects=download.redirects,
                  content_type=download.content_type, attempts=download.attempts,
                  retries=max(0, download.attempts - 1), file_size=download.size,
                  sha256=download.sha256, head=head)
    temp = download.temp_path
    try:
        holder = ctx.state.holder_for_hash(download.sha256)
        existing = Path(holder["local_path"]) if holder else ctx.files.find(download.sha256)
        if existing:
            temp.unlink(missing_ok=True)
            if holder:
                ambiguities = [] if holder.get("company") == candidate.company else [
                    f"identical file already saved for company {holder['company']!r}; check the entity relationship"]
                return finish(STATUS_DUPLICATE, f"identical file (SHA-256) already saved from "
                              f"{holder.get('original_pdf_url')}", duplicate_of=str(existing), ambiguities=ambiguities)
            return finish(STATUS_ALREADY, "identical file already present in the folder (not previously "
                          "recorded for this URL)", local_path=str(existing), file_role=file_role(existing))

        inspected = temp.with_suffix("")          # <uuid>.pdf.part -> <uuid>.pdf, still in TEMP_DOWNLOAD_DIR
        os.replace(temp, inspected)
        temp = inspected
        analysis = ctx.analyser.analyse(temp, candidate.company, candidate.link_text, candidate.url)
        status, reason, classification = decide(analysis)
        record.update(analysis_fields(analysis))
        record["classification"] = classification
        if status not in (STATUS_KEPT, STATUS_REVIEW):
            temp.unlink(missing_ok=True)          # clearly out of range / irrelevant / fund-level
            return finish(status, f"{reason} (temporary download deleted)")
        match = (analysis.get("entity") or {}).get("match")
        if status == STATUS_KEPT and match not in (None, "name-in-opening-pages"):
            record["ambiguities"].append(f"company name match level: {match}")
        report_type = analysis.get("report_type") or "other"
        folder = REPORTS_DIR if status == STATUS_KEPT else NEEDS_REVIEW_DIR
        path, _ = place_file(temp, folder, build_filename(candidate.company, report_type,
                                                          period_slug(analysis), download.sha256),
                             download.sha256)
        ctx.files.add(download.sha256, path)
        related = [
            {"path": r.get("local_path"), "url": r.get("original_pdf_url"),
             "relation": "same company, report type and reporting period - possible revision, language "
                         "version or companion document"}
            for r in ctx.state.kept_records(candidate.company)
            if r.get("report_type") == report_type and r.get("reporting_period_label")
            and r.get("reporting_period_label") == record.get("reporting_period_label")
            and r.get("sha256") != download.sha256
        ]
        return finish(status, reason, local_path=str(path), file_role=file_role(path), related_documents=related[:5])
    finally:
        if temp.exists() and temp.parent.resolve() == TEMP_DOWNLOAD_DIR.resolve():
            temp.unlink(missing_ok=True)


# ============================================================
# 14. SUMMARY AND COVERAGE
# ============================================================

def build_summary(state: FetchState, companies: dict[str, list[Source]], input_issues: list[dict]) -> dict:
    """Company-level picture from the latest journal records (never from one 'done' flag)."""
    all_years = list(range(YEAR_MIN, YEAR_MAX + 1))
    per_company = {}
    totals = Counter()
    with state.lock:
        docs = list(state.docs.values())
        sources = dict(state.sources)
    docs_by_company = defaultdict(list)
    for record in docs:
        docs_by_company[record.get("company")].append(record)
    for company, company_sources in companies.items():
        source_status = {s.url: (sources.get((company, s.url)) or {}).get("status", "not-yet-discovered")
                         for s in company_sources}
        records = docs_by_company.get(company, [])
        kept = [r for r in records if r.get("status") in HOLDS_FILE and r.get("file_role") == "reports"
                and FetchState._file_exists(r)]
        review = [r for r in records if r.get("status") in HOLDS_FILE and r.get("file_role") == "needs-review"
                  and FetchState._file_exists(r)]
        verified = sorted({y for r in kept for y in (r.get("verified_esg_data_years") or [])})
        title_only = sorted({y for r in kept if not r.get("verified_esg_data_years")
                             for y in (r.get("reporting_period_years") or []) if YEAR_MIN <= y <= YEAR_MAX})
        in_review = sorted({y for r in review for y in (r.get("verified_esg_data_years") or [])
                            + [y for y in (r.get("reporting_period_years") or []) if YEAR_MIN <= y <= YEAR_MAX]})
        statuses = Counter(r.get("status") for r in records)
        failures = {s: statuses[s] for s in (STATUS_DOWNLOAD_FAILED, STATUS_ACCESS, STATUS_OVERSIZED) if statuses[s]}
        discovery_done = all(v in (SOURCE_COMPLETE, SOURCE_LIMITED) for v in source_status.values())
        undone = sum(1 for r in records if r.get("status") is None)
        per_company[company] = {
            "sources": source_status,
            "discovery_completed_for_supplied_sources": discovery_done,
            "discovery_limited": [u for u, v in source_status.items() if v == SOURCE_LIMITED],
            "documents_recorded": len(records),
            "downloads_completed": len(kept) + len(review),
            "kept_files": [r.get("local_path") for r in kept],
            "needs_review_files": [r.get("local_path") for r in review],
            "verified_esg_data_years": verified,
            "years_from_title_only": [y for y in title_only if y not in verified],
            "years_only_in_review_files": [y for y in in_review if y not in verified],
            "coverage_not_yet_verified": [y for y in all_years if y not in verified],
            "unresolved_issues": {
                "access_or_unreachable_sources": [u for u, v in source_status.items()
                                                  if v in (STATUS_ACCESS, STATUS_ARCHIVE_UNREACHABLE)],
                "document_failures": failures,
                "documents_needing_review": len(review),
                "unprocessed_documents": undone,
            },
            "status_counts": dict(statuses),
        }
        totals.update(statuses)
    return {
        "generated_at": now_iso(),
        "year_range": [YEAR_MIN, YEAR_MAX],
        "reports_dir": str(REPORTS_DIR),
        "needs_review_dir": str(NEEDS_REVIEW_DIR),
        "fetch_log": str(FETCH_LOG),
        "note": ("'verified_esg_data_years' are years supported by dated ESG content or an explicit "
                 "reporting period in a kept document. They do not mean every requested metric is "
                 "available. 'coverage_not_yet_verified' is not evidence that a report does not exist."),
        "companies": len(companies),
        "document_status_totals": dict(totals),
        "input_issues": input_issues,
        "per_company": per_company,
    }


def write_summary_files(summary: dict) -> None:
    atomic_write_text(FETCH_SUMMARY, json.dumps(summary, indent=2, ensure_ascii=False, default=str))
    columns = ["company", "discovery_completed", "discovery_limited_sources", "kept_files",
               "needs_review_files", "verified_esg_data_years", "years_from_title_only",
               "years_only_in_review_files", "coverage_not_yet_verified", "access_or_unreachable_sources",
               "document_failures"]
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(columns)
    for company, info in summary["per_company"].items():
        writer.writerow([
            company, info["discovery_completed_for_supplied_sources"], len(info["discovery_limited"]),
            len(info["kept_files"]), len(info["needs_review_files"]),
            " ".join(map(str, info["verified_esg_data_years"])),
            " ".join(map(str, info["years_from_title_only"])),
            " ".join(map(str, info["years_only_in_review_files"])),
            " ".join(map(str, info["coverage_not_yet_verified"])),
            len(info["unresolved_issues"]["access_or_unreachable_sources"]),
            sum(info["unresolved_issues"]["document_failures"].values()),
        ])
    atomic_write_text(COVERAGE_CSV, "﻿" + buffer.getvalue())   # BOM so Excel reads UTF-8


# ============================================================
# 15. COMMAND LINE AND MAIN
# ============================================================

def check_folder_layout() -> None:
    """Temporary and review folders must never be inside a folder extract.py scans."""
    reports = REPORTS_DIR.resolve()
    for folder in (TEMP_DOWNLOAD_DIR, NEEDS_REVIEW_DIR, DRY_RUN_DIR):
        resolved = folder.resolve()
        if resolved == reports or reports in resolved.parents or resolved in reports.parents:
            raise SystemExit(f"Configuration error: {folder} must be outside {REPORTS_DIR}.")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Discover, download and screen company ESG report PDFs for extract.py.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=("Normal runs resume: finished sources and documents are not fetched again.\n"
                "--retry-failed retries earlier download failures, access issues, oversized files\n"
                "and unreachable archives. --refresh re-crawls every source to find new reports."))
    parser.add_argument("--links", type=Path, default=LINKS_FILE,
                        help=f"spreadsheet (.xlsx/.xlsm) or CSV with company and archive_url columns "
                             f"(default: {LINKS_FILE.name})")
    parser.add_argument("--dry-run", action="store_true",
                        help="discover and classify links and send HEAD requests only; no PDF bodies are "
                             "downloaded and no project data changes (results go to fetch_work/dry_runs/)")
    parser.add_argument("--limit", type=int, help="process only the first N companies (after --company)")
    parser.add_argument("--company", action="append", default=[],
                        help="process only this company (case-insensitive; exact match, else substring). "
                             "Repeatable.")
    parser.add_argument("--retry-failed", action="store_true",
                        help="retry documents/sources that previously failed (download-failed, "
                             "access-restricted, oversized, archive-unreachable)")
    parser.add_argument("--refresh", action="store_true",
                        help="re-crawl sources whose discovery already finished, to find new reports; "
                             "files already saved are not downloaded again")
    parser.add_argument("--max-workers", type=int, default=MAX_WORKERS,
                        help=f"companies processed in parallel (default {MAX_WORKERS})")
    parser.add_argument("--no-browser", action="store_true", help="disable the Playwright fallback")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.max_workers < 1:
        parser.error("--max-workers must be at least 1")
    if not args.links.is_absolute():
        candidate = Path.cwd() / args.links
        args.links = candidate if candidate.exists() else BASE_DIR / args.links
    return args


def select_companies(companies: dict[str, list[Source]], wanted: list[str], limit: int | None):
    selected = dict(companies)
    if wanted:
        chosen = {}
        for name in wanted:
            exact = [c for c in companies if c.casefold() == name.strip().casefold()]
            matches = exact or [c for c in companies if name.strip().casefold() in c.casefold()]
            if not matches:
                raise SystemExit(f"--company {name!r} matches no company in the links file.")
            for company in matches:
                chosen[company] = companies[company]
        selected = chosen
    if limit:
        selected = dict(list(selected.items())[:limit])
    return selected


def clean_stale_temp_files() -> int:
    """Remove leftovers from interrupted runs. Only this script's own temp files."""
    removed = 0
    if TEMP_DOWNLOAD_DIR.is_dir():
        for path in TEMP_DOWNLOAD_DIR.iterdir():
            if path.is_file() and re.fullmatch(r"[0-9a-f]{32}\.pdf(?:\.part)?", path.name):
                path.unlink(missing_ok=True)
                removed += 1
    return removed


def main(argv=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    args = parse_args(argv)
    if MISSING_DEPENDENCY is not None:
        say(f"Missing dependency: {MISSING_DEPENDENCY}. Install with:\n"
            f'  "{sys.executable}" -m pip install requests beautifulsoup4 playwright pymupdf openpyxl')
        return 2
    check_folder_layout()
    if hasattr(signal, "SIGBREAK"):   # Ctrl+Break on Windows behaves like Ctrl+C
        signal.signal(signal.SIGBREAK, signal.default_int_handler)

    try:
        companies, input_issues = read_links_file(args.links)
    except InputError as error:
        say(f"Input error: {error}")
        return 2
    selected = select_companies(companies, args.company, args.limit)

    dry_run = args.dry_run
    if dry_run:
        DRY_RUN_DIR.mkdir(parents=True, exist_ok=True)
        journal_path = DRY_RUN_DIR / f"dry_run_{RUN_ID}.jsonl"
    else:
        for folder in (FETCH_DIR, REPORTS_DIR, NEEDS_REVIEW_DIR, TEMP_DOWNLOAD_DIR):
            folder.mkdir(parents=True, exist_ok=True)
        journal_path = FETCH_LOG
    state = FetchState.load(FETCH_LOG)
    removed = 0 if dry_run else clean_stale_temp_files()
    files = FileIndex()
    indexed = files.build([REPORTS_DIR, NEEDS_REVIEW_DIR], HASH_CACHE_FILE, write_cache=not dry_run)

    stop_event = threading.Event()
    throttle = DomainThrottle(DOMAIN_DELAY_SECONDS)
    use_browser = USE_BROWSER_FALLBACK and not args.no_browser
    journal = Journal(journal_path)
    stats = Stats(len(selected))
    ctx = RunContext(net=Net(throttle, stop_event), browser=BrowserWorker(throttle, stop_event, use_browser),
                     state=state, journal=journal, files=files, stats=stats, analyser=PdfAnalyser(stop_event),
                     stop=stop_event, dry_run=dry_run, use_browser=use_browser,
                     retry_failed=args.retry_failed, refresh=args.refresh)
    for issue in input_issues:
        if issue.get("company") is None or issue["company"] in selected or not args.company:
            ctx.record(dict(issue))

    total_sources = sum(len(v) for v in selected.values())
    say("=" * 75)
    say("ESG REPORT FETCHER" + ("  [DRY RUN]" if dry_run else ""))
    say("=" * 75)
    say(f"Links file:          {args.links}")
    say(f"Companies / sources: {len(selected)} / {total_sources} "
        f"(input issues: {sum(1 for i in input_issues if i['status'] == STATUS_INVALID_INPUT)} invalid, "
        f"{sum(1 for i in input_issues if i['status'] == STATUS_INPUT_WARNING)} warnings)")
    say(f"Target ESG years:    {YEAR_MIN}-{YEAR_MAX}")
    say(f"Reports folder:      {REPORTS_DIR}  ({indexed} existing PDFs indexed incl. review folder)")
    say(f"Needs-review folder: {NEEDS_REVIEW_DIR}")
    say(f"Journal:             {journal_path}")
    say(f"Workers:             {args.max_workers}   browser fallback: {'on' if use_browser else 'off'}")
    if state.bad_lines:
        say(f"Note: {state.bad_lines} unreadable journal line(s) ignored (e.g. cut off by a crash).")
    if removed:
        say(f"Removed {removed} temporary file(s) left by an interrupted run.")
    if dry_run:
        say("DRY RUN checks: spreadsheet parsing, archive page reachability, link discovery (static and "
            "browser), link classification and HEAD metadata (status, size, Content-Type). It cannot check "
            "PDF contents, reporting periods, ESG years, duplicates by hash or whether a URL really serves "
            "a PDF, because no document bodies are downloaded. No reports, journal or summary are changed.")
    say("=" * 75)

    finished = threading.Event()

    def progress_loop():
        while not finished.wait(PROGRESS_INTERVAL_SECONDS):
            say(f"[progress] {stats.line()}")

    threading.Thread(target=progress_loop, name="progress", daemon=True).start()
    interrupted = False
    executor = ThreadPoolExecutor(max_workers=args.max_workers, thread_name_prefix="company")
    futures = {executor.submit(process_company, company, sources, ctx): company
               for company, sources in selected.items()}
    try:
        pending = set(futures)
        while pending:
            done, pending = wait(pending, timeout=0.5, return_when=FIRST_COMPLETED)
            for future in done:
                error = future.exception()
                if error and not isinstance(error, StopRequested):
                    say(f"[{futures[future]}] unexpected failure: {short_error(error, 300)}")
                    ctx.record({"record_type": "company-note", "company": futures[future],
                                "reason": f"unexpected failure: {short_error(error, 300)}"})
    except KeyboardInterrupt:
        interrupted = True
        say("\nStopping: finishing the current step, cancelling queued companies...")
        stop_event.set()
        ctx.analyser.kill_all()
    finally:
        try:
            executor.shutdown(wait=True, cancel_futures=True)
        except KeyboardInterrupt:
            say("Second interrupt: exiting without waiting for workers.")
        finished.set()
        ctx.browser.close()
        journal.close()

    say("=" * 75)
    say(("RUN INTERRUPTED - completed documents are saved; rerun to resume" if interrupted else "RUN FINISHED")
        + ("  [DRY RUN]" if dry_run else ""))
    say("=" * 75)
    say(stats.line())
    if journal.error:
        say(f"WARNING: journal write error: {journal.error}")
    if dry_run:
        say(f"Dry-run results: {journal_path}")
        return 130 if interrupted else 0

    final_state = FetchState.load(FETCH_LOG)
    summary = build_summary(final_state, selected, input_issues)
    write_summary_files(summary)
    per_company = summary["per_company"]
    fully_verified = sum(1 for info in per_company.values() if not info["coverage_not_yet_verified"])
    some_verified = sum(1 for info in per_company.values() if info["verified_esg_data_years"])
    say(f"Companies with all {YEAR_MIN}-{YEAR_MAX} years verified: {fully_verified}/{len(per_company)}")
    say(f"Companies with at least one verified year:      {some_verified}/{len(per_company)}")
    say(f"Companies with years still 'coverage not yet verified': {len(per_company) - fully_verified} "
        "(not evidence that reports are unavailable)")
    say(f"Kept PDFs (read by extract.py): {REPORTS_DIR}")
    say(f"Files needing review:           {NEEDS_REVIEW_DIR}")
    say(f"Journal (JSON lines):           {FETCH_LOG}")
    say(f"Summary / coverage:             {FETCH_SUMMARY} / {COVERAGE_CSV}")
    say("extract.py was not run. Run it yourself after reviewing the results.")
    return 130 if interrupted else 0


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--analyse-pdf":
        raise SystemExit(run_pdf_child())
    raise SystemExit(main())

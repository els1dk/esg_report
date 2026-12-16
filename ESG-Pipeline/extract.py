import sys
from pathlib import Path


def _compress_pdf_child(source: Path, output: Path, target_bytes: int) -> None:
    """Run only in this file's isolated compression mode, never in a thread."""
    import io
    import pymupdf
    from PIL import Image

    with pymupdf.open(source) as document:
        page_count = document.page_count
        document.save(output, garbage=4, deflate=True, clean=True)

    if output.stat().st_size > target_bytes:
        images_path = output.with_suffix(".images.pdf")
        with pymupdf.open(output) as document:
            seen = set()
            for page in document:
                for image_info in page.get_images(full=True):
                    xref = image_info[0]
                    if xref in seen:
                        continue
                    seen.add(xref)
                    try:
                        data = document.extract_image(xref)
                        with Image.open(io.BytesIO(data["image"])) as original:
                            image = original.convert("RGB")
                            image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
                            buffer = io.BytesIO()
                            image.save(buffer, format="JPEG", quality=60)
                        page.replace_image(xref, stream=buffer.getvalue())
                    except Exception:
                        # Keep images that cannot be safely decoded/replaced.
                        continue
            document.save(images_path, garbage=4, deflate=True, clean=True)
        images_path.replace(output)

    with pymupdf.open(output) as document:
        if not document.is_pdf or page_count < 1 or document.page_count != page_count:
            raise ValueError("Compressed PDF failed page-count validation")


# The same .py file handles compression in a child process. Exit before
# loading API credentials, creating output folders or starting extraction.
if __name__ == "__main__" and len(sys.argv) > 1 and sys.argv[1] == "--compress-pdf":
    try:
        if len(sys.argv) != 5:
            raise ValueError("Compression requires source, output and byte limit")
        source = Path(sys.argv[2]).resolve()
        output = Path(sys.argv[3]).resolve()
        if source == output:
            raise ValueError("Compression must never overwrite the original PDF")
        _compress_pdf_child(source, output, int(sys.argv[4]))
    except Exception as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        raise SystemExit(1)
    raise SystemExit(0)


from dotenv import load_dotenv
import openai
from openai import OpenAI
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from threading import Event, Lock, Thread
from datetime import datetime
from pydantic import BaseModel
from typing import Literal
import os
import re
import json
import time
import random
import hashlib
import subprocess
import tempfile
import pandas as pd


# ============================================================
# 1. SETTINGS
# ============================================================

BASE_DIR = Path(__file__).resolve().parent

REPORTS_DIR = BASE_DIR / "reports"
OUTPUTS_DIR = BASE_DIR / "outputs"
JSON_DIR = OUTPUTS_DIR / "completed_reports"

EXCEL_OUTPUT = OUTPUTS_DIR / "esg_extracted_results.xlsx"
FAILURES_FILE = OUTPUTS_DIR / "failed_reports.json"
OVERSIZED_FILE = OUTPUTS_DIR / "oversized_reports.json"
CONTEXT_EXCEEDED_FILE = OUTPUTS_DIR / "context_exceeded_reports.json"

# Number of reports processed simultaneously.
# Start with 3. Reduce to 2 if you receive many rate-limit errors.
MAX_WORKERS = 2

# Maximum attempts per report for temporary API errors (timeouts,
# connection errors, rate limits, 5xx). Permanent errors are not retried.
MAX_ATTEMPTS = 6

# Backoff between attempts: 5s, then 10s (plus up to 1s jitter),
# never more than RETRY_MAX_DELAY_SECONDS.
RETRY_BASE_DELAY_SECONDS = 20
RETRY_MAX_DELAY_SECONDS = 120

# Explicit per-request timeouts (seconds). These bound each wait on the
# network, e.g. the longest gap without response data from the server.
# A 50 MB upload needs ~1.5 Mbit/s to finish within UPLOAD_TIMEOUT.
UPLOAD_TIMEOUT_SECONDS = 300
EXTRACTION_TIMEOUT_SECONDS = 600
CLEANUP_TIMEOUT_SECONDS = 30

# How often to print a "still working" line while a stage is running.
PROGRESS_INTERVAL_SECONDS = 30

# The existing model from your original code.
MODEL = "gpt-4.1"

# Use "low" for faster and cheaper PDF processing.
# Change to "high" if tables or small text are being missed.
PDF_DETAIL = "low"

# Upload originals up to 50 MB. Only try compression below 100 MB.
# MB uses decimal bytes (1 MB = 1,000,000 bytes).
MAX_FILE_SIZE_MB = 50
MAX_COMPRESSION_INPUT_MB = 100
COMPRESSION_TIMEOUT_SECONDS = 120


# ============================================================
# 2. CREATE REQUIRED FOLDERS
# ============================================================

REPORTS_DIR.mkdir(parents=True, exist_ok=True)
OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
JSON_DIR.mkdir(parents=True, exist_ok=True)


# ============================================================
# 3. OPENAI CONNECTION
# ============================================================

load_dotenv(BASE_DIR / ".env")

# Which AI reads the PDFs. Set in .env:
#   EXTRACT_PROVIDER=openai   (default, MODEL above, needs OPENAI_API_KEY)
#   EXTRACT_PROVIDER=gemini   (free tier possible, needs GEMINI_API_KEY)
EXTRACT_PROVIDER = (os.getenv("EXTRACT_PROVIDER") or "openai").strip().lower()
if EXTRACT_PROVIDER not in ("openai", "gemini"):
    raise ValueError(f"EXTRACT_PROVIDER must be 'openai' or 'gemini', not {EXTRACT_PROVIDER!r}")

# Gemini settings (only used when EXTRACT_PROVIDER=gemini).
GEMINI_API_KEY = (os.getenv("GEMINI_API_KEY") or "").strip()
GEMINI_MODEL = (os.getenv("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
# Requests per minute allowed by your Gemini project (see AI Studio -> Usage/Rate limits).
# Calls are spaced out so this is never exceeded, across all parallel workers.
GEMINI_RPM = float(os.getenv("GEMINI_RPM") or 10)
GEMINI_MAX_OUTPUT_TOKENS = int(os.getenv("GEMINI_MAX_OUTPUT_TOKENS") or 32768)
GEMINI_THINKING = (os.getenv("GEMINI_THINKING") or "").strip().lower()   # optional: minimal/low/medium/high
GEMINI_INLINE_LIMIT_MB = 18     # bigger PDFs go through the Gemini Files API (max 50 MB)

api_key = os.getenv("OPENAI_API_KEY")

if EXTRACT_PROVIDER == "openai" and not api_key:
    raise ValueError(
        "\nOPENAI_API_KEY was not found.\n\n"
        f"Expected .env file:\n{BASE_DIR / '.env'}\n\n"
        "The file should contain:\n"
        "OPENAI_API_KEY=your-api-key-here\n"
        "(or EXTRACT_PROVIDER=gemini and GEMINI_API_KEY=... to use Gemini)\n"
    )
if EXTRACT_PROVIDER == "gemini" and not GEMINI_API_KEY:
    raise ValueError(
        "\nEXTRACT_PROVIDER=gemini but GEMINI_API_KEY was not found.\n\n"
        f"Add it to {BASE_DIR / '.env'}:\n"
        "GEMINI_API_KEY=your-key  (free key: https://aistudio.google.com/apikey)\n"
    )

# max_retries=0: the SDK's own automatic retries are disabled so they
# don't multiply with the retry loop in call_openai_with_retries.
client = OpenAI(api_key=api_key, max_retries=0) if api_key else None


# ============================================================
# 4. EXTRACTION PROMPT
# ============================================================

PROMPT = """
You are an ESG sustainability data extraction assistant.

Analyze only the PDF attached to this request.

Do not use information from:
- another report
- another company
- a previous request
- a previous conversation
- external sources

Extract ESG data for ALL historical years that are clearly reported
in the attached PDF.

Extract ONLY these ESG metrics:

8 - Scope 1 GHG emissions total
9 - Scope 2 GHG emissions total
10 - Scope 3 GHG emissions total
33 - Waste diverted from disposal: total reused/recycled
48 - Water discharge: percentage returned that is purified
50 - Water consumption: total
69 - Maternity leave fully covered
70 - Paternity leave fully covered
71 - Women on board
73 - Women in leadership
75 - Women in management
77 - Women-to-men average salary ratio: board
80 - Women-to-men average salary ratio: leadership
83 - Women-to-men average salary ratio: management
86 - Women-to-men average salary ratio: workforce
89 - Suppliers with forced or compulsory labor violations
90 - Suppliers with child labor violations

Return ONLY valid JSON as a list of objects.

Each object must contain exactly these fields:

company_name
company_id
industry
year
theme_id
metric
value
unit
source_page
confidence
notes

Rules:

1. Extract every actual historical year clearly reported in the PDF.

2. If a table contains multiple years, create one separate object
   per metric and per year.

3. Do not extract:
   - targets
   - future commitments
   - goals
   - forecasts
   - scenarios
   - future estimates
   - reduction ambitions

4. Extract a baseline only when it is an actual historical reported
   result for that year.

5. Do not guess or invent missing information.

6. Do not copy a value from one year into another year.

7. Do not calculate totals unless the total is explicitly provided.

8. Keep value and unit in separate fields.

9. Preserve the unit exactly as reported whenever possible.

10. source_page must identify the PDF page where the value appears.

11. confidence must be:
    "high", "medium", or "low".

12. For Scope 2, state in notes whether the value is:
    - market-based
    - location-based
    - method not specified

13. For Scope 3, extract only the total Scope 3 value.
    Do not treat individual Scope 3 categories as the total.

14. If company_id is not explicitly provided, return "Not found".

15. If industry cannot be determined directly from the PDF,
    return "Not found".

16. Do not create one Not Found row for every missing metric.

17. If none of the requested ESG metrics are found anywhere in the PDF,
    return exactly one object:

[
  {
    "company_name": "Not found",
    "company_id": "Not found",
    "industry": "Not found",
    "year": "Not found",
    "theme_id": "Not found",
    "metric": "Not found",
    "value": "Not found",
    "unit": "Not found",
    "source_page": "Not found",
    "confidence": "low",
    "notes": "None of the requested ESG metrics were found in this PDF."
  }
]

Return JSON only.
Do not add Markdown.
Do not wrap the response in a code block.
Do not add an explanation before or after the JSON.
"""


# ============================================================
# 4b. CONFIG FINGERPRINT
# ============================================================

# Identifies which MODEL / PDF_DETAIL / PROMPT combination produced a
# checkpoint. Any change to these three values invalidates old
# checkpoints so they are automatically reprocessed instead of being
# silently blended with results from a different configuration.
OPENAI_FINGERPRINT = hashlib.sha256(
    f"{MODEL}|{PDF_DETAIL}|{PROMPT}".encode("utf-8")
).hexdigest()[:16]
GEMINI_FINGERPRINT = hashlib.sha256(
    f"gemini:{GEMINI_MODEL}|{PROMPT}".encode("utf-8")
).hexdigest()[:16]

# The configuration that NEW checkpoints are written with.
CONFIG_FINGERPRINT = GEMINI_FINGERPRINT if EXTRACT_PROVIDER == "gemini" else OPENAI_FINGERPRINT
ACTIVE_MODEL_LABEL = f"gemini:{GEMINI_MODEL}" if EXTRACT_PROVIDER == "gemini" else f"openai:{MODEL}"
FINGERPRINT_LABELS = {OPENAI_FINGERPRINT: f"openai:{MODEL}", GEMINI_FINGERPRINT: f"gemini:{GEMINI_MODEL}"}

# Checkpoints from BOTH configured models stay valid, so switching provider
# never re-extracts (and never re-pays for) reports that are already done.
# Changing the prompt or a model name still invalidates that model's checkpoints.
ACCEPTED_FINGERPRINTS = set(FINGERPRINT_LABELS)


class ESGMetricRow(BaseModel):
    company_name: str
    company_id: str
    industry: str
    year: str
    theme_id: str
    metric: str
    value: str
    unit: str
    source_page: str
    confidence: Literal["high", "medium", "low"]
    notes: str


class ESGExtractionResult(BaseModel):
    rows: list[ESGMetricRow]


# ============================================================
# 5. OUTPUT COLUMNS
# ============================================================

MODEL_COLUMNS = [
    "company_name",
    "company_id",
    "industry",
    "year",
    "theme_id",
    "metric",
    "value",
    "unit",
    "source_page",
    "confidence",
    "notes",
]

EXCEL_COLUMNS = [
    "source_file",
    "company_name",
    "company_id",
    "industry",
    "year",
    "theme_id",
    "metric",
    "value",
    "unit",
    "source_page",
    "confidence",
    "notes",
]


# ============================================================
# 6. THREAD LOCKS
# ============================================================

# Prevent several worker threads from writing Excel or printing
# at exactly the same moment.
print_lock = Lock()
excel_lock = Lock()
failure_lock = Lock()
oversized_lock = Lock()
context_exceeded_lock = Lock()
# ============================================================
# 7. HELPER FUNCTIONS
# ============================================================

def safe_filename(filename: str) -> str:
    """
    Create a safe JSON filename from the PDF filename.
    """
    return "".join(
        character if character.isalnum() or character in "-_." else "_"
        for character in filename
    )


def json_path_for_pdf(pdf_path: Path) -> Path:
    """
    Return the checkpoint JSON path belonging to a PDF.
    """
    safe_name = safe_filename(pdf_path.name)
    return JSON_DIR / f"{safe_name}.json"


def extract_json(response_text: str) -> list:
    """
    Extract a JSON list from the model response.
    """

    if not response_text:
        raise ValueError("The model returned an empty response.")

    cleaned = response_text.strip()

    if cleaned.startswith("```"):
        cleaned = (
            cleaned
            .replace("```json", "")
            .replace("```JSON", "")
            .replace("```", "")
            .strip()
        )

    start = cleaned.find("[")
    end = cleaned.rfind("]")

    if start == -1 or end == -1 or end < start:
        raise ValueError(
            "No JSON list was found in the response.\n\n"
            f"Response beginning:\n{cleaned[:1000]}"
        )

    json_text = cleaned[start:end + 1]

    try:
        result = json.loads(json_text)
    except json.JSONDecodeError as error:
        raise ValueError(
            "The model returned invalid JSON.\n\n"
            f"JSON error: {error}\n\n"
            f"Response beginning:\n{cleaned[:1000]}"
        ) from error

    if not isinstance(result, list):
        raise ValueError("The model response was not a JSON list.")

    if not result:
        raise ValueError("The model returned an empty JSON list.")

    return result


def normalize_rows(rows: list, source_file: str) -> list:
    """
    Add source_file and make sure every object has every required field.
    """

    normalized_rows = []

    for row_number, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            raise ValueError(
                f"Result item {row_number} is not a JSON object."
            )

        normalized_row = {
            "source_file": source_file
        }

        for column in MODEL_COLUMNS:
            value = row.get(column, "Not found")

            if value is None or value == "":
                value = "Not found"

            normalized_row[column] = value

        normalized_rows.append(normalized_row)

    return normalized_rows


def load_completed_json(json_path: Path) -> list | None:
    """
    Load a completed report checkpoint.

    Returns None when the JSON does not exist, is invalid, is a legacy
    bare-list checkpoint with no config fingerprint, or was extracted
    under a different MODEL / PDF_DETAIL / PROMPT configuration than
    the one currently in use.
    """

    if not json_path.exists():
        return None

    try:
        with json_path.open("r", encoding="utf-8") as file:
            data = json.load(file)
    except (OSError, json.JSONDecodeError):
        return None

    if isinstance(data, list):
        with print_lock:
            print(
                "Legacy checkpoint with no config fingerprint: "
                f"{json_path.name} — reprocessing."
            )
        return None

    if not isinstance(data, dict):
        return None

    rows = data.get("rows")

    if not isinstance(rows, list) or not rows:
        return None

    for row in rows:
        if not isinstance(row, dict):
            return None

    cached_fingerprint = data.get("config_fingerprint")

    if cached_fingerprint not in ACCEPTED_FINGERPRINTS:
        with print_lock:
            print(
                f"Config fingerprint mismatch for {json_path.name}: "
                f"cached={cached_fingerprint} "
                f"current={CONFIG_FINGERPRINT} — reprocessing."
            )
        return None

    return rows


def save_json_safely(json_path: Path, rows: list) -> None:
    """
    Save JSON atomically.

    The temporary file is written first and then renamed. This helps
    prevent a half-written JSON file if the script is interrupted.
    """

    temporary_path = json_path.with_suffix(".tmp")

    payload = {
        "config_fingerprint": CONFIG_FINGERPRINT,
        "model": ACTIVE_MODEL_LABEL,
        "pdf_detail": PDF_DETAIL,
        "extracted_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "rows": rows,
    }

    with temporary_path.open("w", encoding="utf-8") as file:
        json.dump(
            payload,
            file,
            indent=2,
            ensure_ascii=False,
        )

    temporary_path.replace(json_path)


def load_all_completed_rows(pdf_files: list[Path]) -> list:
    """
    Load results only for PDFs currently present in the reports folder.

    Old JSON files for PDFs no longer in reports are not included.
    """

    all_rows = []

    for pdf_path in pdf_files:
        json_path = json_path_for_pdf(pdf_path)
        rows = load_completed_json(json_path)

        if rows:
            all_rows.extend(rows)

    return all_rows


def deduplicate_rows(rows: list) -> list:
    """
    Collapse exact-duplicate rows across source PDFs.

    Rows are grouped by (company_name, year, theme_id, value, unit).
    A group is only collapsed when every one of those five fields
    matches exactly. Rows that share company/year/theme_id but differ
    in value or unit are a genuine disagreement between sources and
    are left as separate rows.

    Collapsed rows keep every field from the first row in the group,
    except source_file and source_page, which combine the distinct
    values from every row in the group, joined by "; ".
    """

    groups = {}
    group_order = []

    for row in rows:
        key = (
            row.get("company_name"),
            row.get("year"),
            row.get("theme_id"),
            row.get("value"),
            row.get("unit"),
        )

        if key not in groups:
            groups[key] = []
            group_order.append(key)

        groups[key].append(row)

    deduplicated_rows = []

    for key in group_order:
        group_rows = groups[key]

        if len(group_rows) == 1:
            deduplicated_rows.append(group_rows[0])
            continue

        merged_row = dict(group_rows[0])

        distinct_source_files = []
        for row in group_rows:
            source_file = row.get("source_file")
            if source_file and source_file not in distinct_source_files:
                distinct_source_files.append(source_file)
        merged_row["source_file"] = "; ".join(distinct_source_files)

        distinct_source_pages = []
        for row in group_rows:
            source_page = row.get("source_page")
            if source_page and source_page not in distinct_source_pages:
                distinct_source_pages.append(source_page)
        merged_row["source_page"] = "; ".join(distinct_source_pages)

        deduplicated_rows.append(merged_row)

    return deduplicated_rows


def load_failures() -> list:
    """
    Load the current failed-report list.
    """

    if not FAILURES_FILE.exists():
        return []

    try:
        with FAILURES_FILE.open("r", encoding="utf-8") as file:
            failures = json.load(file)

        if isinstance(failures, list):
            return failures

    except (OSError, json.JSONDecodeError):
        pass

    return []


def save_failures(failures: list) -> None:
    """
    Save the failed-report list.
    """

    temporary_path = FAILURES_FILE.with_suffix(".tmp")

    with temporary_path.open("w", encoding="utf-8") as file:
        json.dump(
            failures,
            file,
            indent=2,
            ensure_ascii=False,
        )

    temporary_path.replace(FAILURES_FILE)


def record_failure(source_file: str, error_message: str) -> None:
    """
    Add or update a report failure.
    """

    with failure_lock:
        failures = load_failures()

        failures = [
            failure
            for failure in failures
            if failure.get("source_file") != source_file
        ]

        failures.append(
            {
                "source_file": source_file,
                "error": error_message,
                "failed_at": datetime.now().strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
            }
        )

        save_failures(failures)


def remove_failure(source_file: str) -> None:
    """
    Remove a report from the failure list after it succeeds.
    """

    with failure_lock:
        failures = load_failures()

        updated_failures = [
            failure
            for failure in failures
            if failure.get("source_file") != source_file
        ]

        save_failures(updated_failures)


def load_oversized() -> list:
    """
    Load the current oversized-report list.
    """

    if not OVERSIZED_FILE.exists():
        return []

    try:
        with OVERSIZED_FILE.open("r", encoding="utf-8") as file:
            oversized = json.load(file)

        if isinstance(oversized, list):
            return oversized

    except (OSError, json.JSONDecodeError):
        pass

    return []


def save_oversized(oversized: list) -> None:
    """
    Save the oversized-report list.
    """

    temporary_path = OVERSIZED_FILE.with_suffix(".tmp")

    with temporary_path.open("w", encoding="utf-8") as file:
        json.dump(
            oversized,
            file,
            indent=2,
            ensure_ascii=False,
        )

    temporary_path.replace(OVERSIZED_FILE)


def record_oversized(
    source_file: str,
    original_size_mb: float,
    compressed_size_mb: float | None,
    reason: str,
) -> None:
    """
    Add or update an oversized-report entry.
    """

    with oversized_lock:
        oversized = load_oversized()

        oversized = [
            entry
            for entry in oversized
            if entry.get("source_file") != source_file
        ]

        oversized.append(
            {
                "source_file": source_file,
                "original_size_mb": round(original_size_mb, 2),
                "compressed_size_mb": (
                    round(compressed_size_mb, 2)
                    if compressed_size_mb is not None
                    else None
                ),
                "reason": reason,
                "flagged_at": datetime.now().strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
            }
        )

        save_oversized(oversized)


def load_context_exceeded() -> list:
    """
    Load the current context-length-exceeded report list.
    """

    if not CONTEXT_EXCEEDED_FILE.exists():
        return []

    try:
        with CONTEXT_EXCEEDED_FILE.open("r", encoding="utf-8") as file:
            context_exceeded = json.load(file)

        if isinstance(context_exceeded, list):
            return context_exceeded

    except (OSError, json.JSONDecodeError):
        pass

    return []


def save_context_exceeded(context_exceeded: list) -> None:
    """
    Save the context-length-exceeded report list.
    """

    temporary_path = CONTEXT_EXCEEDED_FILE.with_suffix(".tmp")

    with temporary_path.open("w", encoding="utf-8") as file:
        json.dump(
            context_exceeded,
            file,
            indent=2,
            ensure_ascii=False,
        )

    temporary_path.replace(CONTEXT_EXCEEDED_FILE)


def record_context_exceeded(source_file: str, reason: str) -> None:
    """
    Add or update a context-length-exceeded report entry.
    """

    with context_exceeded_lock:
        context_exceeded = load_context_exceeded()

        context_exceeded = [
            entry
            for entry in context_exceeded
            if entry.get("source_file") != source_file
        ]

        context_exceeded.append(
            {
                "source_file": source_file,
                "reason": reason,
                "flagged_at": datetime.now().strftime(
                    "%Y-%m-%d %H:%M:%S"
                ),
            }
        )

        save_context_exceeded(context_exceeded)


def rebuild_excel(pdf_files: list[Path]) -> None:
    """
    Rebuild Excel from all completed JSON checkpoints.

    This is called after each newly completed PDF.
    """

    with excel_lock:
        all_rows = load_all_completed_rows(pdf_files)

        if not all_rows:
            return

        completed_report_names = {
            row["source_file"]
            for row in all_rows
            if row.get("source_file")
        }

        deduplicated_rows = deduplicate_rows(all_rows)
        duplicates_collapsed = len(all_rows) - len(deduplicated_rows)

        results_df = pd.DataFrame(deduplicated_rows)

        for column in EXCEL_COLUMNS:
            if column not in results_df.columns:
                results_df[column] = "Not found"

        results_df = results_df[EXCEL_COLUMNS]

        failures = load_failures()
        oversized = load_oversized()
        context_exceeded = load_context_exceeded()

        summary_df = pd.DataFrame(
            [
                {
                    "last_updated": datetime.now().strftime(
                        "%Y-%m-%d %H:%M:%S"
                    ),
                    "config_fingerprint": CONFIG_FINGERPRINT,
                    "model": ACTIVE_MODEL_LABEL,
                    "pdf_detail": PDF_DETAIL,
                    "reports_in_folder": len(pdf_files),
                    "reports_completed": len(completed_report_names),
                    "reports_remaining": (
                        len(pdf_files) - len(completed_report_names)
                    ),
                    "failed_reports": len(failures),
                    "oversized_reports": len(oversized),
                    "context_exceeded_reports": len(context_exceeded),
                    "rows_extracted": len(results_df),
                    "duplicates_collapsed": duplicates_collapsed,
                    "reports_folder": str(REPORTS_DIR),
                }
            ]
        )

        temporary_excel = OUTPUTS_DIR / "esg_extracted_results.tmp.xlsx"

        with pd.ExcelWriter(
            temporary_excel,
            engine="openpyxl",
        ) as writer:

            results_df.to_excel(
                writer,
                sheet_name="ESG Results",
                index=False,
            )

            summary_df.to_excel(
                writer,
                sheet_name="Run Summary",
                index=False,
            )

            if failures:
                failures_df = pd.DataFrame(failures)

                failures_df.to_excel(
                    writer,
                    sheet_name="Failed Reports",
                    index=False,
                )

            if oversized:
                oversized_df = pd.DataFrame(oversized)

                oversized_df.to_excel(
                    writer,
                    sheet_name="Oversized Reports",
                    index=False,
                )

            if context_exceeded:
                context_exceeded_df = pd.DataFrame(context_exceeded)

                context_exceeded_df.to_excel(
                    writer,
                    sheet_name="Context Exceeded Reports",
                    index=False,
                )

        format_excel(temporary_excel)

        temporary_excel.replace(EXCEL_OUTPUT)


EXCEL_REBUILD_INTERVAL_SECONDS = 300
_last_excel_rebuild = [0.0]


def maybe_rebuild_excel(pdf_files: list[Path]) -> None:
    """Rebuild the Excel only if the last rebuild is older than the interval."""
    with excel_lock:
        if time.monotonic() - _last_excel_rebuild[0] < EXCEL_REBUILD_INTERVAL_SECONDS:
            return
        _last_excel_rebuild[0] = time.monotonic()
    rebuild_excel(pdf_files)


def format_excel(excel_path: Path) -> None:
    """
    Apply basic formatting to the Excel workbook.
    """

    from openpyxl import load_workbook
    from openpyxl.styles import Font, Alignment
    from openpyxl.utils import get_column_letter

    workbook = load_workbook(excel_path)

    for worksheet in workbook.worksheets:
        worksheet.freeze_panes = "A2"
        worksheet.auto_filter.ref = worksheet.dimensions

        for cell in worksheet[1]:
            cell.font = Font(bold=True)
            cell.alignment = Alignment(
                horizontal="center",
                vertical="center",
            )

        for column_cells in worksheet.columns:
            column_letter = get_column_letter(
                column_cells[0].column
            )

            maximum_length = 0

            for cell in column_cells:
                if cell.value is not None:
                    maximum_length = max(
                        maximum_length,
                        len(str(cell.value)),
                    )

            worksheet.column_dimensions[column_letter].width = min(
                maximum_length + 2,
                60,
            )

        for row in worksheet.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = Alignment(
                    vertical="top",
                    wrap_text=True,
                )

    workbook.save(excel_path)


def get_file_size_mb(path: Path) -> float:
    """
    Return a file's size in megabytes.
    """

    return path.stat().st_size / 1_000_000


def format_elapsed(seconds: float) -> str:
    """
    Format a duration as "45s" or "3m 05s".
    """

    minutes, seconds = divmod(int(seconds), 60)

    if minutes:
        return f"{minutes}m {seconds:02d}s"

    return f"{seconds}s"


@contextmanager
def report_stage(source_file: str, stage: str, detail: str = ""):
    """
    Print when a stage of a report starts and ends, and print a status
    line every PROGRESS_INTERVAL_SECONDS while it is still running.
    """

    label = f"{stage} ({detail})" if detail else stage
    started_at = time.monotonic()
    stop_event = Event()

    with print_lock:
        print(f"[{source_file}] {label} started")

    def print_status_updates() -> None:
        while not stop_event.wait(PROGRESS_INTERVAL_SECONDS):
            elapsed = format_elapsed(time.monotonic() - started_at)

            with print_lock:
                print(f"[{source_file}] still in {label} — {elapsed} elapsed")

    status_thread = Thread(target=print_status_updates, daemon=True)
    status_thread.start()

    outcome = "failed"

    try:
        yield
        outcome = "finished"
    except TimeoutError:
        outcome = "timed out"
        raise
    finally:
        stop_event.set()
        status_thread.join()

        elapsed = format_elapsed(time.monotonic() - started_at)

        with print_lock:
            print(f"[{source_file}] {label} {outcome} after {elapsed}")


def check_pdf_size(pdf_path: Path) -> dict:
    """Choose direct upload, bounded compression, or an immediate size skip."""
    size_mb = get_file_size_mb(pdf_path)
    result = {"original_size_mb": size_mb, "compressed_size_mb": None}
    if size_mb >= MAX_COMPRESSION_INPUT_MB:
        return {
            **result,
            "oversized": True,
            "reason": f"Original PDF is at least {MAX_COMPRESSION_INPUT_MB} MB; not compressed",
        }
    if size_mb > MAX_FILE_SIZE_MB:
        return {**result, "compress": True}
    return {**result, "upload_path": pdf_path}


@contextmanager
def prepare_pdf_for_upload(pdf_path: Path):
    """Keep a temporary compressed copy alive only while it is being used."""
    result = check_pdf_size(pdf_path)
    if not result.get("compress"):
        yield result
        return

    # subprocess.run kills and waits for a timed-out child before this
    # directory is cleaned up. At most one child runs per report worker.
    with tempfile.TemporaryDirectory(prefix="esg_compress_") as directory:
        output = Path(directory) / "compressed.pdf"
        command = [
            sys.executable, str(Path(__file__).resolve()), "--compress-pdf",
            str(pdf_path.resolve()), str(output), str(int(MAX_FILE_SIZE_MB * 1_000_000)),
        ]
        try:
            with report_stage(pdf_path.name, "compression"):
                try:
                    completed = subprocess.run(
                        command, stdin=subprocess.DEVNULL, capture_output=True,
                        timeout=COMPRESSION_TIMEOUT_SECONDS,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except subprocess.TimeoutExpired as error:
                    raise TimeoutError(
                        f"Compression exceeded {COMPRESSION_TIMEOUT_SECONDS}s; skipped this run"
                    ) from error
                if completed.returncode:
                    detail = completed.stderr.decode("utf-8", errors="replace")[-400:].strip()
                    raise RuntimeError(f"Compression failed: {detail or 'child process error'}")
                size_mb = get_file_size_mb(output)
                if size_mb == 0:
                    raise ValueError("Compression produced an empty PDF")
        except (TimeoutError, RuntimeError, OSError, ValueError) as error:
            yield {**result, "oversized": True, "reason": str(error)}
            return

        if size_mb > MAX_FILE_SIZE_MB:
            yield {
                **result, "oversized": True, "compressed_size_mb": size_mb,
                "reason": f"Compressed PDF still exceeds {MAX_FILE_SIZE_MB} MB",
            }
            return
        with print_lock:
            print(f"Compressed {pdf_path.name}: {result['original_size_mb']:.1f} MB -> {size_mb:.1f} MB")
        yield {**result, "upload_path": output, "compressed_size_mb": size_mb}


def remove_oversized(source_file: str) -> None:
    """Clear an earlier size/compression skip once this report is usable."""
    with oversized_lock:
        entries = load_oversized()
        remaining = [entry for entry in entries if entry.get("source_file") != source_file]
        if len(remaining) != len(entries):
            save_oversized(remaining)


class ContextLengthExceededError(RuntimeError):
    """
    Raised when a PDF's content is too large for the model's context
    window. Unlike transient errors (rate limits, network blips), this
    is deterministic — the same PDF and prompt will always fail the
    same way, so it must never go through the retry/backoff loop.
    """


def is_context_length_error(error: Exception) -> bool:
    """
    Detect OpenAI's "context_length_exceeded" error robustly: check
    the SDK's .code attribute first, and fall back to matching the
    error's string representation in case the SDK doesn't expose it
    as an attribute.
    """

    if getattr(error, "code", None) == "context_length_exceeded":
        return True

    return "context_length_exceeded" in str(error)


class QuotaExhaustedError(RuntimeError):
    """
    The OpenAI account has no credits / quota left. Every further request
    would fail the same way, so the run must stop (not retry, and not mark
    the report as failed). Add credits and run again: it resumes.
    """


# OpenAI reports an empty balance as HTTP 429 with code
# "credit_balance_exhausted" (newer) or "insufficient_quota" (older),
# and type "insufficient_quota". A plain 429 rate limit is different and
# IS retried.
QUOTA_ERROR_CODES = {"insufficient_quota", "credit_balance_exhausted", "billing_hard_limit_reached"}


def is_quota_error(error: Exception) -> bool:
    if getattr(error, "code", None) in QUOTA_ERROR_CODES:
        return True
    body = getattr(error, "body", None)
    if isinstance(body, dict):
        details = body.get("error", body)
        if isinstance(details, dict) and (
            details.get("code") in QUOTA_ERROR_CODES
            or details.get("type") in QUOTA_ERROR_CODES
        ):
            return True
    text = str(error)
    return any(code in text for code in QUOTA_ERROR_CODES)


# Set as soon as one worker sees an exhausted quota, so queued reports
# are not started (and not recorded as failures).
quota_stop = Event()


# HTTP statuses worth retrying, matching the SDK's own retry policy
# (plus any 5xx server error).
TRANSIENT_STATUS_CODES = {408, 409, 429}


def is_transient_error(error: Exception) -> bool:
    """
    Return True for temporary API errors that may succeed on retry:
    timeouts, connection errors, rate limits and server errors.

    Everything else (bad requests, authentication, exhausted quota,
    invalid model output, local errors) is permanent and not retried.
    """

    # APITimeoutError is a subclass of APIConnectionError.
    if isinstance(error, openai.APIConnectionError):
        return True

    if isinstance(error, openai.APIStatusError):
        # A 429 caused by an exhausted quota will not fix itself.
        if is_quota_error(error):
            return False

        return (
            error.status_code in TRANSIENT_STATUS_CODES
            or error.status_code >= 500
        )

    return False


def describe_error(error: Exception) -> str:
    """
    Include the exception type, e.g. "APITimeoutError: Request timed out."
    """

    return f"{type(error).__name__}: {error}"


def delete_uploaded_file(pdf_path: Path, file_id: str) -> None:
    """
    Delete an uploaded file from OpenAI. Never raises: a cleanup failure
    is reported but must not affect the report's extraction result.
    """

    try:
        with report_stage(pdf_path.name, "cleanup"):
            client.files.delete(file_id, timeout=CLEANUP_TIMEOUT_SECONDS)
    except Exception as error:
        with print_lock:
            print(
                f"[{pdf_path.name}] warning: could not delete uploaded "
                f"file {file_id} ({describe_error(error)}). "
                "Extraction results are not affected."
            )


# ============================================================
# 7b. GEMINI (used when EXTRACT_PROVIDER=gemini)
# ============================================================

_gemini_client = None
_gemini_lock = Lock()
_gemini_next_slot = [0.0]


def get_gemini_client():
    global _gemini_client
    with _gemini_lock:
        if _gemini_client is None:
            from google import genai   # pip install google-genai
            _gemini_client = genai.Client(api_key=GEMINI_API_KEY)
    return _gemini_client


def wait_for_gemini_slot() -> None:
    """Space request starts so all workers together stay under GEMINI_RPM."""
    interval = 60.0 / max(GEMINI_RPM, 0.1)
    with _gemini_lock:
        now = time.monotonic()
        slot = max(now, _gemini_next_slot[0])
        _gemini_next_slot[0] = slot + interval
    if slot > now:
        time.sleep(slot - now)


class GeminiRetryableError(RuntimeError):
    def __init__(self, message: str, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


def _gemini_retry_after(text: str) -> float | None:
    for pattern in (r"retry[_ ]?delay['\"]?\s*[:=]\s*['\"]?(\d+(?:\.\d+)?)s",
                    r"retry in (\d+(?:\.\d+)?)\s*s"):
        match = re.search(pattern, text, re.IGNORECASE)
        if match:
            return float(match.group(1))
    return None


def classify_gemini_error(error: Exception) -> Exception:
    """Map a google-genai error onto the error types the retry loop understands."""
    if isinstance(error, (QuotaExhaustedError, ContextLengthExceededError, GeminiRetryableError)):
        return error
    text = str(error)
    low = text.lower()
    code = getattr(error, "code", None)
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    name = type(error).__name__.lower()
    if code == 429 or "resource_exhausted" in low:
        # Per-DAY quota (free tier) -> stop like an empty OpenAI balance; per-minute -> wait and retry.
        if re.search(r"per ?day|perday|daily", text, re.IGNORECASE):
            return QuotaExhaustedError(f"Gemini daily quota reached (resets at midnight Pacific time): {text[:300]}")
        return GeminiRetryableError(f"Gemini rate limit: {text[:300]}", _gemini_retry_after(text))
    if code in (401, 403) or "api key not valid" in low or "api_key_invalid" in low \
            or "permission_denied" in low or (code == 404 and "model" in low):
        # A wrong key or model name fails for EVERY report: pause instead of failing them all.
        return QuotaExhaustedError(f"Gemini rejected the request - check GEMINI_API_KEY / GEMINI_MODEL in .env: "
                                   f"{text[:300]}")
    if code == 400 and "token" in low and ("exceed" in low or "limit" in low or "too long" in low):
        return ContextLengthExceededError(f"Document too large for {GEMINI_MODEL}: {text[:300]}")
    if (code is not None and code >= 500) or "timeout" in name or "timed out" in low \
            or "connect" in name or "remoteprotocol" in name or "readerror" in name:
        return GeminiRetryableError(f"Gemini temporary error: {type(error).__name__}: {text[:300]}")
    return RuntimeError(f"Gemini permanent error: {type(error).__name__}: {text[:500]}")


def call_gemini_once(pdf_path: Path, upload_path: Path, attempt_label: str = "", model: str | None = None) -> list:
    from google.genai import types

    model = model or GEMINI_MODEL
    gemini = get_gemini_client()
    uploaded = None
    try:
        if upload_path.stat().st_size <= GEMINI_INLINE_LIMIT_MB * 1_000_000:
            document = types.Part.from_bytes(data=upload_path.read_bytes(), mime_type="application/pdf")
        else:
            with report_stage(pdf_path.name, "upload", attempt_label):
                uploaded = gemini.files.upload(file=str(upload_path),
                                               config=types.UploadFileConfig(mime_type="application/pdf"))
                for _ in range(60):          # usually ACTIVE immediately
                    state = str(getattr(uploaded, "state", "") or "")
                    if "PROCESSING" not in state.upper():
                        break
                    time.sleep(2)
                    uploaded = gemini.files.get(name=uploaded.name)
                if "FAILED" in str(getattr(uploaded, "state", "")).upper():
                    raise RuntimeError("Gemini could not process the uploaded PDF")
            document = uploaded

        config = dict(
            temperature=0.0,
            max_output_tokens=GEMINI_MAX_OUTPUT_TOKENS,
            response_mime_type="application/json",
            response_schema=ESGExtractionResult,
            http_options=types.HttpOptions(timeout=EXTRACTION_TIMEOUT_SECONDS * 1000),
        )
        if GEMINI_THINKING:
            config["thinking_config"] = types.ThinkingConfig(thinking_level=GEMINI_THINKING)

        wait_for_gemini_slot()
        with report_stage(pdf_path.name, "extraction", attempt_label):
            response = gemini.models.generate_content(
                model=model,
                contents=[document, f"Source filename: {pdf_path.name}\n\n{PROMPT}"],
                config=types.GenerateContentConfig(**config),
            )

        finish = ""
        if getattr(response, "candidates", None):
            finish = str(getattr(response.candidates[0], "finish_reason", "") or "")
        result = getattr(response, "parsed", None)
        if result is None:
            text = (getattr(response, "text", None) or "").strip()
            if "MAX_TOKENS" in finish.upper():
                raise RuntimeError(
                    f"Gemini answer was cut off at {GEMINI_MAX_OUTPUT_TOKENS} output tokens "
                    "(raise GEMINI_MAX_OUTPUT_TOKENS in .env)")
            if not text:
                raise GeminiRetryableError(f"Gemini returned an empty answer (finish reason: {finish or 'unknown'})")
            try:
                result = ESGExtractionResult.model_validate_json(text)
            except Exception:
                result = ESGExtractionResult(rows=[ESGMetricRow(**row) for row in extract_json(text)])
        rows = [row.model_dump() for row in result.rows]
        if not rows:
            raise ValueError("Gemini returned no rows (not even the 'Not found' row).")
        return normalize_rows(rows=rows, source_file=pdf_path.name)
    except Exception as error:
        raise classify_gemini_error(error) from error
    finally:
        if uploaded is not None:
            try:
                gemini.files.delete(name=uploaded.name)
            except Exception:
                pass


class GeminiOverloadedError(RuntimeError):
    """Google answered '503 UNAVAILABLE / high demand' on every attempt: the model is busy, not the PDF."""


def _is_overloaded(error: Exception) -> bool:
    text = str(error).lower()
    return "503" in text or "unavailable" in text or "high demand" in text or "overloaded" in text


def call_gemini_with_retries(pdf_path: Path, upload_path: Path | None = None, model: str | None = None,
                             max_attempts: int | None = None) -> list:
    upload_path = upload_path or pdf_path
    attempts = max_attempts or MAX_ATTEMPTS
    last_error = None
    for attempt in range(1, attempts + 1):
        try:
            return call_gemini_once(pdf_path, upload_path, f"attempt {attempt}/{attempts}", model)
        except QuotaExhaustedError:
            quota_stop.set()
            raise
        except ContextLengthExceededError:
            raise
        except GeminiRetryableError as error:
            last_error = error
            if attempt >= attempts:
                break
            delay = error.retry_after + random.uniform(1, 3) if error.retry_after else min(
                RETRY_MAX_DELAY_SECONDS, RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1)) + random.uniform(0, 1))
            with print_lock:
                print(f"[{pdf_path.name}] temporary Gemini error on attempt {attempt}/{attempts}: {error}")
                print(f"  Retrying in {delay:.1f} seconds.")
            time.sleep(delay)
    if last_error is not None and _is_overloaded(last_error):
        raise GeminiOverloadedError(f"{model or GEMINI_MODEL} is overloaded at Google (503 high demand) - "
                                    f"try again later or use another GEMINI_MODEL")
    raise RuntimeError(f"Failed after {attempts} attempts: {last_error}")


def call_openai_with_retries(pdf_path: Path, upload_path: Path | None = None) -> list:
    """Upload a PDF while retaining its original filename in extracted rows."""

    if upload_path is None:
        upload_path = pdf_path

    if EXTRACT_PROVIDER == "gemini":
        return call_gemini_with_retries(pdf_path, upload_path)

    last_error = None

    for attempt in range(1, MAX_ATTEMPTS + 1):
        uploaded_file = None
        attempt_label = f"attempt {attempt}/{MAX_ATTEMPTS}"

        try:
            with report_stage(pdf_path.name, "upload", attempt_label):
                with upload_path.open("rb") as pdf_file:
                    uploaded_file = client.files.create(
                        file=pdf_file,
                        purpose="user_data",
                        timeout=UPLOAD_TIMEOUT_SECONDS,
                    )

            report_prompt = (
                f"Source filename: {pdf_path.name}\n\n"
                f"{PROMPT}"
            )

            with report_stage(pdf_path.name, "extraction", attempt_label):
                response = client.responses.parse(
                    model=MODEL,
                    input=[
                        {
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_file",
                                    "file_id": uploaded_file.id,
                                    "detail": PDF_DETAIL,
                                },
                                {
                                    "type": "input_text",
                                    "text": report_prompt,
                                },
                            ],
                        }
                    ],
                    text_format=ESGExtractionResult,
                    timeout=EXTRACTION_TIMEOUT_SECONDS,
                )

            result = response.output_parsed

            if result is None:
                raise ValueError("The model did not return structured output.")

            rows = [row.model_dump() for row in result.rows]

            return normalize_rows(
                rows=rows,
                source_file=pdf_path.name,
            )

        except Exception as error:
            last_error = error

            if is_quota_error(error):
                quota_stop.set()
                raise QuotaExhaustedError(
                    "OpenAI credits/quota exhausted: "
                    f"{describe_error(error)}"
                ) from error

            if is_context_length_error(error):
                raise ContextLengthExceededError(
                    "Context length exceeded — document too large for "
                    f"the model to process in one request: {pdf_path.name}"
                ) from error

            if not is_transient_error(error):
                raise RuntimeError(
                    f"Permanent error on attempt {attempt}, not retried: "
                    f"{describe_error(error)}"
                ) from error

            if attempt >= MAX_ATTEMPTS:
                break

            # Bounded exponential backoff with random jitter.
            delay = min(
                RETRY_MAX_DELAY_SECONDS,
                RETRY_BASE_DELAY_SECONDS * (2 ** (attempt - 1))
                + random.uniform(0, 1),
            )

            with print_lock:
                print(
                    f"[{pdf_path.name}] temporary error on attempt "
                    f"{attempt}/{MAX_ATTEMPTS}: {describe_error(error)}"
                )
                print(f"  Retrying in {delay:.1f} seconds.")

        finally:
            # Runs after a successful return too; it never raises, so
            # a failed cleanup cannot discard extracted rows.
            if uploaded_file is not None:
                delete_uploaded_file(pdf_path, uploaded_file.id)

        time.sleep(delay)

    raise RuntimeError(
        f"Failed after {MAX_ATTEMPTS} attempts: {describe_error(last_error)}"
    )


def process_pdf(pdf_path: Path, pdf_files: list[Path]) -> dict:
    """
    Process one PDF unless it already has a valid checkpoint JSON.
    """

    json_path = json_path_for_pdf(pdf_path)

    existing_rows = load_completed_json(json_path)

    if existing_rows:
        return {
            "status": "skipped",
            "source_file": pdf_path.name,
            "rows": len(existing_rows),
        }

    if quota_stop.is_set():
        return {"status": "quota", "source_file": pdf_path.name}

    with print_lock:
        print(f"Starting: {pdf_path.name}")

    try:
        with prepare_pdf_for_upload(pdf_path) as size_check:
            if size_check.get("oversized"):
                record_oversized(
                    source_file=pdf_path.name,
                    original_size_mb=size_check["original_size_mb"],
                    compressed_size_mb=size_check["compressed_size_mb"],
                    reason=size_check["reason"],
                )
                remove_failure(pdf_path.name)

                with print_lock:
                    print(f"Skipped: {pdf_path.name} — {size_check['reason']}")

                return {
                    "status": "oversized",
                    "source_file": pdf_path.name,
                    "original_size_mb": size_check["original_size_mb"],
                }

            rows = call_openai_with_retries(pdf_path, size_check["upload_path"])

        # Save the report checkpoint immediately.
        save_json_safely(json_path, rows)

        remove_failure(pdf_path.name)
        remove_oversized(pdf_path.name)

        # Rebuilding the whole Excel after every report re-reads every
        # checkpoint (slow once there are thousands). Rebuild at most every
        # EXCEL_REBUILD_INTERVAL_SECONDS; the final rebuild runs at the end.
        maybe_rebuild_excel(pdf_files)

        with print_lock:
            print(
                f"Saved: {pdf_path.name} — "
                f"{len(rows)} extracted rows"
            )

        return {
            "status": "success",
            "source_file": pdf_path.name,
            "rows": len(rows),
        }

    except QuotaExhaustedError as error:
        # Not the report's fault: leave it pending (no failure record).
        with print_lock:
            print(f"STOPPED (no OpenAI credits left): {pdf_path.name}")
        return {
            "status": "quota",
            "source_file": pdf_path.name,
            "error": str(error),
        }

    except ContextLengthExceededError as error:
        record_context_exceeded(
            source_file=pdf_path.name,
            reason=(
                "Document too large for the model's context window — "
                "needs to be split into smaller sections before processing"
            ),
        )

        # This report is now tracked as context-exceeded, not a
        # retry-worthy failure, so drop any stale failed_reports entry.
        remove_failure(pdf_path.name)

        with print_lock:
            print(f"Context length exceeded: {pdf_path.name}")
            print(f"Reason: {error}")

        return {
            "status": "context_exceeded",
            "source_file": pdf_path.name,
            "error": str(error),
        }

    except Exception as error:
        error_message = str(error)

        record_failure(
            source_file=pdf_path.name,
            error_message=error_message,
        )

        with print_lock:
            print(f"FAILED: {pdf_path.name}")
            print(f"Reason: {error_message}")

        return {
            "status": "failed",
            "source_file": pdf_path.name,
            "error": error_message,
        }



def main():
    # ============================================================
    # 8. FIND REPORTS
    # ============================================================

    pdf_files = sorted(
        path
        for path in REPORTS_DIR.iterdir()
        if path.is_file() and path.suffix.lower() == ".pdf"
    )

    if not pdf_files:
        raise FileNotFoundError(
            f"\nNo PDFs were found in:\n{REPORTS_DIR}\n"
        )


    # ============================================================
    # 9. DETERMINE WHAT IS ALREADY COMPLETED
    # ============================================================

    completed_files = []
    pending_files = []
    already_oversized_files = []
    already_context_exceeded_files = []

    oversized_source_files = {
        entry.get("source_file")
        for entry in load_oversized()
        if entry.get("source_file")
    }

    context_exceeded_source_files = {
        entry.get("source_file")
        for entry in load_context_exceeded()
        if entry.get("source_file")
    }

    for pdf_path in pdf_files:
        json_path = json_path_for_pdf(pdf_path)

        if load_completed_json(json_path):
            completed_files.append(pdf_path)
        elif (pdf_path.name in oversized_source_files
              and get_file_size_mb(pdf_path) >= MAX_COMPRESSION_INPUT_MB):
            already_oversized_files.append(pdf_path)
            print(f"Skipped (at least {MAX_COMPRESSION_INPUT_MB} MB): {pdf_path.name}")
        elif pdf_path.name in context_exceeded_source_files:
            already_context_exceeded_files.append(pdf_path)
            with print_lock:
                print(
                    "Skipped (context length exceeded previously): "
                    f"{pdf_path.name} — needs to be split into smaller "
                    "sections."
                )
        else:
            pending_files.append(pdf_path)


    print("\n" + "=" * 75)
    print("ESG REPORT EXTRACTION")
    print("=" * 75)
    print(f"Reports folder:       {REPORTS_DIR}")
    print(f"Total PDF reports:    {len(pdf_files)}")
    print(f"Already completed:    {len(completed_files)}")
    print(f"Flagged oversized:    {len(already_oversized_files)}")
    print(f"Context exceeded:     {len(already_context_exceeded_files)}")
    print(f"Still to process:     {len(pending_files)}")
    print(f"Parallel workers:     {MAX_WORKERS}")
    print(f"Direct upload:        up to {MAX_FILE_SIZE_MB} MB")
    print(f"Compression:          over {MAX_FILE_SIZE_MB} and under {MAX_COMPRESSION_INPUT_MB} MB, {COMPRESSION_TIMEOUT_SECONDS}s limit")
    print(f"Skip originals:       {MAX_COMPRESSION_INPUT_MB} MB or larger")
    print(f"Model:                {ACTIVE_MODEL_LABEL}")
    print(f"PDF detail:           {PDF_DETAIL if EXTRACT_PROVIDER == 'openai' else '-'}")
    print(f"Config fingerprint:   {CONFIG_FINGERPRINT}")
    print("=" * 75)


    # Rebuild Excel immediately from any reports completed in an earlier run.
    if completed_files:
        rebuild_excel(pdf_files)

    if not pending_files:
        if already_oversized_files or already_context_exceeded_files:
            print(
                "\nAll reports are already completed, oversized, or "
                "context-exceeded."
            )
        else:
            print("\nAll reports are already completed.")
        print(f"Excel file: {EXCEL_OUTPUT}")
        raise SystemExit(0)


    # ============================================================
    # 10. PROCESS PENDING REPORTS IN PARALLEL
    # ============================================================

    successful_count = 0
    failed_count = 0
    oversized_count = 0
    context_exceeded_count = 0
    finished_count = 0
    quota_cancelled = False

    try:
        with ThreadPoolExecutor(
            max_workers=MAX_WORKERS
        ) as executor:

            future_to_pdf = {
                executor.submit(
                    process_pdf,
                    pdf_path,
                    pdf_files,
                ): pdf_path
                for pdf_path in pending_files
            }

            try:
                for future in as_completed(future_to_pdf):
                    pdf_path = future_to_pdf[future]

                    if future.cancelled():
                        continue   # cancelled after the quota ran out

                    finished_count += 1

                    try:
                        result = future.result()
                    except Exception as error:
                        failed_count += 1

                        print(
                            f"Unexpected failure for {pdf_path.name}: "
                            f"{error}"
                        )

                        continue

                    if result["status"] == "success":
                        successful_count += 1

                    elif result["status"] == "failed":
                        failed_count += 1

                    elif result["status"] == "oversized":
                        oversized_count += 1

                    elif result["status"] == "context_exceeded":
                        context_exceeded_count += 1

                    elif result["status"] == "quota":
                        # Cancel everything still queued; reports already
                        # running stop on their own. Nothing is marked failed.
                        if not quota_cancelled:
                            quota_cancelled = True
                            with print_lock:
                                print(
                                    "\nOpenAI credits/quota are exhausted. "
                                    "Stopping - the remaining reports stay "
                                    "pending (they are NOT marked failed).\n"
                                    "Add credits, then run again to resume."
                                )
                            for other in future_to_pdf:
                                other.cancel()
                        continue

                    total_completed_now = (
                        len(completed_files) + successful_count
                    )

                    with print_lock:
                        print(
                            "\nProgress: "
                            f"{total_completed_now}/{len(pdf_files)} "
                            "reports saved"
                        )
                        print(
                            f"This run: {finished_count}/{len(pending_files)} "
                            "finished"
                        )

            except KeyboardInterrupt:
                # Cancel queued reports; running API calls finish normally.
                print("\n\nStopping queued reports...")
                executor.shutdown(wait=False, cancel_futures=True)
                raise

    except KeyboardInterrupt:
        print("\n\nStopping extraction...")

        # Any PDF whose JSON was already saved remains completed.
        rebuild_excel(pdf_files)

        print("Completed report checkpoints were preserved.")
        print(f"Current Excel file: {EXCEL_OUTPUT}")

        raise SystemExit(130)


    # ============================================================
    # 11. FINAL EXCEL AND SUMMARY
    # ============================================================

    rebuild_excel(pdf_files)

    final_rows = load_all_completed_rows(pdf_files)

    final_completed_files = {
        row.get("source_file")
        for row in final_rows
        if row.get("source_file")
    }

    print("\n" + "=" * 75)
    print("EXTRACTION RUN FINISHED")
    print("=" * 75)
    print(f"Config fingerprint:   {CONFIG_FINGERPRINT}")
    print(f"Total reports:        {len(pdf_files)}")
    print(f"Completed reports:    {len(final_completed_files)}")
    print(
        f"Remaining reports:    "
        f"{len(pdf_files) - len(final_completed_files)}"
    )
    print(f"Failed during run:    {failed_count}")
    print(f"Oversized this run:   {oversized_count}")
    print(f"Oversized total:      {len(load_oversized())}")
    print(f"Context exceeded run: {context_exceeded_count}")
    print(f"Context exceeded tot: {len(load_context_exceeded())}")
    print(f"Total Excel rows:     {len(final_rows)}")
    print(f"Excel file:           {EXCEL_OUTPUT}")
    print(f"Checkpoint folder:    {JSON_DIR}")
    print("=" * 75)


if __name__ == "__main__":
    main()

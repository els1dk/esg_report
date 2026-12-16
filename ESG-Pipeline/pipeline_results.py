"""
pipeline_results.py - turn raw extraction rows into the final ESG table.

The extractor returns one row per value per PDF, and most companies have
several PDFs that report the same year (e.g. the 2022 and the 2023 report
both contain 2022 Scope 1). This module picks ONE value per
company / year / metric (Scope 2 keeps market- and location-based apart),
standardises units, and flags what a person should look at:

    choice rule (measured against Validated_Database_New300: 73% -> 80% correct)
        1. values the model says it calculated/derived come last
        2. the newest report wins (restated figures replace old ones)
        3. then higher confidence

Run directly to export:  python pipeline_results.py export  [out.xlsx]
Benchmark vs. a human-validated file:
                         python pipeline_results.py benchmark Validated_Database.xlsx
"""

from __future__ import annotations

import json
import re
import sys
import unicodedata
from pathlib import Path

import pandas as pd

import pipeline_db as pdb

METRIC_NAMES = {
    8: "Scope 1 GHG emissions total", 9: "Scope 2 GHG emissions total", 10: "Scope 3 GHG emissions total",
    33: "Waste diverted from disposal: total reused/recycled",
    48: "Water discharge: percentage returned that is purified", 50: "Water consumption: total",
    69: "Maternity leave fully covered", 70: "Paternity leave fully covered", 71: "Women on board",
    73: "Women in leadership", 75: "Women in management",
    77: "Women-to-men average salary ratio: board", 80: "Women-to-men average salary ratio: leadership",
    83: "Women-to-men average salary ratio: management", 86: "Women-to-men average salary ratio: workforce",
    89: "Suppliers with forced or compulsory labor violations", 90: "Suppliers with child labor violations",
}
EMISSIONS, WASTE, WATER = {8, 9, 10}, {33}, {50}
PERCENT = {48, 71, 73, 75, 89, 90}
RATIO = {77, 80, 83, 86}
WEEKS = {69, 70}
CONF_RANK = {"high": 0, "medium": 1, "low": 2}
DERIVED_RE = re.compile(r"calculat|derived|computed|sum of|implied|estimated from|we added|by adding|"
                        r"subtract|not explicitly (?:stated|printed|reported)", re.I)
REPORT_TYPE_LABEL = {
    "sustainability": "Sustainability / ESG Report", "esg-data": "Sustainability / ESG Report",
    "responsibility": "Sustainability / ESG Report", "impact": "Sustainability / ESG Report",
    "esg-index": "Sustainability / ESG Report", "annual": "Annual / Integrated Report",
    "integrated": "Annual / Integrated Report", "annual-sustainability": "Annual / Integrated Report",
    "interim-or-financial": "Annual / Integrated Report", "climate": "Climate Report",
}
TOLERANCE = 0.015


# ------------------------------------------------------------------
# Numbers and units
# ------------------------------------------------------------------
def parse_number(value) -> float | None:
    text = str(value if value is not None else "").strip().replace(" ", "").replace("\xa0", "")
    text = text.replace("%", "").replace("−", "-").strip()
    if not text or text.lower() in ("not found", "nan", "none", "n/a", "-"):
        return None
    text = text.replace(" ", "")
    if re.fullmatch(r"-?\d{1,3}(,\d{3})+(\.\d+)?", text):
        text = text.replace(",", "")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+(,\d+)?", text):          # 1.234.567,8
        text = text.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"-?\d+,\d{1,2}", text):                         # 5,6 (decimal comma)
        text = text.replace(",", ".")
    try:
        number = float(text)
    except ValueError:
        return None
    return number if number == number else None


def _fold(unit: str) -> str:
    text = unicodedata.normalize("NFKD", str(unit or "")).encode("ascii", "ignore").decode()
    return text.replace("₂", "2").replace("³", "3").lower().strip()


def _scale_words(u: str) -> float:
    if re.search(r"\bbillion", u):
        return 1e9
    if re.search(r"\bmillion|\bmillions\b|\bmio\b|\bmn\b|\bmillones|\bmilioni|\bmln\b", u):
        return 1e6
    if re.search(r"thousand|\btsd\b|'000|\b000\b|\b1[.,]000\b|\bmila\b|\bmigliaia|\btausend|\bmilhares|\bmiles de", u):
        return 1e3
    return 1.0


def standardise(theme_id: int, value: float | None, unit: str) -> tuple[float | None, str, str | None]:
    """
    Return (value, standard unit, problem). Only well-recognised units are
    converted; anything else is returned unchanged with a problem note so it
    lands in the review list instead of silently being wrong.
    """
    if value is None:
        return None, unit, "no numeric value"
    raw = str(unit or "").strip()
    u = _fold(raw)
    if theme_id in PERCENT or (theme_id in WASTE and ("%" in raw or "percent" in u or "per cent" in u)):
        if "%" in raw or "percent" in u or "per cent" in u or "procent" in u or u in ("", "not found"):
            return value, "%", None
        return value, raw, f"unit '{raw}' is not a percentage"
    if theme_id in RATIO:
        return value, "ratio", None
    raw = re.sub(r"\s*\((?:[^)]*)\)", "", raw).strip() or raw                # drop "(Group)" etc.
    raw = re.sub(r"\s*(?:/\s*(?:year|yr|y|a|annum)|per (?:year|annum))\s*$", "", raw, flags=re.I)
    u = _fold(raw)
    if "/" in raw or " per " in f" {u} " or "intensity" in u:
        return value, raw, f"intensity unit '{raw}' - not a total"
    if theme_id in WEEKS:
        if "week" in u:
            return value, "weeks", None
        if "day" in u:
            return round(value / 7, 4), "weeks", None
        if "month" in u:
            return round(value * 4.345, 4), "weeks", None
        return value, raw, f"unit '{raw}' not converted"

    if theme_id in EMISSIONS or theme_id in WASTE:
        target = "t CO2e" if theme_id in EMISSIONS else "t"
        if re.search(r"(^|[^a-z])Mt", raw):                       # Mt = megatonne (case matters)
            base = 1e6
        elif re.search(r"(^|[^a-zA-Z])(MT|mt)([^a-z]|$)", raw):    # MT / mt = metric tons in most US reports
            return value, target, f"ambiguous unit '{raw}' (MT read as metric tons)"
        elif re.search(r"\bkt\b|ktco2|kilo ?ton", u) or re.search(r"\bgg\b", u):
            base = 1e3
        elif re.search(r"\bkg\b|kgco2|kilogram", u):
            base = 1e-3
        elif re.search(r"\bpounds?\b|\blbs?\b", u):
            base = 0.000453592
        elif re.search(r"u\.?s\.? ?tons?|short ton", u):
            base = 0.907185
        elif re.search(r"(^|[^a-z])t($|[^a-z])|tco2|teq|\bton|tonn|tonel|metric", u):
            base = 1.0
        else:
            return value, raw, f"unit '{raw}' not recognised"
        return value * base * _scale_words(u), target, None

    if theme_id in WATER:
        if re.search(r"kilo-?gallon|\bkgal", u):
            base = 3.78541
        elif re.search(r"gallon|\bgal\b", u):
            base = 0.00378541
        elif "Mm3" in raw or "Mm³" in raw:
            base = 1e6
        elif re.search(r"m3|cubic met|cu\.? ?m|metros cub|metri cubi|kubikmeter|\bmc\b", u):
            base = 1.0
        elif re.search(r"megalit", u) or re.search(r"(^|[^a-zA-Z])M[lL]([^a-zA-Z]|$)", raw):
            base = 1e3
        elif re.search(r"gigalit|\bgl\b", u):
            base = 1e6
        elif re.search(r"kilolit|\bkl\b", u):
            base = 1.0
        elif re.search(r"hectolit|\bhl\b", u):
            base = 0.1
        elif re.search(r"lit(er|re)|\bl\b", u):
            base = 1e-3
        else:
            return value, raw, f"unit '{raw}' not recognised"
        return value * base * _scale_words(u), "m³", None
    return value, raw, None


# ------------------------------------------------------------------
# Candidates -> final table
# ------------------------------------------------------------------
def model_labels(con) -> dict:
    return pdb.get_control(con, "fingerprint_labels", {}) or {}


def candidates_from_db(con=None, model: str | None = None) -> pd.DataFrame:
    """All extracted rows of finished PDFs. `model` (e.g. 'gemini:...') keeps only that model's rows."""
    con = con or pdb.connect()
    query = """
        SELECT c.name company, c.key company_key, m.source_file, m.company_ref, m.industry, m.year, m.theme_id,
               m.metric, m.value, m.unit, m.source_page, m.confidence, m.notes,
               d.report_type, d.period_years, d.publication_year, d.fingerprint
        FROM metrics m JOIN documents d ON d.id = m.document_id JOIN companies c ON c.id = m.company_id
        WHERE d.status = 'done'"""
    df = pd.read_sql_query(query, con)
    labels = model_labels(con)
    df["model"] = df.fingerprint.map(lambda f: labels.get(f, "openai:gpt-4.1" if f else "unknown"))
    if model:
        df = df[df.model == model]
    df["period_max"] = df.period_years.map(lambda s: max(json.loads(s or "[]") or [0]))
    return df


def _best_text(series: pd.Series) -> str:
    vals = [v for v in series.astype(str) if v and v not in ("Not found", "None", "nan")]
    return max(set(vals), key=vals.count) if vals else ""


def build_final(cand: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Return (final one-value-per-metric table, all candidates with scores)."""
    df = cand.copy()
    df["theme"] = pd.to_numeric(df.theme_id, errors="coerce")
    df["yr"] = pd.to_numeric(df.year.astype(str).str.extract(r"((?:19|20)\d{2})", expand=False), errors="coerce")
    df["num"] = df.value.map(parse_number)
    df = df[df.theme.notna() & df.yr.notna() & df.num.notna()].copy()
    df["theme"] = df.theme.astype(int)
    df["yr"] = df.yr.astype(int)
    std = [standardise(t, v, u) for t, v, u in zip(df.theme, df.num, df.unit)]
    df["std_value"] = [s[0] for s in std]
    df["std_unit"] = [s[1] for s in std]
    df["unit_problem"] = [s[2] for s in std]
    notes = df.notes.astype(str)
    df["derived"] = notes.str.contains(DERIVED_RE)
    df["method"] = ""
    is9 = df.theme == 9
    df.loc[is9, "method"] = notes[is9].str.lower().map(
        lambda n: "market-based" if "market" in n and "location" not in n
        else "location-based" if "location" in n and "market" not in n else "method not specified")
    df["conf_rank"] = df.confidence.astype(str).str.lower().map(CONF_RANK).fillna(3)
    df["period_max"] = pd.to_numeric(df.get("period_max", 0), errors="coerce").fillna(0)
    df["publication_year"] = pd.to_numeric(df.get("publication_year", 0), errors="coerce").fillna(0)
    df = df.sort_values(["company_key", "yr", "theme", "method", "derived", "period_max", "publication_year",
                         "conf_rank", "source_file"],
                        ascending=[True, True, True, True, True, False, False, True, True])
    df["rank"] = df.groupby(["company_key", "yr", "theme", "method"]).cumcount() + 1

    company_ref = df.groupby("company_key").company_ref.agg(_best_text)
    industry = df.groupby("company_key").industry.agg(_best_text)
    out = []
    for key, group in df.groupby(["company_key", "yr", "theme", "method"], sort=False):
        best = group.iloc[0]
        others = group.iloc[1:]
        flags = []

        def same(a, b):
            return a is not None and b is not None and abs(a - b) <= TOLERANCE * max(abs(b), 1e-9)
        disagree = [o for o in others.itertuples() if not same(o.std_value, best.std_value)]
        if disagree:
            flags.append(f"{len(disagree)} other report(s) give a different value")
        if best.derived:
            flags.append("model calculated this value")
        if isinstance(best.unit_problem, str) and best.unit_problem:
            flags.append(best.unit_problem)
        if str(best.confidence).lower() == "low":
            flags.append("low confidence")
        if best.method == "method not specified":
            flags.append("Scope 2 method not specified")
        alternatives = "; ".join(f"{o.value} {o.unit} ({o.source_file} p.{o.source_page})" for o in disagree[:4])
        page = str(best.source_page)
        out.append({
            "Company": best.company,
            "Ticker/id": company_ref.get(best.company_key, ""),
            "Industry/Sector": industry.get(best.company_key, ""),
            "Reporting Year": int(best.yr),
            "Report Type": REPORT_TYPE_LABEL.get(str(best.get("report_type")), "Other"),
            "Metric ID": int(best.theme),
            "Metric / Data Point": METRIC_NAMES.get(int(best.theme), best.metric),
            "Validated Value": best.std_value,
            "Unit": best.std_unit,
            "Company Target in Report?": "", "Target Detail / Wording": "", "Target Year": "",
            "Report Audited?": "",
            "Notes": "; ".join(x for x in (f"p.{page}" if page not in ("", "Not found") else "",
                                           best.method if best.theme == 9 else "") if x),
            "Entered By": "AI pipeline - REVIEW" if flags else "AI pipeline",
            "Review flags": "; ".join(flags),
            "Original value": best.value, "Original unit": best.unit,
            "Source file": best.source_file, "Source page": page, "Confidence": best.confidence,
            "Extracted by": best.get("model", ""),
            "Reports agreeing": 1 + len(others) - len(disagree), "Reports disagreeing": len(disagree),
            "Alternatives": alternatives,
            "_key": best.company_key,
        })
    final = pd.DataFrame(out)
    return final, df


def export_excel(path: Path, con=None) -> Path:
    con = con or pdb.connect()
    final, cands = build_final(candidates_from_db(con))
    companies = pd.read_sql_query(
        "SELECT c.name Company, c.status Status, c.fetched_at Fetched, c.done_at Done, c.last_error 'Last error', "
        "(SELECT COUNT(*) FROM documents d WHERE d.company_id=c.id) PDFs, "
        "(SELECT COUNT(*) FROM documents d WHERE d.company_id=c.id AND d.status='done') 'PDFs extracted', "
        "(SELECT COUNT(*) FROM documents d WHERE d.company_id=c.id AND d.status IN ('failed','oversized',"
        "'context_exceeded')) 'PDFs not extracted' FROM companies c ORDER BY c.name", con)
    problems = pd.read_sql_query(
        "SELECT c.name Company, d.filename File, d.status Status, d.attempts Attempts, d.error Error "
        "FROM documents d JOIN companies c ON c.id=d.company_id WHERE d.status IN ('failed','oversized',"
        "'context_exceeded') ORDER BY c.name", con)
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with pd.ExcelWriter(path, engine="openpyxl") as writer:
        cols = [c for c in final.columns if c != "_key"] if len(final) else ["Company"]
        (final[cols] if len(final) else pd.DataFrame(columns=cols)).to_excel(writer, sheet_name="Final data", index=False)
        review = final[final["Review flags"] != ""][cols] if len(final) else pd.DataFrame(columns=cols)
        review.to_excel(writer, sheet_name="Review queue", index=False)
        keep = ["company", "yr", "theme", "method", "rank", "value", "unit", "std_value", "std_unit",
                "source_file", "source_page", "confidence", "derived", "notes"]
        keep += ["model"] if "model" in cands.columns else []
        (cands[keep] if len(cands) else pd.DataFrame(columns=keep)).to_excel(writer, sheet_name="All candidates", index=False)
        companies.to_excel(writer, sheet_name="Companies", index=False)
        problems.to_excel(writer, sheet_name="PDF problems", index=False)
    try:
        from openpyxl import load_workbook
        from openpyxl.styles import Font, PatternFill
        wb = load_workbook(path)
        for ws in wb.worksheets:
            ws.freeze_panes = "A2"
            for cell in ws[1]:
                cell.font = Font(bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="1F6F50")
            for column in ws.columns:
                width = max((len(str(c.value)) for c in list(column)[:200] if c.value is not None), default=8)
                ws.column_dimensions[column[0].column_letter].width = min(max(width + 2, 9), 60)
            ws.auto_filter.ref = ws.dimensions
        wb.save(path)
    except Exception:
        pass
    return path


# ------------------------------------------------------------------
# Accuracy against a human-validated file
# ------------------------------------------------------------------
def benchmark(final: pd.DataFrame, validated: pd.DataFrame) -> dict:
    """
    For every human-validated value: did the pipeline find a value for that
    company/year/metric, and is it the same number after unit standardisation?
    'scale-tolerant' also accepts a value that is right except for a factor
    of 1,000 / 1,000,000 / 100 (i.e. the number is right, the unit was not).
    """
    v = validated.copy()
    v["ckey"] = v["Company"].map(pdb.company_key)
    v["num"] = v["Validated Value"].map(parse_number)
    v["yr"] = pd.to_numeric(v["Reporting Year"], errors="coerce")
    v["mid"] = pd.to_numeric(v["Metric ID"], errors="coerce")
    v = v[v.num.notna() & v.yr.notna() & v.mid.notna()]
    v = v[v.ckey.isin(set(final["_key"]))]           # only companies the pipeline has processed
    ai = {}
    for k, y, m, val in zip(final["_key"], final["Reporting Year"], final["Metric ID"], final["Validated Value"]):
        ai.setdefault((k, int(y), int(m)), []).append(val)

    def close(a, b):
        return a is not None and abs(a - b) <= TOLERANCE * max(abs(b), 1e-9)
    scales = (1, 1e3, 1e6, 1e-3, 1e-6, 100, 0.01)
    per, total = {}, {"validated": 0, "found": 0, "correct": 0, "correct_scale_tolerant": 0}
    for r in v.itertuples():
        key = (r.ckey, int(r.yr), int(r.mid))
        found = key in ai
        correct = found and any(close(x, r.num) for x in ai[key])
        loose = found and any(close(x * s, r.num) for x in ai[key] for s in scales if x is not None)
        p = per.setdefault(int(r.mid), {"validated": 0, "found": 0, "correct": 0, "correct_scale_tolerant": 0})
        for d in (p, total):
            d["validated"] += 1
            d["found"] += found
            d["correct"] += correct
            d["correct_scale_tolerant"] += loose
    return {"companies_compared": int(v.ckey.nunique()), "total": total, "per_metric": per}


def benchmark_table(result: dict) -> pd.DataFrame:
    rows = []
    for mid, p in sorted(result["per_metric"].items()) + [("ALL", result["total"])]:
        n, f = p["validated"], p["found"]
        rows.append({"Metric ID": mid, "Metric": METRIC_NAMES.get(mid, "All metrics") if mid != "ALL" else "All metrics",
                     "Validated values": n, "Found by AI": f"{f / n:.0%}" if n else "-",
                     "Correct when found": f"{p['correct'] / f:.0%}" if f else "-",
                     "Correct (scale-tolerant)": f"{p['correct_scale_tolerant'] / f:.0%}" if f else "-",
                     "Correct overall": f"{p['correct'] / n:.0%}" if n else "-"})
    return pd.DataFrame(rows)


if __name__ == "__main__":
    if len(sys.argv) >= 2 and sys.argv[1] == "export":
        out = Path(sys.argv[2]) if len(sys.argv) > 2 else pdb.BASE_DIR / "outputs" / "pipeline_final_results.xlsx"
        print("Written:", export_excel(out))
    elif len(sys.argv) >= 3 and sys.argv[1] == "benchmark":
        final, _ = build_final(candidates_from_db())
        print(benchmark_table(benchmark(final, pd.read_excel(sys.argv[2]))).to_string(index=False))
    else:
        print(__doc__)

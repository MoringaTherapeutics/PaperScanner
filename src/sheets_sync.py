"""One-way database -> Google Sheets sync.

Only tabs whose names start with 'DB_' are ever written or cleared. The legacy tabs
(Studies, Composition_Values, Robustness_Screen, ...) are never touched. Human verdicts are
entered in 'Review_Verdicts', which is only ever read (and created with a header if absent).
"""
from __future__ import annotations

import json
import os

from .database import fetch_all, upsert

GENERATED_PREFIX = "DB_"
VERDICT_TAB = "Review_Verdicts"
VERDICT_HEADER = ["measurement_id", "verdict", "reviewer", "note"]
CHUNK_ROWS = 5000
REVIEW_ROWS = 300

# Must mirror the SELECT in QUERIES["DB_Measurements"] (a test enforces this).
MEASUREMENT_HEADER = [
    "measurement_id", "study_id", "doi", "doi_link", "fulltext_link", "version_source", "year",
    "publication_title", "analyte", "plant_part", "preparation", "solvent", "solvent_concentration",
    "technique", "temperature", "duration", "value_original", "unit_original", "basis",
    "uncertainty_type", "uncertainty_value", "n", "method", "locator", "source_quote", "verification_status",
    # Append only: Review_Verdicts formulas point at the columns above by letter.
    "paper_retrieved_at_pt", "created_at_pt", "verified_at_pt",
]
# Context columns on Review_Verdicts, looked up live from DB_Measurements by measurement_id.
REVIEW_LOOKUPS = [
    ("analyte", "analyte"), ("value_original", "value_original"), ("unit_original", "unit_original"),
    ("basis", "basis"), ("source_quote", "source_quote"), ("doi_link", "doi_link"),
    ("fulltext_link", "fulltext_link"), ("current_status", "verification_status"),
]


class RefusedWrite(RuntimeError):
    pass


def assert_generated(tab: str) -> None:
    if not tab.startswith(GENERATED_PREFIX):
        raise RefusedWrite(f"refusing to write to non-generated tab {tab!r}")


# DOI first, then the page the text came from, then the OpenAlex record.
PAPER_LINK = "COALESCE('https://doi.org/' || p.doi, sd.source_url, 'https://openalex.org/' || p.publication_id)"



def _pt(col: str, name: str | None = None) -> str:
    """Timestamp as Pacific time text, e.g. 2026-11-02 23:19:47. The _pt suffix names the zone."""
    name = name or col.split(".")[-1]
    return f"to_char({col} AT TIME ZONE 'America/Los_Angeles', 'YYYY-MM-DD HH24:MI:SS') AS {name}_pt"


QUERIES = {
    "DB_Measurements": (
        "SELECT m.measurement_id, st.study_id, p.doi, 'https://doi.org/' || p.doi AS doi_link, "
        "sd.source_url AS fulltext_link, sd.version_source, p.year, p.title AS publication_title, a.name AS analyte, "
        "e.plant_part, e.preparation, pr.solvent, pr.solvent_concentration, pr.technique, pr.temperature, "
        "pr.duration, m.value_original, m.unit_original, m.basis, m.uncertainty_type, m.uncertainty_value, "
        "m.n, m.method, m.locator, m.source_quote, m.verification_status, "
        f"{_pt('sd.retrieved_at', 'paper_retrieved_at')}, {_pt('m.created_at')}, {_pt('m.verified_at')} "
        "FROM measurements m JOIN extracts e USING (extract_id) JOIN studies st USING (study_id) "
        "LEFT JOIN publications p ON p.publication_id=st.publication_id "
        "LEFT JOIN source_documents sd ON sd.publication_id=st.publication_id JOIN analytes a USING (analyte_id) "
        "LEFT JOIN extraction_protocols pr ON pr.protocol_id=e.protocol_id "
        "ORDER BY st.study_id, e.extract_id, a.name"
    ),
    "DB_Extracts": (
        "SELECT e.extract_id, e.study_id, e.plant_part, e.cultivar, e.sample_state, e.preparation, "
        "pr.solvent, pr.solvent_concentration, pr.technique, e.flag_macronutrients, e.flag_minerals, "
        "e.flag_polyphenols, e.flag_tannins, e.flag_bioactives, e.flag_antioxidant_assays, "
        f"{PAPER_LINK} AS paper_link, {_pt('sd.retrieved_at', 'paper_retrieved_at')}, {_pt('e.created_at')} "
        "FROM extracts e LEFT JOIN extraction_protocols pr USING (protocol_id) "
        "LEFT JOIN studies st ON st.study_id=e.study_id "
        "LEFT JOIN publications p ON p.publication_id=st.publication_id "
        "LEFT JOIN source_documents sd ON sd.publication_id=p.publication_id ORDER BY e.study_id"
    ),
    "DB_Search_Audit": (
        "SELECT run_id, species_id, query_family, query_string, filters, "
        f"{_pt('started_at')}, {_pt('finished_at')}, reported_total, retrieved_count, "
        "failed_count, pages_done, pagination_complete, retry_count, errors FROM search_runs ORDER BY started_at DESC"
    ),
    "DB_Quarantine": (
        "SELECT q.kind, q.ref_id, array_to_string(q.reasons, '; ') AS reasons, "
        f"{_pt('q.created_at')}, "
        # Legacy studies are here because no paper matched, so say that instead of linking a wrong DOI.
        f"COALESCE({PAPER_LINK}, 'No confirmed paper') AS paper_link "
        "FROM quarantine q LEFT JOIN studies st ON st.study_id=q.ref_id "
        "LEFT JOIN publications p ON p.publication_id=st.publication_id "
        "LEFT JOIN source_documents sd ON sd.publication_id=p.publication_id "
        "ORDER BY q.created_at DESC, q.quarantine_id"
    ),
    "DB_Run_Log": (
        "SELECT exec_id, CASE WHEN status='running' AND heartbeat_at < now() - interval '15 minutes' THEN 'died' "
        f"ELSE status END AS status, stage AS last_stage, {_pt('started_at')}, {_pt('heartbeat_at', 'last_active_at')}, "
        f"{_pt('finished_at')}, round(extract(epoch FROM COALESCE(finished_at, heartbeat_at) - started_at)/60, 1) AS minutes, "
        "report->>'species_processed' AS species, report->>'pages_fetched' AS search_pages, "
        "report->>'unique_new_publications' AS new_papers, report->>'extracts_created' AS new_extracts, "
        "report->>'new_measurements_total' AS new_measurements, report->>'llm_calls' AS ai_calls, "
        "(SELECT count(*) FROM run_events v WHERE v.exec_id=x.exec_id AND level='error') AS error_events, "
        "(SELECT count(*) FROM run_events v WHERE v.exec_id=x.exec_id AND level='warning') AS warning_events, "
        "errors, trigger, run_url, software_version FROM execution_log x ORDER BY exec_id DESC"
    ),
    "DB_Run_Events": (
        f"SELECT event_id, exec_id, {_pt('at')}, level, stage, ref_id, message FROM run_events "
        "ORDER BY event_id DESC LIMIT 2000"
    ),
}


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, (dict, list)):
        return json.dumps(v)
    return str(v)


def to_grid(rows: list[dict]) -> list[list[str]]:
    if not rows:
        return [["(no rows)"]]
    header = list(rows[0])
    return [header] + [[_cell(r[c]) for c in header] for r in rows]


def open_workbook(sa_json: str | None = None, sheet_id: str | None = None):
    import gspread

    info = json.loads(sa_json or os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
    return gspread.service_account_from_dict(info).open_by_key(sheet_id or os.environ["SPREADSHEET_ID"])


def write_tab(wb, tab: str, grid: list[list[str]]) -> None:
    assert_generated(tab)
    try:
        ws = wb.worksheet(tab)
    except Exception:
        ws = wb.add_worksheet(title=tab, rows=max(len(grid) + 10, 100), cols=max(len(grid[0]), 5))
    ws.clear()
    if ws.row_count < len(grid):
        ws.resize(rows=len(grid) + 10)
    for i in range(0, len(grid), CHUNK_ROWS):
        ws.update(values=grid[i:i + CHUNK_ROWS], range_name=f"A{i + 1}")


def _col_letter(i: int) -> str:
    return chr(ord("A") + i)


def review_formulas() -> list[str]:
    """Row-2 lookup formulas; copied down the sheet so reviewers see the value, unit and quote."""
    out = []
    for _, src in REVIEW_LOOKUPS:
        c = _col_letter(MEASUREMENT_HEADER.index(src))
        out.append(f'=IF($A2="","",IFERROR(INDEX(DB_Measurements!${c}:${c},MATCH($A2,DB_Measurements!$A:$A,0)),"not found"))')
    return out


def ensure_review_tab(wb) -> bool:
    """Create Review_Verdicts (header, dropdown, context lookups) if absent. Never touches an existing one."""
    try:
        wb.worksheet(VERDICT_TAB)
        return False
    except Exception:
        pass
    header = VERDICT_HEADER + [name for name, _ in REVIEW_LOOKUPS]
    ws = wb.add_worksheet(title=VERDICT_TAB, rows=REVIEW_ROWS, cols=len(header))
    ws.update(values=[header], range_name="A1")
    ws.update(values=[review_formulas()], range_name=f"{_col_letter(len(VERDICT_HEADER))}2",
              value_input_option="USER_ENTERED")
    sid = getattr(ws, "id", None)
    first_lookup = len(VERDICT_HEADER)
    wb.batch_update({"requests": [
        {"setDataValidation": {"range": {"sheetId": sid, "startRowIndex": 1, "endRowIndex": REVIEW_ROWS,
                                         "startColumnIndex": 1, "endColumnIndex": 2},
                               "rule": {"condition": {"type": "ONE_OF_LIST", "values": [
                                   {"userEnteredValue": v} for v in ("approve", "reject", "needs_work")]},
                                        "showCustomUi": True, "strict": True}}},
        {"copyPaste": {"source": {"sheetId": sid, "startRowIndex": 1, "endRowIndex": 2,
                                  "startColumnIndex": first_lookup, "endColumnIndex": len(header)},
                       "destination": {"sheetId": sid, "startRowIndex": 2, "endRowIndex": REVIEW_ROWS,
                                       "startColumnIndex": first_lookup, "endColumnIndex": len(header)},
                       "pasteType": "PASTE_FORMULA"}},
        {"updateSheetProperties": {"properties": {"sheetId": sid, "gridProperties": {"frozenRowCount": 1}},
                                   "fields": "gridProperties.frozenRowCount"}},
    ]})
    return True


def sync_out(conn, wb) -> dict:
    sizes = {}
    for tab, sql in QUERIES.items():
        grid = to_grid(fetch_all(conn, sql))
        write_tab(wb, tab, grid)
        sizes[tab] = len(grid) - 1
    ensure_review_tab(wb)
    return sizes


def sync_run_log(conn, wb) -> None:
    for tab in ("DB_Run_Log", "DB_Run_Events"):
        write_tab(wb, tab, to_grid(fetch_all(conn, QUERIES[tab])))


def sync_verdicts_in(conn, wb) -> dict:
    """Read human verdicts; approve -> Y, reject -> N. Never rewrites value_original."""
    try:
        rows = wb.worksheet(VERDICT_TAB).get_all_records()
    except Exception:
        return {"read": 0, "applied": 0}
    applied = 0
    for r in rows:
        mid, verdict, reviewer = r.get("measurement_id"), (r.get("verdict") or "").lower(), r.get("reviewer")
        if not mid or verdict not in ("approve", "reject", "needs_work") or not reviewer:
            continue
        upsert(conn, "validation_reviews", {"measurement_id": mid, "reviewer": reviewer,
                                            "verdict": verdict, "note": r.get("note") or None},
               ["measurement_id", "reviewer"])
        if verdict in ("approve", "reject"):
            conn.execute(
                "UPDATE measurements SET verification_status=%s, verified_by=%s, verified_at=now() "
                "WHERE measurement_id=%s",
                ["Y" if verdict == "approve" else "N", reviewer, mid],
            )
            applied += 1
    conn.commit()
    return {"read": len(rows), "applied": applied}

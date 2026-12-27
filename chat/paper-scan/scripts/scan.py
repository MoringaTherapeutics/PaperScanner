#!/usr/bin/env python3
"""Chat-run scanner helper. Never calls an AI API or opens a database connection.

Claude reads papers; this script checks what Claude extracted against the paper text and prints SQL
that Claude runs through the Supabase connector. Standard library only.

  scan.py start  --species SP_X [--note TEXT]
  scan.py queue  screen|read --species SP_X [--limit N]
  scan.py add    --species SP_X --exec N --query TEXT papers.json
  scan.py screen --species SP_X --exec N decisions.json
  scan.py paper  --species SP_X --exec N --pub W1 --title T --text fulltext.json [--pmcid PMC1] extraction.json
  scan.py error  --exec N --message TEXT [--pub W1] [--level error|warning] [--park]
  scan.py finish --exec N --status completed|completed_with_errors|stopped_early|cancelled|failed [--note TEXT]
  scan.py report --exec N
  scan.py scores --exec N
  scan.py cells  rows.json
"""
import argparse
import hashlib
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import protocol  # noqa: E402
from src import extraction, fulltext_ids, quality  # noqa: E402

VERSION = "chat-1"
MODEL = "claude-chat"


def q(v):
    """SQL literal."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    return "'" + str(v).replace("\x00", "").replace("'", "''") + "'"


class Recorder:
    """Stands in for a database connection: collects upserts so they can be sent as one checked payload."""

    def __init__(self):
        self.tables = {}
        self.now = datetime.now(timezone.utc).isoformat()

    def upsert(self, _conn, table, row, conflict_cols, update_cols=None):
        t = self.tables.setdefault(table, {"key": tuple(conflict_cols), "update": None, "rows": {}, "cols": []})
        t["update"] = [c for c in row if c not in conflict_cols] if update_cols is None else list(update_cols)
        t["cols"] += [c for c in row if c not in t["cols"]]
        t["rows"].setdefault(json.dumps([row[c] for c in conflict_cols], sort_keys=True), {}).update(row)

    def execute(self, sql, params=()):
        if not sql.startswith("UPDATE extracts SET "):
            raise RuntimeError(f"unexpected statement: {sql[:60]}")
        cols = [c.split("=")[0].strip() for c in sql[len("UPDATE extracts SET "):].split(" WHERE ")[0].split(",")]
        for r in self.tables["extracts"]["rows"].values():
            if r["extract_id"] == params[-1]:
                r.update(zip(cols, params))
        t = self.tables["extracts"]
        t["cols"] += [c for c in cols if c not in t["cols"]]
        t["update"] += [c for c in cols if c not in t["update"]]

    def commit(self):
        pass


def checked_sql(tables, extra=""):
    """One atomic statement. If a single character is lost on the way, the md5 differs and nothing is saved."""
    for d in tables.values():
        for r in d["rows"].values():
            for c in d["cols"]:
                if c.startswith("flag_"):  # table default; a missing key would be sent as NULL
                    r.setdefault(c, "U")
    # A missing key and a null load the same way, so nulls are left out to keep the payload short.
    payload = json.dumps({t: [{k: v for k, v in r.items() if v is not None} for r in d["rows"].values()] for t, d in tables.items()}, ensure_ascii=False,
                         separators=(",", ":")).replace("\\u0000", "")
    tag = "$scan$"
    if "$scan" in payload:
        raise SystemExit("payload contains the quoting tag")
    out = ["DO $do$ DECLARE t text := " + tag + payload + tag + "; j jsonb; BEGIN",
           f"IF md5(t) <> '{hashlib.md5(payload.encode()).hexdigest()}' THEN RAISE EXCEPTION 'payload changed in transit; nothing saved'; END IF;",
           "j := t::jsonb;"]
    for name, d in tables.items():
        cols = ", ".join(d["cols"])
        act = ("DO UPDATE SET " + ", ".join(f"{c}=EXCLUDED.{c}" for c in d["update"])) if d["update"] else "DO NOTHING"
        out.append(f"INSERT INTO {name} ({cols}) SELECT {cols} FROM jsonb_populate_recordset(NULL::{name}, j->'{name}') "
                   f"ON CONFLICT ({', '.join(d['key'])}) {act};")
    return "\n".join(out + ([extra] if extra else []) + ["END $do$;"])


def event_sql(exec_id, stage, message, level="info", ref=None):
    return (f"INSERT INTO run_events(exec_id, at, level, stage, ref_id, message) VALUES ({exec_id}, clock_timestamp(), "
            f"{q(level)}, {q(stage)}, {q(ref)}, {q(message[:2000])});\n"
            f"UPDATE execution_log SET heartbeat_at=clock_timestamp(), stage={q(stage)} WHERE exec_id={exec_id};")


def load(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def paper_text(path, pmcid=None):
    """Full text from a saved PubMed-connector result, or from a plain .txt file."""
    raw = Path(path).read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return raw
    arts = [a for a in data.get("articles", []) if a.get("full_text")]
    if pmcid:
        want = fulltext_ids.norm_pmcid(pmcid)
        arts = [a for a in arts if fulltext_ids.norm_pmcid((a.get("identifiers") or {}).get("pmcid")
                                                           or (a.get("identifiers") or {}).get("pmc")) == want]
    if len(arts) != 1:
        raise SystemExit(f"expected exactly one matching article with full text, found {len(arts)}; pass --pmcid")
    return arts[0]["full_text"]


def cmd_start(a):
    print((HERE.parent / "tracking.sql").read_text().strip())
    print("UPDATE execution_log SET status='died', errors=COALESCE(errors, 'stopped without finishing during: ' || "
          "COALESCE(stage,'unknown')) WHERE status='running' AND heartbeat_at < now() - interval '2 hours';")
    print("INSERT INTO execution_log(started_at, heartbeat_at, status, stage, software_version, trigger, report) VALUES "
          f"(clock_timestamp(), clock_timestamp(), 'running', 'starting', {q(VERSION)}, 'chat', "
          f"jsonb_build_object('species_processed', (SELECT accepted_name FROM species WHERE species_id={q(a.species)}), "
          f"'note', {q(a.note)}::text)) RETURNING exec_id;")


def cmd_queue(a):
    pmc = "p.pmcid IS NOT NULL AND p.duplicate_of IS NULL AND COALESCE(p.raw->>'is_retracted','false') <> 'true'"
    rank = ("LEFT JOIN (SELECT publication_id, min(rank) r FROM search_results GROUP BY 1) k USING (publication_id) ")
    base = f"FROM species_publications sp JOIN publications p USING (publication_id) {rank}"
    if a.what == "screen":
        print(f"SELECT p.publication_id, p.title, left(p.raw->>'abstract', 700) AS abstract {base}"
              f"WHERE sp.species_id={q(a.species)} AND {pmc} AND NOT EXISTS (SELECT 1 FROM screening s WHERE "
              "s.publication_id=p.publication_id AND s.species_id=sp.species_id AND s.stage=1) "
              f"ORDER BY k.r, p.publication_id LIMIT {a.limit};")
    else:
        print(f"SELECT p.publication_id, 'PMC' || regexp_replace(p.pmcid, '\\D', '', 'g') AS pmcid, p.doi, p.year, p.title {base}"
              "JOIN screening s ON s.publication_id=p.publication_id AND s.species_id=sp.species_id AND s.stage=1 "
              "AND s.decision IN ('likely_eligible','uncertain') "
              "LEFT JOIN source_documents d ON d.publication_id=p.publication_id "
              f"WHERE sp.species_id={q(a.species)} AND {pmc} AND (d.publication_id IS NULL OR "
              "(d.status='failed' AND d.retrieved_at < now() - interval '7 days')) "
              f"ORDER BY (s.decision='likely_eligible') DESC, k.r, p.publication_id LIMIT {a.limit};")


def cmd_add(a):
    papers = load(a.file)
    rows = []
    for p in papers:
        if not str(p.get("publication_id", "")).startswith("W") or not p.get("title"):
            raise SystemExit(f"each paper needs an OpenAlex publication_id (W...) and a title: {p}")
        rows.append({"publication_id": p["publication_id"], "doi": (p.get("doi") or "").lower().replace("https://doi.org/", "") or None,
                     "pmid": p.get("pmid"), "pmcid": p.get("pmcid"), "title": p["title"], "year": p.get("year"),
                     "raw": {"abstract": p.get("abstract"), "is_retracted": bool(p.get("is_retracted"))}})
    body = json.dumps(rows, ensure_ascii=False, separators=(",", ":"))
    md5 = hashlib.md5(body.encode()).hexdigest()
    print(f"""DO $do$ DECLARE t text := $scan${body}$scan$; BEGIN
IF md5(t) <> '{md5}' THEN RAISE EXCEPTION 'payload changed in transit; nothing saved'; END IF;
INSERT INTO publications(publication_id, doi, pmid, pmcid, title, year, raw) SELECT publication_id, doi, pmid, pmcid, title, year, raw
 FROM jsonb_populate_recordset(NULL::publications, t::jsonb) ON CONFLICT DO NOTHING;
INSERT INTO species_publications(species_id, publication_id) SELECT DISTINCT {q(a.species)}, p.publication_id
 FROM jsonb_populate_recordset(NULL::publications, t::jsonb) n JOIN publications p ON p.publication_id=n.publication_id OR p.doi=n.doi
 ON CONFLICT DO NOTHING;
{event_sql(a.exec, 'search', f'{len(rows)} papers added from chat search: {a.query}')}
END $do$;""")


def cmd_screen(a):
    rec, counts = Recorder(), {}
    for d in load(a.file):
        if d.get("decision") not in ("likely_eligible", "likely_ineligible", "uncertain") or not d.get("reason"):
            raise SystemExit(f"bad decision: {d}")
        counts[d["decision"]] = counts.get(d["decision"], 0) + 1
        rec.upsert(None, "screening", {"publication_id": d["publication_id"], "species_id": a.species, "stage": 1,
                                       "decision": d["decision"], "reason": d["reason"][:500], "reviewer": MODEL},
                   ["publication_id", "species_id", "stage", "reviewer"])
    print(checked_sql(rec.tables, event_sql(a.exec, "screening", f"screened: {json.dumps(counts, sort_keys=True)}")))


def cmd_paper(a):
    result, text = load(a.file), paper_text(a.text, a.pmcid)
    if len(text) < 1500:
        raise SystemExit("full text too short; log it with 'error --park' instead")
    rec, study = Recorder(), "S_" + a.pub
    extraction.upsert = rec.upsert
    pmcid = fulltext_ids.norm_pmcid(a.pmcid)
    rec.upsert(None, "source_documents", {
        "publication_id": a.pub, "status": "retrieved", "version_source": "pmc",
        "source_url": f"https://pmc.ncbi.nlm.nih.gov/articles/{pmcid}/" if pmcid else None,
        "content_sha256": hashlib.sha256(text.encode()).hexdigest(), "n_chars": len(text), "error": None,
        "retrieved_at": rec.now}, ["publication_id"])
    extracts = result.get("extracts") or []
    decision = "include" if extracts else ("requires_review" if result.get("eligible") else "exclude")
    rec.upsert(None, "screening", {"publication_id": a.pub, "species_id": a.species, "stage": 2, "decision": decision,
                                   "reason": (result.get("reason") or "original composition data present")[:500],
                                   "reviewer": MODEL, "fulltext_available": True},
               ["publication_id", "species_id", "stage", "reviewer"])
    counts = {"extracts": 0, "verified": 0, "review": 0, "quarantined": 0}
    if extracts:
        rec.upsert(None, "studies", {"study_id": study, "publication_id": a.pub, "species_id": a.species,
                                     "claimed_title": a.title, "verification_status": "U", "origin": "pipeline"},
                   ["study_id"], update_cols=["publication_id", "species_id"])
        doc = extraction.normalize(text)
        for e in extracts:
            for m in e.get("measurements") or []:
                verdict, why = extraction.judge_measurement(m, doc)
                print(f"{verdict:10} {m.get('analyte')}: {m.get('value_original')} {m.get('unit')}"
                      + (f"  <- {'; '.join(why)}" if why else ""), file=sys.stderr)
        counts = extraction.store_extraction(rec, study, a.species, result, text, MODEL)
        dom = [r for r in quality.parse_assessment(result.get("quality")) if r["evidence"] != "not assessed"]
        for r in dom:
            rec.upsert(None, "quality_assessments", {"study_id": study, **r}, ["study_id", "domain"])
        bad, score, steps = protocol.check(result.get("protocol_score"), doc, extraction.normalize)
        if bad:
            raise SystemExit("protocol score not accepted; nothing written:\n- " + "\n- ".join(bad))
        rec.upsert(None, "protocol_scores", {"study_id": study, **score, "scored_by": MODEL,
                                             "scored_at": rec.now}, ["study_id"])
        for st in steps:
            rec.upsert(None, "protocol_steps", {"study_id": study, **st}, ["study_id", "step_id"])
        print(f"protocol strength {score['protocol_strength']} (steps {score['steps_score']}, "
              f"pitfall intensity {score['pitfall_intensity']})", file=sys.stderr)
    # extraction creates analytes after extracts; parents must be inserted first
    order = ["source_documents", "screening", "studies", "extraction_protocols", "analytes", "extracts", "measurements",
             "quarantine", "quality_assessments", "protocol_scores", "protocol_steps"]
    missing = set(rec.tables) - set(order)
    assert not missing, missing
    msg = (f"{decision}: {counts['verified']} verified, {counts['review']} to review, {counts['quarantined']} quarantined")
    extra = (f"UPDATE studies SET verification_status='Y', verification_note='>=1 value passed the quote check' "
             f"WHERE study_id={q(study)};\n" if counts["verified"] else "") + event_sql(a.exec, "extraction", msg, ref=a.pub)
    print(msg, file=sys.stderr)
    print(checked_sql({t: rec.tables[t] for t in order if t in rec.tables}, extra))


def cmd_error(a):
    if a.park:
        if not a.pub:
            raise SystemExit("--park needs --pub")
        print("INSERT INTO source_documents(publication_id, status, error, retrieved_at) VALUES "
              f"({q(a.pub)}, 'failed', {q(a.message[:500])}, now()) ON CONFLICT (publication_id) DO UPDATE SET "
              "status='failed', error=EXCLUDED.error, retrieved_at=now();")
    print(event_sql(a.exec, "extraction" if a.pub else "run", a.message, a.level, a.pub))


def cmd_finish(a):
    e = a.exec
    print(f"""UPDATE execution_log x SET finished_at=clock_timestamp(), heartbeat_at=clock_timestamp(), status={q(a.status)},
errors=(SELECT string_agg(COALESCE(ref_id || ': ', '') || message, '; ' ORDER BY event_id) FROM run_events WHERE exec_id={e} AND level='error'),
report=COALESCE(report, '{{}}'::jsonb) || jsonb_build_object('llm_calls', 0, 'finish_note', {q(a.note)}::text,
 'extracts_created', (SELECT count(*) FROM extracts WHERE created_at >= x.started_at),
 'new_measurements_total', (SELECT count(*) FROM measurements WHERE created_at >= x.started_at),
 'unique_new_publications', (SELECT count(*) FROM publications WHERE first_seen_at >= x.started_at))
WHERE exec_id={e} RETURNING exec_id, status, started_at, finished_at, errors, report;""")


def cmd_report(a):
    pt = "to_char({} AT TIME ZONE 'America/Los_Angeles','YYYY-MM-DD HH24:MI:SS')"
    print(f"""SELECT m.measurement_id, st.study_id, 'https://doi.org/' || p.doi AS doi_link, a.name AS analyte, e.plant_part, e.preparation,
 m.value_original, m.unit_original, m.basis, m.uncertainty_type, m.uncertainty_value, m.method, m.locator, m.source_quote,
 m.verification_status, {pt.format('d.retrieved_at')} AS paper_retrieved_at_pt, {pt.format('m.created_at')} AS created_at_pt
FROM measurements m JOIN extracts e USING (extract_id) JOIN studies st USING (study_id) JOIN analytes a USING (analyte_id)
JOIN publications p ON p.publication_id=st.publication_id LEFT JOIN source_documents d ON d.publication_id=p.publication_id
WHERE m.created_at >= (SELECT started_at FROM execution_log WHERE exec_id={a.exec}) ORDER BY st.study_id, a.name;""")


def cmd_scores(a):
    """Protocol columns in the same order and with the same names as the Studies tab."""
    print(f"""SELECT s.study_id, 'https://doi.org/' || p.doi AS paper_link, c.techniques_used, c.protocol_strength, c.score_rationale AS protocol_score_rationale,
 c.protocol_endpoints, c.protocol_title, c.protocol_details, c.study_architecture, c.steps_score, c.pitfalls, c.pitfall_intensity, c.steps_rationale,
 to_char(c.scored_at AT TIME ZONE 'America/Los_Angeles','YYYY-MM-DD HH24:MI:SS') AS scored_at_pt
FROM protocol_scores c JOIN studies s USING (study_id) JOIN publications p ON p.publication_id=s.publication_id
WHERE c.scored_at >= (SELECT started_at FROM execution_log WHERE exec_id={a.exec}) ORDER BY c.protocol_strength DESC;""")


def cmd_cells(a):
    """JSON rows -> one Google Sheets array formula (paste, then convert to values)."""
    rows = load(a.file)
    rows = [list(r.values()) if isinstance(r, dict) else r for r in rows]
    cell = lambda v: str(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else '"' + ("" if v is None else str(v)).replace('"', '""').replace("\n", " ") + '"'  # noqa: E731
    out = "={" + ";".join(",".join(map(cell, r)) for r in rows) + "}"
    if len(out) > 45000:
        raise SystemExit("too long for one cell; split the rows")
    print(out)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    s = ap.add_subparsers(dest="cmd", required=True)
    def add(name, *flags, file=False):
        p = s.add_parser(name)
        for f in flags:
            p.add_argument(f, required=True, type=int if f == "--exec" else str)
        if file:
            p.add_argument("file")
        return p
    add("start", "--species").add_argument("--note")
    p = s.add_parser("queue"); p.add_argument("what", choices=["screen", "read"]); p.add_argument("--species", required=True)
    p.add_argument("--limit", type=int, default=10)
    add("add", "--species", "--exec", "--query", file=True)
    add("screen", "--species", "--exec", file=True)
    add("paper", "--species", "--exec", "--pub", "--title", "--text", file=True).add_argument("--pmcid")
    p = add("error", "--exec", "--message"); p.add_argument("--pub"); p.add_argument("--park", action="store_true")
    p.add_argument("--level", choices=["warning", "error"], default="error")
    p = add("finish", "--exec"); p.add_argument("--note")
    p.add_argument("--status", required=True, choices=["completed", "completed_with_errors", "stopped_early", "cancelled", "failed"])
    add("report", "--exec")
    add("scores", "--exec")
    add("cells", file=True)
    a = ap.parse_args()
    globals()["cmd_" + a.cmd](a)


if __name__ == "__main__":
    main()

"""One bounded, resumable execution of the scanner."""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

import psycopg

from . import __version__, extraction, fulltext, openalex_search as oas, quality, screening
from .database import fetch_all, upsert
from .llm import BudgetExceeded, LLM, LLMUnavailable
from .runlog import RunLog
from .taxonomy import Species, build_queries, load_registry

RERUN_AFTER_DAYS = 30
QUALITY_RETRY_LIMIT = 3  # earlier studies re-rated per run
NOT_COMPLETE = "Complete within documented search scope"


def load_species(conn, registry: list[Species]) -> None:
    for sp in registry:
        upsert(conn, "species", {"species_id": sp.species_id, "accepted_name": sp.accepted_name,
                                 "authority": sp.authority, "priority": sp.priority},
               ["species_id"], update_cols=["accepted_name", "authority", "priority"])
        for n in sp.synonyms:
            upsert(conn, "synonyms", {"species_id": sp.species_id, "name": n, "kind": "synonym"},
                   ["species_id", "name"], update_cols=())
        for n in sp.common_names:
            upsert(conn, "synonyms", {"species_id": sp.species_id, "name": n, "kind": "common_name"},
                   ["species_id", "name"], update_cols=())
    conn.commit()


def pick_species(conn, registry: list[Species], wanted: str | None = None) -> Species:
    """Highest-priority unfinished species. Unfinished work is never abandoned for a new day."""
    if wanted:
        return next(s for s in registry if s.species_id == wanted)
    rows = {r["species_id"]: r["coverage_status"] for r in fetch_all(conn, "SELECT species_id, coverage_status FROM species")}
    for sp in registry:
        if rows.get(sp.species_id, "Not started") != NOT_COMPLETE:
            return sp
    return registry[0]


def _query_done_recently(conn, species_id: str, qh: str, filt: str) -> bool:
    rows = fetch_all(
        conn,
        "SELECT 1 FROM search_runs WHERE species_id=%s AND query_hash=%s AND filters=%s AND pagination_complete "
        f"AND finished_at > now() - interval '{RERUN_AFTER_DAYS} days' LIMIT 1",
        [species_id, qh, filt],
    )
    return bool(rows)


def run_searches(conn, oa: oas.OpenAlexClient, sp: Species, page_budget: int) -> tuple[list[dict], int]:
    ledger, remaining = [], page_budget
    for q in build_queries(sp):
        if remaining <= 0:
            break
        # Resolve the filter plan first so oversized queries are split into documented year blocks.
        filters = [""]
        if not _query_done_recently(conn, sp.species_id, q["hash"], ""):
            filters = oas.plan_filters(oas.count_only(oa, q["query"]))
        for filt in filters:
            if remaining <= 0:
                break
            qh = oas.query_hash(sp.species_id, q["query"], filt)
            if _query_done_recently(conn, sp.species_id, qh, filt):
                continue
            res = oas.run_query(conn, oa, sp.species_id, q["family"], q["query"], filt, max_pages=remaining)
            remaining -= res["pages_this_call"]
            ledger.append(res)
    return ledger, page_budget - remaining


def pending_extraction(conn, species_id: str, limit: int) -> list[dict]:
    return fetch_all(
        conn,
        "SELECT p.publication_id, p.title, p.oa_urls, p.pmcid FROM species_publications sp "
        "JOIN publications p USING (publication_id) "
        "JOIN screening s ON s.publication_id=p.publication_id AND s.species_id=sp.species_id AND s.stage=1 "
        "  AND s.decision IN ('likely_eligible','uncertain') "
        "LEFT JOIN source_documents d ON d.publication_id=p.publication_id "
        "LEFT JOIN (SELECT publication_id, min(rank) AS best_rank FROM search_results GROUP BY publication_id) r "
        "  ON r.publication_id=p.publication_id "
        "WHERE sp.species_id=%s AND p.duplicate_of IS NULL AND (d.publication_id IS NULL "
        "  OR (d.status='failed' AND d.retrieved_at < now() - interval '7 days') "
        "  OR (d.status='unavailable' AND d.retrieved_at < now() - interval '30 days')) "
        "ORDER BY (s.decision='likely_eligible') DESC, p.is_oa DESC NULLS LAST, "
        "r.best_rank, p.publication_id LIMIT %s",
        [species_id, limit],
    )


def pending_quality(conn, species_id: str, limit: int) -> list[dict]:
    """Extracted studies with no real quality rating (never assessed, or the model reply failed)."""
    return fetch_all(
        conn,
        "SELECT s.study_id, p.publication_id, p.oa_urls, p.pmcid FROM studies s "
        "JOIN publications p USING (publication_id) WHERE s.species_id=%s AND s.origin='pipeline' "
        "AND NOT EXISTS (SELECT 1 FROM quality_assessments q WHERE q.study_id=s.study_id "
        "  AND q.evidence IS DISTINCT FROM 'not assessed') ORDER BY s.study_id LIMIT %s",
        [species_id, limit],
    )


def store_quality(conn, llm: LLM, study_id: str, text: str, model: str) -> bool:
    rows = quality.assess(llm, text, model)
    for a in rows:
        upsert(conn, "quality_assessments", {"study_id": study_id, **a}, ["study_id", "domain"])
    return bool(rows)


def process_paper(conn, llm: LLM, sp: Species, pub: dict, do_quality: bool, model: str) -> dict:
    doc = fulltext.retrieve(pub)
    text = doc.pop("text")
    doc["retrieved_at"] = datetime.now(timezone.utc)  # refresh on retry, or the 7/30-day wait never restarts
    upsert(conn, "source_documents", doc, ["publication_id"])
    reviewer = model
    if not text:
        upsert(conn, "screening", {
            "publication_id": pub["publication_id"], "species_id": sp.species_id, "stage": 2,
            "decision": "requires_review", "reason": f"full text {doc['status']}: {doc['error']}",
            "reviewer": "pipeline", "fulltext_available": False,
        }, ["publication_id", "species_id", "stage", "reviewer"])
        conn.commit()
        return {"outcome": doc["status"], "error": doc["error"]}

    result = extraction.run_model(llm, sp.accepted_name, pub["title"], text, model)
    if not result["extracts"] and result["parse_failures"]:
        decision, reason = "requires_review", "model output unparseable"
    elif not result["extracts"]:
        decision = "exclude" if not result["eligible"] else "requires_review"
        reason = result["reason"] or "no extractable original measurements"
    else:
        decision, reason = "include", result["reason"] or "original composition data present"
    upsert(conn, "screening", {
        "publication_id": pub["publication_id"], "species_id": sp.species_id, "stage": 2,
        "decision": decision, "reason": reason[:500], "reviewer": reviewer, "fulltext_available": True,
    }, ["publication_id", "species_id", "stage", "reviewer"])
    out = {"outcome": decision}
    if decision == "include":
        study_id = "S_" + pub["publication_id"]
        upsert(conn, "studies", {"study_id": study_id, "publication_id": pub["publication_id"],
                                 "species_id": sp.species_id, "claimed_title": pub["title"],
                                 "verification_status": "U", "origin": "pipeline"},
               ["study_id"], update_cols=["publication_id", "species_id"])
        counts = extraction.store_extraction(conn, study_id, sp.species_id, result, text, model)
        out.update(counts)
        if counts["verified"]:
            conn.execute("UPDATE studies SET verification_status='Y', verification_note=%s WHERE study_id=%s",
                         ["DOI/OpenAlex record exists and >=1 value passed the quote check", study_id])
        if do_quality:
            out["quality_failed"] = 0 if store_quality(conn, llm, study_id, text, model) else 1
    conn.commit()
    return out


def update_status(conn, sp: Species) -> str:
    def one(sql, *args):
        return fetch_all(conn, sql, list(args))[0]["n"]

    sid = sp.species_id
    runs = one("SELECT count(*) n FROM search_runs WHERE species_id=%s", sid)
    open_runs = one("SELECT count(*) n FROM search_runs WHERE species_id=%s AND NOT pagination_complete", sid)
    if runs == 0:
        status = "Discovery in progress"
    elif open_runs:
        status = "Retrieval incomplete"
    elif screening.pending_stage1(conn, sid, 1):
        status = "Screening in progress"
    elif pending_extraction(conn, sid, 1):
        status = "Full-text extraction in progress"
    else:
        status = "Coverage audit pending"  # 'Complete' is set only by an explicit, passing audit
    conn.execute("UPDATE species SET coverage_status=%s WHERE species_id=%s AND coverage_status<>%s",
                 [status, sid, NOT_COMPLETE])
    conn.commit()
    return status


def record_crash(conn, publication_id: str, error: str) -> None:
    """Park a paper that broke the code, so it is retried in 7 days instead of blocking every run."""
    upsert(conn, "source_documents", {"publication_id": publication_id, "status": "failed", "error": error[:500],
                                      "retrieved_at": datetime.now(timezone.utc)}, ["publication_id"])
    conn.commit()


def run_scan(conn, oa, llm: LLM, registry: list[Species], species_id: str | None = None, *,
             page_budget: int = 25, screen_limit: int = 200, extract_limit: int = 10,
             do_quality: bool = True, sheets_wb=None) -> dict:
    """Run once. Whatever happens (error, outage, Stop button), the run is closed in execution_log."""
    log = RunLog(conn, __version__)
    report: dict = {"software_version": __version__, "errors": []}
    try:
        _scan(conn, oa, llm, registry, species_id, log, report, page_budget=page_budget, screen_limit=screen_limit,
              extract_limit=extract_limit, do_quality=do_quality, sheets_wb=sheets_wb)
        status = ("stopped_early" if report.get("stopped_early")
                  else "completed_with_errors" if report["errors"] else "completed")
        log.finish(status, report)  # before the sync, so the sheet shows the final status
    except BaseException as e:
        cancelled = isinstance(e, KeyboardInterrupt)
        message = "stopped by the user" if cancelled else f"{type(e).__name__}: {e}"
        report["errors"].append(f"{message} [during: {log.stage_name}]")
        report["llm_calls"] = llm.calls
        try:
            conn.rollback()
            log.event(message, "warning" if cancelled else "error")
            log.finish("cancelled" if cancelled else "failed", report)
            _sync_log(conn, sheets_wb, log)
        except psycopg.Error as e2:  # database gone: the next run marks this one 'died'
            print(f"could not record the failure: {e2}", flush=True)
        raise
    if sheets_wb is not None:
        from . import sheets_sync
        log.stage("sheet sync")
        try:
            report["verdicts_applied"] = sheets_sync.sync_verdicts_in(conn, sheets_wb)
            report["sheet_rows"] = sheets_sync.sync_out(conn, sheets_wb)
        except Exception as e:
            conn.rollback()
            report["errors"].append(f"sheets sync failed: {type(e).__name__}: {e}")
            log.event(report["errors"][-1], "error")
            status = "completed_with_errors" if status == "completed" else status
        log.finish(status, report)
        _sync_log(conn, sheets_wb, log)
    return report


def _sync_log(conn, wb, log: RunLog) -> None:
    """Refresh only the run-log tabs. Monitoring must never break a scan."""
    if wb is None:
        return
    from . import sheets_sync
    try:
        sheets_sync.sync_run_log(conn, wb)
    except Exception as e:
        conn.rollback()
        log.event(f"run-log tabs not updated: {type(e).__name__}: {e}", "warning")


def _scan(conn, oa, llm: LLM, registry: list[Species], species_id: str | None, log: RunLog, report: dict, *,
          page_budget: int, screen_limit: int, extract_limit: int, do_quality: bool, sheets_wb) -> None:
    def stage(name: str) -> None:
        log.stage(name)
        _sync_log(conn, sheets_wb, log)

    sp = pick_species(conn, registry, species_id)
    report["species_processed"] = sp.accepted_name
    ids_before = fetch_all(conn, "SELECT count(*) n FROM publications")[0]["n"]
    meas_before = fetch_all(conn, "SELECT count(*) n FROM measurements")[0]["n"]

    stage("search")
    ledger, pages = run_searches(conn, oa, sp, page_budget)
    report.update(
        queries_executed=len(ledger), pages_fetched=pages,
        new_search_hits_retrieved=sum(r["retrieved"] for r in ledger),
        unreconciled_queries=[r["run_id"] for r in ledger if r["complete"] and r["reconciliation"]["status"] != "reconciled"],
    )
    for r in ledger:
        if r["error"]:
            report["errors"].append(r["error"])
            log.event(str(r["error"]), "error", r["run_id"])
    report["unique_new_publications"] = fetch_all(conn, "SELECT count(*) n FROM publications")[0]["n"] - ids_before
    report["duplicates_identified"] = fetch_all(
        conn, "SELECT count(*) n FROM publications WHERE duplicate_of IS NOT NULL")[0]["n"]

    try:
        stage("screening")
        report["stage1_provisional"] = screening.run_stage1(conn, llm, sp.species_id, sp.accepted_name, screen_limit,
                                                            beat=log.beat)
        log.event(f"screened: {report['stage1_provisional']}")
        stage("extraction")
        outcomes: dict[str, int] = {}
        quality_failed = 0
        totals = {"verified": 0, "review": 0, "quarantined": 0, "extracts": 0}
        for pub in pending_extraction(conn, sp.species_id, extract_limit):
            pid = pub["publication_id"]
            try:
                res = process_paper(conn, llm, sp, pub, do_quality, extraction.EXTRACT_MODEL)
            except (BudgetExceeded, LLMUnavailable, psycopg.OperationalError):
                raise
            except Exception as e:  # one bad paper must not end the run
                conn.rollback()
                error = f"{type(e).__name__}: {e}"
                record_crash(conn, pid, error)
                report["errors"].append(f"{pid}: {error}")
                log.event(error, "error", pid)
                res = {"outcome": "crashed"}
            else:
                if res.get("error"):
                    log.event(f"full text {res['outcome']}: {res['error']}", "warning", pid)
                else:
                    log.event(f"{res['outcome']}: {res.get('verified', 0)} verified, {res.get('review', 0)} to review, "
                              f"{res.get('quarantined', 0)} quarantined", "info", pid)
                if res.get("quality_failed"):
                    log.event("quality rating failed; retried on a later run", "warning", pid)
            outcomes[res["outcome"]] = outcomes.get(res["outcome"], 0) + 1
            quality_failed += res.get("quality_failed", 0)
            for k in totals:
                totals[k] += res.get(k, 0)
        report["stage2_outcomes"] = outcomes
        report["quality_ratings_failed"] = quality_failed
        report["extracts_created"] = totals["extracts"]
        report["measurements_verified_by_quote_check"] = totals["verified"]
        report["measurements_needing_review"] = totals["review"]
        report["measurements_quarantined"] = totals["quarantined"]
        report["new_measurements_total"] = fetch_all(conn, "SELECT count(*) n FROM measurements")[0]["n"] - meas_before
        stage("quality retries")
        if do_quality:  # last, so retries never take budget from new papers
            retried = 0
            for st in pending_quality(conn, sp.species_id, QUALITY_RETRY_LIMIT):
                text = fulltext.retrieve(st)["text"]
                if text and store_quality(conn, llm, st["study_id"], text, extraction.EXTRACT_MODEL):
                    retried += 1
                conn.commit()
            report["quality_ratings_recovered"] = retried
    except BudgetExceeded as e:
        conn.rollback()
        report["errors"].append(str(e))
        log.event(str(e), "warning")
        report["stopped_early"] = "LLM call budget reached; checkpoint saved"
    except LLMUnavailable as e:  # finished papers are committed; the current one is retried next run
        conn.rollback()
        report["errors"].append(str(e))
        log.event(str(e), "error")
        report["stopped_early"] = "model API unavailable; checkpoint saved"

    stage("summary")
    report["llm_calls"] = llm.calls
    report["coverage_status"] = update_status(conn, sp)
    report["remaining_work"] = {
        "stage1_pending": len(screening.pending_stage1(conn, sp.species_id, 100000)),
        "fulltext_pending": len(pending_extraction(conn, sp.species_id, 100000)),
        "open_search_runs": fetch_all(conn, "SELECT count(*) n FROM search_runs WHERE species_id=%s AND NOT pagination_complete", [sp.species_id])[0]["n"],
    }
    report["next_planned_operation"] = (
        "resume search checkpoints" if report["remaining_work"]["open_search_runs"]
        else "screen remaining records" if report["remaining_work"]["stage1_pending"]
        else "retrieve and extract remaining full texts" if report["remaining_work"]["fulltext_pending"]
        else "run coverage audit"
    )


def coverage_audit(conn, sp: Species, sentinel_path: str = "config/sentinels.json") -> dict:
    """Evaluate the audit questions we can answer from recorded data; leave human ones as None."""
    sid = sp.species_id
    one = lambda sql, *a: fetch_all(conn, sql, list(a))[0]["n"]  # noqa: E731
    planned = {q["hash"] for q in build_queries(sp)}
    done = {r["query_hash"] for r in fetch_all(
        conn, "SELECT DISTINCT query_hash FROM search_runs WHERE species_id=%s AND pagination_complete AND reported_total IS NOT NULL AND reported_total = retrieved_count + failed_count AND (errors IS NULL OR errors = '')", [sid])}
    sentinels = []
    if os.path.exists(sentinel_path):
        sentinels = json.load(open(sentinel_path)).get(sid, [])
    found = {r["publication_id"] for r in fetch_all(
        conn, "SELECT publication_id FROM species_publications WHERE species_id=%s", [sid])}
    recall = (sum(s in found for s in sentinels) / len(sentinels)) if sentinels else None
    checks = {
        "all_planned_queries_run": bool(planned) and planned <= done,
        "all_result_pages_processed": one("SELECT count(*) n FROM search_runs WHERE species_id=%s AND NOT pagination_complete", sid) == 0 and one("SELECT count(*) n FROM search_runs WHERE species_id=%s", sid) > 0,
        "reconciled": one("SELECT count(*) n FROM search_runs WHERE species_id=%s AND (NOT pagination_complete "
                          "OR reported_total IS NULL OR reported_total <> retrieved_count + failed_count "
                          "OR (errors IS NOT NULL AND errors <> ''))", sid) == 0 and one("SELECT count(*) n FROM search_runs WHERE species_id=%s", sid) > 0,
        "deduplicated": True,  # enforced by unique keys on publications.doi / publication_id
        "all_records_screened": not screening.pending_stage1(conn, sid, 1),
        "fulltext_failures_documented": one(
            "SELECT count(*) n FROM source_documents d JOIN species_publications sp USING (publication_id) "
            "WHERE sp.species_id=%s AND d.status<>'retrieved' AND d.error IS NULL", sid) == 0,
        "references_and_citing_checked": None,       # needs citation expansion run; not implemented as automatic
        "supplementary_data_examined": None,         # human
        "sentinels_recovered": (recall == 1.0) if recall is not None else None,
        "filters_documented": True,
        "language_and_coverage_limits_documented": None,  # human
    }
    status = "Coverage audit pending"
    notes = "Human sign-off required for null checks before marking complete."
    conn.execute(
        "INSERT INTO coverage_audits(species_id,status,checks,sentinel_recall,notes) VALUES (%s,%s,%s,%s,%s)",
        [sid, status, json.dumps(checks), recall, notes])
    conn.commit()
    return {"checks": checks, "sentinel_recall": recall, "status": status}

"""Every run must leave a truthful record, however it ends."""
import psycopg
import pytest

from src import fulltext, pipeline, sheets_sync
from src.database import apply_migrations, fetch_all
from tests.conftest import ROOT
from tests.fakes import DOC, FakeLLM, FakeOpenAlex, extraction_payload, make_work
from tests.test_e2e import FakeWB

SP = "SP_CURCUMA_LONGA"


@pytest.fixture()
def text(monkeypatch):
    monkeypatch.setattr(fulltext, "retrieve", lambda pub: {
        "publication_id": pub["publication_id"], "status": "retrieved", "source_url": "u",
        "version_source": "publishedVersion", "content_sha256": "x", "n_chars": len(DOC), "error": None, "text": DOC})


def scan(conn, registry, n=3, llm=None, wb=None):
    return pipeline.run_scan(conn, FakeOpenAlex([make_work(i) for i in range(n)]), llm or FakeLLM(extraction_payload()),
                             registry, SP, page_budget=100, sheets_wb=wb)


def rows(conn, sql="SELECT * FROM execution_log ORDER BY exec_id"):
    return fetch_all(conn, sql)


def test_clean_run_is_completed_with_events(seeded, registry, text):
    scan(seeded, registry)
    r = rows(seeded)[0]
    assert r["status"] == "completed" and r["started_at"] < r["finished_at"] and r["errors"] is None
    ev = rows(seeded, "SELECT * FROM run_events ORDER BY event_id")
    assert [e["stage"] for e in ev if e["message"] == "started"] == ["search", "screening", "extraction", "quality retries", "summary"]
    assert {e["ref_id"] for e in ev if e["ref_id"]} == {"W1000", "W1001", "W1002"}
    assert len({e["at"] for e in ev}) == len(ev)


@pytest.mark.parametrize("exc,status", [(KeyboardInterrupt(), "cancelled"), (psycopg.errors.QueryCanceled("statement timeout"), "failed")])
def test_abort_is_recorded_with_its_stage(seeded, registry, text, monkeypatch, exc, status):
    def boom(*a, **k): raise exc
    monkeypatch.setattr(pipeline.screening, "run_stage1", boom)
    wb = FakeWB()
    with pytest.raises(type(exc)):
        scan(seeded, registry, wb=wb)
    r = rows(seeded)[0]
    assert r["status"] == status and r["stage"] == "screening" and "screening" in r["errors"] and r["finished_at"]
    grid = wb.tabs["DB_Run_Log"].written[0][1]
    assert dict(zip(grid[0], grid[1]))["status"] == status


def test_real_statement_timeout_is_recorded(seeded, registry, text, monkeypatch):
    def slow(conn, *a, **k):
        conn.execute("SET LOCAL statement_timeout=50")
        conn.execute("SELECT pg_sleep(2)")
    monkeypatch.setattr(pipeline.screening, "run_stage1", slow)
    with pytest.raises(psycopg.errors.QueryCanceled):
        scan(seeded, registry)
    assert "QueryCanceled" in rows(seeded)[0]["errors"]


def test_killed_run_is_marked_died_by_the_next_one(seeded, registry, text):
    seeded.execute("INSERT INTO execution_log(status, stage, heartbeat_at) VALUES ('running','search', now()-interval '1 day'),"
                   "('running','search', now())")
    seeded.commit()
    shown = fetch_all(seeded, sheets_sync.QUERIES["DB_Run_Log"])
    assert [s["status"] for s in shown] == ["running", "died"]
    scan(seeded, registry)
    assert [r["status"] for r in rows(seeded)] == ["died", "running", "completed"]
    assert "search" in rows(seeded)[0]["errors"]


def test_one_bad_paper_does_not_end_the_run_or_block_the_next(seeded, registry, text, monkeypatch):
    real = pipeline.extraction.store_extraction

    def flaky(conn, study_id, *a, **k):
        if study_id == "S_W1000":
            raise ValueError("odd table")
        return real(conn, study_id, *a, **k)
    monkeypatch.setattr(pipeline.extraction, "store_extraction", flaky)
    r = scan(seeded, registry)
    assert r["stage2_outcomes"] == {"crashed": 1, "include": 2}
    assert rows(seeded)[0]["status"] == "completed_with_errors"
    e = rows(seeded, "SELECT * FROM run_events WHERE level='error'")
    assert len(e) == 1 and e[0]["ref_id"] == "W1000" and "odd table" in e[0]["message"]
    assert "stage2_outcomes" in r and not fetch_all(seeded, "SELECT 1 FROM studies WHERE study_id='S_W1000'")
    assert scan(seeded, registry)["stage2_outcomes"] == {}


def test_failed_download_waits_again_after_a_retry(seeded, registry, monkeypatch):
    monkeypatch.setattr(fulltext, "retrieve", lambda pub: {
        "publication_id": pub["publication_id"], "status": "failed", "source_url": None, "version_source": None,
        "content_sha256": None, "n_chars": None, "error": "HTTP 403", "text": None})
    scan(seeded, registry, n=1)
    seeded.execute("UPDATE source_documents SET retrieved_at=now()-interval '8 days'")
    seeded.commit()
    assert scan(seeded, registry, n=1)["stage2_outcomes"] == {"failed": 1}
    assert scan(seeded, registry, n=1)["stage2_outcomes"] == {}
    assert len(rows(seeded, "SELECT 1 FROM run_events WHERE level='warning' AND position('HTTP 403' in message) > 0")) == 2


def test_sheet_failure_is_recorded(seeded, registry, text, monkeypatch):
    def boom(*a): raise RuntimeError("quota")
    monkeypatch.setattr(sheets_sync, "sync_out", boom)
    r = scan(seeded, registry, wb=FakeWB())
    assert "quota" in r["errors"][0] and rows(seeded)[0]["status"] == "completed_with_errors"


def test_every_tab_has_timestamps_and_old_rows_stay_blank(seeded, registry, text):
    wb = FakeWB()
    scan(seeded, registry, wb=wb)
    for tab, sql in sheets_sync.QUERIES.items():
        head = list(fetch_all(seeded, sql)[0])
        assert any(h.endswith("_pt") for h in head), tab
        assert not any(h.endswith("_at") for h in head), tab
    seeded.execute("ALTER TABLE measurements DROP COLUMN created_at")
    apply_migrations(seeded, ROOT / "migrations")
    assert {m["created_at_pt"] for m in fetch_all(seeded, sheets_sync.QUERIES["DB_Measurements"])} == {None}
    head = wb.tabs["DB_Run_Log"].written[0][1]
    assert dict(zip(head[0], head[1]))["status"] == "completed"


def test_cancel_button_signal_closes_the_run(seeded):
    """Real process, real SIGTERM, in the middle of a slow database query."""
    import os, signal, subprocess, sys, time
    code = (
        "import sys, main; from src import pipeline, openalex_search\n"
        "pipeline.run_searches = lambda conn, *a: conn.execute('SELECT pg_sleep(30)')\n"
        "sys.exit(main.main(['scan', '--species', 'SP_CURCUMA_LONGA', '--no-sheets']))")
    env = {**os.environ, "DATABASE_URL": os.environ["TEST_DATABASE_URL"], "OPENALEX_API_KEY": "x"}
    p = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    for _ in range(100):
        time.sleep(0.1)
        seeded.rollback()
        if fetch_all(seeded, "SELECT 1 FROM execution_log WHERE stage='search'"):
            break
    time.sleep(0.5)
    p.send_signal(signal.SIGTERM)
    out = p.communicate(timeout=7)[0].decode()
    seeded.rollback()
    r = rows(seeded)[0]
    assert r["status"] == "cancelled" and "search" in r["errors"], out

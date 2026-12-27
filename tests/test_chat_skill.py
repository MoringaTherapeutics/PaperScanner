"""The chat version must apply the same checks as the pipeline, and its SQL must work on the real schema."""
import json
import re
import subprocess
import sys

import pytest

from chat.build_skill import build
from src.database import fetch_all
from tests.fakes import DOC, extraction_payload

SP = "SP_CURCUMA_LONGA"


@pytest.fixture(scope="module")
def skill(tmp_path_factory):
    return build(tmp_path_factory.mktemp("s") / "paper-scan.skill")


@pytest.fixture()
def run(skill, tmp_path):
    def _run(*args, data=None, ok=True):
        args = [str(a) for a in args]
        if data is not None:
            f = tmp_path / "in.json"
            f.write_text(json.dumps(data))
            args.append(str(f))
        r = subprocess.run([sys.executable, "-I", str(skill / "scripts/scan.py"), *args], capture_output=True, text=True)
        assert (r.returncode == 0) is ok, r.stderr
        return r.stdout
    return _run


def test_uses_no_api_key_or_database_connection(skill):
    code = (skill / "scripts/scan.py").read_text()
    assert "anthropic" not in code.lower() and "psycopg" not in code and "environ" not in code


def test_whole_run_on_the_real_schema(seeded, run, tmp_path):
    db = seeded
    cur = db.cursor()
    cur.execute(run("start", "--species", SP))
    while cur.nextset():
        pass
    db.commit()  # the connector runs each call in its own transaction
    db.autocommit = True
    eid = fetch_all(db, "SELECT max(exec_id) n FROM execution_log")[0]["n"]
    papers = [{"publication_id": f"W{i}", "doi": f"10.1/{i}", "pmcid": f"PMC{i}", "title": f"It's paper {i}", "year": 2020,
               "abstract": "composition"} for i in (1, 2, 3)]
    db.execute(run("add", "--species", SP, "--exec", eid, "--query", "turmeric", data=papers))
    db.execute(run("add", "--species", SP, "--exec", eid, "--query", "again", data=papers))
    assert len(fetch_all(db, run("queue", "screen", "--species", SP))) == 3
    db.execute(run("screen", "--species", SP, "--exec", eid, data=[
        {"publication_id": "W1", "decision": "likely_eligible", "reason": "it's original"},
        {"publication_id": "W2", "decision": "uncertain", "reason": "no abstract"},
        {"publication_id": "W3", "decision": "likely_ineligible", "reason": "review"}]))
    ready = fetch_all(db, run("queue", "read", "--species", SP))
    assert [r["publication_id"] for r in ready] == ["W1", "W2"] and ready[0]["pmcid"] == "PMC1"
    txt = tmp_path / "ft.json"
    txt.write_text(json.dumps({"articles": [{"identifiers": {"pmcid": "PMC1"}, "full_text": DOC},
                                            {"identifiers": {"pmcid": "PMC9"}, "full_text": "other"}]}))
    sql = run("paper", "--species", SP, "--exec", eid, "--pub", "W1", "--title", "It's", "--text", txt, "--pmcid", "1",
              data=extraction_payload())
    for _ in range(2):  # running it twice changes nothing
        db.execute(sql)
    assert fetch_all(db, "SELECT count(*) n FROM measurements")[0]["n"] == 3
    assert fetch_all(db, "SELECT count(*) n FROM quarantine")[0]["n"] == 1  # the made-up tannin value
    assert {r["flag_polyphenols"] for r in fetch_all(db, "SELECT flag_polyphenols FROM extracts")} == {"Y"}
    assert fetch_all(db, "SELECT verification_status v FROM studies")[0]["v"] == "Y"
    db.execute(run("error", "--exec", eid, "--pub", "W2", "--park", "--message", "no full text"))
    assert fetch_all(db, run("queue", "read", "--species", SP)) == []
    done = fetch_all(db, run("finish", "--exec", eid, "--status", "completed_with_errors"))[0]
    assert done["errors"] == "W2: no full text" and done["finished_at"] > done["started_at"]
    assert done["report"]["species_processed"] == "Curcuma longa" and done["report"]["llm_calls"] == 0
    rows = fetch_all(db, run("report", "--exec", eid))
    assert len(rows) == 3 and all(r["created_at_pt"] for r in rows)


def test_same_verdicts_as_the_pipeline(seeded, run, tmp_path):
    from src import extraction
    seeded.execute("INSERT INTO publications(publication_id, title) VALUES ('W1','t')")
    seeded.execute("INSERT INTO studies(study_id, publication_id) VALUES ('S_W1','W1')")
    extraction.store_extraction(seeded, "S_W1", SP, extraction_payload(), DOC, "claude-chat")
    want = fetch_all(seeded, "SELECT * FROM measurements ORDER BY 1")
    seeded.execute("DELETE FROM measurements; DELETE FROM extracts; DELETE FROM quarantine")
    seeded.execute("INSERT INTO execution_log(status) VALUES ('running')")
    txt = tmp_path / "t.txt"; txt.write_text(DOC)
    seeded.execute(run("paper", "--species", SP, "--exec", 1, "--pub", "W1", "--title", "t", "--text", txt, data=extraction_payload()))
    got = fetch_all(seeded, "SELECT * FROM measurements ORDER BY 1")
    drop = {"created_at"}
    assert [{k: v for k, v in r.items() if k not in drop} for r in got] == [{k: v for k, v in r.items() if k not in drop} for r in want]


def test_altered_payload_saves_nothing(seeded, run):
    import psycopg
    seeded.execute("INSERT INTO publications(publication_id, title) VALUES ('W1','t')")
    seeded.execute("INSERT INTO execution_log(status) VALUES ('running')")
    seeded.commit()
    sql = run("screen", "--species", SP, "--exec", 1, data=[{"publication_id": "W1", "decision": "uncertain", "reason": "dose 12.4"}])
    with pytest.raises(psycopg.errors.RaiseException, match="nothing saved"):
        seeded.execute(sql.replace("12.4", "12.5"))
    seeded.rollback()
    assert fetch_all(seeded, "SELECT 1 FROM screening") == []


def test_cells_escapes_quotes(run):
    assert run("cells", data=[["a", 'b"c', 1.5], ["d", None, 2]]).strip() == '={"a","b""c",1.5;"d","",2}'

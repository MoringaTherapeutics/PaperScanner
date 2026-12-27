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
QUOTE = "extracted with water, or with 50% ethanol"


def protocol_section(**over):
    steps = [{"id": i, "credit": "none", "note": "not reported"} for i in (1, 4, 5, 11, 13, 21, 23, 25, 30, 31, 33)]
    p = {"steps": steps + [{"id": 10, "credit": "partial", "quote": QUOTE}], "pitfalls": "Basis not stated.",
         "pitfall_intensity": 3, "techniques_used": "Folin-Ciocalteu", "protocol_endpoints": ["C. Extraction design"],
         "protocol_title": ["P1 - Species Chemical Fingerprint"], "protocol_details": "Role: x. Pitfall: y.",
         "study_architecture": "Tier 1", "steps_rationale": "two solvents compared."}
    return {**p, **over}


def payload(**over):
    return {**extraction_payload(), "protocol_score": protocol_section(**over)}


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
              data=payload())
    for _ in range(2):  # running it twice changes nothing
        db.execute(sql)
    assert fetch_all(db, "SELECT count(*) n FROM measurements")[0]["n"] == 3
    assert fetch_all(db, "SELECT count(*) n FROM quarantine")[0]["n"] == 1  # the made-up tannin value
    assert {r["flag_polyphenols"] for r in fetch_all(db, "SELECT flag_polyphenols FROM extracts")} == {"Y"}
    assert fetch_all(db, "SELECT verification_status v FROM studies")[0]["v"] == "Y"
    sc = fetch_all(db, run("scores", "--exec", eid))
    assert len(sc) == 1 and float(sc[0]["steps_score"]) == 0.4 and float(sc[0]["protocol_strength"]) == 0.2 and sc[0]["scored_at_pt"]
    assert sc[0]["protocol_score_rationale"].startswith("0.2: steps score 0.4 x 0.5 for pitfall intensity 3.")
    assert len(fetch_all(db, "SELECT 1 FROM protocol_steps WHERE quote IS NOT NULL")) == 1
    assert len(fetch_all(db, "SELECT 1 FROM protocol_steps")) == 12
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
    seeded.execute(run("paper", "--species", SP, "--exec", 1, "--pub", "W1", "--title", "t", "--text", txt, data=payload()))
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


HAND = {  # scores given by hand in the sheet: 12 credits in rubric order, steps score, intensity, strength
    "BS001": ("0f p 0 0 0 0 0 f p p 0", 2.8, 1, 2.5), "GI001": ("0f f p 0 0 0 p f f 0 0", 4.2, 3, 2.1),
    "GI004": ("0p f - - 0 0 0 p 0 p 0", 2.4, 3, 1.2), "TU003": ("00 p 0 0 p p f p 0 p 0", 2.9, 3, 1.5),
    "BL003": ("0f f 0 0 0 p 0 f f p 0", 4.1, 2, 3.1), "OK003": ("fp p 0 p 0 p p p 0 p 0", 3.8, 2, 2.9),
    "WM003": ("0f p 0 p 0 p 0 f f p 0", 4.0, 2, 3.0), "BM003": ("0f p 0 0 0 0 0 p f p 0", 2.8, 3, 1.4),
}


@pytest.fixture(scope="module")
def protocol(skill):
    import importlib.util
    spec = importlib.util.spec_from_file_location("protocol", skill / "scripts/protocol.py")
    m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
    return m


@pytest.mark.parametrize("study", HAND)
def test_code_reproduces_the_scores_already_in_the_sheet(protocol, study):
    codes, score, level, final = HAND[study]
    names = {"f": "full", "p": "partial", "0": "none", "-": "na"}
    credits = dict(zip(protocol.STEPS, (names[c] for c in codes.replace(" ", ""))))
    assert len(credits) == 12
    s = protocol.steps_score(credits)
    assert (float(s), float(protocol.strength(s, level))) == (score, final)


def _step(i, **kw):
    p = protocol_section()
    p["steps"] = [{**s, **kw} if s["id"] == i else s for s in p["steps"]]
    return p["steps"]


@pytest.mark.parametrize("over,why", [
    ({"steps": _step(1, credit="full", quote="voucher no. 12345 deposited")}, "step 1: quote not found"),
    ({"steps": _step(1, credit="full", quote="")}, "step 1: full credit needs a quote"),
    ({"steps": _step(33, credit="na")}, "step 33: always applies"),
    ({"steps": _step(4, note="")}, "step 4: say in 'note'"),
    ({"steps": protocol_section()["steps"][1:]}, "steps not scored: [1]"),
    ({"pitfall_intensity": 1}, "must be 3"), ({"pitfalls": ""}, "need them listed"),
    ({"protocol_title": ["P9 - Made up"]}, "protocol_title must be"),
])
def test_unsupported_scores_are_refused(skill, tmp_path, over, why):
    txt = tmp_path / "t.txt"; txt.write_text(DOC)
    f = tmp_path / "in.json"; f.write_text(json.dumps(payload(**over)))
    r = subprocess.run([sys.executable, "-I", str(skill / "scripts/scan.py"), "paper", "--species", SP, "--exec", "1", "--pub", "W1",
                        "--title", "t", "--text", str(txt), str(f)], capture_output=True, text=True)
    assert r.returncode != 0 and r.stdout == "" and why in r.stderr, r.stderr


def test_paper_without_values_needs_no_score(run, tmp_path):
    txt = tmp_path / "t.txt"; txt.write_text(DOC)
    out = run("paper", "--species", SP, "--exec", 1, "--pub", "W1", "--title", "t", "--text", txt,
              data={"eligible": False, "reason": "review", "extracts": []})
    assert "protocol_scores" not in out and '"exclude"' in out

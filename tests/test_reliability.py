"""Regression tests for faults found in the first live runs (Oct-Nov 2026)."""
import json
import pytest

from src import extraction as ex, fulltext, pipeline, quality, screening
from src.database import apply_migrations, fetch_all
from src.llm import LLM, LLMUnavailable
from tests.conftest import ROOT
from tests.fakes import DOC, FakeLLM, FakeOpenAlex, extraction_payload, make_work

SP = "SP_CURCUMA_LONGA"


@pytest.mark.parametrize("raw,expected", [
    ("2,525 \u00b1 31", 2525.0), ("42,663,365.1", 42663365.1), ("3,361,958,577.3", 3361958577.3),
    ("1,234.5", 1234.5), ("12,4", 12.4), ("0,125", 0.125), ("3,14", 3.14), ("1234", 1234.0), ("7.737", 7.737),
])
def test_commas(raw, expected):
    assert ex.to_float(raw) == expected


@pytest.mark.parametrize("value,verdict", [("2,525", "review"), ("2,525 \u00b1 31", "review"),
                                           ("2,525.5", "verified"), ("25,5", "verified")])
def test_ambiguous_comma_is_never_auto_verified(value, verdict):
    doc = ex.normalize(f"Potassium (mg/100 g) {value} end")
    m = {"value_original": value, "source_quote": f"Potassium (mg/100 g) {value}", "unit": "mg/100 g", "basis": "dry",
         "method": "ICP-OES", "locator": "Table 1"}
    assert ex.judge_measurement(m, doc)[0] == verdict


@pytest.mark.parametrize("raw", ["3071761", "PMC3071761", "pmc3071761"])
def test_pmcid_prefix(raw):
    assert fulltext.candidate_urls([], raw)[0]["url"].endswith("/PMC3071761/fullTextXML")


def test_bad_pmcid_is_skipped():
    assert fulltext.candidate_urls([], "") == [] and fulltext.candidate_urls([], "n/a") == []


def test_api_failure_and_missing_key_become_llm_unavailable(monkeypatch):
    import anthropic

    class Boom:
        class messages:
            @staticmethod
            def create(**k): raise anthropic.AnthropicError("credit balance is too low")

    with pytest.raises(LLMUnavailable, match="credit balance"):
        LLM(client=Boom()).ask("s", "u", "m")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    with pytest.raises(LLMUnavailable, match="not set"):
        LLM().ask("s", "u", "m")


class Replies:
    def __init__(self, *r): self.r, self.calls = list(r), 0
    def ask(self, *a, **k): self.calls += 1; return self.r.pop(0)


GOOD = json.dumps({"domains": [{"domain": d, "rating": "low concern", "evidence": "stated"} for d in quality.DOMAINS]})


def test_quality_retries_then_reports_failure_instead_of_inventing_ratings():
    cut = GOOD[:200]
    assert len(quality.assess(Replies(cut, GOOD), "t", "m")) == 15
    assert quality.assess(Replies(cut, cut), "t", "m") == []


# ---- database-backed ---------------------------------------------------------------------------
@pytest.fixture()
def text(monkeypatch):
    monkeypatch.setattr(fulltext, "retrieve", lambda pub: {
        "publication_id": pub["publication_id"], "status": "retrieved", "source_url": "u",
        "version_source": "publishedVersion", "content_sha256": "x", "n_chars": len(DOC), "error": None, "text": DOC})


class DiesAfter(FakeLLM):
    def ask(self, *a, **k):
        if self.calls >= 3:
            raise LLMUnavailable("model API call failed: credit")
        return super().ask(*a, **k)


def test_model_outage_is_logged_and_the_next_run_finishes(seeded, registry, text):
    works = [make_work(i) for i in range(4)]
    r = pipeline.run_scan(seeded, FakeOpenAlex(works), DiesAfter(extraction_payload()), registry, SP, page_budget=100)
    assert "model API unavailable" in r["stopped_early"]
    log = fetch_all(seeded, "SELECT errors FROM execution_log")
    assert len(log) == 1 and "credit" in log[0]["errors"]
    r2 = pipeline.run_scan(seeded, FakeOpenAlex(works), FakeLLM(extraction_payload()), registry, SP, page_budget=100)
    assert not r2["errors"] and r2["stage2_outcomes"] == {"include": 4}


def test_unrated_studies_are_rated_on_a_later_run(seeded, registry, text):
    works = [make_work(i) for i in range(4)]
    pipeline.run_scan(seeded, FakeOpenAlex(works), FakeLLM(extraction_payload()), registry, SP, page_budget=100)
    seeded.execute("UPDATE quality_assessments SET rating='insufficient information', evidence='not assessed'")
    seeded.commit()
    r = pipeline.run_scan(seeded, FakeOpenAlex(works), FakeLLM(extraction_payload()), registry, SP, page_budget=100)
    assert r["quality_ratings_recovered"] == 3 and len(pipeline.pending_quality(seeded, SP, 10)) == 1


def test_screening_order_is_best_rank_first(seeded, registry):
    pipeline.run_searches(seeded, FakeOpenAlex([make_work(i) for i in (5, 2, 8)]), registry[0], 100)
    assert [p["publication_id"] for p in screening.pending_stage1(seeded, SP, 10)] == ["W1005", "W1002", "W1008"]


def test_migration_repairs_only_unmistakable_thousands(seeded, registry, text):
    pipeline.run_scan(seeded, FakeOpenAlex([make_work(1)]), FakeLLM(extraction_payload()), registry, SP, page_budget=100)
    ids = [r["measurement_id"] for r in fetch_all(seeded, "SELECT measurement_id FROM measurements ORDER BY 1")]
    for mid, raw, num in zip(ids, ["42,663,365.1", "2,525", "12,4"], [42.663, 2.525, 12.4]):
        seeded.execute("UPDATE measurements SET value_original=%s, value_numeric=%s WHERE measurement_id=%s", [raw, num, mid])
    for _ in range(2):
        apply_migrations(seeded, ROOT / "migrations")
    got = {r["value_original"]: r["value_numeric"] for r in fetch_all(seeded, "SELECT * FROM measurements")}
    assert got["42,663,365.1"] == 42663365.1 and got["2,525"] == 2.525 and got["12,4"] == 12.4


def test_extract_and_quarantine_tabs_link_to_the_paper(seeded, registry, text):
    from src.sheets_sync import QUERIES

    pipeline.run_scan(seeded, FakeOpenAlex([make_work(1), make_work(2)]), FakeLLM(extraction_payload()), registry, SP, page_budget=100)
    seeded.execute("UPDATE publications SET doi=NULL WHERE publication_id='W1002'")
    seeded.execute("UPDATE source_documents SET source_url=NULL WHERE publication_id='W1002'")
    seeded.execute("INSERT INTO quarantine(kind, ref_id, payload, reasons) VALUES ('legacy_value','TU001','{}','{x}')")
    ext = {r["study_id"]: r["paper_link"] for r in fetch_all(seeded, QUERIES["DB_Extracts"])}
    assert ext == {"S_W1001": "https://doi.org/10.1000/test.1", "S_W1002": "https://openalex.org/W1002"}
    q = {r["ref_id"]: r["paper_link"] for r in fetch_all(seeded, QUERIES["DB_Quarantine"])}
    assert q["TU001"] == "No confirmed paper" and q["S_W1001"].startswith("https://doi.org/")
    assert len(fetch_all(seeded, QUERIES["DB_Extracts"])) == 4

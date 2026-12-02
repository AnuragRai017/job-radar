from __future__ import annotations

import asyncio
from types import SimpleNamespace

from app.apply import llm_answers
from app.apply.llm_answers import clean_answer, draft_answer
from app.apply.profile import ApplicantProfile
from app.config import settings
from app.fit.openrouter import FIT_CRITERIA, build_payload, parse_fit_score
from app.fit.resume import build_profile
from app.fit.scoring import FitScorer, heuristic_fit
from app.models import Job

RESUME_TEXT = """\
ANURAG RAI
Data & Platform Engineer with 4+ years of experience building ETL pipelines,
analytics platforms, and LLM automation.
Languages: Python, SQL, TypeScript
Data: ETL, BigQuery, Data Pipelines
Cloud: GCP, GitHub Actions
"""


def _profile() -> ApplicantProfile:
    return ApplicantProfile(
        first_name="Anurag",
        last_name="Rai",
        email="raianu.work@gmail.com",
        phone="9651339863",
        country="India",
        location="Bengaluru, Karnataka, India",
        linkedin="https://www.linkedin.com/in/example",
        resume_path="data/Anurag_Rai_Resume.pdf",
        years_experience=5,
        tech_stack="Python, SQL, TypeScript, BigQuery, GCP",
    )


def test_build_payload_asks_one_score_question() -> None:
    payload = build_payload(
        resume_text="RESUME TEXT", job_text="JOB TEXT", model="liquid/d1.2"
    )
    assert payload["model"] == "liquid/d1.2"
    assert "RESUME TEXT" in payload["state"]
    assert "JOB TEXT" in payload["state"]
    question = payload["questions"]["fit_score"]
    assert question["type"] == "score"
    assert question["criteria"] == list(FIT_CRITERIA)
    assert len(FIT_CRITERIA) == 10  # API allows at most 10 levels


def test_parse_fit_score_maps_levels_to_hundred() -> None:
    def answer(raw: float) -> int | None:
        return parse_fit_score({"answers": {"fit_score": {"type": "score", "score": raw}}})

    assert answer(0.0) == 0
    assert answer(4.5) == 50
    assert answer(9.0) == 100
    assert answer(12.5) == 100  # clamped
    assert answer(-3.0) == 0  # clamped


def test_parse_fit_score_fails_closed() -> None:
    assert parse_fit_score(None) is None
    assert parse_fit_score({}) is None
    assert parse_fit_score({"answers": {}}) is None
    assert (
        parse_fit_score({"answers": {"fit_score": {"type": "refusal"}}}) is None
    )
    assert (
        parse_fit_score({"answers": {"fit_score": {"type": "noul", "noul": 0.9}}})
        is None
    )
    assert (
        parse_fit_score({"answers": {"fit_score": {"type": "score", "score": "high"}}})
        is None
    )


def test_decisions_fit_requires_api_key() -> None:
    from app.fit.openrouter import decisions_fit

    result = asyncio.run(
        decisions_fit(resume_text="r", job_text="j", model="liquid/d1.2", api_key="")
    )
    assert result is None


def test_draft_answer_gates_below_threshold(monkeypatch) -> None:
    def _fail_post(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("network must not be called when gated")

    monkeypatch.setattr(llm_answers, "curl_requests", SimpleNamespace(post=_fail_post))
    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(settings, "apply_llm_enabled", True)
    monkeypatch.setattr(settings, "apply_llm_min_fit", 60)

    profile = _profile()
    assert draft_answer("Q?", profile=profile, company="X", title="Y", fit_score=None) is None
    assert draft_answer("Q?", profile=profile, company="X", title="Y", fit_score=59) is None
    monkeypatch.setattr(settings, "apply_llm_enabled", False)
    assert draft_answer("Q?", profile=profile, company="X", title="Y", fit_score=80) is None
    monkeypatch.setattr(settings, "apply_llm_enabled", True)
    monkeypatch.setattr(settings, "openrouter_api_key", "")
    assert draft_answer("Q?", profile=profile, company="X", title="Y", fit_score=80) is None


def test_draft_answer_calls_llm_for_high_fit(monkeypatch) -> None:
    captured: dict = {}

    class _Response:
        status_code = 200

        @staticmethod
        def json() -> dict:
            return {
                "choices": [
                    {"message": {"content": "I am based in Bengaluru and open to relocating."}}
                ]
            }

    def _post(url, **kwargs):  # noqa: ANN001, ANN003
        captured["url"] = url
        captured.update(kwargs)
        return _Response()

    monkeypatch.setattr(llm_answers, "curl_requests", SimpleNamespace(post=_post))
    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(settings, "apply_llm_enabled", True)
    monkeypatch.setattr(settings, "apply_llm_min_fit", 60)
    monkeypatch.setattr(settings, "apply_llm_model", "baidu/ernie-5.5-flash-preview:free")

    answer = draft_answer(
        "Where are you based?",
        profile=_profile(),
        company="Acme",
        title="Data Engineer",
        fit_score=72,
    )
    assert answer == "I am based in Bengaluru and open to relocating."
    assert captured["url"].endswith("/api/v1/chat/completions")
    assert captured["json"]["model"] == "baidu/ernie-5.5-flash-preview:free"
    assert captured["headers"]["Authorization"] == "Bearer test-key"


def test_clean_answer_normalises_model_output() -> None:
    assert clean_answer("```\nHello there\n```") == "Hello there"
    assert clean_answer("- First point\n- second") == "First point - second"
    assert clean_answer("UNKNOWN") is None
    assert clean_answer("N/A.") is None
    assert clean_answer("") is None
    assert clean_answer(None) is None
    long = "word " * 300
    cleaned = clean_answer(long)
    assert cleaned is not None and len(cleaned) <= 600


def test_decisions_fit_assessment_blends_and_records_method(monkeypatch) -> None:
    async def _fake_decisions_fit(**kwargs):  # noqa: ANN003
        assert kwargs["model"] == "liquid/d1.2"
        assert kwargs["api_key"] == "test-key"
        return 80

    monkeypatch.setattr("app.fit.scoring.decisions_fit", _fake_decisions_fit)
    monkeypatch.setattr(settings, "fit_provider", "openrouter")
    monkeypatch.setattr(settings, "openrouter_api_key", "test-key")
    monkeypatch.setattr(settings, "fit_llm_enabled", True)

    profile = build_profile(RESUME_TEXT)
    job = Job(
        source="test",
        company="Acme",
        external_id="data-1",
        title="Data Platform Engineer",
        location="Bengaluru, India",
        description_html="<p>Python SQL BigQuery</p>",
        description_text="Python SQL BigQuery ETL pipelines on GCP",
        apply_url="https://example.com/data-1",
    )
    heuristic = heuristic_fit(
        job_id=job.id or 1,
        company=job.company,
        title=job.title,
        location=job.location or "",
        description=job.description_text or "",
        profile=profile,
    )
    scorer = FitScorer(max_jobs=5)
    assert scorer.model == "liquid/d1.2"
    assessment = asyncio.run(scorer._decisions_fit(job, profile, heuristic))

    assert assessment is not None
    assert assessment.method == "decisions"
    assert assessment.model == "liquid/d1.2"
    expected = max(0, min(100, round(0.75 * 80 + 0.25 * heuristic.score)))
    assert assessment.score == expected
    assert assessment.reasons == heuristic.reasons

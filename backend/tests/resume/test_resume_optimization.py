from __future__ import annotations

from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.database import session_local
from app.agent_runtime import ModelTurn
from app.main import app
from app.features.jobs.model import Job
from app.features.resumes.repository import ResumeRepository

client = TestClient(app)


class _FakeOptimizationProvider:
    name = "gemma4"
    model = "gemma4:26b"

    async def _generate_text(self, prompt: str, **kwargs) -> str:
        if "quality gate" in prompt.lower():
            return '{"p0_blockers":[],"coverage_matrix":[{"capability":"RAG","resume_evidence":"InternAgent 项目使用 Qdrant 和 RAG","status":"covered"}]}'
        return (
            "{"
            '"input_health":{"status":"complete","assumptions":[],"gaps":[]},'
            '"target_profile":{"title":"AI Agent 工程师实习生","company":"青程科技","core_capabilities":["Python","RAG","Qdrant"],"confidence":0.91},'
            '"experience_mapping":[{"resume_item":"InternAgent","target_capability":"RAG 工程化","evidence_level":"strong","risk_flags":[]}],'
            '"rewrite_suggestions":[{"section":"projects","original_bullet":"InternAgent 项目","optimized_bullet":"基于 FastAPI、Qdrant 和 RAG 构建求职 Agent 闭环，负责检索与评测链路。","rationale":"把真实项目翻译成目标岗位语言","confidence":0.88,"risk_level":"low"}],'
            '"quality_gate":{"p0_blockers":[],"coverage_matrix":[{"capability":"RAG","resume_evidence":"InternAgent 项目使用 Qdrant 和 RAG","status":"covered"}]},'
            '"interview_handoff":{"likely_followups":["你如何评估 RAG 召回质量？"],"risk_talk_tracks":["如果被问到指标，说明当前是本地评测集而非生产流量。"],"bullet_deep_dive":[{"bullet":"基于 FastAPI、Qdrant 和 RAG 构建求职 Agent 闭环","skill_tag":"RAG","evidence":"简历项目中出现 FastAPI、Qdrant、RAG"}]}'
            "}"
        )

    async def complete(self, messages, **kwargs) -> ModelTurn:
        return ModelTurn(
            content=await self._generate_text(messages[-1].content, **kwargs),
            provider=self.name,
            model=self.model,
        )


class _BadOptimizationProvider:
    name = "gemma4"
    model = "gemma4:26b"

    async def _generate_text(self, prompt: str, **kwargs) -> str:
        return "not json"

    async def complete(self, messages, **kwargs) -> ModelTurn:
        return ModelTurn(
            content=await self._generate_text(messages[-1].content, **kwargs),
            provider=self.name,
            model=self.model,
        )


def _reset_data() -> None:
    with session_local() as session:
        session.execute(text("DELETE FROM resume_optimization_reports"))
        session.execute(text("DELETE FROM chat_sessions"))
        session.execute(text("DELETE FROM interview_sessions"))
        session.execute(text("DELETE FROM applications"))
        session.execute(text("DELETE FROM resumes"))
        session.execute(text("DELETE FROM jobs"))
        session.execute(text("DELETE FROM users"))
        session.commit()


def _prepare_user_resume_and_job() -> tuple[dict[str, str], str, str]:
    _reset_data()
    register_resp = client.post(
        "/api/v1/auth/register",
        json={"email": "optimize@example.com", "password": "Test1234!", "name": "Optimize User"},
    )
    register_data = register_resp.json()["data"]
    headers = {"Authorization": f"Bearer {register_data['access_token']}"}
    user_id = register_data["user_id"]

    with session_local() as session:
        session.add(
            Job(
                external_id="opt-job-001",
                source="official_company",
                title="AI Agent 工程师实习生",
                company="青程科技",
                city="北京",
                salary_range="200-300/天",
                jd_text="负责 Python、RAG、Qdrant、FastAPI 工程化和 Agent 评测体系。",
                apply_url="https://example.org/jobs/ai-agent-intern",
                is_active=True,
            )
        )
        session.commit()
        job = session.query(Job).filter(Job.external_id == "opt-job-001").one()

        resume_repo = ResumeRepository(session)
        resume = resume_repo.create(
            user_id=user_id,
            file_url="/tmp/optimize-resume.docx",
            file_name="optimize-resume.docx",
            parse_status="done",
        )
        resume_repo.mark_done(
            resume=resume,
            parsed_content={
                "summary": "做过 InternAgent 求职项目。",
                "skills": ["Python", "FastAPI", "Qdrant", "RAG"],
                "projects": [
                    {
                        "name": "InternAgent",
                        "description": "使用 FastAPI、Qdrant、RAG 和 SSE 构建求职 Agent。",
                        "impact": "完成评测和 Docker 化。",
                    }
                ],
                "experience": [],
                "education": [],
            },
            score_report={"overall_score": 82, "status": "ready"},
        )
        return headers, str(resume.id), str(job.id)


def test_resume_optimize_with_job_creates_structured_report(monkeypatch) -> None:
    monkeypatch.setattr("app.features.resumes.optimization.get_provider", lambda: _FakeOptimizationProvider())
    headers, resume_id, job_id = _prepare_user_resume_and_job()

    resp = client.post(
        f"/api/v1/resume/{resume_id}/optimize",
        headers=headers,
        json={"job_id": job_id},
    )

    assert resp.status_code == 200
    body = resp.json()
    assert body["code"] == 0
    data = body["data"]
    assert data["optimization_id"]
    assert data["input_health"]["status"] == "complete"
    assert data["target_profile"]["title"] == "AI Agent 工程师实习生"
    assert data["target_profile"]["confidence"] >= 0.8
    assert data["experience_mapping"][0]["evidence_level"] == "strong"
    assert "FastAPI" in data["rewrite_suggestions"][0]["optimized_bullet"]
    assert not data["quality_gate"]["p0_blockers"]
    assert data["interview_handoff"]["likely_followups"]
    assert data["source"] == "gemma4"
    assert data["status"] == "ready"

    latest = client.get(f"/api/v1/resume/{resume_id}/optimizations/latest", headers=headers)
    assert latest.status_code == 200
    assert latest.json()["data"]["optimization_id"] == data["optimization_id"]


def test_resume_optimize_with_target_role_marks_workable_assumptions(monkeypatch) -> None:
    monkeypatch.setattr("app.features.resumes.optimization.get_provider", lambda: _FakeOptimizationProvider())
    headers, resume_id, _job_id = _prepare_user_resume_and_job()

    resp = client.post(
        f"/api/v1/resume/{resume_id}/optimize",
        headers=headers,
        json={"target_role": "后端开发实习生"},
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["input_health"]["status"] == "workable"
    assert data["input_health"]["assumptions"]
    assert data["target_profile"]["confidence"] <= 0.7


def test_resume_optimize_rejects_unparsed_resume() -> None:
    headers, resume_id, _job_id = _prepare_user_resume_and_job()
    with session_local() as session:
        session.execute(text("UPDATE resumes SET parse_status='processing' WHERE id=:resume_id"), {"resume_id": resume_id})
        session.commit()

    resp = client.post(
        f"/api/v1/resume/{resume_id}/optimize",
        headers=headers,
        json={"target_role": "AI Agent 工程师实习生"},
    )

    assert resp.status_code == 400
    assert resp.json()["code"] == 2010


def test_resume_optimize_fallback_does_not_invent_claims(monkeypatch) -> None:
    monkeypatch.setattr("app.features.resumes.optimization.get_provider", lambda: _BadOptimizationProvider())
    headers, resume_id, job_id = _prepare_user_resume_and_job()

    resp = client.post(
        f"/api/v1/resume/{resume_id}/optimize",
        headers=headers,
        json={"job_id": job_id, "resume_already_submitted": True},
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["source"] == "fallback_rule"
    assert data["status"] == "fallback"
    assert data["resume_already_submitted"] is True
    assert data["rewrite_suggestions"] == []
    assert data["interview_handoff"]["risk_talk_tracks"]
    serialized = str(data)
    assert "清华" not in serialized
    assert "100万" not in serialized

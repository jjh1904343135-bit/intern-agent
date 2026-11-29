from __future__ import annotations

from app.core.errors import AppError

import json
from typing import Any
from uuid import uuid4

from app.agent_runtime import AgentMessage, AgentRuntime, RuntimePolicy, RuntimeRequest, SqlRuntimeTrace
from app.agent_runtime.providers.claude_provider import ClaudeProviderError
from app.agent_runtime.providers.factory import get_provider
from app.prompts import PromptRegistry
from app.features.jobs.repository import JobRepository
from app.features.resumes.optimization_repository import ResumeOptimizationRepository
from app.features.resumes.repository import ResumeRepository
from app.integrations.job_sources.discovery import extract_skills
from app.features.resumes.planner import ResumeRewritePlanner, apply_review, review_summary
from app.utils.llm_json import LLMJsonError, extract_json_object


# 改写建议条目的字段契约：schema 里不声明 items 时模型会自创字段名（before/after 等），
# 下游与评审读到的 optimized_bullet 为空（真实模型测试发现评审把 3 条全判为“内容为空”）。
REWRITE_ITEM_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "section": {"type": "string"},
        "original_bullet": {"type": "string", "description": "简历原文"},
        "optimized_bullet": {"type": "string", "description": "改写后的句子，只能使用原文中已有的事实"},
        "rationale": {"type": "string"},
        "target_requirement": {"type": "string"},
        "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
        "risk_level": {"type": "string", "enum": ["low", "medium", "high"]},
    },
    "required": ["section", "original_bullet", "optimized_bullet", "rationale"],
}


class ResumeOptimizationWorkflowError(AppError):
    """领域异常；由 app.core.errors 的全局处理器统一转成 HTTP 响应。"""


class ResumeOptimizationWorkflow:
    """Generate truthful target-role resume optimization reports."""

    def __init__(
        self,
        resume_repository: ResumeRepository,
        job_repository: JobRepository,
        optimization_repository: ResumeOptimizationRepository,
    ):
        self.resume_repository = resume_repository
        self.job_repository = job_repository
        self.optimization_repository = optimization_repository

    async def optimize(
        self,
        *,
        user_id: str,
        resume_id: str,
        job_id: str | None = None,
        raw_jd: str | None = None,
        target_role: str | None = None,
        resume_already_submitted: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        resume = self.resume_repository.get_by_id(resume_id=resume_id, user_id=user_id)
        if resume is None:
            raise ResumeOptimizationWorkflowError(status_code=404, code=2009, message="Resume not found")
        if resume.parse_status != "done" or not isinstance(resume.parsed_content, dict):
            raise ResumeOptimizationWorkflowError(status_code=400, code=2010, message="Resume must be parsed before optimization")

        job = self.job_repository.get_by_id(job_id=job_id) if job_id else None
        if job_id and job is None:
            raise ResumeOptimizationWorkflowError(status_code=404, code=3003, message="Job not found")

        cleaned_raw_jd = (raw_jd or "").strip()
        cleaned_target_role = (target_role or "").strip() or (job.title if job is not None else None)
        if not job and not cleaned_raw_jd and not cleaned_target_role:
            raise ResumeOptimizationWorkflowError(status_code=400, code=2011, message="Target job, raw JD, or target role is required")

        if not force:
            latest = self.optimization_repository.get_latest(
                user_id=user_id,
                resume_id=resume_id,
                job_id=job_id,
                target_role=cleaned_target_role,
            )
            if latest is not None:
                return self._public_payload(latest)

        input_health = self._input_health(job=job, raw_jd=cleaned_raw_jd, target_role=cleaned_target_role)
        target_profile = self._target_profile(job=job, raw_jd=cleaned_raw_jd, target_role=cleaned_target_role, input_health=input_health)
        input_snapshot = {
            "resume_id": resume_id,
            "job_id": job_id,
            "target_role": cleaned_target_role,
            "raw_jd_present": bool(cleaned_raw_jd),
            "resume_already_submitted": resume_already_submitted,
            "input_health": input_health,
            "target_profile": target_profile,
        }
        fallback = self._fallback_report(
            parsed_resume=resume.parsed_content,
            input_health=input_health,
            target_profile=target_profile,
            resume_already_submitted=resume_already_submitted,
        )

        provider = get_provider()
        source = "fallback_rule"
        status = "fallback"
        error_message = None
        report = fallback
        plan: dict[str, Any] | None = None
        review: dict[str, Any] = {}
        compact_resume = self._compact_resume(resume.parsed_content)
        target_context = self._target_context(job=job, raw_jd=cleaned_raw_jd, target_profile=target_profile)
        try:
            run_key = f"resume-optimize:{uuid4()}"
            trace = SqlRuntimeTrace(
                self.resume_repository.db,
                run_key=run_key,
                request_id=run_key,
                workflow="resume_optimize",
                assistant_type="resume_assistant",
                user_id=user_id,
                safe_metadata={"resume_id": resume_id, "job_id": job_id},
            ).start()
            planner = ResumeRewritePlanner(provider=provider, trace=trace, run_key=run_key)
            # 1) Plan: align JD requirements with resume evidence; gaps stay gaps
            plan = None if resume_already_submitted else await planner.plan(resume=compact_resume, target=target_context)
            rendered = PromptRegistry().render(
                "resume/optimization",
                {
                    "resume_json": json.dumps(compact_resume, ensure_ascii=False),
                    "target_context": json.dumps({**target_context, **({"rewrite_plan": plan} if plan else {})}, ensure_ascii=False),
                    "input_health": json.dumps(input_health, ensure_ascii=False),
                    "resume_already_submitted": str(resume_already_submitted).lower(),
                },
            )
            # 2) Execute: generate the report following the plan
            result = await AgentRuntime(provider=provider).execute(
                RuntimeRequest(
                    run_key=run_key,
                    request_id=run_key,
                    workflow="resume_optimize",
                    component="resume_optimization_task",
                    assistant_type="resume_assistant",
                    mode="model_task",
                    messages=(
                        AgentMessage(role="system", content=rendered.system),
                        AgentMessage(role="user", content=rendered.user),
                    ),
                    response_schema={
                        "type": "object",
                        "properties": {
                            "target_profile": {"type": "object"},
                            "experience_mapping": {"type": "array"},
                            "rewrite_suggestions": {"type": "array", "items": REWRITE_ITEM_SCHEMA},
                            "quality_gate": {"type": "object"},
                            "interview_handoff": {"type": "object"},
                        },
                        "required": ["target_profile", "experience_mapping", "rewrite_suggestions", "quality_gate", "interview_handoff"],
                    },
                    policy=RuntimePolicy(max_model_rounds=1),
                    recorder=trace,
                    model_options={"temperature": 0.1, "max_tokens": 2200},
                )
            )
            if result.status != "completed":
                trace.finish(status=result.status, provider=result.provider, model=result.model, error_code=result.finish_reason)
                raise RuntimeError(result.finish_reason)
            payload = extract_json_object(result.content)
            report = self._normalize_report(
                payload=payload,
                fallback=fallback,
                input_health=input_health,
                target_profile=target_profile,
                resume_already_submitted=resume_already_submitted,
            )
            # 3) Reflect: independent reviewer; revise once with feedback, drop fabrications
            report, review = await self._reflect(
                planner=planner, report=report, resume=compact_resume, target=target_context,
                rendered=rendered, provider=provider, trace=trace, run_key=run_key,
            )
            trace.finish(status="completed", provider=result.provider, model=result.model)
            source = provider.name
            status = "ready"
        except (ClaudeProviderError, LLMJsonError, ValueError, TypeError, RuntimeError) as exc:
            error_message = str(exc)

        if plan:
            report["plan"] = plan
        if review:
            report["review"] = review
        record = self.optimization_repository.create(
            user_id=user_id,
            resume_id=resume_id,
            job_id=job_id,
            target_role=cleaned_target_role,
            input_snapshot=input_snapshot,
            report=report,
            source=source,
            model=getattr(provider, "model", None),
            status=status,
            error_message=error_message,
        )
        return self._public_payload(record)

    async def _reflect(self, *, planner, report, resume, target, rendered, provider, trace, run_key) -> tuple[dict[str, Any], dict[str, Any]]:
        suggestions = list(report.get("rewrite_suggestions") or [])
        if not suggestions:
            return report, {}
        verdicts = await planner.review(resume=resume, target=target, suggestions=suggestions)
        passed, revise, rejected = apply_review(suggestions, verdicts)
        revised_ok: list[dict[str, Any]] = []
        rounds = 1
        if revise:
            rounds = 2
            feedback = [
                {
                    "original_bullet": item.get("original_bullet"),
                    "previous": item.get("optimized_bullet"),
                    "reviewer_feedback": (item.get("review") or {}).get("feedback"),
                }
                for item in revise
            ]
            instruction = (
                "\n\n评审认为以下改写需要修订（仍然不得编造任何原简历中没有的事实）。"
                '只输出 JSON：{"rewrite_suggestions": [...]}，只包含这些条目的修订版：\n'
            )
            retry = await AgentRuntime(provider=provider).execute(
                RuntimeRequest(
                    run_key=f"{run_key}:revise",
                    request_id=run_key,
                    workflow="resume_optimize",
                    component="resume_optimization_revise",
                    assistant_type="resume_assistant",
                    mode="model_task",
                    messages=(
                        AgentMessage(role="system", content=rendered.system),
                        AgentMessage(role="user", content=rendered.user + instruction + json.dumps(feedback, ensure_ascii=False)),
                    ),
                    response_schema={"type": "object", "properties": {"rewrite_suggestions": {"type": "array", "items": REWRITE_ITEM_SCHEMA}}, "required": ["rewrite_suggestions"]},
                    policy=RuntimePolicy(max_model_rounds=1),
                    recorder=trace,
                    model_options={"temperature": 0.1, "max_tokens": 1200},
                )
            )
            if retry.status == "completed":
                try:
                    candidates = [item for item in extract_json_object(retry.content).get("rewrite_suggestions") or [] if isinstance(item, dict)]
                except LLMJsonError:
                    candidates = []
                second = await planner.review(resume=resume, target=target, suggestions=candidates)
                ok, _, failed = apply_review(candidates, second)
                # 二次评审只接受被明确判为通过的条目
                revised_ok = [item for item in ok if item.get("review")]
                rejected.extend(failed)
        report["rewrite_suggestions"] = [*passed, *revised_ok]
        return report, review_summary(passed=passed, revised_ok=revised_ok, rejected=rejected, total=len(suggestions), rounds=rounds)

    def latest(self, *, user_id: str, resume_id: str, job_id: str | None = None) -> dict[str, Any] | None:
        record = self.optimization_repository.get_latest(user_id=user_id, resume_id=resume_id, job_id=job_id)
        return self._public_payload(record) if record is not None else None

    @staticmethod
    def _input_health(*, job, raw_jd: str, target_role: str | None) -> dict[str, Any]:
        if job is not None:
            return {"status": "complete", "assumptions": [], "gaps": []}
        if raw_jd:
            return {
                "status": "complete",
                "assumptions": ["用户提供了 JD 文本，系统未验证岗位是否仍开放。"],
                "gaps": [],
            }
        return {
            "status": "workable",
            "assumptions": [f"仅基于目标方向“{target_role}”生成通用岗位画像。"],
            "gaps": ["缺少可验证 JD，岗位能力和关键词置信度较低。"],
        }

    @staticmethod
    def _target_profile(*, job, raw_jd: str, target_role: str | None, input_health: dict[str, Any]) -> dict[str, Any]:
        title = str(target_role or (job.title if job is not None else "目标岗位"))
        company = job.company if job is not None else None
        text = " ".join(
            item
            for item in [
                title,
                company or "",
                raw_jd,
                (job.jd_text if job is not None else "") or "",
            ]
            if item
        )
        skills = extract_skills(text) or _fallback_capabilities(title)
        confidence = 0.9 if job is not None else 0.78 if raw_jd else 0.55
        if input_health.get("status") == "workable":
            confidence = min(confidence, 0.65)
        return {
            "title": title,
            "company": company,
            "core_capabilities": skills[:8],
            "confidence": round(confidence, 2),
        }

    @staticmethod
    def _target_context(*, job, raw_jd: str, target_profile: dict[str, Any]) -> dict[str, Any]:
        return {
            "target_profile": target_profile,
            "job": {
                "title": job.title,
                "company": job.company,
                "city": job.city,
                "jd_text": job.jd_text,
                "source": job.source,
            }
            if job is not None
            else None,
            "raw_jd": raw_jd[:4000] if raw_jd else None,
        }

    @staticmethod
    def _compact_resume(parsed_resume: dict[str, Any]) -> dict[str, Any]:
        return {
            "summary": parsed_resume.get("summary") or "",
            "skills": list(parsed_resume.get("skills") or [])[:20],
            "projects": [item for item in list(parsed_resume.get("projects") or []) if isinstance(item, dict)][:6],
            "experience": [item for item in list(parsed_resume.get("experience") or []) if isinstance(item, dict)][:6],
            "education": [item for item in list(parsed_resume.get("education") or []) if isinstance(item, dict)][:4],
        }

    def _fallback_report(
        self,
        *,
        parsed_resume: dict[str, Any],
        input_health: dict[str, Any],
        target_profile: dict[str, Any],
        resume_already_submitted: bool,
    ) -> dict[str, Any]:
        compact = self._compact_resume(parsed_resume)
        skills = [str(item) for item in compact.get("skills") or []]
        target_skills = [str(item) for item in target_profile.get("core_capabilities") or []]
        matched = [skill for skill in skills if skill.lower() in {item.lower() for item in target_skills}]
        primary_project = next((item for item in compact.get("projects") or [] if isinstance(item, dict)), {})
        project_name = str(primary_project.get("name") or "最相关项目")
        safe_skill_text = "、".join((matched or skills or target_skills)[:4]) or "岗位核心能力"
        mapping = [
            {
                "resume_item": project_name,
                "target_capability": safe_skill_text,
                "evidence_level": "strong" if matched else "medium" if skills else "weak",
                "risk_flags": [] if matched else ["缺少和目标岗位完全一致的关键词证据。"],
            }
        ]
        rewrite_suggestions = []
        if not resume_already_submitted and primary_project:
            rewrite_suggestions.append(
                {
                    "section": "projects",
                    "original_bullet": project_name,
                    "optimized_bullet": f"围绕 {project_name} 项目，突出 {safe_skill_text} 的真实实践、本人职责和可验证结果。",
                    "rationale": "保留真实项目事实，只把表达翻译成目标岗位语言。",
                    "confidence": 0.62,
                    "risk_level": "medium" if not matched else "low",
                }
            )
        risk_talk_tracks = [
            "如果被问到量化指标，先说明当前已有的可验证结果，再补充你会如何设计指标。",
            "如果被问到简历没有覆盖的技能，说明学习路径、验证方式和可迁移项目经验。",
        ]
        return {
            "input_health": input_health,
            "target_profile": target_profile,
            "experience_mapping": mapping,
            "rewrite_suggestions": rewrite_suggestions,
            "quality_gate": {
                "p0_blockers": [],
                "coverage_matrix": [
                    {
                        "capability": capability,
                        "resume_evidence": project_name if project_name else "简历未提供明确项目",
                        "status": "covered" if capability in matched else "weak",
                    }
                    for capability in target_skills[:6]
                ],
            },
            "interview_handoff": {
                "likely_followups": [f"请结合 {project_name} 说明你如何使用 {safe_skill_text} 解决实际问题。"],
                "risk_talk_tracks": risk_talk_tracks,
                "bullet_deep_dive": [
                    {
                        "bullet": rewrite_suggestions[0]["optimized_bullet"] if rewrite_suggestions else project_name,
                        "skill_tag": (matched or target_skills or ["项目经历"])[0],
                        "evidence": f"简历中已有 {project_name} 项目和 {safe_skill_text} 相关信息。",
                    }
                ],
            },
            "resume_already_submitted": resume_already_submitted,
        }

    @staticmethod
    def _normalize_report(
        *,
        payload: dict[str, Any],
        fallback: dict[str, Any],
        input_health: dict[str, Any],
        target_profile: dict[str, Any],
        resume_already_submitted: bool,
    ) -> dict[str, Any]:
        report = dict(fallback)
        for key in ("experience_mapping", "rewrite_suggestions"):
            if isinstance(payload.get(key), list):
                report[key] = payload[key]
        if isinstance(payload.get("quality_gate"), dict):
            report["quality_gate"] = {
                "p0_blockers": list(payload["quality_gate"].get("p0_blockers") or []),
                "coverage_matrix": list(payload["quality_gate"].get("coverage_matrix") or []),
            }
        if isinstance(payload.get("interview_handoff"), dict):
            report["interview_handoff"] = {
                "likely_followups": list(payload["interview_handoff"].get("likely_followups") or [])[:8],
                "risk_talk_tracks": list(payload["interview_handoff"].get("risk_talk_tracks") or [])[:8],
                "bullet_deep_dive": list(payload["interview_handoff"].get("bullet_deep_dive") or [])[:8],
            }
        report["input_health"] = input_health
        report["target_profile"] = _merge_target_profile(fallback=target_profile, payload=payload.get("target_profile"))
        report["resume_already_submitted"] = resume_already_submitted
        if resume_already_submitted:
            report["rewrite_suggestions"] = []
        return report

    @staticmethod
    def _public_payload(record) -> dict[str, Any]:
        report = dict(record.report or {})
        return {
            "optimization_id": str(record.id),
            "resume_id": str(record.resume_id),
            "job_id": str(record.job_id) if record.job_id else None,
            "target_role": record.target_role,
            "source": record.source,
            "model": record.model,
            "status": record.status,
            "error_message": record.error_message,
            "input_snapshot": record.input_snapshot,
            "created_at": record.created_at.isoformat() if record.created_at else None,
            "updated_at": record.updated_at.isoformat() if record.updated_at else None,
            **report,
        }


def _fallback_capabilities(title: str) -> list[str]:
    lower = title.lower()
    if "java" in lower or "后端" in title or "backend" in lower:
        return ["Java", "SQL", "Redis", "系统设计"]
    if "产品" in title or "product" in lower:
        return ["需求分析", "用户研究", "数据分析", "跨团队沟通"]
    if "ai" in lower or "agent" in lower or "rag" in lower:
        return ["Python", "RAG", "LLM", "Agent"]
    return ["项目经历", "沟通表达", "问题拆解"]


def _merge_target_profile(*, fallback: dict[str, Any], payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return fallback
    merged = dict(fallback)
    if payload.get("title"):
        merged["title"] = str(payload.get("title"))
    if payload.get("company"):
        merged["company"] = str(payload.get("company"))
    if isinstance(payload.get("core_capabilities"), list) and payload["core_capabilities"]:
        merged["core_capabilities"] = [str(item) for item in payload["core_capabilities"][:8]]
    try:
        merged["confidence"] = max(0.0, min(1.0, float(payload.get("confidence", merged.get("confidence", 0.5)))))
    except (TypeError, ValueError):
        pass
    if fallback.get("confidence", 1) <= 0.7:
        merged["confidence"] = min(float(merged.get("confidence") or 0.7), float(fallback["confidence"]))
    return merged

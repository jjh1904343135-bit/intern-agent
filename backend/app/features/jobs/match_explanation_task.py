from __future__ import annotations

import json
from typing import Any

from app.agent_runtime import AgentMessage, AgentRuntime, RuntimePolicy, RuntimeRequest
from app.agent_runtime.providers.base import LLMProvider
from app.prompts import PromptRegistry
from app.utils.llm_json import LLMJsonError, extract_json_object


class JobMatchExplanationTask:
    """LLM explanation layer for job recommendations. Scoring remains service-owned."""

    def __init__(self, *, provider: LLMProvider, enabled: bool = True) -> None:
        self.provider = provider
        self.enabled = enabled

    async def explain(
        self,
        *,
        job: dict[str, Any],
        resume_profile: dict[str, Any],
        score_dimensions: list[dict[str, Any]],
        request_id: str | None = None,
        trace=None,
    ) -> dict[str, Any]:
        fallback = self._fallback(job=job, resume_profile=resume_profile, score_dimensions=score_dimensions)
        if not self.enabled or self.provider.name.lower() == "mock":
            return fallback
        try:
            rendered = PromptRegistry().render(
                "jobs/match_explanation",
                {
                    "job": json.dumps(_compact(job), ensure_ascii=False),
                    "resume_profile": json.dumps(_compact(resume_profile), ensure_ascii=False),
                    "score_dimensions": json.dumps(score_dimensions, ensure_ascii=False),
                },
            )
            run_key = request_id or "job-match"
            result = await AgentRuntime(provider=self.provider).execute(
                RuntimeRequest(
                    run_key=run_key,
                    request_id=run_key,
                    workflow="job_match_explanation",
                    component="job_match_explanation_task",
                    assistant_type="ai_assistant",
                    mode="model_task",
                    messages=(
                        AgentMessage(role="system", content=rendered.system),
                        AgentMessage(role="user", content=rendered.user),
                    ),
                    response_schema={"type": "object", "properties": {"explanation": {"type": "string"}}, "required": ["explanation"]},
                    policy=RuntimePolicy(max_model_rounds=1),
                    recorder=trace,
                    model_options={"temperature": 0.0, "max_tokens": 900},
                )
            )
            if result.status != "completed":
                raise RuntimeError(result.finish_reason)
            payload = extract_json_object(result.content)
        except LLMJsonError as exc:
            return {**fallback, "fallback_notice": "模型返回不是合法 JSON，已使用规则解释。", "error_type": "llm_json_error", "error_message": str(exc)[:240]}
        except (TimeoutError, RuntimeError, ValueError) as exc:
            return {**fallback, "fallback_notice": "模型解释服务暂时不可用，已使用规则解释。", "error_type": type(exc).__name__, "error_message": str(exc)[:240]}
        except Exception as exc:
            # Boundary catch: do not hide diagnostics, but avoid leaking raw prompt/user data.
            return {**fallback, "fallback_notice": "岗位解释链路异常，已使用规则解释。", "error_type": type(exc).__name__, "error_message": str(exc)[:240]}
        return {
            "source": "llm",
            "explanation": _text(payload.get("explanation")) or fallback["explanation"],
            "matched_skills": _list(payload.get("matched_skills")) or fallback["matched_skills"],
            "missing_skills": _list(payload.get("missing_skills")) or fallback["missing_skills"],
            "strengths": _list(payload.get("strengths")) or fallback["strengths"],
            "risks": _list(payload.get("risks")) or fallback["risks"],
            "suggested_resume_improvements": _list(payload.get("suggested_resume_improvements")) or fallback["suggested_resume_improvements"],
            "application_priority": _priority(payload.get("application_priority")) or fallback["application_priority"],
            "evidence": _evidence(payload.get("evidence")),
        }

    @staticmethod
    def _fallback(*, job: dict[str, Any], resume_profile: dict[str, Any], score_dimensions: list[dict[str, Any]]) -> dict[str, Any]:
        skills = [str(item) for item in resume_profile.get("skills") or []]
        jd = str(job.get("jd_text") or job.get("summary") or "")
        matched = [skill for skill in skills if skill and skill.lower() in jd.lower()][:6]
        missing = [str(item) for item in job.get("missing_skills") or []][:6]
        title = job.get("raw_title") or job.get("title") or job.get("canonical_title") or "该岗位"
        return {
            "source": "rule_fallback",
            "explanation": f"{title} 与你的技能存在一定重合，建议结合 JD 补充更具体的项目证据、量化结果和本人贡献。",
            "matched_skills": matched,
            "missing_skills": missing,
            "strengths": ["已有技能与岗位要求存在交集"] if matched else [],
            "risks": ["缺少可验证的简历证据"] if not matched else [],
            "suggested_resume_improvements": ["补充与 JD 关键词对应的项目指标、个人贡献和业务结果"],
            "application_priority": "medium",
            "evidence": [],
        }


def _compact(payload: dict[str, Any]) -> dict[str, Any]:
    allowed = {
        "raw_title",
        "title",
        "canonical_title",
        "company",
        "city",
        "salary",
        "salary_range",
        "jd_text",
        "summary",
        "skills",
        "projects",
        "experience",
        "education",
        "missing_skills",
        "matched_skills",
        "source_reliability",
    }
    return {key: value for key, value in payload.items() if key in allowed}


def _text(value: Any) -> str:
    return str(value or "").strip()[:800]


def _list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = _text(item)
        if text and text not in result:
            result.append(text[:120])
    return result[:8]


def _priority(value: Any) -> str | None:
    text = str(value or "").strip().lower()
    return text if text in {"high", "medium", "low"} else None


def _evidence(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        resume_evidence = _text(item.get("resume_evidence"))
        job_requirement = _text(item.get("job_requirement"))
        supports = _text(item.get("supports"))
        if resume_evidence or job_requirement or supports:
            result.append(
                {
                    "resume_evidence": resume_evidence,
                    "job_requirement": job_requirement,
                    "supports": supports,
                }
            )
    return result[:6]

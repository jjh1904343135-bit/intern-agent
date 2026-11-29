from __future__ import annotations

import json
import re
from typing import Any

from app.agent_runtime.tools import tool_specs_for_names
from app.agent_runtime import AgentMessage, AgentRuntime, RuntimePolicy, RuntimeRequest
from app.features.interviews.state_models import AnswerSignals, EvaluationState
from app.features.interviews.signals import _extract_all_skills
from app.agent_runtime.providers.base import LLMProvider
from app.prompts import PromptRegistry
from app.utils.llm_json import LLMJsonError, extract_json_object


# 面试官 Agent 可用的只读工具：查知识库核对技术事实、读简历核对候选人自述。
INTERVIEWER_TOOLS = ("knowledge_search", "resume_profile")

INTERVIEWER_AGENT_GUIDANCE = (
    "\n\n你可以先调用工具收集证据再评分："
    "候选人回答涉及具体技术原理时，用 knowledge_search 查参考答案核对正确性；"
    "回答提到项目经历时，可用 resume_profile 核对是否与简历一致。"
    "简单的行为题或明显答非所问时不需要调用工具。"
    "evidence 中引用的技术事实应来自工具观察或候选人原话。"
)


_SCORE = {"type": "integer", "minimum": 1, "maximum": 5}
_TEXTS = {"type": "array", "items": {"type": "string"}}

# 完整声明输出 schema：Ollama 的 format 是约束解码，schema 中未声明的字段**根本不会生成**。
# 旧 schema 只声明了 3 个字段，导致 next_question / next_action 永远缺失、被模板兜底话术替代（真实模型测试发现）。
EVALUATION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,  # 完整声明 → 允许 Ollama 严格约束解码
    "properties": {
        "answer_signals": {
            "type": "object",
            "properties": {
                "completeness": _SCORE, "correctness": _SCORE, "depth": _SCORE, "specificity": _SCORE, "ownership": _SCORE,
                "red_flags": _TEXTS, "mentioned_skills": _TEXTS, "missing_expected_points": _TEXTS,
            },
            "required": ["completeness", "correctness", "depth", "specificity", "ownership", "red_flags", "missing_expected_points"],
        },
        "evaluation_state": {
            "type": "object",
            "properties": {
                "technical_depth": _SCORE, "practical_experience": _SCORE, "communication": _SCORE, "problem_solving": _SCORE,
                "ownership": _SCORE, "role_fit": _SCORE, "confidence": _SCORE, "evidence": _TEXTS,
            },
            "required": ["technical_depth", "practical_experience", "communication", "problem_solving", "ownership", "role_fit", "evidence"],
        },
        "followup_strategy": {"type": "string", "enum": ["clarify", "drill_down", "challenge", "transfer"]},
        "difficulty": _SCORE,
        "next_action": {"type": "string", "enum": ["ask_main_question", "ask_probe", "summarize"]},
        "continue_reason": {"type": "string"},
        "next_question": {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["main", "probe"]},
                "category": {"type": "string", "enum": ["experience", "technical", "system_design", "behavioral", "coding"]},
                "skill_tag": {"type": "string"},
                "prompt": {"type": "string"},
                "ideal_signals": _TEXTS,
                "followup_axes": _TEXTS,
                "difficulty": _SCORE,
            },
            "required": ["type", "prompt", "skill_tag"],
        },
    },
    # 校验只要求核心字段（下游对其余字段有兜底）；但所有字段都必须“声明”，约束解码才会生成它们。
    "required": ["answer_signals", "evaluation_state", "followup_strategy"],
}


class InterviewAnswerEvaluationTask:
    """面试官评估器。

    传入 ``tool_executor`` 时以 **Agent** 模式运行：可先调用知识库/简历工具核对事实，再输出结构化评估
    （工具轮自由推理，最终轮受 JSON Schema 约束）；不传时退化为单次受约束模型调用。
    确定性评分只在模型不可用时兜底。
    """

    def __init__(self, *, provider: LLMProvider, enabled: bool = True, tool_executor=None) -> None:
        self.provider = provider
        self.enabled = enabled
        self.tool_executor = tool_executor

    async def evaluate(
        self,
        *,
        answer: str,
        planned_question: dict,
        job_profile: dict,
        current_evaluation: dict | None,
        current_difficulty: int,
        request_id: str | None = None,
        trace=None,
    ) -> dict[str, Any]:
        fallback = fallback_evaluation_decision(
            answer=answer,
            planned_question=planned_question,
            job_profile=job_profile,
            current_evaluation=current_evaluation,
            current_difficulty=current_difficulty,
        )
        if not self.enabled or self.provider.name.lower() == "mock":
            return fallback

        try:
            rendered = PromptRegistry().render(
                "interview/answer_eval",
                {
                    "answer": answer,
                    "planned_question": json.dumps(planned_question, ensure_ascii=False),
                    "job_profile": json.dumps(job_profile, ensure_ascii=False),
                    "current_evaluation": json.dumps(current_evaluation or {}, ensure_ascii=False),
                    "current_difficulty": current_difficulty,
                },
            )
            run_key = request_id or "interview-evaluator"
            agentic = self.tool_executor is not None
            result = await AgentRuntime(provider=self.provider).execute(
                RuntimeRequest(
                    run_key=run_key,
                    request_id=run_key,
                    workflow="interview_answer_evaluation",
                    component="interviewer_agent" if agentic else "interview_answer_evaluation_task",
                    assistant_type="interview_assistant",
                    mode="agent" if agentic else "model_task",
                    messages=(
                        AgentMessage(role="system", content=rendered.system + (INTERVIEWER_AGENT_GUIDANCE if agentic else "")),
                        AgentMessage(role="user", content=rendered.user),
                    ),
                    tools=tuple(tool_specs_for_names(list(INTERVIEWER_TOOLS))) if agentic else (),
                    response_schema=EVALUATION_SCHEMA,
                    policy=RuntimePolicy(max_model_rounds=3, max_tool_calls=3, tool_timeout_seconds=20) if agentic else RuntimePolicy(max_model_rounds=1),
                    recorder=trace,
                    model_options={"temperature": 0.0, "max_tokens": 1000},
                ),
                tool_executor=self.tool_executor,
            )
            if result.status != "completed":
                raise RuntimeError(result.finish_reason)
            payload = extract_json_object(result.content)
        except (LLMJsonError, Exception):
            return fallback

        try:
            signals = _signals_from_payload(payload.get("answer_signals") or {})
            evaluation = _evaluation_from_payload(payload.get("evaluation_state") or {}, current=current_evaluation)
            strategy = _safe_strategy(payload.get("followup_strategy")) or fallback["followup_strategy"]
            difficulty = _score(payload.get("difficulty"), default=current_difficulty)
            next_prompt = (
                str(payload.get("next_prompt") or "").strip()
                or str((payload.get("next_question") or {}).get("prompt") or "").strip()
                or build_followup_prompt(
                    strategy=strategy,
                    planned_question=planned_question,
                    answer_signals=signals,
                    difficulty=difficulty,
                )
            )
            next_action = _safe_next_action(payload.get("next_action")) or fallback["next_action"]
            next_question = _question_from_payload(
                payload.get("next_question"),
                fallback=fallback["next_question"],
                next_prompt=next_prompt,
                next_action=next_action,
                difficulty=difficulty,
            )
        except Exception:
            return fallback

        return {
            "source": "llm",
            "answer_signals": signals,
            "evaluation_state": evaluation,
            "followup_strategy": strategy,
            "difficulty": difficulty,
            "next_action": next_action,
            "continue_reason": str(payload.get("continue_reason") or fallback["continue_reason"]).strip()[:300],
            "coverage_update": payload.get("coverage_update") if isinstance(payload.get("coverage_update"), dict) else {},
            "next_question": next_question,
            "next_prompt": next_prompt[:1000],
        }


def analyze_answer(*, answer: str, planned_question: dict, job_profile: dict) -> AnswerSignals:
    """Fallback signal extraction; intentionally generic so non-technical roles are not penalized."""

    text = answer.strip()
    mentioned_skills = _extract_all_skills(text)
    expected = [str(item) for item in planned_question.get("ideal_signals") or []]
    missing = [item for item in expected if item.lower() not in text.lower()]
    red_flags: list[str] = []
    if len(text) < 30:
        red_flags.append("回答过短")
    if not _has_ownership_signal(text):
        red_flags.append("个人贡献边界不清晰")
    if not _has_specific_evidence(text):
        red_flags.append("缺少具体场景或结果证据")

    specificity = max(_score_specificity(text), min(5, len(mentioned_skills) + 1))
    ownership = _score_ownership(text)

    return AnswerSignals(
        completeness=_score_by_length(text),
        correctness=_score_expected_hits(text=text, expected=expected),
        depth=_score_depth(text),
        specificity=specificity,
        ownership=ownership,
        red_flags=red_flags,
        mentioned_skills=mentioned_skills,
        missing_expected_points=missing[:5],
    )


def fallback_evaluation_decision(
    *,
    answer: str,
    planned_question: dict,
    job_profile: dict,
    current_evaluation: dict | None,
    current_difficulty: int,
) -> dict[str, Any]:
    signals = analyze_answer(answer=answer, planned_question=planned_question, job_profile=job_profile)
    evaluation = update_evaluation_state(current=current_evaluation, answer_signals=signals, planned_question=planned_question)
    difficulty = adjust_difficulty(current_difficulty=current_difficulty, answer_signals=signals)
    strategy = select_followup_strategy(answer_signals=signals, difficulty=difficulty)
    next_action = "ask_probe" if strategy in {"clarify", "drill_down"} else "ask_main_question"
    next_prompt = build_followup_prompt(
        strategy=strategy,
        planned_question=planned_question,
        answer_signals=signals,
        difficulty=difficulty,
    )
    skill_tag = str(planned_question.get("skill_tag") or "岗位能力")
    return {
        "source": "rule_fallback",
        "answer_signals": signals,
        "evaluation_state": evaluation,
        "followup_strategy": strategy,
        "difficulty": difficulty,
        "next_action": next_action,
        "continue_reason": "规则兜底判断当前还需要继续收集面试证据。",
        "coverage_update": {},
        "next_question": {
            "type": "probe" if next_action == "ask_probe" else "main",
            "prompt": next_prompt,
            "category": planned_question.get("category") or "experience",
            "skill_tag": skill_tag,
            "ideal_signals": planned_question.get("ideal_signals") or [],
            "followup_axes": planned_question.get("followup_axes") or [],
            "difficulty": difficulty,
        },
        "next_prompt": next_prompt,
    }


def update_evaluation_state(*, current: dict | None, answer_signals: AnswerSignals, planned_question: dict) -> EvaluationState:
    previous = EvaluationState(**{**EvaluationState().to_dict(), **(current or {})})
    evidence = list(previous.evidence or [])
    skill_tag = str(planned_question.get("skill_tag") or "岗位能力")
    if answer_signals.mentioned_skills:
        evidence.append(f"回答中提到 {skill_tag} 相关能力：{'、'.join(answer_signals.mentioned_skills[:4])}")
    if answer_signals.red_flags:
        evidence.append(f"风险：{'、'.join(answer_signals.red_flags)}")

    return EvaluationState(
        technical_depth=_blend_score(previous.technical_depth, answer_signals.depth),
        practical_experience=_blend_score(previous.practical_experience, answer_signals.specificity),
        communication=_blend_score(previous.communication, answer_signals.completeness),
        problem_solving=_blend_score(previous.problem_solving, answer_signals.correctness),
        ownership=_blend_score(previous.ownership, answer_signals.ownership),
        role_fit=_blend_score(previous.role_fit, min(5, max(1, len(answer_signals.mentioned_skills) + 1))),
        confidence=_blend_score(previous.confidence, round((answer_signals.completeness + answer_signals.specificity) / 2)),
        evidence=evidence[-8:],
    )


def select_followup_strategy(*, answer_signals: AnswerSignals, difficulty: int) -> str:
    if answer_signals.completeness <= 2 or "回答过短" in answer_signals.red_flags:
        return "clarify"
    if answer_signals.depth <= 2 and answer_signals.specificity < 4:
        return "drill_down"
    if difficulty >= 4 and answer_signals.correctness >= 4:
        return "transfer"
    return "challenge"


def adjust_difficulty(*, current_difficulty: int, answer_signals: AnswerSignals) -> int:
    average = (
        answer_signals.completeness
        + answer_signals.correctness
        + answer_signals.depth
        + answer_signals.specificity
        + answer_signals.ownership
    ) / 5
    if answer_signals.specificity >= 4 or answer_signals.depth >= 4 or average >= 4:
        return min(5, current_difficulty + 1)
    if average <= 2 and (answer_signals.completeness <= 2 or "回答过短" in answer_signals.red_flags):
        return max(1, current_difficulty - 1)
    return current_difficulty


def build_followup_prompt(*, strategy: str, planned_question: dict, answer_signals: AnswerSignals, difficulty: int) -> str:
    skill = str(planned_question.get("skill_tag") or "这个能力点")
    if strategy == "clarify":
        return f"你刚才提到的 {skill} 还比较概括。请补一个具体场景：目标是什么、你做了什么、结果如何？"
    if strategy == "drill_down":
        return f"继续下钻 {skill}：为什么这样处理？如果目标、资源或约束变化，你会优先调整哪里？"
    if strategy == "transfer":
        return f"把你刚才的方法迁移到一个更复杂的新场景里还成立吗？请说明需要调整的边界和风险控制。"
    return f"我挑战一下你的方案：如果 {skill} 的关键假设不成立，你会如何发现并修正？"


def _score_by_length(text: str) -> int:
    if len(text) >= 180:
        return 5
    if len(text) >= 100:
        return 4
    if len(text) >= 50:
        return 3
    return 2 if text else 1


def _score_expected_hits(*, text: str, expected: list[str]) -> int:
    if not expected:
        return 3
    hits = sum(1 for item in expected if item.lower() in text.lower())
    return min(5, max(1, hits + 1))


def _score_depth(text: str) -> int:
    keywords = [
        "为什么",
        "取舍",
        "权衡",
        "指标",
        "复盘",
        "风险",
        "失败",
        "验证",
        "边界",
        "成本",
        "guardrail",
        "监控",
    ]
    hits = sum(1 for item in keywords if item.lower() in text.lower())
    if "遇到" in text and "先" in text and "再" in text:
        hits += 1
    return min(5, max(1, hits + 2))


def _score_specificity(text: str) -> int:
    has_number = bool(re.search(r"\d", text))
    evidence_words = ["项目", "用户", "客户", "接口", "流程", "指标", "上线", "交付", "增长", "转化", "测试", "复盘"]
    hits = sum(1 for item in evidence_words if item in text)
    if has_number:
        hits += 1
    return min(5, max(1, hits + 1))


def _score_ownership(text: str) -> int:
    ownership_words = [
        "我负责",
        "我在",
        "我参与",
        "我主导",
        "我设计",
        "我实现",
        "我推动",
        "我协调",
        "我验证",
        "我复盘",
        "我搭建",
        "我补",
        "我的职责",
    ]
    hits = sum(1 for item in ownership_words if item in text)
    return min(5, max(1, hits + 1))


def _has_ownership_signal(text: str) -> bool:
    return any(
        item in text
        for item in ["我负责", "我在", "我参与", "我主导", "我设计", "我实现", "我推动", "我协调", "我搭建", "我的职责"]
    )


def _has_specific_evidence(text: str) -> bool:
    return bool(re.search(r"\d", text)) or any(item in text for item in ["项目", "场景", "结果", "指标", "用户", "上线", "交付", "复盘"])


def _signals_from_payload(payload: dict[str, Any]) -> AnswerSignals:
    return AnswerSignals(
        completeness=_score(payload.get("completeness"), default=2),
        correctness=_score(payload.get("correctness"), default=2),
        depth=_score(payload.get("depth"), default=2),
        specificity=_score(payload.get("specificity"), default=2),
        ownership=_score(payload.get("ownership"), default=2),
        red_flags=_list_of_text(payload.get("red_flags"), limit=6),
        mentioned_skills=_list_of_text(payload.get("mentioned_skills"), limit=10),
        missing_expected_points=_list_of_text(payload.get("missing_expected_points"), limit=8),
    )


def _evaluation_from_payload(payload: dict[str, Any], *, current: dict | None) -> EvaluationState:
    previous = EvaluationState(**{**EvaluationState().to_dict(), **(current or {})})
    evidence = _list_of_text(payload.get("evidence"), limit=10) or list(previous.evidence or [])
    return EvaluationState(
        technical_depth=_score(payload.get("technical_depth"), default=previous.technical_depth),
        practical_experience=_score(payload.get("practical_experience"), default=previous.practical_experience),
        communication=_score(payload.get("communication"), default=previous.communication),
        problem_solving=_score(payload.get("problem_solving"), default=previous.problem_solving),
        ownership=_score(payload.get("ownership"), default=previous.ownership),
        role_fit=_score(payload.get("role_fit"), default=previous.role_fit),
        confidence=_score(payload.get("confidence"), default=previous.confidence),
        evidence=evidence[-10:],
    )


def _score(value: Any, *, default: int) -> int:
    try:
        return max(1, min(5, int(round(float(value)))))
    except (TypeError, ValueError):
        return max(1, min(5, int(default)))


def _safe_strategy(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if text in {"clarify", "drill_down", "challenge", "transfer"} else None


def _safe_next_action(value: Any) -> str | None:
    text = str(value or "").strip()
    return text if text in {"ask_main_question", "ask_probe", "summarize"} else None


def _question_from_payload(
    value: Any,
    *,
    fallback: dict,
    next_prompt: str,
    next_action: str,
    difficulty: int,
) -> dict:
    payload = value if isinstance(value, dict) else {}
    return {
        "type": payload.get("type") or ("probe" if next_action == "ask_probe" else "main"),
        "prompt": str(payload.get("prompt") or next_prompt).strip()[:1000],
        "category": payload.get("category") or fallback.get("category") or "experience",
        "skill_tag": payload.get("skill_tag") or fallback.get("skill_tag") or "岗位能力",
        "ideal_signals": _list_of_text(payload.get("ideal_signals"), limit=8) or fallback.get("ideal_signals") or [],
        "followup_axes": _list_of_text(payload.get("followup_axes"), limit=6) or fallback.get("followup_axes") or [],
        "difficulty": _score(payload.get("difficulty"), default=difficulty),
    }


def _blend_score(previous: int, current: int) -> int:
    """Allow scores to move down while keeping one weak answer from dominating the whole interview."""
    if previous <= 1:
        return _score(current, default=current)
    return _score((float(previous) * 0.55) + (float(current) * 0.45), default=current)


def _list_of_text(value: Any, *, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text[:120])
    return result[:limit]

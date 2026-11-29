from __future__ import annotations

from typing import Any

from app.features.interviews.evaluation_task import (
    InterviewAnswerEvaluationTask,
    adjust_difficulty,
    analyze_answer,
    build_followup_prompt,
    select_followup_strategy,
    update_evaluation_state,
)
from app.features.interviews.state_models import AnswerSignals, EvaluationState, InterviewState
from app.features.interviews.question_planner import build_question_plan
from app.features.interviews.signals import extract_candidate_profile, extract_job_profile, get_job_detail
from app.agent_runtime.providers.base import LLMProvider

MAX_MAIN_QUESTIONS = 12
TERMINAL_STATUSES = {"summary_ready", "finished", "user_stopped", "summary"}


def initialize_interview_agent_state(*, session_id: str, job, resume, round_type: str = "mixed") -> dict[str, Any]:
    raw_job = get_job_detail(job=job)
    job_profile = extract_job_profile(raw_job)
    candidate_profile = extract_candidate_profile(
        resume_id=str(resume.id),
        file_name=resume.file_name,
        parsed_resume=resume.parsed_content or {},
        job_profile=job_profile,
    )
    difficulty = _initial_difficulty(job_profile.level)
    plan = build_question_plan(
        job_profile=job_profile,
        candidate_profile=candidate_profile,
        round_type=round_type,
        difficulty=difficulty,
    )
    state = InterviewState(
        session_id=session_id,
        job_profile=job_profile.to_dict(),
        candidate_profile=candidate_profile.to_dict(),
        round_type=round_type if round_type in {"screening", "technical", "hm", "behavioral", "mixed"} else "mixed",
        question_plan=[item.to_dict() for item in plan],
        evaluation_state=EvaluationState().to_dict(),
        difficulty=difficulty,
        remaining_focus=list(job_profile.interview_focus),
    ).to_dict()
    opening = _normalize_question(plan[0].to_dict() if plan else _default_question(), question_id="q-1", question_type="main", round_index=1)
    state.update(
        {
            "current_question": opening,
            "question_ledger": [opening],
            "turns": [],
            "coverage_state": _initial_coverage_state(state),
            "main_question_count": 1,
            "probe_count": 0,
            "max_main_questions": MAX_MAIN_QUESTIONS,
            "interview_status": "waiting_user",
        }
    )
    return state


def first_question(agent_state: dict[str, Any]) -> dict[str, Any]:
    current = agent_state.get("current_question") if isinstance(agent_state, dict) else None
    if isinstance(current, dict) and current.get("prompt"):
        return current
    plan = list(agent_state.get("question_plan") or []) if isinstance(agent_state, dict) else []
    if plan:
        return _normalize_question(plan[0], question_id=str(plan[0].get("id") or "q-1"), question_type="main", round_index=1)
    return _default_question()


def next_planned_question(agent_state: dict[str, Any], *, round_index: int) -> dict[str, Any]:
    plan = list(agent_state.get("question_plan") or [])
    if 0 <= round_index - 1 < len(plan):
        return _normalize_question(plan[round_index - 1], question_id=str(plan[round_index - 1].get("id") or f"q-{round_index}"), question_type="main", round_index=round_index)
    return first_question(agent_state)


def process_answer(
    *,
    agent_state: dict[str, Any] | None,
    round_index: int,
    question_id: str,
    answer: str,
) -> dict[str, Any]:
    state = dict(agent_state or {})
    planned_question = _current_question_for_answer(state=state, question_id=question_id, round_index=round_index)
    signals = analyze_answer(answer=answer, planned_question=planned_question, job_profile=state.get("job_profile") or {})
    evaluation = update_evaluation_state(current=state.get("evaluation_state"), answer_signals=signals, planned_question=planned_question)
    difficulty = adjust_difficulty(current_difficulty=int(state.get("difficulty") or 2), answer_signals=signals)
    strategy = select_followup_strategy(answer_signals=signals, difficulty=difficulty)
    next_prompt = build_followup_prompt(strategy=strategy, planned_question=planned_question, answer_signals=signals, difficulty=difficulty)
    next_action = "ask_probe" if strategy in {"clarify", "drill_down"} else "ask_main_question"
    decision = {
        "source": "rule_fallback",
        "answer_signals": signals,
        "evaluation_state": evaluation,
        "followup_strategy": strategy,
        "difficulty": difficulty,
        "next_action": next_action,
        "continue_reason": _followup_reason(strategy=strategy, signals=signals.to_dict()),
        "next_question": {
            "type": "probe" if next_action == "ask_probe" else "main",
            "prompt": next_prompt,
            "category": planned_question.get("category") or "experience",
            "skill_tag": planned_question.get("skill_tag") or "岗位能力",
            "ideal_signals": planned_question.get("ideal_signals") or [],
            "followup_axes": planned_question.get("followup_axes") or [],
            "difficulty": difficulty,
        },
    }
    return _apply_decision(state=state, planned_question=planned_question, answer=answer, decision=decision)


async def process_answer_with_llm(
    *,
    agent_state: dict[str, Any] | None,
    round_index: int,
    question_id: str,
    answer: str,
    provider: LLMProvider,
    request_id: str | None = None,
    trace=None,
    tool_executor=None,
) -> dict[str, Any]:
    state = dict(agent_state or {})
    planned_question = _current_question_for_answer(state=state, question_id=question_id, round_index=round_index)
    decision = await InterviewAnswerEvaluationTask(provider=provider, tool_executor=tool_executor).evaluate(
        answer=answer,
        planned_question=planned_question,
        job_profile=state.get("job_profile") or {},
        current_evaluation=state.get("evaluation_state"),
        current_difficulty=int(state.get("difficulty") or 2),
        request_id=request_id,
        trace=trace,
    )
    return _apply_decision(state=state, planned_question=planned_question, answer=answer, decision=decision)


def build_summary(agent_state: dict[str, Any] | None) -> dict[str, Any]:
    state = agent_state or {}
    evaluation = state.get("evaluation_state") or EvaluationState().to_dict()
    keys = ["technical_depth", "practical_experience", "communication", "problem_solving", "ownership", "role_fit"]
    average = round(sum(int(evaluation.get(key) or 1) for key in keys) / len(keys), 2)
    probability = "70%-85%" if average >= 4 else "50%-70%" if average >= 3 else "30%-50%"
    strongest = max(keys, key=lambda key: int(evaluation.get(key) or 1))
    weakest = min(keys, key=lambda key: int(evaluation.get(key) or 1))
    return {
        "fit_level": average,
        "pass_probability": probability,
        "strongest_dimension": strongest,
        "weakest_dimension": weakest,
        "risk_points": _risk_points(state),
        "improvement_suggestions": _improvements(state, weakest),
        "score_dimensions": _summary_score_dimensions(evaluation),
        "evidence_chain": _evidence_chain(state),
        "coverage_state": state.get("coverage_state") or {},
        "main_question_count": int(state.get("main_question_count") or 0),
        "probe_count": int(state.get("probe_count") or 0),
    }


def build_summary_report(agent_state: dict[str, Any] | None, *, ended_by: str) -> dict[str, Any]:
    summary = build_summary(agent_state)
    notice = "基于当前已有轮次生成，覆盖度可能不足。" if ended_by == "user" else "模型判断当前证据已足够生成总结。"
    return {**summary, "ended_by": ended_by, "notice": notice}


def _apply_decision(*, state: dict[str, Any], planned_question: dict[str, Any], answer: str, decision: dict[str, Any]) -> dict[str, Any]:
    signals = _ensure_signals(decision.get("answer_signals"))
    evaluation = _ensure_evaluation(decision.get("evaluation_state"), current=state.get("evaluation_state"))
    difficulty = _score(decision.get("difficulty"), default=int(state.get("difficulty") or 2))
    strategy = str(decision.get("followup_strategy") or "challenge")
    next_action = _safe_next_action(decision.get("next_action"))
    source = str(decision.get("source") or "llm")
    continue_reason = str(decision.get("continue_reason") or _followup_reason(strategy=strategy, signals=signals.to_dict()))

    _mark_question_answered(state=state, question_id=str(planned_question.get("question_id") or planned_question.get("id")))
    turn = {
        "question_id": planned_question.get("question_id") or planned_question.get("id"),
        "round_index": planned_question.get("round_index"),
        "question_type": planned_question.get("type") or "main",
        "planned_question": planned_question,
        "answer": answer,
        "answer_signals": signals.to_dict(),
        "followup_strategy": strategy,
        "evaluation_source": source,
        "continue_reason": continue_reason,
    }
    state.setdefault("turns", []).append(turn)
    state.setdefault("asked_questions", []).append(turn)
    state["evaluation_state"] = evaluation.to_dict()
    state["difficulty"] = difficulty
    state["last_followup_strategy"] = strategy
    state["coverage_state"] = _merge_coverage_state(state=state, planned_question=planned_question, decision=decision, signals=signals)
    state["remaining_focus"] = _remaining_focus(state)

    main_count = int(state.get("main_question_count") or _count_questions(state, "main"))
    if main_count >= MAX_MAIN_QUESTIONS and next_action != "summarize":
        next_action = "summarize"
        continue_reason = "已达到隐藏安全上限，自动进入总结。"

    next_question: dict[str, Any] | None = None
    if next_action == "summarize":
        state["current_question"] = None
        state["interview_status"] = "summary_ready"
        next_prompt = "本轮面试证据已足够，下面生成总结报告。"
    else:
        next_question = _build_next_question(state=state, planned_question=planned_question, decision=decision, next_action=next_action, difficulty=difficulty)
        state["current_question"] = next_question
        state.setdefault("question_ledger", []).append(next_question)
        state["interview_status"] = "waiting_user"
        state["main_question_count"] = _count_questions(state, "main")
        state["probe_count"] = _count_questions(state, "probe")
        next_prompt = str(next_question.get("prompt") or "请继续结合具体经历回答。")

    state["main_question_count"] = _count_questions(state, "main")
    state["probe_count"] = _count_questions(state, "probe")
    return {
        "source": source,
        "agent_state": state,
        "answer_signals": signals.to_dict(),
        "evaluation_state": evaluation.to_dict(),
        "difficulty": difficulty,
        "followup_strategy": strategy,
        "next_action": next_action,
        "continue_reason": continue_reason,
        "next_question": next_question,
        "current_question": state.get("current_question"),
        "next_prompt": next_prompt,
    }


def _current_question_for_answer(*, state: dict[str, Any], question_id: str, round_index: int) -> dict[str, Any]:
    current = state.get("current_question")
    if isinstance(current, dict) and current.get("prompt"):
        return _normalize_question(
            current,
            question_id=str(current.get("question_id") or current.get("id") or question_id),
            question_type=str(current.get("type") or "main"),
            round_index=int(current.get("round_index") or round_index),
        )
    ledger = list(state.get("question_ledger") or [])
    for item in reversed(ledger):
        if item.get("status") == "asked":
            return _normalize_question(
                item,
                question_id=str(item.get("question_id") or item.get("id") or question_id),
                question_type=str(item.get("type") or "main"),
                round_index=int(item.get("round_index") or round_index),
            )
    return next_planned_question(state, round_index=round_index)


def _build_next_question(*, state: dict[str, Any], planned_question: dict[str, Any], decision: dict[str, Any], next_action: str, difficulty: int) -> dict[str, Any]:
    raw = dict(decision.get("next_question") or {})
    raw_prompt = str(raw.get("prompt") or decision.get("next_prompt") or "").strip()
    if not raw_prompt:
        raw_prompt = _fallback_next_question_prompt(state=state, planned_question=planned_question, next_action=next_action)
    if next_action == "ask_probe":
        parent_id = str(planned_question.get("question_id") or planned_question.get("id") or "q-1")
        question_id = str(raw.get("question_id") or raw.get("id") or f"{parent_id}-p{_count_questions(state, 'probe') + 1}")
        question_type = "probe"
        round_index = int(planned_question.get("round_index") or state.get("main_question_count") or 1)
        parent_question_id = parent_id
    else:
        next_index = _count_questions(state, "main") + 1
        question_id = str(raw.get("question_id") or raw.get("id") or f"q-{next_index}")
        question_type = "main"
        round_index = next_index
        parent_question_id = None
    return _normalize_question(
        {
            **planned_question,
            **raw,
            "prompt": raw_prompt,
            "parent_question_id": parent_question_id,
            "difficulty": difficulty,
        },
        question_id=question_id,
        question_type=question_type,
        round_index=round_index,
    )


def _normalize_question(question: dict[str, Any], *, question_id: str, question_type: str, round_index: int) -> dict[str, Any]:
    prompt = str(question.get("prompt") or "请继续结合目标岗位回答一个具体项目案例。")
    normalized = {
        "id": question_id,
        "question_id": question_id,
        "type": question_type if question_type in {"main", "probe"} else "main",
        "parent_question_id": question.get("parent_question_id"),
        "round_index": round_index,
        "category": question.get("category") or "experience",
        "skill_tag": question.get("skill_tag") or "岗位能力",
        "prompt": prompt,
        "ideal_signals": list(question.get("ideal_signals") or []),
        "followup_axes": list(question.get("followup_axes") or []),
        "difficulty": int(question.get("difficulty") or 2),
        "status": question.get("status") or "asked",
    }
    return normalized


def _default_question() -> dict[str, Any]:
    return _normalize_question(
        {
            "category": "experience",
            "skill_tag": "岗位能力",
            "prompt": "请结合你的简历，说明你最匹配这个岗位的一段经历。",
            "ideal_signals": ["项目背景", "本人动作", "结果"],
            "followup_axes": ["clarify"],
            "difficulty": 2,
        },
        question_id="q-1",
        question_type="main",
        round_index=1,
    )


def _safe_next_action(value: Any) -> str:
    text = str(value or "").strip()
    return text if text in {"ask_main_question", "ask_probe", "summarize"} else "ask_main_question"


def _ensure_signals(value: Any) -> AnswerSignals:
    if isinstance(value, AnswerSignals):
        return value
    payload = value if isinstance(value, dict) else {}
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


def _ensure_evaluation(value: Any, *, current: dict | None) -> EvaluationState:
    if isinstance(value, EvaluationState):
        return value
    payload = value if isinstance(value, dict) else {}
    previous = {**EvaluationState().to_dict(), **(current or {})}
    return EvaluationState(
        technical_depth=_score(payload.get("technical_depth"), default=previous["technical_depth"]),
        practical_experience=_score(payload.get("practical_experience"), default=previous["practical_experience"]),
        communication=_score(payload.get("communication"), default=previous["communication"]),
        problem_solving=_score(payload.get("problem_solving"), default=previous["problem_solving"]),
        ownership=_score(payload.get("ownership"), default=previous["ownership"]),
        role_fit=_score(payload.get("role_fit"), default=previous["role_fit"]),
        confidence=_score(payload.get("confidence"), default=previous["confidence"]),
        evidence=_list_of_text(payload.get("evidence"), limit=10) or list(previous.get("evidence") or []),
    )


def _score(value: Any, *, default: int) -> int:
    try:
        return max(1, min(5, int(round(float(value)))))
    except (TypeError, ValueError):
        return max(1, min(5, int(default)))


def _list_of_text(value: Any, *, limit: int) -> list[str]:
    if not isinstance(value, list):
        return []
    result: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text and text not in result:
            result.append(text[:160])
    return result[:limit]


def _count_questions(state: dict[str, Any], question_type: str) -> int:
    return len([item for item in state.get("question_ledger") or [] if item.get("type") == question_type])


def _mark_question_answered(*, state: dict[str, Any], question_id: str) -> None:
    updated = []
    for item in state.get("question_ledger") or []:
        copied = dict(item)
        if copied.get("question_id") == question_id or copied.get("id") == question_id:
            copied["status"] = "evaluated"
        updated.append(copied)
    state["question_ledger"] = updated


def _initial_coverage_state(state: dict[str, Any]) -> dict[str, Any]:
    focus = list((state.get("job_profile") or {}).get("interview_focus") or [])
    if not focus:
        focus = ["项目经历", "岗位技能", "沟通表达"]
    return {item: {"status": "pending", "evidence_count": 0} for item in focus}


def _merge_coverage_state(*, state: dict[str, Any], planned_question: dict[str, Any], decision: dict[str, Any], signals: AnswerSignals) -> dict[str, Any]:
    coverage = dict(state.get("coverage_state") or _initial_coverage_state(state))
    payload = decision.get("coverage_update")
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(value, dict):
                coverage[str(key)] = {**coverage.get(str(key), {}), **value}
    skill = str(planned_question.get("skill_tag") or "岗位能力")
    current = dict(coverage.get(skill) or {"status": "pending", "evidence_count": 0})
    current["evidence_count"] = int(current.get("evidence_count") or 0) + (1 if signals.specificity >= 3 else 0)
    current["status"] = "covered" if current["evidence_count"] >= 1 and signals.depth >= 3 else "partial"
    coverage[skill] = current
    return coverage


def _fallback_next_question_prompt(*, state: dict[str, Any], planned_question: dict[str, Any], next_action: str) -> str:
    if next_action == "ask_probe":
        return build_followup_prompt(
            strategy="clarify",
            planned_question=planned_question,
            answer_signals=AnswerSignals(2, 2, 2, 2, 2),
            difficulty=int(state.get("difficulty") or 2),
        )
    remaining = _remaining_focus(state)
    focus = remaining[0] if remaining else "岗位核心能力"
    return f"我们换一个方向。请结合一个具体经历，说明你如何证明自己的 {focus} 能力。"


def _summary_score_dimensions(evaluation: dict[str, Any]) -> list[dict[str, Any]]:
    labels = {
        "technical_depth": ("技术深度", 0.22),
        "practical_experience": ("项目实践", 0.20),
        "communication": ("表达沟通", 0.15),
        "problem_solving": ("问题解决", 0.16),
        "ownership": ("责任边界", 0.14),
        "role_fit": ("岗位匹配", 0.13),
    }
    evidence = list(evaluation.get("evidence") or [])
    return [
        {
            "dimension": label,
            "score": int(evaluation.get(key) or 1),
            "weight": weight,
            "evidence": evidence[-3:] or ["来自本场面试回答信号。"],
            "problems": [] if int(evaluation.get(key) or 1) >= 4 else [f"{label} 的证据还不够充分。"],
            "suggestions": [_dimension_suggestion(key)],
            "confidence": 0.78 if evidence else 0.62,
        }
        for key, (label, weight) in labels.items()
    ]


def _evidence_chain(state: dict[str, Any]) -> list[dict[str, Any]]:
    candidate_profile = state.get("candidate_profile") or {}
    project_names = [str(item.get("name") or "") for item in candidate_profile.get("projects") or [] if isinstance(item, dict) and item.get("name")]
    chain: list[dict[str, Any]] = []
    for item in state.get("turns") or state.get("asked_questions") or []:
        planned = item.get("planned_question") or {}
        signals = item.get("answer_signals") or {}
        strategy = item.get("followup_strategy")
        chain.append(
            {
                "question_id": item.get("question_id"),
                "round_index": item.get("round_index"),
                "question_type": item.get("question_type") or planned.get("type") or "main",
                "question_focus": planned.get("skill_tag"),
                "job_requirement": planned.get("prompt") or "岗位要求未记录。",
                "resume_evidence": "、".join(project_names[:3]) or candidate_profile.get("summary") or "简历证据不足。",
                "answer_signal_summary": {
                    "completeness": signals.get("completeness"),
                    "depth": signals.get("depth"),
                    "specificity": signals.get("specificity"),
                    "ownership": signals.get("ownership"),
                    "red_flags": signals.get("red_flags") or [],
                    "missing_expected_points": signals.get("missing_expected_points") or [],
                },
                "followup_reason": _followup_reason(strategy=strategy, signals=signals),
            }
        )
    return chain


def _dimension_suggestion(key: str) -> str:
    suggestions = {
        "technical_depth": "补充架构、指标、失败场景和技术取舍。",
        "practical_experience": "用真实项目说明个人动作和交付结果。",
        "communication": "用更短结构表达背景、动作、结果和复盘。",
        "problem_solving": "说明定位路径、验证方法和回归测试。",
        "ownership": "明确本人负责的模块、决策和影响。",
        "role_fit": "把回答和目标岗位 JD 关键职责一一对应。",
    }
    return suggestions.get(key, "继续补充可验证证据。")


def _followup_reason(*, strategy: str | None, signals: dict[str, Any]) -> str:
    if strategy == "clarify":
        return "回答过短或个人贡献不清晰，需要补具体场景。"
    if strategy == "drill_down":
        return "回答有基本内容但深度不足，需要继续追问设计原因和失败场景。"
    if strategy == "transfer":
        return "回答较完整，可以提高难度并考察迁移能力。"
    if strategy == "challenge":
        return "回答已有证据，可以挑战关键假设和风险处理。"
    red_flags = signals.get("red_flags") or []
    return f"根据回答信号继续追问：{'、'.join(red_flags) or '暂无明显风险'}。"


def _initial_difficulty(level: str) -> int:
    return {"intern": 2, "junior": 2, "mid": 3, "senior": 4, "staff": 5, "manager": 4}.get(level, 2)


def _remaining_focus(state: dict[str, Any]) -> list[str]:
    coverage = state.get("coverage_state") or {}
    remaining = [key for key, value in coverage.items() if not isinstance(value, dict) or value.get("status") != "covered"]
    return remaining[:6]


def _risk_points(state: dict[str, Any]) -> list[str]:
    risks: list[str] = []
    for item in state.get("turns") or state.get("asked_questions") or []:
        signals = item.get("answer_signals") or {}
        risks.extend(signals.get("red_flags") or [])
        risks.extend(f"缺少 {point}" for point in (signals.get("missing_expected_points") or [])[:2])
    return list(dict.fromkeys(risks))[:5] or ["暂无明显高频风险点，但仍建议准备更量化的项目证据。"]


def _improvements(state: dict[str, Any], weakest: str) -> list[str]:
    suggestions = {
        "technical_depth": "为核心项目准备架构图、失败场景、指标和取舍。",
        "practical_experience": "用 STAR 结构补充具体动作、结果和复盘。",
        "communication": "练习用更短句说明目标、协作对象和对齐方式。",
        "problem_solving": "准备问题定位路径：现象、假设、验证、修复、回归。",
        "ownership": "明确本人负责的模块、决策和影响。",
        "role_fit": "把简历项目改写成和目标岗位 JD 一一对应的证据链。",
    }
    missing = (state.get("candidate_profile") or {}).get("missing_skills") or []
    result = [suggestions.get(weakest, suggestions["role_fit"])]
    if missing:
        result.append(f"补一条能证明 {'、'.join(missing[:3])} 的项目或学习验证记录。")
    result.append("每个项目准备 1 分钟版和 3 分钟版，避免回答过散。")
    return result[:4]

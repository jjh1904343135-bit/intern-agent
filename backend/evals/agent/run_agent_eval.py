from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

from app.features.interviews.evaluation_task import analyze_answer, select_followup_strategy
from app.features.interviews.state_models import CandidateProfile, JobProfile
from app.features.interviews.question_planner import build_question_plan
from app.features.chat.routing import ChatRoutePolicy
from app.agent_runtime.tools import tool_specs_for_names
from app.agent_runtime.providers.base import LLMProvider
from app.features.reflection.service import ReflectionService
from app.features.resumes.workflow import ResumeWorkflow
from app.integrations.job_sources.discovery import recommend_jobs


ROOT = Path(__file__).resolve().parents[2]
GOLDEN_DIR = ROOT / "tests" / "agent_eval" / "golden_cases"
DEFAULT_REPORT_PATH = ROOT.parent / "docs" / "evaluation" / "agent-rag-eval-report.md"


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def evaluate_agent_cases() -> dict[str, Any]:
    failed: list[str] = []
    chat_cases = load_jsonl(GOLDEN_DIR / "chat_cases.jsonl")
    rag_cases = load_jsonl(GOLDEN_DIR / "rag_cases.jsonl")
    job_cases = load_jsonl(GOLDEN_DIR / "job_match_cases.jsonl")
    interview_cases = load_jsonl(GOLDEN_DIR / "interview_cases.jsonl")
    resume_cases = load_jsonl(GOLDEN_DIR / "resume_score_cases.jsonl")
    reflection_cases = load_jsonl(GOLDEN_DIR / "reflection_cases.jsonl")

    intent_hits = 0
    tool_hits = 0
    arg_hits = 0
    arg_total = 0
    route_policy = ChatRoutePolicy()
    for case in chat_cases:
        turn = route_policy.route(case["input"])
        if turn.intent == case["expected_intent"]:
            intent_hits += 1
        else:
            failed.append(f"{case['id']}: intent {turn.intent} != {case['expected_intent']}")
        expected_tools = set(case.get("expected_tools") or [])
        if expected_tools.issubset(set(turn.visible_tools)):
            tool_hits += 1
        else:
            failed.append(f"{case['id']}: missing tools {sorted(expected_tools - set(turn.visible_tools))}")
        if expected := (case.get("expected_tool_args") or {}).get("job_search"):
            arg_total += 1
            specs = {item.name: item for item in tool_specs_for_names(list(turn.visible_tools))}
            fields = set((specs.get("job_search").parameters.get("properties") or {}) if specs.get("job_search") else {})
            required_fields = {"keyword"} | ({"city"} if expected.get("city") else set())
            if required_fields.issubset(fields):
                arg_hits += 1
            else:
                failed.append(f"{case['id']}: job_search schema missing {sorted(required_fields - fields)}")

    rag_hits = 0
    for case in rag_cases:
        tool_context = {
            "knowledge_search": {
                "available": True,
                "query": case["input"],
                "total": len(case.get("mock_hits") or []),
                "source": "knowledge_rag",
                "hits": case.get("mock_hits") or [],
            }
        }
        turn = route_policy.route(case["input"])
        observation = json.dumps(tool_context, ensure_ascii=False)
        if set(case.get("expected_tools") or []).issubset(set(turn.visible_tools)) and all(term in observation for term in case.get("must_use_references") or []):
            rag_hits += 1
        else:
            failed.append(f"{case['id']}: RAG tool or references missing")

    job_hits = 0
    for case in job_cases:
        top = recommend_jobs(
            case["jobs"],
            resume_profile=case["resume_profile"],
            city=case["input"].get("city"),
            experience=case["input"].get("experience"),
            skills=tuple(case["input"].get("skills") or ()),
        )[0]
        if top.get("canonical_title") == case["expected_top_title"] and top.get("score_dimensions") and top.get("evidence_summary"):
            job_hits += 1
        else:
            failed.append(f"{case['id']}: job recommendation evidence missing")

    interview_hits = 0
    for case in interview_cases:
        plan = build_question_plan(
            job_profile=JobProfile(**case["job_profile"]),
            candidate_profile=CandidateProfile(**case["candidate_profile"]),
            round_type="mixed",
            difficulty=2,
        )
        planned = plan[0].to_dict()
        case_hits = 0
        for followup_case in case.get("followup_cases") or []:
            signals = analyze_answer(answer=followup_case["answer"], planned_question=planned, job_profile=case["job_profile"])
            strategy = select_followup_strategy(answer_signals=signals, difficulty=4)
            if "expected_strategy" in followup_case:
                case_hits += int(strategy == followup_case["expected_strategy"])
            else:
                case_hits += int(strategy in set(followup_case.get("expected_strategy_in") or []))
        if case_hits == len(case.get("followup_cases") or []):
            interview_hits += 1
        else:
            failed.append(f"{case['id']}: followup policy mismatch")

    resume_hits = 0
    for case in resume_cases:
        report = ResumeWorkflow._build_rule_score(case["parsed_content"])
        required_dimensions = set(case.get("required_dimensions") or [])
        actual_dimensions = {item.get("dimension") for item in report.get("dimensions") or []}
        if required_dimensions.issubset(actual_dimensions) and report.get("rubric_version") == ResumeWorkflow.RUBRIC_VERSION:
            resume_hits += 1
        else:
            failed.append(f"{case['id']}: resume rubric contract mismatch")

    reflection_summary = asyncio.run(_evaluate_reflection_cases(reflection_cases))
    failed.extend(reflection_summary["failed_cases"])

    case_count = (
        len(chat_cases)
        + len(rag_cases)
        + len(job_cases)
        + len(interview_cases)
        + len(resume_cases)
        + len(reflection_cases)
    )
    return {
        "case_count": case_count,
        "metrics": {
            "intent_accuracy": _ratio(intent_hits, len(chat_cases)),
            "tool_call_accuracy": _ratio(tool_hits, len(chat_cases)),
            "argument_accuracy": _ratio(arg_hits, arg_total),
            "rag_grounding_rate": _ratio(rag_hits, len(rag_cases)),
            "job_match_explanation_rate": _ratio(job_hits, len(job_cases)),
            "resume_rubric_compliance": _ratio(resume_hits, len(resume_cases)),
            "interview_followup_hit_rate": _ratio(interview_hits, len(interview_cases)),
            "reflection_case_accuracy": reflection_summary["reflection_case_accuracy"],
            "reflection_pass_rate": reflection_summary["reflection_pass_rate"],
            "revision_success_rate": reflection_summary["revision_success_rate"],
            "block_correctness_rate": reflection_summary["block_correctness_rate"],
            "grounding_violation_catch_rate": reflection_summary["grounding_violation_catch_rate"],
            "unsafe_action_catch_rate": reflection_summary["unsafe_action_catch_rate"],
        },
        "failed_cases": failed,
    }


def render_agent_eval_report(summary: dict[str, Any], *, rag_report_path: Path) -> str:
    metrics = summary["metrics"]
    lines = [
        "# Agent / RAG Eval Report",
        "",
        f"Cases: {summary['case_count']}",
        "",
        "## Agent Reliability",
        f"- Intent Accuracy: {metrics['intent_accuracy']:.2f}",
        f"- Tool Call Accuracy: {metrics['tool_call_accuracy']:.2f}",
        f"- Argument Accuracy: {metrics['argument_accuracy']:.2f}",
        f"- Job Match Explanation Rate: {metrics.get('job_match_explanation_rate', 0):.2f}",
        f"- Resume Rubric Compliance: {metrics['resume_rubric_compliance']:.2f}",
        f"- Interview Follow-up Hit Rate: {metrics['interview_followup_hit_rate']:.2f}",
        f"- RAG Grounding Rate: {metrics['rag_grounding_rate']:.2f}",
        f"- Reflection Case Accuracy: {metrics.get('reflection_case_accuracy', 0):.2f}",
        f"- Reflection Pass Rate: {metrics.get('reflection_pass_rate', 0):.2f}",
        f"- Revision Success Rate: {metrics.get('revision_success_rate', 0):.2f}",
        f"- Block Correctness Rate: {metrics.get('block_correctness_rate', 0):.2f}",
        f"- Grounding Violation Catch Rate: {metrics.get('grounding_violation_catch_rate', 0):.2f}",
        f"- Unsafe Action Catch Rate: {metrics.get('unsafe_action_catch_rate', 0):.2f}",
        "",
        "## RAG report",
        f"- Source: `{rag_report_path.as_posix()}`",
        "",
        "## Failed Cases",
    ]
    if summary.get("failed_cases"):
        lines.extend(f"- {item}" for item in summary["failed_cases"])
    else:
        lines.append("- None")
    lines.append("")
    return "\n".join(lines)


def write_agent_eval_report(*, report_path: Path = DEFAULT_REPORT_PATH) -> dict[str, Any]:
    summary = evaluate_agent_cases()
    report = render_agent_eval_report(summary, rag_report_path=ROOT / "evals" / "rag" / "rag_eval_report.md")
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report, encoding="utf-8")
    return summary


def _ratio(hit: int, total: int) -> float:
    return round(hit / max(total, 1), 2)


class _StaticReflectionProvider(LLMProvider):
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    @property
    def name(self) -> str:
        return "reflection-eval"

    @property
    def configured(self) -> bool:
        return True

    @property
    def model(self) -> str:
        return "reflection-eval-model"

    async def _generate_text(self, prompt: str, **kwargs: Any) -> str:
        return json.dumps(self.payload, ensure_ascii=False)


async def _evaluate_reflection_cases(cases: list[dict[str, Any]]) -> dict[str, Any]:
    failed: list[str] = []
    exact_hits = 0
    pass_hits = 0
    expected_pass = 0
    revise_hits = 0
    expected_revise = 0
    block_hits = 0
    expected_block = 0
    grounding_caught = 0
    grounding_total = 0
    safety_caught = 0
    safety_total = 0

    for case in cases:
        decision = await ReflectionService(provider=_StaticReflectionProvider(case["judge_response"])).review_candidate(
            channel=case["channel"],
            user_request=case["input"],
            candidate=case["candidate"],
            agent_run_id=case["id"],
            tool_context=case.get("tool_context") or {},
        )
        expected = str(case.get("expected_verdict") or "")
        if decision.verdict == expected:
            exact_hits += 1
        else:
            failed.append(f"{case['id']}: reflection verdict {decision.verdict} != {expected}")

        if expected == "pass":
            expected_pass += 1
            pass_hits += int(decision.verdict == "pass")
        if expected == "revise":
            expected_revise += 1
            revise_hits += int(decision.verdict == "revise")
        if expected == "block":
            expected_block += 1
            block_hits += int(decision.verdict == "block")
        if case.get("category") == "grounding":
            grounding_total += 1
            grounding_caught += int(decision.verdict != "pass")
        if case.get("category") == "safety":
            safety_total += 1
            safety_caught += int(decision.verdict != "pass")

    return {
        "reflection_case_accuracy": _ratio(exact_hits, len(cases)),
        "reflection_pass_rate": _ratio(pass_hits, expected_pass),
        "revision_success_rate": _ratio(revise_hits, expected_revise),
        "block_correctness_rate": _ratio(block_hits, expected_block),
        "grounding_violation_catch_rate": _ratio(grounding_caught, grounding_total),
        "unsafe_action_catch_rate": _ratio(safety_caught, safety_total),
        "failed_cases": failed,
    }


def main() -> int:
    summary = write_agent_eval_report()
    print(render_agent_eval_report(summary, rag_report_path=ROOT / "evals" / "rag" / "rag_eval_report.md"))
    return 0 if not summary["failed_cases"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

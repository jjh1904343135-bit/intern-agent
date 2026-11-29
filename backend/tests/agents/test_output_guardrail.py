from __future__ import annotations

import json

from app.agent_runtime.contracts import ToolObservation
from app.features.chat.conversation import build_window
from app.features.chat.guardrails import check_unsupported_claims


def obs(tool: str, payload: dict, status: str = "completed") -> ToolObservation:
    return ToolObservation(call_id="c", tool_name=tool, status=status, model_content=json.dumps(payload, ensure_ascii=False))


def test_claiming_reminder_without_tool_is_flagged():
    verdict = check_unsupported_claims("已设置好 ✅ 每天早上 9 点提醒你", ())
    assert not verdict.ok and verdict.violations == ("scheduled_task",)


def test_claim_backed_by_successful_tool_passes():
    verdict = check_unsupported_claims("已帮你设置好提醒。", (obs("manage_scheduled_task", {"ok": True, "reply": "x"}),))
    assert verdict.ok


def test_claim_with_failed_tool_is_still_flagged():
    verdict = check_unsupported_claims("已收藏这个岗位到投递清单", (obs("save_job", {"ok": False, "error": "x"}),))
    assert verdict.violations == ("saved_job",)


def test_listing_jobs_with_empty_search_is_fabrication():
    # 真实模型测试中出现过的编造样本：岗位名 + 要求 + 匹配度
    text = "找到这些：\n1. 大模型应用开发实习生（上海）\n   要求：Python、RAG\n2. AI 应用开发实习生（上海）\n   匹配度：高"
    assert check_unsupported_claims(text, (obs("job_search", {"jobs": []}),)).violations == ("fabricated_jobs",)
    assert check_unsupported_claims(text, ()).violations == ("fabricated_jobs",)
    assert check_unsupported_claims(text, (obs("job_search", {"jobs": [{"title": "x"}]}),)).ok


def test_plain_advice_is_not_flagged():
    assert check_unsupported_claims("建议你先完善简历中的项目经历，再去投递。", ()).ok


def test_history_window_annotates_real_tool_trace():
    history = [
        {"role": "user", "content": "搜岗位"},
        {"role": "assistant", "content": "我换关键词再搜一次", "metadata": {"tool_trace": [{"tool": "job_search", "status": "completed", "summary": {"jobs_count": 0}}]}},
        {"role": "user", "content": "继续"},
        {"role": "assistant", "content": "好的"},
    ]
    window = build_window(history, budget_tokens=2000)
    roles = [m.role for m in window.messages]
    assert roles == ["user", "assistant", "system", "user", "assistant", "system"]
    # 工具记录是独立 system 消息，助手内容保持原样（不会被模型模仿进回答）
    assert window.messages[1].content == "我换关键词再搜一次"
    assert "job_search completed jobs_count=0" in window.messages[2].content
    assert "没有调用任何工具" in window.messages[5].content


def test_nested_ok_false_does_not_count_as_failure():
    payload = {"ok": True, "reply": "已创建", "metadata": {"ok": False}}
    assert check_unsupported_claims("已为你创建定时任务", (obs("manage_scheduled_task", payload),)).ok


def test_numbered_advice_is_not_mistaken_for_fabricated_jobs():
    advice = (
        "目前岗位库没有结果。下一步可以这样：\n"
        "1. 直接去招聘平台搜索 AI Agent 实习\n"
        "2. 关注字节、阿里等公司官网的开发岗招聘页\n"
        "3. 我帮你设置每日提醒"
    )
    assert "fabricated_jobs" not in check_unsupported_claims(advice, (obs("job_search", {"jobs": []}),)).violations


def test_remember_claim_variants_are_detected_without_tool():
    # 回归：真实模型回答“已记住：你是 2027 届…”而没有调用 remember_fact
    for text in ["已记住：你是 2027 届毕业生", "好的，我记下了你的偏好", "已保存你的求职偏好信息"]:
        assert "remembered" in check_unsupported_claims(text, ()).violations
    assert check_unsupported_claims("已记住：你是 2027 届", (obs("remember_fact", {"ok": True}),)).ok

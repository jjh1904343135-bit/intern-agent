"""聊天 Agent 端到端（HTTP + SSE + 数据库）：写工具执行、审批挂起与恢复、记忆写入。

用脚本化 provider 驱动真实的 ChatWorkflow / AgentRuntime / ChatToolSet / 数据库，
只替换“模型决策”这一层，从而确定性地验证整条链路。
"""

from __future__ import annotations

import json
import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.agent_runtime.contracts import StreamChunk, ToolCall
from app.core.database import session_local
from app.features.jobs.model import Job
from app.main import app

client = TestClient(app)


class ScriptedProvider:
    """每轮按脚本产出：tool_calls 或文本。工具调用参数可以是从上一轮观察中取值的函数。"""

    name = "scripted"
    model = "scripted-model"

    def __init__(self, script):
        self.script = list(script)
        self.calls = 0

    async def stream(self, messages, *, tools=None, response_schema=None, **kwargs):
        self.calls += 1
        if response_schema is not None:  # 后处理任务（记忆抽取等）
            yield StreamChunk(kind="token", text='{"facts": []}')
            yield StreamChunk(kind="done")
            return
        step = self.script.pop(0) if self.script else "完成。"
        if callable(step):
            step = step(messages)
        if isinstance(step, tuple):  # (前置话术, 工具调用)：同一轮先说一句再调用工具
            preface, step = step
            yield StreamChunk(kind="token", text=preface)
        if isinstance(step, ToolCall):
            yield StreamChunk(kind="tool_calls", tool_calls=(step,))
            yield StreamChunk(kind="done", finish_reason="tool_calls")
            return
        for i in range(0, len(step), 4):
            yield StreamChunk(kind="token", text=step[i : i + 4])
        yield StreamChunk(kind="done", usage={"completion_tokens": len(step)})

    async def complete(self, *args, **kwargs):  # pragma: no cover - runtime uses stream
        raise AssertionError("stream expected")


def _events(body: str) -> list[dict]:
    out = []
    for chunk in body.strip().split("\n\n"):
        data = [line[6:] for line in chunk.splitlines() if line.startswith("data: ")]
        if data:
            out.append(json.loads("".join(data)))
    return out


@pytest.fixture()
def user(monkeypatch):
    monkeypatch.setattr("app.jobs.queue.enqueue", _noop_enqueue)
    email = f"agent-{uuid.uuid4().hex[:8]}@example.com"
    data = client.post("/api/v1/auth/register", json={"email": email, "password": "Test1234!", "name": "Agent"}).json()["data"]
    with session_local() as db:
        job = Job(
            external_id=f"agent-job-{uuid.uuid4().hex[:6]}",
            source="ashby",
            title="AI Agent Engineer Intern",
            company="Qingcheng",
            city="Shanghai",
            jd_text="LLM agent tool calling RAG",
            apply_url="https://example.com/job",
            is_active=True,
        )
        db.add(job)
        db.commit()
        job_id = str(job.id)
    return {"headers": {"Authorization": f"Bearer {data['access_token']}"}, "user_id": data["user_id"], "job_id": job_id}


async def _noop_enqueue(*args, **kwargs):
    return True


def _use(monkeypatch, provider):
    monkeypatch.setattr("app.features.chat.workflow.get_provider", lambda: provider)


def _chat(headers, message, session_id=""):
    with client.stream("POST", "/api/v1/chat/stream", headers=headers, json={"message": message, "session_id": session_id}) as resp:
        assert resp.status_code == 200
        return _events("".join(resp.iter_text()))


def test_low_risk_write_tool_executes_and_persists(monkeypatch, user):
    provider = ScriptedProvider([ToolCall("c1", "save_job", {"job_id": user["job_id"]}), "已加入投递清单。"])
    _use(monkeypatch, provider)

    events = _chat(user["headers"], "把这个岗位收藏一下")

    types = [e["type"] for e in events]
    assert types[0] == "start" and types[-1] == "end"
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["tool_name"] == "save_job" and result["status"] == "completed"
    with session_local() as db:
        status = db.execute(
            text("SELECT status FROM applications WHERE user_id = :u AND job_id = :j"),
            {"u": user["user_id"], "j": user["job_id"]},
        ).scalar_one()
    assert status == "saved"
    assert events[-1]["metadata"]["intent"] == "job_search"
    assert "save_job" in events[-1]["metadata"]["tools"]


def test_high_risk_write_suspends_then_resume_executes(monkeypatch, user):
    # 先收藏一个岗位，拿到 application_id
    _use(monkeypatch, ScriptedProvider([ToolCall("c0", "save_job", {"job_id": user["job_id"]}), "ok"]))
    _chat(user["headers"], "收藏")
    with session_local() as db:
        app_id = str(db.execute(text("SELECT id FROM applications WHERE user_id = :u"), {"u": user["user_id"]}).scalar_one())

    _use(monkeypatch, ScriptedProvider([("我来帮你更新状态。", ToolCall("w1", "update_application_status", {"application_id": app_id, "status": "opened"}))]))
    events = _chat(user["headers"], "我已经打开这个岗位了，帮我更新状态")

    approval = next(e for e in events if e["type"] == "approval_required")
    assert approval["calls"][0]["tool_name"] == "update_application_status"
    # 前置话术真流式外发，并作为挂起时的助手消息
    assert "".join(e["content_delta"] for e in events if e["type"] == "delta").startswith("我来帮你更新状态")
    assert events[-1]["metadata"]["status"] == "awaiting_approval"
    with session_local() as db:
        assert db.execute(text("SELECT status FROM applications WHERE id = :i"), {"i": app_id}).scalar_one() == "saved"
        assert db.execute(text("SELECT status FROM agent_checkpoints WHERE run_key = :r"), {"r": approval["run_key"]}).scalar_one() == "pending"

    _use(monkeypatch, ScriptedProvider(["状态已更新为已打开。"]))
    with client.stream(
        "POST",
        f"/api/v1/chat/runs/{approval['run_key']}/resume",
        headers=user["headers"],
        json={"decisions": [{"call_id": "w1", "approved": True}]},
    ) as resp:
        resumed = _events("".join(resp.iter_text()))

    assert [e["type"] for e in resumed if e["type"] in {"tool_call", "tool_result"}] == ["tool_call", "tool_result"]
    assert resumed[-1]["type"] == "end" and resumed[-1]["metadata"]["status"] == "ready"
    with session_local() as db:
        assert db.execute(text("SELECT status FROM applications WHERE id = :i"), {"i": app_id}).scalar_one() == "opened"
        assert db.execute(text("SELECT status FROM agent_checkpoints WHERE run_key = :r"), {"r": approval["run_key"]}).scalar_one() == "resolved"

    # 重复提交审批不会再次执行
    with client.stream(
        "POST", f"/api/v1/chat/runs/{approval['run_key']}/resume", headers=user["headers"], json={"decisions": [{"call_id": "w1", "approved": True}]}
    ) as resp:
        again = _events("".join(resp.iter_text()))
    assert again[-1]["type"] == "error" and again[-1]["code"] == 6011


def test_rejected_approval_never_executes(monkeypatch, user):
    _use(monkeypatch, ScriptedProvider([ToolCall("c0", "save_job", {"job_id": user["job_id"]}), "ok"]))
    _chat(user["headers"], "收藏")
    with session_local() as db:
        app_id = str(db.execute(text("SELECT id FROM applications WHERE user_id = :u"), {"u": user["user_id"]}).scalar_one())

    _use(monkeypatch, ScriptedProvider([ToolCall("w1", "update_application_status", {"application_id": app_id, "status": "closed"})]))
    run_key = next(e for e in _chat(user["headers"], "关掉这个投递") if e["type"] == "approval_required")["run_key"]

    _use(monkeypatch, ScriptedProvider(["好的，保持不变。"]))
    with client.stream(
        "POST", f"/api/v1/chat/runs/{run_key}/resume", headers=user["headers"], json={"decisions": [{"call_id": "w1", "approved": False, "reason": "先不关"}]}
    ) as resp:
        resumed = _events("".join(resp.iter_text()))

    assert next(e for e in resumed if e["type"] == "tool_result")["error_code"] == "approval_rejected"
    with session_local() as db:
        assert db.execute(text("SELECT status FROM applications WHERE id = :i"), {"i": app_id}).scalar_one() == "saved"


def test_other_user_cannot_resume_someone_elses_run(monkeypatch, user):
    _use(monkeypatch, ScriptedProvider([ToolCall("c0", "save_job", {"job_id": user["job_id"]}), "ok"]))
    _chat(user["headers"], "收藏")
    with session_local() as db:
        app_id = str(db.execute(text("SELECT id FROM applications WHERE user_id = :u"), {"u": user["user_id"]}).scalar_one())
    _use(monkeypatch, ScriptedProvider([ToolCall("w1", "update_application_status", {"application_id": app_id, "status": "closed"})]))
    run_key = next(e for e in _chat(user["headers"], "关掉") if e["type"] == "approval_required")["run_key"]

    other = client.post(
        "/api/v1/auth/register", json={"email": f"o-{uuid.uuid4().hex[:6]}@example.com", "password": "Test1234!", "name": "O"}
    ).json()["data"]
    with client.stream(
        "POST", f"/api/v1/chat/runs/{run_key}/resume", headers={"Authorization": f"Bearer {other['access_token']}"},
        json={"decisions": [{"call_id": "w1", "approved": True}]},
    ) as resp:
        events = _events("".join(resp.iter_text()))
    assert events[-1]["type"] == "error" and events[-1]["code"] == 6010


def test_remember_fact_upserts_long_term_memory(monkeypatch, user):
    _use(monkeypatch, ScriptedProvider([ToolCall("m1", "remember_fact", {"key": "target_city", "fact": "期望在上海工作", "category": "preference"}), "记住了。"]))
    events = _chat(user["headers"], "我以后只考虑上海的岗位")
    assert events[-1]["metadata"]["memory_updates"]["count"] == 1

    _use(monkeypatch, ScriptedProvider([ToolCall("m2", "remember_fact", {"key": "target_city", "fact": "期望在杭州工作", "category": "preference"}), "更新了。"]))
    _chat(user["headers"], "改主意了，去杭州")
    with session_local() as db:
        rows = db.execute(
            text("SELECT summary FROM assistant_memories WHERE user_id = :u AND key = 'target_city' AND deleted_at IS NULL"),
            {"u": user["user_id"]},
        ).scalars().all()
    assert rows == ["期望在杭州工作"]


def test_multi_turn_history_is_sent_as_real_messages(monkeypatch, user):
    seen = {}

    def capture(messages):
        seen["roles"] = [m.role for m in messages]
        return "第二轮回答"

    _use(monkeypatch, ScriptedProvider(["第一轮回答"]))
    first = _chat(user["headers"], "第一轮问题")
    session_id = first[-1]["conversation_id"]

    _use(monkeypatch, ScriptedProvider([capture]))
    _chat(user["headers"], "第二轮问题", session_id=session_id)

    # 历史为真实多轮消息；助手消息后附一条 system 工具记录（本例未调用工具）
    assert seen["roles"] == ["system", "user", "assistant", "system", "user"]


def test_guardrail_retracts_false_completion_and_runs_correction(monkeypatch, user):
    # 第一轮：没调用工具却声称“已设置好提醒”；纠正轮：调用工具后如实回答。
    provider = ScriptedProvider([
        "已设置好 ✅ 每天 9 点提醒你。",
        ToolCall("s1", "manage_scheduled_task", {"action": "create", "request": "每天早上9点提醒我看新岗位"}),
        "已为你创建每天 9 点的提醒。",
    ])
    _use(monkeypatch, provider)

    events = _chat(user["headers"], "每天早上9点提醒我看新岗位")
    types = [e["type"] for e in events]

    assert "retract" in types
    retract_at = types.index("retract")
    assert "tool_call" in types[retract_at:]
    final = events[-1]
    assert final["metadata"]["guardrail"] == {"violations": ["scheduled_task"], "corrected": True}
    assert "已设置好 ✅" not in final["full_content"]
    with session_local() as db:
        count = db.execute(text("SELECT count(*) FROM assistant_scheduled_tasks WHERE user_id = :u"), {"u": user["user_id"]}).scalar_one()
    assert count == 1

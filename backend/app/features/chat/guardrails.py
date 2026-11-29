"""输出护栏：拦截“声称完成了实际没做的操作”的幻觉。

真实模型测试中观察到的失败模式：上一轮模型说“我再搜一次”，下一轮在没有调用任何工具的情况下
直接编造岗位列表，或回答“已设置好提醒 ✅”。提示词里写“只有工具 ok=true 才能说完成”不够——
需要代码层面校验：回答中出现完成类声明，但本轮没有对应工具成功执行，即判定为虚假完成。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass

from app.agent_runtime.contracts import ToolObservation

# 声明类型 -> 能支撑该声明的工具
_CLAIMS: tuple[tuple[str, re.Pattern[str], frozenset[str]], ...] = (
    (
        "scheduled_task",
        re.compile(r"(已|帮你|为你)?(设置|设定|创建|安排)(好|了)?.{0,12}(提醒|定时|任务)|提醒.{0,6}(已|设置好)|已设置好"),
        frozenset({"manage_scheduled_task"}),
    ),
    (
        "saved_job",
        re.compile(r"已(经)?(收藏|加入|添加|保存).{0,10}(岗位|投递|清单|列表)"),
        frozenset({"save_job"}),
    ),
    (
        "status_updated",
        re.compile(r"(已|已经)(更新|修改|标记|改为|改成).{0,10}(状态|投递|已投|面试|关闭)"),
        frozenset({"update_application_status"}),
    ),
    (
        "remembered",
        # “已记住：…”“我记下了”“帮你记住了你的…”等多种说法（真实模型回答“已记住：你是 2027 届…”未被旧规则识别）
        re.compile(r"(已|已经|我|帮你)(记住|记下|记录)(了|好了|下来)?|已(保存|写入).{0,6}(记忆|偏好|信息)"),
        frozenset({"remember_fact"}),
    ),
)

# 编造岗位的特征：列表项里同时出现“公司/岗位名式”的标题和岗位要素（薪资/要求/匹配度/地点括注）。
# 只匹配“序号+岗位词”会把“1. 直接去招聘平台搜索”这类建议误判为编造（真实模型测试中出现过）。
_JOB_ITEM = re.compile(r"(?:^|\n)\s*(?:\d+[.、)]|[-•])\s*[^\n]{0,24}(?:实习生|工程师|开发岗|研究员)", re.M)
_JOB_DETAIL = re.compile(r"(要求|任职|薪资|月薪|日薪|匹配度|岗位职责|base|Base|\d+[kK])")

@dataclass(frozen=True)
class GuardrailVerdict:
    ok: bool
    violations: tuple[str, ...] = ()

    def correction_message(self) -> str:
        names = "、".join(self.violations)
        return (
            f"[系统校验] 你的回答声称完成了以下事项，但本轮并没有成功执行对应工具：{names}。"
            "请重新回答：如果确实需要执行，就先调用对应工具；如果工具没有返回结果（如岗位库为空），"
            "要如实告诉用户，不要编造岗位或声称已完成。"
        )


def _payload(obs: ToolObservation) -> dict:
    try:
        value = json.loads(obs.model_content)
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _succeeded(obs: ToolObservation) -> bool:
    # 只看顶层 ok 字段；嵌套字段里的 ok=false 不代表工具失败（子串匹配会误判）。
    return obs.status == "completed" and _payload(obs).get("ok", True) is not False


def check_unsupported_claims(text: str, observations: tuple[ToolObservation, ...]) -> GuardrailVerdict:
    succeeded = {obs.tool_name for obs in observations if _succeeded(obs)}
    violations: list[str] = []
    for name, pattern, tools in _CLAIMS:
        if pattern.search(text) and not (succeeded & tools):
            violations.append(name)
    if len(_JOB_ITEM.findall(text)) >= 2 and _JOB_DETAIL.search(text) and not _has_job_results(observations):
        violations.append("fabricated_jobs")
    return GuardrailVerdict(ok=not violations, violations=tuple(violations))


def _has_job_results(observations: tuple[ToolObservation, ...]) -> bool:
    for obs in observations:
        if obs.status != "completed":
            continue
        payload = _payload(obs)
        if obs.tool_name == "job_search" and payload.get("jobs"):
            return True
        if obs.tool_name == "application_list" and payload.get("items"):
            return True
    return False

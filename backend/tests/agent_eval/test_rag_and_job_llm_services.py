from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from app.agent_runtime.providers.base import LLMProvider
from app.features.jobs.match_explanation_task import JobMatchExplanationTask
from app.features.knowledge.rag import KnowledgeQueryRewriteTask


class JsonProvider(LLMProvider):
    def __init__(self, response: str) -> None:
        self.response = response
        self.prompts: list[str] = []

    @property
    def name(self) -> str:
        return "json-test"

    @property
    def configured(self) -> bool:
        return True

    @property
    def model(self) -> str:
        return "fake-json-model"

    async def _generate_text(self, prompt: str, **kwargs: Any) -> str:
        self.prompts.append(prompt)
        return self.response

    async def stream_generate(self, prompt: str, **kwargs: Any) -> AsyncIterator[str]:
        yield await self.generate(prompt, **kwargs)


def test_knowledge_query_planner_uses_llm_rewrite_plan() -> None:
    provider = JsonProvider(
        '{"queries":["MySQL 索引失效 常见原因","最左前缀 函数 隐式类型转换 like 前置通配符"],'
        '"keywords":["MySQL","索引失效","最左前缀","函数","隐式类型转换","like"],'
        '"rewrite_strategy":"llm_multi_query_v1"}'
    )

    plan = asyncio.run(KnowledgeQueryRewriteTask(provider=provider).rewrite("mysql 为什么有时候索引用不上"))

    assert plan["rewrite_strategy"] == "llm_multi_query_v1"
    assert "MySQL 索引失效 常见原因" in plan["queries"]
    assert "隐式类型转换" in plan["keywords"]


def test_job_match_explainer_uses_llm_evidence_chain() -> None:
    provider = JsonProvider(
        '{"explanation":"该岗位要求 Java、Redis 和接口开发，简历中的 InternAgent 后端模块可以支撑匹配。",'
        '"matched_skills":["Java","Redis"],"missing_skills":["高并发压测"],'
        '"strengths":["有后端项目证据"],"risks":["缺少量化指标"],'
        '"suggested_resume_improvements":["补充接口 QPS 和缓存命中率"],"application_priority":"high",'
        '"evidence":[{"resume_evidence":"InternAgent 后端模块","job_requirement":"熟悉 Java 和 Redis","supports":"后端开发能力"}]}'
    )

    result = asyncio.run(
        JobMatchExplanationTask(provider=provider).explain(
            job={"raw_title":"Java 后端开发实习生","company":"腾讯","jd_text":"熟悉 Java、Redis、接口开发"},
            resume_profile={"projects":[{"name":"InternAgent","description":"后端模块"}],"skills":["Java","Redis"]},
            score_dimensions=[{"dimension":"skill_match","score":0.8}],
        )
    )

    assert result["source"] == "llm"
    assert result["application_priority"] == "high"
    assert result["matched_skills"] == ["Java", "Redis"]
    assert result["evidence"][0]["job_requirement"] == "熟悉 Java 和 Redis"

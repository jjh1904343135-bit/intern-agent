---
name: news-search-tool
description: Use when searching current AI, Agent, LLM, RAG, internet, or technology news through the runtime news_search tool.
runtime_tool: news_search
runtime_kind: runtime
agent_scopes: chat,supervisor,chat_planner
---

# News Search Tool

## Tool Contract
Use this skill when the user asks for latest news, recent trends, current AI/Agent/LLM/RAG updates, or fresh technology market context. The runtime tool calls `NewsSearchService.search` through the in-process `news_search` handler.

Do not use this skill for stable Java/backend knowledge questions; use `knowledge_search` for interview-note facts and technical explanations.

## Script Usage
This skill has no application-data Python script yet. Runtime execution is handled by the backend `news_search` tool definition.

## Output Contract
The runtime tool returns compact JSON with `available`, `source`, `query`, `total`, `items[]`, `fallback_notice`, and optional `error_type`. Each item may include title, URL, source, published time, and summary.

## Answer Synthesis
Only summarize returned news items. Mention when news search is unavailable or when results are incomplete. Do not invent latest events, prices, hiring trends, or company news if the tool returns no evidence.

## Validation
Use chat planning tests to confirm latest/news questions select `news_search`, and runtime tests to confirm unavailable search returns a safe fallback notice.

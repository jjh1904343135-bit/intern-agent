---
name: memory-search-tool
description: Use when recalling the user's confirmed long-term memory (preferences, goals, experience, constraints) during a chat turn.
runtime_tool: memory_search
runtime_kind: runtime
agent_scopes: chat
---

# Memory Search Tool

## Tool Contract
Reads `assistant_memories` through the hybrid retriever (BM25 + dense + MMR) used for automatic recall.
Input: `query` (what to recall), optional `limit` (1-10). Read-only; returns `{available, count, items[{content, source}]}`.
Call it only when the answer depends on the user's background and the system prompt profile does not already contain it.

## Script Usage
This skill has no application-data Python script; the runtime handler lives in `backend/app/features/chat/tools.py`.

## Output Contract
`{"available": bool, "count": int, "items": [{"content": str, "source": str}]}`

## Answer Synthesis
Treat recalled items as the user's own past statements. Cite them naturally ("你之前提到希望在上海工作"),
never invent memories that were not returned, and ask the user when nothing relevant is found.

## Validation
Covered by `backend/tests/chat` and `backend/tests/memory`; the live agent eval checks the model calls it only when the profile lacks the fact.

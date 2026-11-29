---
name: remember-fact-tool
description: Use when the user explicitly states a durable fact about themselves that should be remembered across sessions.
runtime_tool: remember_fact
runtime_kind: runtime
agent_scopes: chat
---

# Remember Fact Tool

## Tool Contract
Low-risk write (user-owned, reversible): upserts into `assistant_memories` keyed by `(user, scope, key)`.
Input: `key` (stable snake_case such as `target_city`), `fact` (one Chinese sentence), `category`
(preference | goal | experience | constraint | profile). Re-using a key overwrites the old fact.
Do not store one-off questions, assistant statements, or guesses.

## Script Usage
This skill has no application-data Python script; the runtime handler lives in `backend/app/features/chat/tools.py`.

## Output Contract
`{"ok": true, "key": str, "memory_id": str, "summary": str}` or `{"ok": false, "error": str}`

## Answer Synthesis
Confirm briefly what was remembered only when the tool returns `ok=true`. Do not announce memory writes
that failed.

## Validation
Covered by `backend/tests/agents/test_chat_agent_tools.py` (upsert by key, overwrite semantics).

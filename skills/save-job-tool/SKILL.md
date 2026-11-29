---
name: save-job-tool
description: Use when adding a job from search results to the user's local application tracker without applying externally.
runtime_tool: save_job
runtime_kind: runtime
agent_scopes: chat
---

# Save Job Tool

## Tool Contract
Low-risk write: creates a local `applications` row with status `saved`. It never submits anything to an
external site. `job_id` must come from a previous `job_search` observation; optional `note`.

## Script Usage
This skill has no application-data Python script; the runtime handler lives in `backend/app/features/chat/tools.py`.

## Output Contract
`{"ok": true, "application_id": str, "status": "saved", "job": {...}}` or `{"ok": false, "error": str, "code": int}`

## Answer Synthesis
Say the job was added to the tracker (not "applied") only when `ok=true`, and point the user to the
original posting URL for the real application.

## Validation
Covered by `backend/tests/agents/test_chat_agent_tools.py`; never touches external sites.

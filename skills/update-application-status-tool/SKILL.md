---
name: update-application-status-tool
description: Use when changing the status of a tracked application; the runtime requires human approval before execution.
runtime_tool: update_application_status
runtime_kind: runtime
agent_scopes: chat
---

# Update Application Status Tool

## Tool Contract
High-risk write: requires explicit user approval. The runtime suspends the run, persists a checkpoint and
emits `approval_required`; the tool only executes after `POST /api/v1/chat/runs/{run_key}/resume`.
Input: `application_id` (from `application_list`), `status` (opened | applied_manual | waiting_feedback |
interviewing | closed). Business transition rules in `ApplicationService` still apply.

## Script Usage
This skill has no application-data Python script; the runtime handler lives in `backend/app/features/chat/tools.py`.

## Output Contract
`{"ok": true, "application_id": str, "status": str, "timeline": [str]}`; before approval the SSE stream emits `approval_required`.

## Answer Synthesis
Before approval, explain what will change and wait. After execution report the new status and timeline;
if rejected, do not retry and offer alternatives.

## Validation
Covered by `backend/tests/agents/test_runtime_streaming_and_approval.py` and the chat approval API tests.

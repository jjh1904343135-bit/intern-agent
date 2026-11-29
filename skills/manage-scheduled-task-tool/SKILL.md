---
name: manage-scheduled-task-tool
description: Use when the user wants to create, list, pause, resume or cancel reminders and scheduled tasks.
runtime_tool: manage_scheduled_task
runtime_kind: runtime
agent_scopes: chat,telegram
---

# Manage Scheduled Task Tool

## Tool Contract
Low-risk write on user-owned tasks. The agent decides *whether* to schedule and *what*; time parsing stays
deterministic (rule parser first, constrained LLM extraction as fallback) inside `ScheduledTaskService`.
Input: `action` (create | list | pause | resume | cancel), `request` (natural language containing the
time and the task, or the task name/ID for pause/resume/cancel). Tasks run later with a safe tool allowlist.

## Script Usage
This skill has no application-data Python script; the runtime handler lives in `backend/app/features/chat/tools.py`.

## Output Contract
`{"ok": bool, "action": str, "reply": str, "metadata": {...}}` or `{"ok": false, "error": "schedule_not_understood", "hint": str}`

## Answer Synthesis
Relay the service `reply` (next run time, delivery channel). When `schedule_not_understood` is returned,
ask the user for a concrete time instead of guessing.

## Validation
Covered by `backend/tests/scheduled_tasks` and the Telegram bridge scheduling test.

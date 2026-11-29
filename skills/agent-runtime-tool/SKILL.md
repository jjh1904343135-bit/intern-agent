---
name: agent-runtime-tool
description: Use when explaining or debugging the Qingcheng AI agent runtime loop, tool visibility, write-tool approval and checkpoint resume.
runtime_tool: agent_runtime_inspection
runtime_kind: diagnostic
agent_scopes: diagnostic
---

# Agent Runtime Tool

## Tool Contract
Diagnostic skill describing `backend/app/agent_runtime/runtime.py`:
- `AgentRuntime.run()` streams `round / token / tool_call / tool_result / approval_required / error / done` events.
- The chat agent sees the full toolset (`CHAT_AGENT_TOOLS`); there is no keyword intent router.
- Read tools always run. Low-risk write tools run directly in interactive sessions. High-risk write tools
  (`requires_approval=True`) suspend the run into a `RuntimeCheckpoint` stored in `agent_checkpoints`.
- `POST /api/v1/chat/runs/{run_key}/resume` resumes with approve / reject / edited-argument decisions.
- Validation errors are returned to the model with the expected schema so it can self-correct.

## Script Usage
This skill has no application-data Python script; inspect runs through `agent_runs` / `agent_steps` and the SSE stream.

## Output Contract
Explain the observed event sequence, which tools were visible, and why a call was executed, rejected or suspended.

## Answer Synthesis
Ground explanations in recorded `agent_steps` rows; never reconstruct hidden prompts.

## Validation
`backend/tests/agents/test_runtime_streaming_and_approval.py` and `backend/tests/agents/test_unified_agent_runtime.py`.

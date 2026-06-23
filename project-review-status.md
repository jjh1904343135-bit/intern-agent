# Project Review Status

Updated: 2026-06-23

## Current Focus

Qingcheng AI has been narrowed toward two internship-interview storylines:

1. Verifiable Agent/RAG engineering.
2. Stateful job-seeking business loop.

This update adds a project-native Reflection/Judge Agent so generated outputs are not accepted only because a pytest assertion or prompt happened to pass once.

## Reflection Agent Status

Implemented:

- `ReflectionService.review_or_degrade(...)` with blocking review before user-visible delivery.
- `ReflectionAgent` backed by the existing LLM provider abstraction.
- Prompt templates under `backend/app/prompts/templates/reflection/`:
  - `general_judge.yaml`
  - `rag_judge.yaml`
  - `interview_judge.yaml`
  - `notification_judge.yaml`
  - `revision.yaml`
- Revision loop capped at 2 attempts.
- High-risk fallback behavior when the Reflection model is unavailable.
- Metadata fields:
  - `reflection_verdict`
  - `reflection_status`
  - `reflection_scores`
  - `reflection_issues_count`
  - `reflection_attempts`
  - `reflection_model`
  - `reflection_evidence_refs`
- Connected output paths:
  - Web AI assistant chat stream.
  - AI assistant memory command replies.
  - Scheduled task creation/execution responses through ChatService.
  - Interview assistant streaming feedback.
  - Proactive Telegram notifications.

Known boundary:

- Deterministic Telegram command replies are still mostly system-template replies, not full Agent outputs. They remain low-risk operational messages.
- Reflection Agent reviews summaries and evidence, not hidden chain-of-thought.

## Evaluation Status

Implemented:

- `backend/tests/agent_eval/golden_cases/reflection_cases.jsonl`
- `backend/tests/agent_eval/test_reflection_agent.py`
- `backend/tests/agent_eval/test_reflection_policy.py`
- `backend/evals/agent/run_agent_eval.py` now includes Reflection metrics.
- `docs/evaluation/agent-rag-eval-report.md` refreshed.

Current generated metrics:

| Metric | Value |
| --- | ---: |
| Intent Accuracy | 1.00 |
| Tool Call Accuracy | 1.00 |
| Argument Accuracy | 1.00 |
| Job Match Explanation Rate | 1.00 |
| Resume Rubric Compliance | 1.00 |
| Interview Follow-up Hit Rate | 1.00 |
| RAG Grounding Rate | 1.00 |
| Reflection Case Accuracy | 1.00 |
| Reflection Pass Rate | 1.00 |
| Revision Success Rate | 1.00 |
| Block Correctness Rate | 1.00 |
| Grounding Violation Catch Rate | 1.00 |
| Unsafe Action Catch Rate | 1.00 |

## Verification Run

Passed locally without Docker:

```powershell
cd D:\codex\intern-agent\backend
pytest tests\agent_eval -q
pytest tests\chat\test_chat_service_custom_runtime.py -q
python -m evals.agent.run_agent_eval
```

Results:

- `tests/agent_eval`: 35 passed.
- `tests/chat/test_chat_service_custom_runtime.py`: 6 passed.
- Reflection targeted tests: 10 passed.
- Agent eval report: no failed cases.

Blocked locally:

```powershell
pytest tests\chat tests\telegram -q
```

Reason:

- Docker Desktop was not running, and host-side pytest tried to resolve PostgreSQL hostname `postgres`, which only exists inside the Docker Compose network.
- Error: `could not translate host name "postgres" to address`.

Recommended next verification after Docker starts:

```powershell
docker compose up -d postgres redis qdrant
docker compose run --rm api pytest tests/chat tests/telegram -q
```

## Interview Agent Adjustment

During verification, `test_interview_followup_policy.py` exposed a fallback evaluator weakness:

- Chinese project ownership patterns like `我在 InternAgent 负责...` were under-scored.
- Concrete tech stacks such as FastAPI/Qdrant/RAG/pytest were not contributing enough to specificity.

Fix:

- Expanded ownership signal detection.
- Let concrete mentioned skills raise fallback specificity.

This keeps LLM as the main evaluator, while making the rule fallback less brittle.

## Security Boundary Update

`docs/security/llm-risk-boundaries.md` now includes Reflection as a lightweight output gate. Reflection is a reviewer, not an executor:

- It cannot call tools.
- It cannot write databases directly.
- It cannot expose hidden prompts or chain-of-thought.
- It can pass, request revision, or block/degrade the candidate answer.

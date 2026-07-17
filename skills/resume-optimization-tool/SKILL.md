---
name: resume-optimization-tool
description: Use when reading an existing resume optimization report inside the Agent runtime; generating a new report requires the explicit resume API or CLI.
runtime_tool: resume_optimization_report
runtime_kind: runtime
agent_scopes: chat,supervisor,chat_planner,interview
---

# Resume Optimization Tool

## Tool Contract
The autonomous Agent tool only reads an existing structured resume optimization report. It never creates or updates a report. Generation is an explicit user action through the resume optimization API or the CLI script below.

Required context:
- A parsed default resume, or an explicit `resume_id`.
- One target source: `job_id`, `raw_jd`, or `target_role`.

The tool must not invent companies, schools, dates, awards, metrics, or responsibilities. If the JD is missing, mark the result as `workable` with assumptions and lower confidence.

## Script Usage
Run inside the API container:
```powershell
docker compose exec api python /app/skills/resume-optimization-tool/scripts/optimize_resume.py --email admin@example.com --target-role "AI Agent 工程师实习生"
```

The CLI is an explicit write operation, not an autonomous Agent tool. Inputs: `--user-id` or `--email`, optional `--resume-id`, optional `--job-id`, optional `--target-role`.

## Output Contract
The runtime output includes `available`, `optimization_id`, `input_health`, `target_profile`, `experience_mapping`, `rewrite_suggestions`, `quality_gate`, and `interview_handoff`.

## Answer Synthesis
Summarize the target positioning, the safest bullet rewrites, evidence gaps, and interview follow-ups. If `resume_already_submitted=true`, do not suggest changing the already-submitted document; provide interview talk tracks and risk repair.

## Validation
```powershell
python skills/resume-optimization-tool/scripts/optimize_resume.py --self-test
python skills/resume-optimization-tool/scripts/optimize_resume.py --help
docker compose exec api pytest tests/resume/test_resume_optimization.py tests/skills/test_runtime_skill_registry.py -q
```

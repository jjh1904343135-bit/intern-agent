class ResumeScoringAgent:
    agent_name = "resume_scorer"
    assistant_type = "resume_assistant"
    runtime_owned = True
    runtime_mode = "structured"
    system_template_id = "resume/score"
    temperature = 0.1
    max_tokens = 1600

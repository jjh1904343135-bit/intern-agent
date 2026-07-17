class ResumeParserAgent:
    agent_name = "resume_parser"
    assistant_type = "resume_assistant"
    runtime_owned = True
    runtime_mode = "structured"
    system_template_id = "resume/parse"
    temperature = 0.0
    max_tokens = 900

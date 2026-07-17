class ResumeOptimizationAgent:
    agent_name = "resume_optimizer"
    assistant_type = "resume_assistant"
    runtime_owned = True
    runtime_mode = "structured"
    system_template_id = "resume/optimization"
    temperature = 0.1
    max_tokens = 2200

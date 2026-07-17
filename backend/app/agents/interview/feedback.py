class InterviewFeedbackAgent:
    agent_name = "interview_feedback"
    assistant_type = "interview_assistant"
    runtime_owned = True
    runtime_mode = "state_machine"
    system_template_id = "interview/feedback"
    temperature = 0.2
    max_tokens = 500

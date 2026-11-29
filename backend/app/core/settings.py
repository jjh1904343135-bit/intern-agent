from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_JWT_SECRET = "intern-agent-dev-secret"
DEV_POSTGRES_PASSWORD = "intern123"
DEV_ENVS = {"dev", "test", "local"}


class Settings(BaseSettings):
    app_name: str = "InternAgent API"
    app_env: str = "dev"
    app_port: int = 8000
    llm_provider: str = "mock"

    postgres_db: str = "internagent"
    postgres_user: str = "intern"
    postgres_password: str = DEV_POSTGRES_PASSWORD
    postgres_port: int = 5432
    database_url: str | None = None

    redis_url: str = "redis://redis:6379/0"
    rate_limit_enabled: bool = True
    rate_limit_login_per_minute: int = 10
    rate_limit_llm_per_minute: int = 20
    log_level: str = "INFO"
    log_json: bool = True
    cors_origins: str = "http://localhost:3000"

    jwt_secret_key: str = DEV_JWT_SECRET
    default_admin_password: str | None = None
    jwt_algorithm: str = "HS256"
    access_token_expire_seconds: int = 900
    refresh_token_expire_days: int = 7
    resume_storage_dir: str = "/app/runtime/resumes"
    ai_assistant_memory_dir: str = "/app/runtime/ai_assistant_memory"
    memory_runtime_root: str = "/app/runtime"
    resume_worker_interval_seconds: int = 2
    qdrant_url: str = "http://qdrant:6333"
    qdrant_api_key: str | None = None
    qdrant_jobs_collection: str = "jobs"
    qdrant_resumes_collection: str = "resumes"
    qdrant_knowledge_collection: str = "knowledge_chunks"
    qdrant_memory_collection: str = "memory_chunks"
    fastembed_model: str = "BAAI/bge-small-en-v1.5"
    embedding_provider: str = "dashscope"
    embedding_model: str = "text-embedding-v4"
    embedding_dimensions: int = 1024
    dashscope_api_key: str | None = None
    dashscope_base_url: str = "https://dashscope.aliyuncs.com"
    # Day 7 只预留 Claude 接入位置，当前仍然走规则引擎，不发起外部请求。
    # Ollama 原生 /api/chat（主力本地模型）
    ollama_base_url: str | None = None
    ollama_model: str = "qwen3.8:27b"
    ollama_timeout_seconds: float = 300.0
    ollama_think: bool = False
    ollama_keep_alive: str = "30m"
    ollama_num_ctx: int = 16384

    claude_api_key: str | None = None
    claude_base_url: str | None = None
    claude_model: str = "gemma4:26b"
    claude_transport: str = "ollama_generate"
    claude_timeout_seconds: int = 120
    llm_fallback_chain: str = "claude,qwen,anthropic_proxy"
    qwen_api_key: str | None = None
    qwen_base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    qwen_model: str = "qwen-plus"
    qwen_timeout_seconds: int = 90
    anthropic_api_key: str | None = None
    anthropic_base_url: str | None = None
    anthropic_model: str | None = None
    anthropic_default_opus_model: str | None = None
    anthropic_default_sonnet_model: str | None = None
    anthropic_default_haiku_model: str | None = None
    anthropic_timeout_seconds: int = 120
    llm_context_window_tokens: int = 8192
    llm_context_compression_ratio: float = 0.5
    llm_context_reserved_output_tokens: int = 900
    chat_llm_planner_enabled: bool = True
    chat_llm_planner_max_tokens: int = 500
    agent_max_model_rounds: int = 6
    chat_history_token_budget: int = 6000
    chat_reflection_mode: str = "evidence"  # off | evidence | always
    agent_max_tool_calls: int = 8
    agent_tool_timeout_seconds: float = 30.0
    agent_tool_result_char_limit: int = 12000
    dream_enabled: bool = True
    dream_interval_hours: int = 2
    dream_max_batch_size: int = 20
    dream_max_iterations: int = 15
    dream_model_override: str | None = None
    memory_rag_limit: int = 5
    # 交叉编码器重排：置空则只用启发式加权重排
    rerank_model: str = "BAAI/bge-reranker-base"
    rerank_cache_dir: str | None = None
    rerank_model_path: str | None = None  # 本地 ONNX 模型目录（离线/内网部署，优先于在线下载）
    rerank_local_only: bool = True  # 只用本地已下载模型，避免请求路径里触发 1GB 下载
    rerank_weight: float = 0.7  # 最终分 = w*交叉编码器 + (1-w)*启发式
    memory_auto_confirm_threshold: float = 0.8
    memory_mmr_lambda: float = 0.75
    memory_context_char_limit: int = 2400
    serpapi_api_key: str | None = None
    apify_token: str | None = None
    enable_tavily_job_search: bool = False
    tavily_api_key: str | None = None
    tavily_max_results: int = 10
    tavily_search_depth: str = "basic"
    tavily_country: str = "china"
    tavily_news_include_domains: str = (
        "qbitai.com,jiqizhixin.com,infoq.cn,36kr.com,"
        "huggingface.co,openai.com,anthropic.com,deepmind.google,"
        "techcrunch.com,theverge.com"
    )
    enable_global_ats: bool = False
    enable_liepin_mcp: bool = False
    liepin_mcp_url: str | None = None
    liepin_mcp_token: str | None = None
    liepin_mcp_tool_name: str | None = None
    liepin_mcp_queries: str = "产品经理@北京;Java@北京;Java@上海;Java@深圳;后端开发@深圳;前端开发@上海;测试开发@杭州;算法工程师@北京;数据分析@上海;运营@杭州;市场@广州;销售@成都;财务@北京;人力资源@上海"
    liepin_mcp_limit_per_query: int = 10
    liepin_mcp_timeout_seconds: int = 30

    telegram_enabled: bool = False
    telegram_bot_token: str | None = None
    telegram_allowed_chat_ids: str = ""
    telegram_default_user_email: str | None = None
    telegram_poll_timeout_seconds: int = 0
    telegram_poll_limit: int = 20
    telegram_timezone: str = "Asia/Shanghai"
    telegram_quiet_start_hour: int = 23
    telegram_quiet_end_hour: int = 8
    telegram_daily_push_limit: int = 3
    telegram_same_type_cooldown_hours: int = 12
    telegram_notification_tick_seconds: int = 300
    telegram_bind_code_ttl_minutes: int = 10
    proactive_daily_max: int = 1
    proactive_tick_prob: float = 0.2
    proactive_min_energy: float = 0.3
    proactive_enable_job_discovery: bool = True
    proactive_enable_news_discovery: bool = True

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    @model_validator(mode="after")
    def _reject_dev_secrets_outside_dev(self) -> "Settings":
        """开发默认值只允许在 dev/test 使用，生产环境缺配置时启动即失败。"""
        if self.app_env in DEV_ENVS:
            return self
        problems = []
        if self.jwt_secret_key == DEV_JWT_SECRET or len(self.jwt_secret_key) < 32:
            problems.append("JWT_SECRET_KEY must be set to a random value of at least 32 chars")
        if self.postgres_password == DEV_POSTGRES_PASSWORD and not self.database_url:
            problems.append("POSTGRES_PASSWORD must be set")
        if problems:
            raise ValueError(f"Insecure settings for APP_ENV={self.app_env}: " + "; ".join(problems))
        return self


settings = Settings()

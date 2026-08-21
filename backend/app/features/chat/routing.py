from __future__ import annotations

from dataclasses import dataclass

from app.agent_runtime.tools import tools_for_intent


@dataclass(frozen=True)
class ChatRoute:
    intent: str
    visible_tools: tuple[str, ...]
    response_contract: str


class ChatRoutePolicy:
    """确定性路由只决定权限边界，不替模型选择具体工具或参数。"""

    _CONTRACTS = {
        "job_search": "包含已识别条件、真实岗位、匹配原因、缺失技能和投递建议；不得编造岗位。",
        "resume_review": "包含简历风险、修改依据和下一步；不得编造候选人经历。",
        "interview_practice": "包含目标岗位、练习重点和下一步；技术事实需要知识库证据。",
        "application_tracking": "包含待跟进事项和下一步；不得声称已完成外部投递。",
        "career_coaching": "包含明确结论、依据和下一步；证据不足时必须说明。",
    }

    def route(self, message: str) -> ChatRoute:
        intent = self._detect_intent(message)
        tools = tools_for_intent(intent, agent_name="chat")
        if intent != "job_search" and self._needs_knowledge(message, intent) and "knowledge_search" not in tools:
            tools.append("knowledge_search")
        if self._looks_like_news(message):
            if "news_search" not in tools:
                tools.append("news_search")
            if "job_search" in tools and not self._looks_like_job_search(message):
                tools.remove("job_search")
        return ChatRoute(
            intent=intent,
            visible_tools=tuple(tools),
            response_contract=self._CONTRACTS[intent],
        )

    @classmethod
    def _detect_intent(cls, message: str) -> str:
        lowered = message.lower()
        if any(token in message for token in ["已经投", "投了", "申请", "进度", "跟进", "等待反馈"]) or "application" in lowered:
            return "application_tracking"
        if cls._needs_knowledge(message, "career_coaching") and any(token in message for token in ["讲一下", "是什么", "怎么答", "八股", "技术面"]):
            return "career_coaching"
        if cls._looks_like_job_search(message):
            return "job_search"
        if any(token in message for token in ["简历", "评分", "风险", "修改"]) or "resume" in lowered:
            return "resume_review"
        if any(token in message for token in ["面试", "追问", "模拟"]) or "interview" in lowered:
            return "interview_practice"
        return "career_coaching"

    @staticmethod
    def _looks_like_job_search(message: str) -> bool:
        lowered = message.lower()
        direct = ["岗位", "实习", "投递", "职位", "招聘", "校招", "社招", "开发岗", "工作机会", "岗位机会", "找工作"]
        if any(token in message for token in direct) or "job" in lowered or "intern" in lowered:
            return True
        verbs = ["找", "搜", "搜索", "查", "看看", "推荐"]
        targets = [
            "腾讯", "阿里", "字节", "美团", "百度", "京东", "网易", "小米", "快手", "滴滴", "华为",
            "后端", "前端", "产品", "算法", "数据", "测试", "运营", "开发", "工程师", "Java", "Python", "Go",
            "北京", "上海", "深圳", "杭州", "广州", "成都",
        ]
        return any(token in message for token in verbs) and any(token in message for token in targets)

    @staticmethod
    def _looks_like_news(message: str) -> bool:
        lowered = message.lower()
        news = ["新闻", "资讯", "动态", "趋势", "最新", "热点", "news", "trend"]
        tech = ["ai", "agent", "大模型", "llm", "互联网", "技术", "人工智能", "rag", "智能体"]
        return any(token in lowered for token in news) and any(token in lowered for token in tech)

    @staticmethod
    def _needs_knowledge(message: str, intent: str) -> bool:
        technical = ["八股", "技术面", "java", "jvm", "spring", "mysql", "redis", "并发", "线程", "算法", "数据库", "后端", "项目追问", "面试题", "内存模型"]
        lowered = message.lower()
        return any(token in lowered for token in technical) or (
            intent in {"resume_review", "interview_practice"} and any(token in message for token in ["项目", "技术", "追问"])
        )

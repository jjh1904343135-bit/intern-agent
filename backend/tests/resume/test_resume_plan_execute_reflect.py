"""简历优化 Reflect 阶段：评审结论拆分通过/修订/拒绝；编造必拒。"""

from app.features.resumes.planner import apply_review, review_summary


def test_fabrication_is_rejected_even_if_scores_are_high():
    suggestions = [
        {"section": "projects", "original_bullet": "做了简单的文档检索", "optimized_bullet": "基于向量检索与分块实现 RAG，降低幻觉 40%"},
        {"section": "skills", "original_bullet": "Python, FastAPI", "optimized_bullet": "Python、FastAPI、LLM API 集成"},
        {"section": "projects", "original_bullet": "图书管理系统", "optimized_bullet": "图书管理系统（Java）"},
    ]
    verdicts = {
        0: {"verdict": "pass", "fabrication": True, "jd_relevance": 5, "improvement": 5, "feedback": "向量检索与 40% 原文没有"},
        1: {"verdict": "pass", "fabrication": False, "jd_relevance": 4, "improvement": 3, "feedback": "ok"},
        2: {"verdict": "revise", "fabrication": False, "jd_relevance": 2, "improvement": 2, "feedback": "与岗位无关"},
    }
    passed, revise, rejected = apply_review(suggestions, verdicts)
    # 评审误判 verdict=pass 但标了 fabrication=true 时，以编造为准拒绝
    assert [s["section"] for s in passed] == ["skills"]
    assert [s["original_bullet"] for s in revise] == ["图书管理系统"]
    assert rejected[0]["review"]["fabrication"] is True

    summary = review_summary(passed=passed, revised_ok=[], rejected=rejected, total=3, rounds=2)
    assert summary["fabrication_caught"] == 1 and summary["passed"] == 1 and summary["reflection_rounds"] == 2

from app.core.database import engine


def test_suite_never_points_at_dev_database():
    # 测试会 DELETE 整张表，必须连独立测试库
    assert engine.url.database.endswith("_test")

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from app.core.security import hash_password
from app.core.settings import DEV_ENVS, settings
from app.features.auth.repository import UserRepository

DEFAULT_ADMIN_ALIAS = "admin"
DEFAULT_ADMIN_EMAIL = "admin@example.com"
DEV_ADMIN_PASSWORD = "password"


def normalize_login_identifier(identifier: str) -> str:
    normalized = identifier.strip().lower()
    if normalized == DEFAULT_ADMIN_ALIAS:
        return DEFAULT_ADMIN_EMAIL
    return normalized


def _next_quota_reset_at() -> datetime:
    now = datetime.utcnow()
    year = now.year + (1 if now.month == 12 else 0)
    month = 1 if now.month == 12 else now.month + 1
    return datetime(year=year, month=month, day=1)


def _admin_password() -> str | None:
    if settings.default_admin_password:
        return settings.default_admin_password
    return DEV_ADMIN_PASSWORD if settings.app_env in DEV_ENVS else None


def ensure_default_admin_user(db: Session) -> None:
    """只在管理员不存在时创建；已存在则不触碰，避免每次启动重置密码。"""
    repository = UserRepository(db)
    if repository.get_by_email(DEFAULT_ADMIN_EMAIL) is not None:
        return
    password = _admin_password()
    if password is None:
        # 非开发环境且未配置 DEFAULT_ADMIN_PASSWORD 时不创建默认账号。
        return
    repository.create(
        email=DEFAULT_ADMIN_EMAIL,
        password_hash=hash_password(password),
        name=DEFAULT_ADMIN_ALIAS,
        quota_reset_at=_next_quota_reset_at(),
    )


def main() -> None:
    from app.core.database import session_local

    with session_local() as db:
        ensure_default_admin_user(db)


if __name__ == "__main__":
    main()

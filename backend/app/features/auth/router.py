from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.features.auth.repository import UserRepository
from app.features.auth.api_models import LoginRequest, RefreshRequest, RegisterRequest
from app.features.auth.service import AuthService
from app.core.redis import rate_limit
from app.core.settings import settings

router = APIRouter(prefix="/api/v1/auth", tags=["auth"])


@router.post("/register", status_code=201, dependencies=[rate_limit("auth", limit=settings.rate_limit_login_per_minute, window_seconds=60, by="ip")])
def register(payload: RegisterRequest, db: Session = Depends(get_db)):
    service = AuthService(UserRepository(db))
    data = service.register(email=payload.email, password=payload.password, name=payload.name)
    return {"code": 0, "data": data}


@router.post("/login", status_code=200, dependencies=[rate_limit("auth", limit=settings.rate_limit_login_per_minute, window_seconds=60, by="ip")])
def login(payload: LoginRequest, db: Session = Depends(get_db)):
    service = AuthService(UserRepository(db))
    data = service.login(email=payload.email, password=payload.password)
    return {"code": 0, "data": data}


@router.post("/refresh", status_code=200)
def refresh(payload: RefreshRequest, db: Session = Depends(get_db)):
    service = AuthService(UserRepository(db))
    data = service.refresh_access_token(refresh_token=payload.refresh_token)
    return {"code": 0, "data": data}
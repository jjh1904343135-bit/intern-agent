from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from app.core.database import get_db
from app.core.security import get_current_user_id
from app.features.dashboard.repository import DashboardRepository
from app.features.dashboard.service import DashboardService

router = APIRouter(prefix="/api/v1/dashboard", tags=["dashboard"])


@router.get("/summary")
def get_dashboard_summary(
    db: Session = Depends(get_db),
    user_id: str = Depends(get_current_user_id),
):
    service = DashboardService(DashboardRepository(db))
    data = service.get_summary(user_id=user_id)
    return {"code": 0, "data": data}

from fastapi import APIRouter, HTTPException, Request, Response, status
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from app.core.config import settings
from app.core.metrics import is_authorized

router = APIRouter()


@router.get("/metrics", include_in_schema=False)
async def metrics(request: Request):
    if not settings.metrics_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    if not is_authorized(request.headers.get("Authorization")):
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, headers={"WWW-Authenticate": "Bearer"})
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

from fastapi import APIRouter, HTTPException
from inspect import isawaitable

from app.services.admin_config import get_admin_config

router = APIRouter(prefix="/api/admin", tags=["service-admin"])


@router.get("/config")
async def _get_admin_config():
    try:
        result = get_admin_config()
        if isawaitable(result):
            result = await result
        return result
    except HTTPException:
        raise
    except Exception as exc:
        import logging as _logging
        _logging.getLogger(__name__).error('admin_config_error: %s', exc, exc_info=True)
        raise HTTPException(status_code=500, detail='Failed to load admin configuration') from exc

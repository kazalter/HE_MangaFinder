from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Work, WorkSource
from app.db.session import get_session
from app.modules.media.service import CoverCacheService
from app.providers.errors import ProviderError

router = APIRouter(prefix="/works", tags=["media"])
SessionDep = Annotated[Session, Depends(get_session)]
_SUPPORTED_PROVIDERS = frozenset({"nhentai", "wnacg", "hanimeone"})


@router.get("/{work_id}/cover", response_class=FileResponse)
async def work_cover(
    work_id: int, request: Request, session: SessionDep
) -> FileResponse:
    rows = list(
        session.execute(
            select(Work.cover_url, WorkSource.provider, WorkSource.external_id)
            .outerjoin(WorkSource, WorkSource.work_id == Work.id)
            .where(Work.id == work_id)
            .order_by(WorkSource.id)
        ).all()
    )
    if not rows or not rows[0][0]:
        raise HTTPException(status_code=404, detail="作品封面不存在")
    cover_url = str(rows[0][0])
    source = next(
        (
            (str(provider), str(external_id))
            for _, provider, external_id in rows
            if provider in _SUPPORTED_PROVIDERS and external_id
        ),
        None,
    )
    if source is None:
        raise HTTPException(status_code=409, detail="该历史来源不支持封面缓存")
    service: CoverCacheService = request.app.state.cover_cache
    try:
        raw_provider, external_id = source
        provider = "nhentai" if raw_provider == "hanimeone" else raw_provider
        cached = await service.get(provider, external_id, cover_url)
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return FileResponse(
        cached.path,
        media_type=cached.content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )

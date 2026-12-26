from dataclasses import asdict
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import WorkGroupMember, WorkSource
from app.db.session import get_session
from app.modules.catalog.operation_history import lock_catalog_write
from app.modules.catalog.repository import CatalogRepository
from app.modules.catalog.schemas import (
    ChapterRead,
    DownloadCreate,
    WorkRead,
    WorkSourceRead,
)
from app.modules.integrations.he_manager import check_library
from app.modules.jobs.download_state import download_states
from app.modules.jobs.repository import JobRepository
from app.modules.jobs.schemas import JobRead
from app.modules.media.urls import work_cover_url
from app.modules.system_config.security import require_admin
from app.providers.base import ProviderCapability
from app.providers.registry import ProviderRegistry

router = APIRouter(prefix="/works", tags=["works"])
SessionDep = Annotated[Session, Depends(get_session)]


@router.get("", response_model=list[WorkRead])
def list_works(session: SessionDep, author_id: int | None = None) -> list[WorkRead]:
    rows = CatalogRepository(session).list_for_author(author_id)
    return [
        WorkRead(
            id=work.id,
            title=work.title,
            description=work.description,
            cover_url=work_cover_url(work),
            status=work.status,
            year=work.year,
            language=work.language,
            tags=work.tags or [],
            discovered_at=discovered_at,
            sources=[
                WorkSourceRead(
                    provider=source.provider,
                    external_id=source.external_id,
                    source_url=source.source_url,
                    source_updated_at=source.source_updated_at,
                )
                for source in work.sources
            ],
        )
        for work, discovered_at in rows
    ]


@router.get("/{work_id}/chapters", response_model=list[ChapterRead])
async def list_chapters(
    work_id: int, provider: str, request: Request, session: SessionDep
) -> list[ChapterRead]:
    source = CatalogRepository(session).get_source(work_id, provider)
    if source is None:
        raise HTTPException(status_code=404, detail="作品来源不存在")
    registry: ProviderRegistry = request.app.state.providers
    source_provider = registry.get_optional(provider)
    if source_provider is None:
        raise HTTPException(status_code=409, detail="该来源已停用，只保留历史记录")
    if ProviderCapability.CHAPTER_LIST not in source_provider.capabilities:
        raise HTTPException(status_code=409, detail="该来源不提供章节列表")
    chapters = await source_provider.list_chapters(source.external_id)
    return [ChapterRead(**asdict(chapter)) for chapter in chapters]


@router.get("/{work_id}/library-check", dependencies=[Depends(require_admin)])
async def library_check(work_id: int, provider: str, session: SessionDep) -> dict:
    source = CatalogRepository(session).get_source(work_id, provider)
    if source is None:
        raise HTTPException(status_code=404, detail="作品来源不存在")
    return await check_library(get_settings(), source.work.title, source.source_url)


@router.post("/{work_id}/downloads", response_model=JobRead, status_code=status.HTTP_202_ACCEPTED)
async def download_chapter(
    work_id: int, payload: DownloadCreate, request: Request, session: SessionDep
) -> JobRead:
    source = CatalogRepository(session).get_source(work_id, payload.provider)
    if source is None:
        raise HTTPException(status_code=404, detail="作品来源不存在")
    registry: ProviderRegistry = request.app.state.providers
    source_provider = registry.get_optional(payload.provider)
    if source_provider is None:
        raise HTTPException(status_code=409, detail="该来源已停用，只保留历史记录")
    if ProviderCapability.DOWNLOAD not in source_provider.capabilities:
        raise HTTPException(status_code=409, detail="该来源不支持下载")
    result = await check_library(get_settings(), source.work.title, source.source_url)
    if result["status"] != "not_found" and not payload.confirm_library_risk:
        raise HTTPException(
            status_code=409, detail="HE Manager 检查发现已有作品或检查未完成，请确认后再下载"
        )
    if payload.expected_group_id is not None:
        # The edition may have been regrouped while Desk was open or while
        # checking HE. Serialize the final decision with the actual enqueue.
        lock_catalog_write(session)
        gid = payload.expected_group_id
        valid = session.scalar(
            select(WorkSource.id)
            .join(WorkGroupMember, WorkGroupMember.work_id == WorkSource.work_id)
            .where(
                WorkGroupMember.group_id == gid,
                WorkSource.work_id == work_id,
                WorkSource.provider == payload.provider,
                WorkSource.external_id == payload.expected_external_id,
            )
        )
        if (
            payload.provider in ("nhentai", "wnacg")
            and payload.chapter_id != payload.expected_external_id
        ):
            raise HTTPException(status_code=409, detail="章节与来源不符，请重新选择")
        if not valid or source.external_id != payload.expected_external_id:
            raise HTTPException(status_code=409, detail="来源或作品组已变更，请同步后重选")
        current = download_states(session, get_settings(), [gid]).get(gid)
        if current and current["status"] in ("pending", "running", "succeeded"):
            same = (work_id, payload.provider, payload.chapter_id) == (
                current["work_id"],
                current["provider"],
                current["chapter_id"],
            )
            if current["status"] == "succeeded":
                if not payload.confirm_library_risk:
                    raise HTTPException(status_code=409, detail="已有下载文件，请确认后再下载")
            elif not same:
                raise HTTPException(status_code=409, detail="另一版本正在下载，请刷新任务状态")
    job = JobRepository(session).enqueue_download(work_id, payload.provider, payload.chapter_id)
    session.commit()
    return JobRead.model_validate(job)

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import get_settings
from app.db.session import SessionLocal, engine, init_db
from app.modules.agent_review.router import router as agent_reviews_router
from app.modules.assistant.router import router as assistant_router
from app.modules.authors.router import router as authors_router
from app.modules.backup.router import router as backup_router
from app.modules.catalog.discovery_repository import DiscoveryRepository
from app.modules.catalog.downloads_router import router as downloads_router
from app.modules.catalog.groups_router import router as groups_router
from app.modules.catalog.image_search_router import router as image_search_router
from app.modules.catalog.operations_router import router as operations_router
from app.modules.catalog.router import router as catalog_router
from app.modules.catalog.scheduler import CatalogScheduler
from app.modules.catalog.series_router import router as series_router
from app.modules.dashboard.router import router as dashboard_router
from app.modules.integrations.router import router as integrations_router
from app.modules.jobs.repository import JobRepository
from app.modules.jobs.router import router as jobs_router
from app.modules.jobs.worker import (
    CoverWorkerThread,
    DownloadWorkerThread,
    GeneralWorkerThread,
    NotificationWorkerThread,
    SocialProcessingWorkerThread,
)
from app.modules.media.router import router as media_router
from app.modules.media.service import CoverCacheService
from app.modules.social.router import router as social_router
from app.modules.social.scheduler import SocialScheduler
from app.modules.sources.router import router as sources_router
from app.modules.system_config.repository import apply_runtime_overrides
from app.modules.system_config.router import router as system_config_router
from app.modules.system_config.security import protect_api_writes
from app.providers.registry import build_registry

settings = get_settings()


class _HealthAccessLogFilter(logging.Filter):
    """Drop routine 200 OK /api/health probes from uvicorn access logs."""

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 5:
            method, path, status_code = args[1], args[2], args[4]
            if method == "GET" and path == "/api/health" and int(status_code) == 200:
                return False
        message = record.getMessage()
        return '"GET /api/health ' not in message or '" 200' not in message


def _install_access_log_filter() -> None:
    access_logger = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _HealthAccessLogFilter) for f in access_logger.filters):
        access_logger.addFilter(_HealthAccessLogFilter())


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    _install_access_log_filter()
    init_db()
    with SessionLocal() as session:
        apply_runtime_overrides(session, settings)
        JobRepository(session).recover_interrupted()
        DiscoveryRepository(session).recover_interrupted(datetime.now(UTC))
    providers = build_registry(settings)
    app.state.providers = providers
    app.state.cover_cache = CoverCacheService(settings.cover_cache_dir, providers)
    general_worker = None
    download_worker = None
    cover_worker = None
    notification_worker = None
    social_processing_worker = None
    catalog_scheduler_task = None
    social_scheduler_task = None
    if settings.worker_enabled:
        general_worker = GeneralWorkerThread(settings)
        general_worker.start()
        download_worker = DownloadWorkerThread(settings)
        download_worker.start()
        cover_worker = CoverWorkerThread(settings)
        cover_worker.start()
        notification_worker = NotificationWorkerThread(settings)
        notification_worker.start()
        social_processing_worker = SocialProcessingWorkerThread(settings)
        social_processing_worker.start()
        catalog_scheduler_task = asyncio.create_task(CatalogScheduler(settings, providers).run())
    if settings.social_enabled:
        social_scheduler_task = asyncio.create_task(SocialScheduler(settings).run())
    yield
    tasks = [
        task
        for task in (
            catalog_scheduler_task,
            social_scheduler_task,
        )
        if task
    ]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    workers = [
        worker
        for worker in (
            general_worker,
            download_worker,
            cover_worker,
            notification_worker,
            social_processing_worker,
        )
        if worker is not None
    ]
    if workers:
        await asyncio.gather(*(worker.stop() for worker in workers), return_exceptions=True)
    await providers.close()
    engine.dispose()


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    lifespan=lifespan,
    dependencies=[Depends(protect_api_writes)],
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.get("/api/health", tags=["system"])
def health() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(authors_router, prefix="/api")
app.include_router(agent_reviews_router, prefix="/api")
app.include_router(assistant_router, prefix="/api")
app.include_router(backup_router, prefix="/api")
app.include_router(catalog_router, prefix="/api")
app.include_router(downloads_router, prefix="/api")
app.include_router(groups_router, prefix="/api")
app.include_router(operations_router, prefix="/api")
app.include_router(image_search_router, prefix="/api")
app.include_router(series_router, prefix="/api")
app.include_router(dashboard_router, prefix="/api")
app.include_router(integrations_router, prefix="/api")
app.include_router(jobs_router, prefix="/api")
app.include_router(media_router, prefix="/api")
app.include_router(sources_router, prefix="/api")
app.include_router(social_router, prefix="/api")
app.include_router(system_config_router, prefix="/api")

if settings.static_dir.exists():
    assets_dir = settings.static_dir / "assets"
    if assets_dir.exists():
        app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

    @app.get("/{path:path}", include_in_schema=False)
    def spa(path: str) -> FileResponse:
        if path == "api" or path.startswith("api/"):
            raise HTTPException(status_code=404, detail="Not Found")
        return FileResponse(settings.static_dir / "index.html")

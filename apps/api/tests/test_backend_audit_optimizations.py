import asyncio
import gc
import time
from datetime import UTC, datetime, timedelta
from io import BytesIO
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.config import Settings
from app.db.base import Base
from app.db.models import (
    ActivityItem,
    ActivityItemPost,
    AdminAccount,
    AdminSession,
    Author,
    AuthorWork,
    CatalogEvent,
    PlannedRelease,
    ReleaseSignal,
    ReleaseSignalPost,
    SocialAccount,
    SocialPost,
    Work,
    WorkFingerprint,
    WorkGroup,
    WorkGroupMember,
    WorkSource,
)
from app.db.session import configure_sqlite_engine, get_session, run_periodic_maintenance
from app.main import app
from app.modules.catalog.cover_fingerprint import fingerprint_image
from app.modules.catalog.incremental import prefetch_covers_for_page
from app.modules.dashboard.repository import DashboardRepository
from app.modules.jobs import worker as worker_module
from app.modules.jobs.worker import CoverWorkerThread
from app.modules.media.service import CoverCacheService
from app.modules.social.media_archive import SocialMediaArchive
from app.modules.social.router import (
    _activity_reads,
    _planned_release_reads,
    _signal_reads,
    social_status,
)
from app.providers.base import DiscoveredWork, RemoteImage
from app.providers.errors import classify_provider_error
from app.providers.registry import ProviderRegistry
from app.providers.wnacg import WnacgProvider


def test_unknown_api_route_returns_404_not_spa_html() -> None:
    client = TestClient(app)
    try:
        response = client.get("/api/does-not-exist-endpoint")
        assert response.status_code == 404
        assert response.json()["detail"] == "Not Found"
    finally:
        client.close()


def test_protect_api_writes_skips_db_session_on_get_requests() -> None:
    session_calls = 0

    def fail_if_called():
        nonlocal session_calls
        session_calls += 1
        raise AssertionError("GET /api/health should not open a DB session")

    app.dependency_overrides[get_session] = fail_if_called
    client = TestClient(app)
    try:
        response = client.get("/api/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        assert session_calls == 0
    finally:
        client.close()
        app.dependency_overrides.pop(get_session, None)


def test_classify_provider_error_distinguishes_connect_from_proxy() -> None:
    wnacg_connect = (
        "mignon p.1: WNACG 所有候选域名均不可用；"
        "www.wnacg.com: 连接失败（请检查网络、DNS 或代理）"
    )
    assert classify_provider_error(wnacg_connect) == "connection"
    assert classify_provider_error("nHentai 请求失败: 代理连接失败") == "proxy"
    assert classify_provider_error("ConnectError: proxy tunnel failed") == "proxy"


@pytest.mark.asyncio
async def test_wnacg_mirror_cooldown_prefers_healthy_mirror() -> None:
    requested_hosts: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested_hosts.append(request.url.host)
        if request.url.host == "dead.example":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(200, text="<html><body>ok</body></html>", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = WnacgProvider(
            user_agent="test",
            base_urls=["https://dead.example", "https://good.example"],
            client=client,
        )
        _, base1 = await provider._request_site("/search/")
        assert base1 == "https://good.example"
        assert requested_hosts == ["dead.example", "good.example"]

        # Simulate active mirror cleared; dead mirror should remain cooled down.
        provider._active_base_url = None
        _, base2 = await provider._request_site("/search/")
        assert base2 == "https://good.example"
        assert requested_hosts == ["dead.example", "good.example", "good.example"]


@pytest.mark.asyncio
async def test_prefetch_covers_preserves_detail_cover_on_warm_listing() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    now = datetime.now(UTC)

    image = Image.new("RGB", (200, 280), "#335577")
    fp = fingerprint_image(image)
    fp["source_url"] = "https://t.nhentai.net/galleries/99/cover.png"

    class CountingHasher:
        def __init__(self) -> None:
            self.calls = 0

        async def fingerprint_url(self, url, provider_name=None, external_id=None):
            self.calls += 1
            return dict(fp)

    with Session(engine) as session:
        author = Author(name="Artist")
        session.add(author)
        session.flush()
        work = Work(
            title="Work A",
            cover_url="https://t.nhentai.net/galleries/99/cover.png",
        )
        session.add(work)
        session.flush()
        session.add_all(
            [
                AuthorWork(author_id=author.id, work_id=work.id),
                WorkSource(
                    work_id=work.id,
                    provider="nhentai",
                    external_id="12345",
                    source_url="https://nhentai.net/g/12345/",
                    detail_fetched_at=now,
                ),
                WorkFingerprint(
                    work_id=work.id,
                    normalized_title="work a",
                    cover_fingerprint=fp,
                ),
            ]
        )
        session.commit()

        # Listing item carries thumb.png with is_detail_complete=False, detail_fetched=False.
        listing_item = DiscoveredWork(
            external_id="12345",
            title="Work A",
            source_url="https://nhentai.net/g/12345/",
            cover_url="https://t.nhentai.net/galleries/99/thumb.png",
            is_detail_complete=False,
            detail_fetched=False,
        )
        hasher = CountingHasher()
        prefetched = await prefetch_covers_for_page(
            session, author.id, "nhentai", [listing_item], hasher  # type: ignore[arg-type]
        )
        assert prefetched == {}
        assert hasher.calls == 0


@pytest.mark.asyncio
async def test_cover_cache_locks_are_garbage_collected(tmp_path: Path) -> None:
    class DummyProvider:
        name = "nhentai"

        async def fetch_cover(self, external_id: str, cover_url: str) -> RemoteImage:
            return RemoteImage(content=b"img", content_type="image/webp")

    service = CoverCacheService(tmp_path, ProviderRegistry([DummyProvider()]))  # type: ignore[list-item]
    await service.get("nhentai", "1", "https://t.nhentai.net/1.webp")
    await service.get("nhentai", "2", "https://t.nhentai.net/2.webp")
    gc.collect()
    assert len(service._locks) == 0


@pytest.mark.asyncio
async def test_social_media_cached_file_throttles_lru_touch(tmp_path: Path) -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    source = BytesIO()
    Image.new("RGB", (400, 400), "#336699").save(source, format="PNG")

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=source.getvalue())

    with Session(engine) as session:
        author = Author(name="Creator")
        session.add(author)
        session.flush()
        account = SocialAccount(author_id=author.id, handle="creator", status="confirmed")
        session.add(account)
        session.flush()
        url = "https://pbs.twimg.com/media/cache-hit.jpg"
        post = SocialPost(
            account_id=account.id,
            platform_post_id="p1",
            text="hello",
            url="https://x.com/creator/status/p1",
            media=[{"type": "image", "url": url}],
            links=[],
            raw_metadata={},
            content_hash="h1",
            posted_at=datetime.now(UTC),
        )
        session.add(post)
        session.flush()

        settings = Settings(social_media_dir=tmp_path, _env_file=None)
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            archive = SocialMediaArchive(session, settings, client)
            await archive.archive(post.id, 0, url)
            session.commit()

        # Immediate hit should NOT trigger an LRU write.
        hit = archive.cached_file(post.id, 0, url)
        assert hit is not None
        asset, path, touched = hit
        assert path.is_file()
        assert touched is False

        # Hit after >1h should mark touched=True.
        asset.last_accessed_at = datetime.now(UTC) - timedelta(hours=2)
        session.commit()
        hit2 = archive.cached_file(post.id, 0, url)
        assert hit2 is not None
        assert hit2[2] is True


def test_dashboard_inbox_and_social_batches_avoid_n_plus_one_queries() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    now = datetime.now(UTC)

    with Session(engine) as session:
        author = Author(name="BatchAuthor")
        session.add(author)
        session.flush()
        account = SocialAccount(author_id=author.id, handle="batch_x", status="confirmed")
        session.add(account)
        session.flush()

        for idx in range(25):
            work = Work(
                title=f"Work {idx}",
                cover_url=f"https://t.nhentai.net/galleries/{idx}/cover.webp",
            )
            group = WorkGroup(title=f"Work {idx}", cover_url=work.cover_url)
            session.add_all([work, group])
            session.flush()
            session.add_all(
                [
                    WorkGroupMember(group_id=group.id, work_id=work.id),
                    WorkSource(
                        work_id=work.id,
                        provider="nhentai",
                        external_id=str(idx),
                        source_url=f"https://nhentai.net/g/{idx}/",
                    ),
                    CatalogEvent(
                        author_id=author.id,
                        group_id=group.id,
                        work_id=work.id,
                        provider="nhentai",
                        external_id=str(idx),
                        event_type="work_discovered",
                        title=work.title,
                    ),
                ]
            )
            post = SocialPost(
                account_id=account.id,
                platform_post_id=f"post-{idx}",
                text=f"Update {idx}",
                url=f"https://x.com/batch_x/status/{idx}",
                media=[],
                links=[],
                raw_metadata={},
                content_hash=f"ch-{idx}",
                posted_at=now - timedelta(minutes=idx),
            )
            session.add(post)
            session.flush()
            activity = ActivityItem(
                author_id=author.id,
                cluster_key=f"act-{idx}",
                primary_post_id=post.id,
                category="update",
                headline=f"Headline {idx}",
                summary=f"Summary {idx}",
                importance="normal",
                confidence=0.9,
                started_at=now,
                ended_at=now,
            )
            planned = PlannedRelease(
                author_id=author.id,
                title=f"Planned {idx}",
                normalized_title=f"planned {idx}",
                status="announced",
            )
            session.add_all([activity, planned])
            session.flush()
            signal = ReleaseSignal(
                author_id=author.id,
                primary_post_id=post.id,
                planned_release_id=planned.id,
                cluster_key=f"sig-{idx}",
                kind="new_release",
                title=f"Planned {idx}",
                confidence=0.95,
                status="confirmed",
            )
            session.add(signal)
            session.flush()
            session.add_all(
                [
                    ActivityItemPost(activity_id=activity.id, post_id=post.id),
                    ReleaseSignalPost(signal_id=signal.id, post_id=post.id),
                ]
            )
        session.commit()

    def count_queries(fn):
        queries = 0

        def before_cursor_execute(*_args):
            nonlocal queries
            queries += 1

        event.listen(engine, "before_cursor_execute", before_cursor_execute)
        try:
            with Session(engine) as s:
                result = fn(s)
        finally:
            event.remove(engine, "before_cursor_execute", before_cursor_execute)
        return result, queries

    inbox_items, inbox_q = count_queries(
        lambda s: DashboardRepository(s).inbox(state="all", author_id=None, limit=50)
    )
    assert len(inbox_items) == 25
    assert all(
        item.cover_url and item.cover_url.startswith("/api/works/") for item in inbox_items
    )
    assert inbox_q <= 5

    activities, act_q = count_queries(
        lambda s: _activity_reads(s, list(s.scalars(select(ActivityItem))))
    )
    assert len(activities) == 25
    assert all(len(item.posts) == 1 for item in activities)
    assert act_q <= 5

    signals, sig_q = count_queries(
        lambda s: _signal_reads(s, list(s.scalars(select(ReleaseSignal))))
    )
    assert len(signals) == 25
    assert sig_q <= 7

    planned, plan_q = count_queries(
        lambda s: _planned_release_reads(s, list(s.scalars(select(PlannedRelease))))
    )
    assert len(planned) == 25
    assert all(item.signal_count == 1 for item in planned)
    assert plan_q <= 5

    status_read, status_q = count_queries(lambda s: social_status(s))
    assert status_read.unread_count == 50
    assert status_q <= 6


def test_periodic_maintenance_prunes_expired_admin_sessions() -> None:
    engine = create_engine("sqlite:///:memory:")
    configure_sqlite_engine(engine)
    Base.metadata.create_all(engine)
    now = datetime.now(UTC)

    with Session(engine) as session:
        account = AdminAccount(username="admin", password_hash="scrypt$test")
        session.add(account)
        session.flush()
        session.add_all(
            [
                AdminSession(
                    account_id=account.id,
                    token_hash="expired-token",
                    expires_at=now - timedelta(hours=1),
                ),
                AdminSession(
                    account_id=account.id,
                    token_hash="active-token",
                    expires_at=now + timedelta(hours=12),
                ),
            ]
        )
        session.commit()

        run_periodic_maintenance(session, now)
        remaining = list(session.scalars(select(AdminSession.token_hash)))
        assert remaining == ["active-token"]


@pytest.mark.asyncio
async def test_worker_thread_stops_promptly_when_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    monkeypatch.setattr(worker_module, "SessionLocal", factory)
    monkeypatch.setattr(worker_module, "build_registry", lambda settings: ProviderRegistry([]))

    settings = Settings(poll_interval_seconds=10.0, _env_file=None)
    thread = CoverWorkerThread(settings)
    thread.start()
    await asyncio.sleep(0.05)
    started = time.monotonic()
    await thread.stop()
    elapsed = time.monotonic() - started
    assert elapsed < 1.5
    assert not thread.thread.is_alive()


def test_dashboard_incomplete_works_ignores_missing_year_and_flags_core_fields():
    from app.db.models import WorkGroup
    from app.modules.dashboard.repository import DashboardRepository

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add_all(
            [
                WorkGroup(
                    title="Complete Without Year",
                    cover_url="https://example.com/1.jpg",
                    year=None,
                    language="ja",
                ),
                WorkGroup(
                    title="Missing Cover",
                    cover_url=None,
                    year=2024,
                    language="ja",
                ),
                WorkGroup(
                    title="Blank Language",
                    cover_url="https://example.com/3.jpg",
                    year=2024,
                    language="   ",
                ),
                WorkGroup(
                    title="   ",
                    cover_url="https://example.com/4.jpg",
                    year=2024,
                    language="zh-Hans",
                ),
            ]
        )
        session.commit()
        dashboard = DashboardRepository(session).dashboard(period_days=30)
        assert dashboard.summary.works == 4
        assert dashboard.summary.incomplete_works == 3

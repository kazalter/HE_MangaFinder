from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import Author, PlannedRelease, ReleaseSignal
from app.modules.catalog.service import DiscoveryService
from app.modules.dashboard.repository import DashboardRepository
from app.modules.social.planned_releases import PlannedReleaseService
from app.providers.base import DiscoveredWork
from app.providers.registry import ProviderRegistry


class PlannedWorkProvider:
    name = "planned"
    display_name = "Planned"
    capabilities = set()

    async def discover_by_author(
        self, author_name: str, *, author_names: set[str] | None = None
    ) -> list[DiscoveredWork]:
        return [
            DiscoveredWork(
                external_id="release-1",
                title="星の本",
                source_url="https://example.test/release-1",
            )
        ]

    async def close(self) -> None:
        return None


def test_multiple_signals_share_one_planned_release_lifecycle() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        author = Author(name="作家")
        session.add(author)
        session.flush()
        first = ReleaseSignal(
            author_id=author.id,
            primary_post_id=1,
            cluster_key="first",
            kind="new_release",
            title="星の本",
            status="confirmed",
        )
        second = ReleaseSignal(
            author_id=author.id,
            primary_post_id=2,
            cluster_key="second",
            kind="preorder",
            title="星の本",
            event_code="C108",
        )
        session.add_all([first, second])
        session.flush()

        service = PlannedReleaseService(session)
        planned = service.absorb_signal(first)
        same = service.absorb_signal(second)

        assert planned is not None and same is not None
        assert same.id == planned.id
        assert first.planned_release_id == second.planned_release_id
        assert same.event_code == "C108"
        assert len(list(session.scalars(select(PlannedRelease)))) == 1


@pytest.mark.asyncio
async def test_catalog_discovery_suggests_exact_planned_release_match() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine, expire_on_commit=False) as session:
        author = Author(name="作家")
        session.add(author)
        session.flush()
        planned = PlannedRelease(
            author_id=author.id,
            title="星の本",
            normalized_title="星の本",
            release_date=datetime.now(UTC) + timedelta(days=7),
        )
        session.add(planned)
        session.commit()

        await DiscoveryService(
            session, ProviderRegistry([PlannedWorkProvider()])
        ).discover_author(author.id)

        session.refresh(planned)
        assert planned.status == "discovered"
        assert planned.suggested_group_id is not None
        dashboard = DashboardRepository(session).dashboard(30)
        assert dashboard.upcoming[0].id == planned.id
        assert dashboard.upcoming[0].linked_group_id is None


def test_release_queue_tracks_one_work_and_preserves_supporting_posts() -> None:
    from app.db.models import SocialAccount, SocialPost
    from app.modules.social.planned_releases import backfill_planned_releases

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        author = Author(name="作家")
        session.add(author)
        session.flush()
        account = SocialAccount(author_id=author.id, platform="x", handle="artist")
        session.add(account)
        session.flush()
        service = PlannedReleaseService(session)

        def signal(post_id, title, body, kind, new_work=True):
            post = SocialPost(
                account_id=account.id, platform_post_id=post_id, text=body,
                url=f"https://x.com/artist/status/{post_id}", content_hash=post_id,
                posted_at=datetime.now(UTC),
            )
            session.add(post)
            session.flush()
            item = ReleaseSignal(
                author_id=author.id, primary_post_id=post.id, cluster_key=post_id,
                title=title, kind=kind,
            )
            session.add(item)
            session.flush()
            service.route_signal(item, post, new_work)
            return item

        preview = signal("1", "星降る夜2", "『星降る夜2』サンプルです", "release_preview")
        assert preview.status == "archived" and preview.planned_release_id is None
        announcement = signal("2", "星降る夜２", "新刊『星降る夜２』を頒布します", "new_release")
        assert preview.status == "supporting"
        update = signal("3", "星降る夜2", "『星降る夜2』の表紙です", "cover_reveal")
        merchandise = signal("4", "星降る夜2 アクスタ", "新作アクリルスタンド", "new_release")
        sequel = signal("5", "星降る夜3", "新刊『星降る夜3』を頒布します", "new_release")
        guess = signal("6", "別の同人誌", "新刊『別の同人誌』を頒布します", "new_release", False)

        assert announcement.status == "pending"
        assert update.status == "supporting"
        assert update.planned_release_id == announcement.planned_release_id
        assert merchandise.status == guess.status == "archived"
        assert merchandise.planned_release_id is None and guess.planned_release_id is None
        assert sequel.planned_release_id != announcement.planned_release_id
        backfill_planned_releases(session)
        assert preview.status == "supporting"
        assert preview.planned_release_id == announcement.planned_release_id
        assert announcement.status == sequel.status == "pending"

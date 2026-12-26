from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.base import Base
from app.db.models import (
    Author,
    AuthorWork,
    CatalogEvent,
    JobStatus,
    PlannedRelease,
    ReleaseSignal,
    SocialAccount,
    SocialMediaAsset,
    SocialPost,
    Work,
    WorkGroup,
    WorkGroupMember,
    WorkSource,
)
from app.modules.dashboard.repository import DashboardRepository
from app.modules.jobs.download_state import download_states
from app.modules.jobs.repository import JobRepository
from app.modules.social.release_cards import release_cards


def database():
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    return Session(engine)


def test_downloads_survive_queue_churn_and_regroup(tmp_path):
    with database() as s:
        cfg = Settings(downloads_dir=tmp_path)
        s.add_all(
            [
                Work(id=1, title="A"),
                WorkGroup(id=5, title="B"),
                WorkGroup(id=6, title="B2"),
                WorkGroupMember(work_id=1, group_id=5),
            ]
        )
        repo = JobRepository(s)
        first = repo.enqueue_download(1, "wnacg", "13")
        first.payload = dict(first.payload, attempts=1)
        assert repo.enqueue_download(1, "wnacg", "13").id == first.id
        first.status = JobStatus.FAILED
        second = repo.enqueue_download(1, "wnacg", "13")
        assert second.id != first.id
        assert download_states(s, cfg, [5])[5]["status"] == "pending"
        path = tmp_path / "book.cbz"
        second.status = JobStatus.SUCCEEDED
        second.payload = dict(second.payload, output_path=str(path))
        assert download_states(s, cfg, [5])[5]["status"] == "file_missing"
        path.write_bytes(b"fixture")
        s.get(WorkGroupMember, (5, 1)).group_id = 6
        assert list(download_states(s, cfg, [5, 6])) == [6]
        assert download_states(s, cfg, [6])[6]["status"] == "succeeded"


def test_version_cover_and_duplicate_across_pages():
    with database() as s:
        now = datetime.now(UTC)
        s.add(Author(id=1, name="A", aliases=["Pen"]))
        for i in [1, 2, 3]:
            s.add(WorkGroup(id=i, title="Book" if i < 3 else "Other"))
            s.add_all(
                [
                    Work(id=i, title="Book", cover_url=f"https://test/{i}"),
                    AuthorWork(work_id=i, author_id=1),
                    WorkGroupMember(work_id=i, group_id=i),
                    WorkSource(
                        work_id=i,
                        provider="nhentai",
                        external_id=str(i),
                        source_url=f"https://nhentai.net/g/{i}/",
                        raw_metadata={
                            "artists": ["Pen" if i < 3 else "Different"],
                            "uploaded_at": (now - timedelta(days=2)).isoformat(),
                        },
                    ),
                    CatalogEvent(
                        id=i,
                        author_id=1,
                        work_id=i,
                        group_id=i,
                        provider="nhentai",
                        external_id=str(i),
                        event_type="work_discovered",
                        title="Book",
                        created_at=now,
                        state="read" if i == 1 else "unread",
                    ),
                ]
            )
        repo = DashboardRepository(s)
        results = repo.inbox(state="unread", author_id=None, limit=10)
        assert "待核实" in results[0].assessment
        assert results[1].related_group_id == 1
        assert results[1].cover_url.startswith("/api/works/2/cover")
        s.get(Work, (2,)).cover_url = None
        assert repo.inbox(state="unread", author_id=None, limit=1, offset=1)[0].cover_url is None


def test_title_announcement_image_must_belong_to_same_confirmed_author():
    with database() as s:
        now = datetime.now(UTC)
        plan = PlannedRelease(id=1, author_id=1, title="星空旅行", normalized_title="星空旅行")
        account = SocialAccount(id=1, author_id=1, handle="one", status="confirmed")
        post = SocialPost(
            id=1,
            account_id=1,
            platform_post_id="a",
            posted_at=now,
            post_type="original",
            text="新刊「星空旅行」通販予約中",
            content_hash="1",
            url="https://x.com/one/status/1",
            media=[{"type": "image", "url": "https://img/a"}],
        )
        asset = SocialMediaAsset(
            post_id=1,
            media_index=0,
            source_url="https://img/a",
            width=700,
            height=1000,
            status="archived",
        )
        s.add_all(
            [
                plan,
                account,
                post,
                asset,
                ReleaseSignal(
                    author_id=1,
                    primary_post_id=1,
                    cluster_key="x",
                    kind="new_release",
                    planned_release_id=1,
                    title=plan.title,
                    status="confirmed",
                    confidence=0.9,
                ),
            ]
        )
        assert release_cards(s, [plan])[1]["cover_kind"] == "原帖首图"
        post.text = "新刊「星空旅行2」通販予約中"
        assert not release_cards(s, [plan])[1].get("cover_url")
        post.text = "新刊「星空旅行」通販予約中"
        account.author_id = 2
        assert not release_cards(s, [plan])[1].get("cover_url")

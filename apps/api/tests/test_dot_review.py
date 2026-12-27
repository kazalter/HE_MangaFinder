from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import (
    Author,
    NotificationOutbox,
    PlannedRelease,
    SocialAccount,
    SocialMediaAsset,
    SocialPost,
)
from app.modules.social.dot_review import feed, review, snapshot
from app.modules.social.planned_releases import backfill_planned_releases
from app.modules.social.release_cards import release_cards


@pytest.fixture
def session() -> Session:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as value:
        yield value


def test_dot_release_review(session):
    s = session
    a = Author(name="Author")
    s.add(a)
    s.flush()
    acct = SocialAccount(author_id=a.id, handle="creator", status="confirmed")
    s.add(acct)
    s.flush()
    post = SocialPost(
        account_id=acct.id,
        platform_post_id="555",
        posted_at=datetime.now(UTC),
        url="https://example.test/post",
        content_hash="a" * 64,
        text="発売しました",
        media=[dict(type="image", url="https://example.test/" + str(i)) for i in range(2)],
    )
    s.add(post)
    s.flush()
    for i in range(2):
        s.add(
            SocialMediaAsset(
                post_id=post.id,
                media_index=i,
                source_url=post.media[i]["url"],
                status="archived",
                content_hash=str(i) * 64,
                local_path=f"archive/{i}.webp",
            )
        )
    s.commit()
    assert feed(s, {})["items"][0]["signal_id"] is None
    info = snapshot(s, post.id)[0]
    assert len(info["assets"]) == 2
    p = dict(
        post_id=post.id,
        decision="released",
        title="Test Novel",
        request_id="test_request",
        model="test",
        explanation="second image is the cover",
        revision=info["revision"],
        asset_id=info["assets"][1]["asset_id"],
    )
    for overrides in [
        dict(asset_id=999),
        dict(plan_id=888),
        dict(revision="0" * 64),
        dict(decision="delete"),
    ]:
        with pytest.raises(ValueError):
            review(s, "preview", p | overrides)
    pre = review(s, "preview", p)
    assert not s.scalar(select(PlannedRelease))
    p["preview_hash"] = pre["preview_hash"]
    with pytest.raises(ValueError):
        review(s, "apply", p | dict(decision="announced"))
    result = review(s, "apply", p)
    assert result["applied"] and review(s, "apply", p)["replayed"]
    backfill_planned_releases(s)
    s.commit()
    plan = s.get(PlannedRelease, result["receipt"]["plan_id"])
    assert plan.status == "released"
    card = release_cards(s, [plan])[plan.id]
    assert card["cover_url"].endswith("/media/1") and "Dot" in card["assessment"]
    assert not s.scalar(select(NotificationOutbox))
    post.content_hash = "c" * 64
    s.flush()
    assert not release_cards(s, [plan])[plan.id].get("cover_url")

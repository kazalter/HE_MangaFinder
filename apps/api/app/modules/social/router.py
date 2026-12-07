from collections import defaultdict
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import (
    ActivityItem,
    AuthorDigest,
    PlannedRelease,
    ReleaseSignal,
    ReleaseSignalPost,
    SocialAccount,
    SocialPost,
    SocialPostProcessing,
    WorkGroup,
)
from app.db.session import get_session
from app.modules.authors.repository import AuthorRepository
from app.modules.jobs.repository import JobRepository
from app.modules.jobs.schemas import JobRead
from app.modules.social.availability import PostAvailabilityService
from app.modules.social.collector import XBrowserCollector
from app.modules.social.digest import DigestService
from app.modules.social.media_archive import SocialAvatarArchive, SocialMediaArchive
from app.modules.social.planned_releases import PlannedReleaseService
from app.modules.social.repository import SocialRepository
from app.modules.social.schemas import (
    ActivityItemRead,
    AuthorDigestRead,
    PlannedReleaseRead,
    PlannedReleaseUpdate,
    ReleaseSignalRead,
    SignalLinkRequest,
    SignalReviewRequest,
    SocialAccountCreate,
    SocialAccountRead,
    SocialAccountSuggestion,
    SocialPostRead,
    SocialStatusRead,
)
from app.modules.social.service import SocialSyncService

router = APIRouter(tags=["social"])
SessionDep = Annotated[Session, Depends(get_session)]


def _require_social_enabled() -> None:
    if not get_settings().social_enabled:
        raise HTTPException(status_code=503, detail="作者动态雷达尚未启用")


def _post_read(post: SocialPost) -> SocialPostRead:
    media: list[dict[str, object]] = []
    for index, item in enumerate(post.media):
        value = dict(item)
        if value.get("type") == "image" and value.get("url"):
            value["source_url"] = value["url"]
            value["url"] = f"/api/social/posts/{post.id}/media/{index}"
        media.append(value)
    return SocialPostRead(
        id=post.id,
        platform_post_id=post.platform_post_id,
        post_type=post.post_type,
        text=post.text,
        url=post.url,
        media=media,
        links=post.links,
        ocr_text=post.ocr_text,
        posted_at=post.posted_at,
        availability_status=post.availability_status,
        availability_reason=post.availability_reason,
        last_availability_checked_at=post.last_availability_checked_at,
    )


def _account_read(account: SocialAccount) -> SocialAccountRead:
    avatar_url = f"/api/social/accounts/{account.id}/avatar" if account.avatar_url else None
    return SocialAccountRead.model_validate(account).model_copy(update={"avatar_url": avatar_url})


def _signal_reads(session: Session, signals: list[ReleaseSignal]) -> list[ReleaseSignalRead]:
    if not signals:
        return []
    repository = SocialRepository(session)
    authors = repository.authors_by_ids(signal.author_id for signal in signals)
    posts_by_signal = repository.signal_posts_by_ids(signal.id for signal in signals)
    planned_ids = sorted(
        {signal.planned_release_id for signal in signals if signal.planned_release_id is not None}
    )
    planned_map: dict[int, PlannedRelease] = (
        {
            item.id: item
            for item in session.scalars(
                select(PlannedRelease).where(PlannedRelease.id.in_(planned_ids))
            )
        }
        if planned_ids
        else {}
    )
    active_planned_ids = [
        pid for pid, item in planned_map.items() if item.status != "archived"
    ]
    related_by_planned: dict[int, list[tuple[int, SocialPost]]] = defaultdict(list)
    if active_planned_ids:
        related_rows = session.execute(
            select(ReleaseSignal.planned_release_id, ReleaseSignal.id, SocialPost)
            .join(ReleaseSignalPost, ReleaseSignalPost.signal_id == ReleaseSignal.id)
            .join(SocialPost, SocialPost.id == ReleaseSignalPost.post_id)
            .where(
                ReleaseSignal.planned_release_id.in_(active_planned_ids),
                ReleaseSignal.status.not_in(["archived", "rejected"]),
            )
            .order_by(SocialPost.posted_at.desc(), SocialPost.id.desc())
        )
        for pid, sid, post in related_rows:
            if pid is not None:
                related_by_planned[int(pid)].append((int(sid), post))

    result: list[ReleaseSignalRead] = []
    for signal in signals:
        author = authors.get(signal.author_id)
        posts = list(posts_by_signal.get(signal.id, ()))
        planned = (
            planned_map.get(signal.planned_release_id)
            if signal.planned_release_id is not None
            else None
        )
        if planned and planned.status != "archived":
            related = [
                post
                for sid, post in related_by_planned.get(planned.id, ())
                if sid != signal.id
            ][:20]
            posts = [*reversed(related), *posts]
        result.append(
            ReleaseSignalRead(
                id=signal.id,
                author_id=signal.author_id,
                author_name=author.name if author else "已删除作者",
                kind=signal.kind,
                title=planned.title if planned and planned.status != "archived" else signal.title,
                event_code=signal.event_code,
                booth=signal.booth,
                release_date=signal.release_date,
                store_urls=signal.store_urls,
                confidence=signal.confidence,
                status=signal.status,
                is_read=signal.is_read,
                evidence=signal.evidence,
                counter_evidence=signal.counter_evidence,
                missing_information=signal.missing_information,
                planned_release_id=signal.planned_release_id,
                linked_group_id=signal.linked_group_id,
                reviewed_by=signal.reviewed_by,
                created_at=signal.created_at,
                updated_at=signal.updated_at,
                posts=[_post_read(post) for post in posts],
            )
        )
    return result


def _signal_read(session: Session, signal: ReleaseSignal) -> ReleaseSignalRead:
    return _signal_reads(session, [signal])[0]


def _planned_release_reads(
    session: Session, items: list[PlannedRelease]
) -> list[PlannedReleaseRead]:
    if not items:
        return []
    authors = SocialRepository(session).authors_by_ids(item.author_id for item in items)
    planned_ids = [item.id for item in items]
    counts: dict[int, int] = {}
    for start in range(0, len(planned_ids), 500):
        batch = planned_ids[start : start + 500]
        for pid, total in session.execute(
            select(ReleaseSignal.planned_release_id, func.count())
            .where(ReleaseSignal.planned_release_id.in_(batch))
            .group_by(ReleaseSignal.planned_release_id)
        ):
            if pid is not None:
                counts[int(pid)] = int(total)
    return [
        PlannedReleaseRead(
            id=planned.id,
            author_id=planned.author_id,
            author_name=(
                authors[planned.author_id].name
                if planned.author_id in authors
                else "已删除作者"
            ),
            title=planned.title,
            status=planned.status,
            release_date=planned.release_date,
            event_code=planned.event_code,
            booth=planned.booth,
            linked_group_id=planned.linked_group_id,
            suggested_group_id=planned.suggested_group_id,
            signal_count=counts.get(planned.id, 0),
            created_at=planned.created_at,
            updated_at=planned.updated_at,
        )
        for planned in items
    ]


def _planned_release_read(session: Session, planned: PlannedRelease) -> PlannedReleaseRead:
    return _planned_release_reads(session, [planned])[0]


def _activity_reads(session: Session, items: list[ActivityItem]) -> list[ActivityItemRead]:
    if not items:
        return []
    repository = SocialRepository(session)
    authors = repository.authors_by_ids(item.author_id for item in items)
    posts_by_activity = repository.activity_posts_by_ids(item.id for item in items)
    return [
        ActivityItemRead(
            id=activity.id,
            author_id=activity.author_id,
            author_name=(
                authors[activity.author_id].name
                if activity.author_id in authors
                else "已删除作者"
            ),
            category=activity.category,
            headline=activity.headline,
            summary=activity.summary,
            importance=activity.importance,
            confidence=activity.confidence,
            is_read=activity.is_read,
            started_at=activity.started_at,
            ended_at=activity.ended_at,
            posts=[_post_read(post) for post in posts_by_activity.get(activity.id, ())],
        )
        for activity in items
    ]


def _activity_read(session: Session, activity: ActivityItem) -> ActivityItemRead:
    return _activity_reads(session, [activity])[0]


def _digest_read(session: Session, digest: AuthorDigest) -> AuthorDigestRead:
    author = SocialRepository(session).author(digest.author_id)
    evidence_posts = list(
        session.scalars(
            select(SocialPost)
            .join(SocialAccount, SocialAccount.id == SocialPost.account_id)
            .where(
                SocialAccount.author_id == digest.author_id,
                SocialPost.id.in_(digest.evidence_post_ids or []),
            )
        )
    )
    return AuthorDigestRead(
        id=digest.id,
        author_id=digest.author_id,
        author_name=author.name if author else "已删除作者",
        period_type=digest.period_type,
        period_start=digest.period_start,
        period_end=digest.period_end,
        summary=digest.summary,
        highlights=digest.highlights,
        uncertainties=digest.uncertainties,
        evidence_post_ids=digest.evidence_post_ids,
        evidence_posts=[_post_read(post) for post in evidence_posts],
        generated_by=digest.generated_by,
        model=digest.model,
        error=digest.error,
        created_at=digest.created_at,
        updated_at=digest.updated_at,
    )


@router.get("/social/status", response_model=SocialStatusRead)
def social_status(session: SessionDep) -> SocialStatusRead:
    settings = get_settings()
    repository = SocialRepository(session)
    unread = int(
        session.scalar(
            select(func.count())
            .select_from(ReleaseSignal)
            .where(
                ReleaseSignal.is_read.is_(False),
                ReleaseSignal.status.in_(["pending", "confirmed", "linked"]),
            )
        )
        or 0
    )
    unread += int(
        session.scalar(
            select(func.count())
            .select_from(ActivityItem)
            .where(ActivityItem.is_read.is_(False))
        )
        or 0
    )
    return SocialStatusRead(
        enabled=settings.social_enabled,
        collector_configured=bool(
            settings.social_enabled and settings.social_collector_base_url.strip()
        ),
        agent_configured=settings.social_agent_configured,
        qq_configured=settings.qq_bot_configured,
        webhook_configured=settings.webhook_configured,
        auto_confirm_threshold=settings.social_auto_confirm_threshold,
        candidate_threshold=settings.social_candidate_threshold,
        pending_count=repository.count_signals("pending"),
        unread_count=unread,
        processing_pending=session.scalar(
            select(func.count())
            .select_from(SocialPostProcessing)
            .where(SocialPostProcessing.status == "pending")
        )
        or 0,
        processing_retry=session.scalar(
            select(func.count())
            .select_from(SocialPostProcessing)
            .where(
                (SocialPostProcessing.status == "retry")
                | (SocialPostProcessing.ocr_status == "retry")
            )
        )
        or 0,
        daily_digest_enabled=settings.social_daily_digest_enabled,
        daily_digest_hour=settings.social_daily_digest_hour,
        daily_digest_timezone=settings.social_daily_digest_timezone,
    )


@router.get("/authors/{author_id}/social-accounts", response_model=list[SocialAccountRead])
def list_social_accounts(author_id: int, session: SessionDep) -> list[SocialAccountRead]:
    if not AuthorRepository(session).get(author_id):
        raise HTTPException(status_code=404, detail="作者不存在")
    return [
        _account_read(item) for item in SocialRepository(session).accounts_for_author(author_id)
    ]


@router.post(
    "/authors/{author_id}/social-accounts",
    response_model=SocialAccountRead,
    status_code=status.HTTP_201_CREATED,
)
async def add_social_account(
    author_id: int, payload: SocialAccountCreate, session: SessionDep
) -> SocialAccountRead:
    _require_social_enabled()
    if not AuthorRepository(session).get(author_id):
        raise HTTPException(status_code=404, detail="作者不存在")
    conflicting_account = session.scalar(
        select(SocialAccount).where(
            SocialAccount.author_id != author_id,
            SocialAccount.platform == "x",
            SocialAccount.handle == payload.handle,
            SocialAccount.status.in_(["confirmed", "suggested"]),
        )
    )
    if conflicting_account and not payload.confirm_identity_conflict:
        conflict_author = AuthorRepository(session).get(conflicting_account.author_id)
        raise HTTPException(
            status_code=409,
            detail={
                "message": "该 X 账号已关联其他作者，需要人工确认身份冲突",
                "author_id": conflicting_account.author_id,
                "author_name": conflict_author.name if conflict_author else "已删除作者",
            },
        )
    profile = None
    try:
        profile = await XBrowserCollector(get_settings()).profile(payload.handle)
    except RuntimeError:
        # Binding should remain available during a temporary X/proxy outage. The next
        # successful account sync gets another chance to fill the profile metadata.
        pass
    try:
        account = SocialRepository(session).add_account(
            author_id,
            payload.handle,
            payload.account_type,
            payload.confirmed,
            profile.display_name if profile else payload.display_name,
            profile.profile_url if profile else None,
            profile.avatar_url if profile else None,
        )
        if payload.confirmed:
            JobRepository(session).enqueue_social_sync(account.id)
        session.commit()
        if account.avatar_url:
            await SocialAvatarArchive(get_settings()).archive(account.avatar_url)
        return _account_read(account)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.get(
    "/authors/{author_id}/social-account-suggestions",
    response_model=list[SocialAccountSuggestion],
)
async def suggest_social_accounts(
    author_id: int, session: SessionDep
) -> list[SocialAccountSuggestion]:
    author = AuthorRepository(session).get(author_id)
    if not author:
        raise HTTPException(status_code=404, detail="作者不存在")
    settings = get_settings()
    _require_social_enabled()
    try:
        return await XBrowserCollector(settings).suggestions(author.name)
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@router.post(
    "/authors/{author_id}/social-accounts/{account_id}/confirm",
    response_model=SocialAccountRead,
)
def confirm_social_account(
    author_id: int, account_id: int, session: SessionDep
) -> SocialAccountRead:
    _require_social_enabled()
    account = SocialRepository(session).get_account(account_id)
    if not account or account.author_id != author_id:
        raise HTTPException(status_code=404, detail="社交账号不存在")
    account.status = "confirmed"
    account.next_sync_at = datetime.now(UTC)
    JobRepository(session).enqueue_social_sync(account.id)
    session.commit()
    return _account_read(account)


@router.get("/social/accounts/{account_id}/avatar", response_class=FileResponse)
async def social_account_avatar(account_id: int, session: SessionDep) -> Response:
    account = SocialRepository(session).get_account(account_id)
    if not account or not account.avatar_url:
        raise HTTPException(status_code=404, detail="社交账号头像不存在")
    path = await SocialAvatarArchive(get_settings()).archive(account.avatar_url)
    if not path:
        raise HTTPException(status_code=502, detail="社交账号头像暂时无法归档")
    return FileResponse(
        path,
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.delete(
    "/authors/{author_id}/social-accounts/{account_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
def delete_social_account(author_id: int, account_id: int, session: SessionDep) -> Response:
    account = SocialRepository(session).get_account(account_id)
    if not account or account.author_id != author_id:
        raise HTTPException(status_code=404, detail="社交账号不存在")
    session.delete(account)
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/authors/{author_id}/social-sync",
    response_model=list[JobRead],
    status_code=status.HTTP_202_ACCEPTED,
)
def sync_author_social(author_id: int, session: SessionDep) -> list[JobRead]:
    _require_social_enabled()
    if not AuthorRepository(session).get(author_id):
        raise HTTPException(status_code=404, detail="作者不存在")
    accounts = [
        account
        for account in SocialRepository(session).accounts_for_author(author_id)
        if account.status == "confirmed"
    ]
    if not accounts:
        raise HTTPException(status_code=409, detail="该作者还没有已确认的 X 账号")
    jobs = [JobRepository(session).enqueue_social_sync(account.id) for account in accounts]
    session.commit()
    return [JobRead.model_validate(job) for job in jobs]


@router.get("/social/radar", response_model=list[ReleaseSignalRead])
def list_radar(
    session: SessionDep,
    author_id: int | None = None,
    signal_status: Annotated[str | None, Query(alias="status")] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 100,
) -> list[ReleaseSignalRead]:
    rows = SocialRepository(session).list_signals(author_id, signal_status, limit)
    return _signal_reads(session, rows)


@router.get("/social/planned-releases", response_model=list[PlannedReleaseRead])
def list_planned_releases(
    session: SessionDep,
    author_id: int | None = None,
    include_closed: bool = False,
    needs_match: bool = False,
    limit: Annotated[int, Query(ge=1, le=300)] = 100,
) -> list[PlannedReleaseRead]:
    statement = select(PlannedRelease).where(PlannedRelease.status != "archived")
    if author_id is not None:
        statement = statement.where(PlannedRelease.author_id == author_id)
    if needs_match:
        statement = statement.where(
            PlannedRelease.status == "discovered",
            PlannedRelease.suggested_group_id.is_not(None),
            PlannedRelease.linked_group_id.is_(None),
        )
    if not include_closed:
        statement = statement.where(PlannedRelease.status.not_in(["released", "cancelled"]))
    rows = list(session.scalars(statement.order_by(PlannedRelease.updated_at.desc()).limit(limit)))
    return _planned_release_reads(session, rows)


@router.patch("/social/planned-releases/{planned_id}", response_model=PlannedReleaseRead)
def update_planned_release(
    planned_id: int, payload: PlannedReleaseUpdate, session: SessionDep
) -> PlannedReleaseRead:
    planned = session.get(PlannedRelease, planned_id)
    if not planned:
        raise HTTPException(status_code=404, detail="待发布作品不存在")
    if payload.title is not None:
        from app.modules.catalog.title_identity import normalize_identity_text

        planned.title = payload.title.strip()
        planned.normalized_title = normalize_identity_text(planned.title)
    for field in ("status", "release_date", "event_code", "booth"):
        if field in payload.model_fields_set:
            setattr(planned, field, getattr(payload, field))
    if payload.group_id is not None:
        if not session.get(WorkGroup, payload.group_id):
            raise HTTPException(status_code=404, detail="聚合作品不存在")
        PlannedReleaseService(session).link(planned, payload.group_id)
    session.commit()
    return _planned_release_read(session, planned)


@router.get("/social/activity", response_model=list[ActivityItemRead])
def list_activity(
    session: SessionDep,
    author_id: int | None = None,
    category: str | None = None,
    limit: Annotated[int, Query(ge=1, le=300)] = 100,
) -> list[ActivityItemRead]:
    rows = SocialRepository(session).list_activities(author_id, category, limit)
    return _activity_reads(session, rows)


@router.get("/authors/{author_id}/social-digest", response_model=AuthorDigestRead | None)
def get_author_digest(author_id: int, session: SessionDep) -> AuthorDigestRead | None:
    if not AuthorRepository(session).get(author_id):
        raise HTTPException(status_code=404, detail="作者不存在")
    digest = SocialRepository(session).latest_digest(author_id)
    return _digest_read(session, digest) if digest else None


@router.post(
    "/authors/{author_id}/social-digest/refresh",
    response_model=AuthorDigestRead | None,
)
async def refresh_author_digest(author_id: int, session: SessionDep) -> AuthorDigestRead | None:
    _require_social_enabled()
    if not AuthorRepository(session).get(author_id):
        raise HTTPException(status_code=404, detail="作者不存在")
    digest = await DigestService(session, get_settings()).refresh(author_id, force=True)
    session.commit()
    return _digest_read(session, digest) if digest else None


@router.post(
    "/social/daily-digest/send",
    response_model=JobRead,
    status_code=status.HTTP_202_ACCEPTED,
)
def send_daily_digest(session: SessionDep) -> JobRead:
    _require_social_enabled()
    job = JobRepository(session).enqueue_daily_digest(force=True)
    session.commit()
    return JobRead.model_validate(job)


@router.get("/authors/{author_id}/social-posts", response_model=list[SocialPostRead])
def list_author_social_posts(
    author_id: int,
    session: SessionDep,
    post_type: str | None = None,
    limit: Annotated[int, Query(ge=1, le=300)] = 100,
) -> list[SocialPostRead]:
    if not AuthorRepository(session).get(author_id):
        raise HTTPException(status_code=404, detail="作者不存在")
    statement = (
        select(SocialPost)
        .join(SocialAccount, SocialAccount.id == SocialPost.account_id)
        .where(SocialAccount.author_id == author_id)
    )
    if post_type:
        statement = statement.where(SocialPost.post_type == post_type)
    rows = list(session.scalars(statement.order_by(SocialPost.posted_at.desc()).limit(limit)))
    return [_post_read(post) for post in rows]


@router.get("/social/posts/{post_id}/media/{media_index}", response_class=FileResponse)
async def social_post_media(post_id: int, media_index: int, session: SessionDep) -> Response:
    post = session.get(SocialPost, post_id)
    if not post or media_index < 0 or media_index >= len(post.media):
        raise HTTPException(status_code=404, detail="帖子图片不存在")
    item = post.media[media_index]
    source_url = str(item.get("url") or "")
    if item.get("type") != "image" or not source_url:
        raise HTTPException(status_code=404, detail="帖子图片不存在")
    archive = SocialMediaArchive(session, get_settings())
    cached = archive.cached_file(post.id, media_index, source_url)
    if cached is not None:
        asset, path, touched = cached
        if touched:
            session.commit()
        return FileResponse(
            path,
            media_type=asset.mime_type or "image/webp",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    asset = await archive.archive(post.id, media_index, source_url)
    archive.apply_existing_importance(asset)
    archive.enforce_quota()
    path = archive.local_file(asset)
    session.commit()
    if path:
        return FileResponse(
            path,
            media_type=asset.mime_type or "image/webp",
            headers={"Cache-Control": "public, max-age=86400"},
        )
    raise HTTPException(status_code=502, detail="帖子图片暂时无法归档")


@router.post("/social/posts/{post_id}/verify", response_model=SocialPostRead)
async def verify_social_post(post_id: int, session: SessionDep) -> SocialPostRead:
    _require_social_enabled()
    post = session.get(SocialPost, post_id)
    if not post:
        raise HTTPException(status_code=404, detail="原始动态不存在")
    try:
        await PostAvailabilityService(session, get_settings()).verify(post)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    session.commit()
    return _post_read(post)


@router.post("/social/activity/{activity_id}/read", status_code=status.HTTP_204_NO_CONTENT)
def mark_activity_read(activity_id: int, session: SessionDep) -> Response:
    item = session.get(ActivityItem, activity_id)
    if not item:
        raise HTTPException(status_code=404, detail="作者动态不存在")
    item.is_read = True
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/social/signals/{signal_id}", response_model=ReleaseSignalRead)
def get_signal(signal_id: int, session: SessionDep) -> ReleaseSignalRead:
    signal = session.get(ReleaseSignal, signal_id)
    if not signal:
        raise HTTPException(status_code=404, detail="动态情报不存在")
    return _signal_read(session, signal)


@router.post("/social/signals/{signal_id}/read", status_code=status.HTTP_204_NO_CONTENT)
def mark_signal_read(signal_id: int, session: SessionDep) -> Response:
    signal = session.get(ReleaseSignal, signal_id)
    if not signal:
        raise HTTPException(status_code=404, detail="动态情报不存在")
    signal.is_read = True
    session.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/social/signals/{signal_id}/review", response_model=ReleaseSignalRead)
def review_signal(
    signal_id: int, payload: SignalReviewRequest, session: SessionDep
) -> ReleaseSignalRead:
    signal = session.get(ReleaseSignal, signal_id)
    if not signal:
        raise HTTPException(status_code=404, detail="动态情报不存在")
    signal.status = "confirmed" if payload.decision == "confirm" else "rejected"
    signal.reviewed_by = "human"
    signal.reviewed_at = datetime.now(UTC)
    signal.is_read = True
    if payload.decision == "confirm":
        post = session.get(SocialPost, signal.primary_post_id)
        account = session.get(SocialAccount, post.account_id) if post else None
        if post and account:
            SocialSyncService(session, get_settings()).queue_notification(signal, account, post)
    session.commit()
    return _signal_read(session, signal)


@router.post("/social/signals/{signal_id}/link-work", response_model=ReleaseSignalRead)
def link_signal(
    signal_id: int, payload: SignalLinkRequest, session: SessionDep
) -> ReleaseSignalRead:
    signal = session.get(ReleaseSignal, signal_id)
    if not signal:
        raise HTTPException(status_code=404, detail="动态情报不存在")
    if not session.get(WorkGroup, payload.group_id):
        raise HTTPException(status_code=404, detail="聚合作品不存在")
    signal.linked_group_id = payload.group_id
    if signal.planned_release_id:
        planned = session.get(PlannedRelease, signal.planned_release_id)
        if planned:
            PlannedReleaseService(session).link(planned, payload.group_id)
    if signal.status == "confirmed":
        signal.status = "linked"
    signal.reviewed_by = "human"
    signal.reviewed_at = datetime.now(UTC)
    signal.is_read = True
    session.commit()
    return _signal_read(session, signal)

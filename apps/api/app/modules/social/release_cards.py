"""Resolve images and evidence without treating arbitrary post media as covers."""

import re
from collections import defaultdict

from sqlalchemy import and_, select
from sqlalchemy.orm import Session, aliased

from app.db.models import (
    AuthorWork,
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
from app.modules.media.urls import _PROXIED_PROVIDERS
from app.modules.social.release_identity import (
    book_context,
    contains_title,
    title_key,
    usable_title,
)

_ANNOUNCEMENT = re.compile(r"新刊|新作|表紙|予告ページ|配信開始|発売|予約開始|頒布|通販予約")
_NOT_COVER = re.compile(
    r"お[品し]書き|おしながき|配置されました|タイムラプス|ランキング|グッズセット"
)


def release_cards(session: Session, items: list[PlannedRelease]) -> dict[int, dict]:
    plans = {p.id: p for p in items if p.status != "archived"}
    if not plans:
        return {}
    root = aliased(SocialPost)
    asset = SocialMediaAsset
    rows = session.execute(
        select(
            ReleaseSignal, SocialPost, root, asset, SocialAccount.status, SocialAccount.author_id
        )
        .join(SocialPost, SocialPost.id == ReleaseSignal.primary_post_id)
        .join(SocialAccount, SocialAccount.id == SocialPost.account_id)
        .outerjoin(
            root,
            and_(
                SocialPost.post_type == "reply",
                root.account_id == SocialPost.account_id,
                root.platform_post_id == SocialPost.conversation_id,
            ),
        )
        .outerjoin(asset, and_(asset.post_id.in_([SocialPost.id, root.id]), asset.media_index == 0))
        .where(ReleaseSignal.planned_release_id.in_(plans))
        .order_by(SocialPost.posted_at.desc(), ReleaseSignal.id.desc())
    )
    signals = defaultdict(set)
    cards = {pid: {"assessment": "线索待核实"} for pid in plans}
    for signal, post, parent, image, status, aid in rows:
        pid = signal.planned_release_id
        plan, card = plans[pid], cards[pid]
        if (
            status != "confirmed"
            or aid != plan.author_id
            or signal.author_id != aid
            or signal.status in {"rejected", "archived"}
            or post.post_type == "retweet"
        ):
            continue
        signals[pid].add(signal.id)
        evidence = parent or post
        if evidence.availability_status in {"deleted", "unavailable"}:
            continue
        if evidence.url.startswith("https://"):
            card.setdefault("source_url", evidence.url)
        body = evidence.text or ""
        if (
            evidence.post_type != "original"
            or not usable_title(plan.title, evidence)
            or not contains_title(body, title_key(plan.title))
            or not _ANNOUNCEMENT.search(body)
            or not book_context(signal, evidence)
            or _NOT_COVER.search(body)
        ):
            continue
        if re.search(r"新刊|新作同人誌", body) and not re.search(r"再版|既刊|再販|総集編", body):
            card["assessment"] = "作者明确预告新刊"
        else:
            if card["assessment"] == "线索待核实":
                card["assessment"] = "作者原帖具名 · 首发待核实"
        if evidence.url.startswith("https://") and not card.get("cover_url"):
            card["source_url"] = evidence.url
        # Multi-image posts may also contain samples. Label the lead image
        # explicitly as announcement art unless the author identifies a cover.
        if (
            image
            and image.post_id == evidence.id
            and image.status == "archived"
            and image.width
            and image.height
            and 0.52 <= image.width / image.height <= 0.86
            and evidence.media
            and evidence.media[0].get("type") == "image"
            and image.source_url == evidence.media[0].get("url")
            and not card.get("cover_url")
        ):
            card["cover_url"] = f"/api/social/posts/{evidence.id}/media/0"
            card["cover_kind"] = (
                "作者封面" if "表紙" in body and len(evidence.media) == 1 else "原帖首图"
            )

    # A sale can be announced in a later original even if only a reply
    # containing a store link triggered the radar. Require a quoted exact
    # title and explicit current-tense sale, never a scheduled date alone.
    for aid, text, url, posted in session.execute(
        select(SocialAccount.author_id, SocialPost.text, SocialPost.url, SocialPost.posted_at)
        .join(SocialPost, SocialPost.account_id == SocialAccount.id)
        .where(
            SocialAccount.author_id.in_({p.author_id for p in plans.values()}),
            SocialAccount.status == "confirmed",
            SocialPost.post_type == "original",
            SocialPost.availability_status.not_in(["deleted", "unavailable"]),
            SocialPost.text.contains("配信")
            | SocialPost.text.contains("発売")
            | SocialPost.text.contains("販売"),
        )
        .order_by(SocialPost.posted_at.desc())
    ):
        if not re.search(
            r"(?:販売|配信)(?:が|を)?開始(?:しました|です|されました)|発売しました", text
        ):
            continue
        if re.search(r"実写|ボイスコミック|音声作品|予定|再販|延期", text):
            continue
        quoted = {title_key(t) for t in re.findall(r"[「『]([^」』]+)[」』]", text)}
        for pid, plan in plans.items():
            if (
                plan.author_id == aid
                and plan.status != "cancelled"
                and len(plan.normalized_title) >= 4
                and plan.normalized_title in quoted
                and url.startswith("https://")
                and not cards[pid].get("sale_url")
            ):
                cards[pid].update(sale_url=url, sale_posted_at=posted)

    # Only use an actual member cover from an author-matched catalog group.
    # A unique bilingual title component is a possible match, never an auto-link.
    candidates = defaultdict(dict)
    signed_covers = {}
    by_author = defaultdict(list)
    for p in plans.values():
        by_author[p.author_id].append(p)
    for aid, gid, title, wid, cover, credit in session.execute(
        select(
            AuthorWork.author_id,
            WorkGroup.id,
            Work.title,
            Work.id,
            Work.cover_url,
            WorkSource.raw_metadata["author_match"].as_string(),
        )
        .join(Work, AuthorWork.work_id == Work.id)
        .join(WorkGroupMember, WorkGroupMember.work_id == Work.id)
        .join(WorkGroup, WorkGroup.id == WorkGroupMember.group_id)
        .join(WorkSource, WorkSource.work_id == Work.id)
        .where(AuthorWork.author_id.in_(by_author), WorkSource.provider.in_(_PROXIED_PROVIDERS))
        .order_by(Work.id)
    ):
        work_name = re.sub(r"^(?:\s*(?:\(C\d+\)|\[[^]]+\]|【[^】]+】))+", "", title, flags=re.I)
        full = title_key(work_name)
        parts = {title_key(part) for part in re.split(r"[|｜]", work_name)}
        for plan in by_author[aid]:
            name = plan.normalized_title
            if plan.linked_group_id:
                if plan.linked_group_id != gid:
                    continue
            elif len(name) < 4 or name not in parts:
                continue
            candidates[plan.id].setdefault(gid, None)
            if cover and candidates[plan.id][gid] is None:
                candidates[plan.id][gid] = wid
            if cover and credit == "creator_credit_exact" and name == full and len(name) >= 8:
                signed_covers.setdefault((plan.id, gid), wid)
    for pid, plan in plans.items():
        card = cards[pid]
        card["signal_count"] = len(signals[pid])
        if plan.linked_group_id:
            card["assessment"] = "已关联馆藏"
            if candidates[pid].get(plan.linked_group_id):
                card.update(
                    cover_url=f"/api/works/{candidates[pid][plan.linked_group_id]}/cover",
                    cover_kind="馆藏封面",
                )
        elif len(candidates[pid]) == 1:
            gid = next(iter(candidates[pid]))
            card["related_group_id"] = gid
            if (
                (wid := signed_covers.get((pid, gid)))
                and card.get("sale_url")
                and not card.get("cover_url")
            ):
                card.update(cover_url=f"/api/works/{wid}/cover", cover_kind="同名版本封面")
            card["assessment"] = "同作者同名 · 待排重"
        elif candidates[pid]:
            card["assessment"] = "多个同名作品 · 待排重"
        card["new_announcement"] = (
            card["assessment"] == "作者明确预告新刊"
            and not card.get("sale_url")
            and plan.status == "announced"
            and not plan.suggested_group_id
        )
    from app.modules.social.dot_review import apply_cards
    apply_cards(session, plans, cards)
    return cards

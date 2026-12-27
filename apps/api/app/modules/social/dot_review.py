"""Private HE Desk reviewer. Run only over the signed local adapter."""

import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.db.models import (
    Author,
    AuthorWork,
    PlannedRelease,
    ReleaseSignal,
    ReleaseSignalPost,
    SocialAccount,
    SocialAgentReview,
    SocialMediaAsset,
    SocialPost,
    WorkGroup,
    WorkGroupMember,
)
from app.modules.catalog.title_identity import normalize_identity_text

VERSION = "dot-vision-v1"
KINDS = {
    "announced": "new_release",
    "released": "on_sale",
    "delayed": "delay",
    "cancelled": "cancellation",
    "reprint": "reprint",
    "sample": "release_preview",
    "unrelated": "other",
}
LABELS = {
    "announced": "新作预告",
    "released": "已发售",
    "delayed": "延期",
    "cancelled": "取消发售",
    "reprint": "再版",
    "sample": "试阅",
    "unrelated": "非新作",
}


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def valid_asset(post, asset):
    i = asset.media_index
    return (
        asset.status == "archived"
        and asset.content_hash
        and asset.local_path
        and asset.post_id == post.id
        and 0 <= i < len(post.media)
        and post.media[i].get("type") == "image"
        and post.media[i].get("url") == asset.source_url
    )


def feed(s, p):
    q = (
        select(SocialPost, SocialAccount.author_id, ReleaseSignal)
        .join_from(SocialPost, SocialAccount, SocialAccount.id == SocialPost.account_id)
        .outerjoin(ReleaseSignal, ReleaseSignal.primary_post_id == SocialPost.id)
        .where(SocialAccount.status == "confirmed", SocialPost.availability_status == "available")
    )
    if p.get("author_id"):
        q = q.where(SocialAccount.author_id == p["author_id"])
    if p.get("cursor"):
        q = q.where(SocialPost.id < p["cursor"])
    n = min(50, p.get("limit", 20))
    rows = list(s.execute(q.order_by(SocialPost.id.desc()).limit(n + 1)))
    return dict(
        items=[
            dict(
                post_id=post.id,
                author_id=aid,
                post_type=post.post_type,
                text=post.text[:360],
                posted_at=post.posted_at.isoformat(),
                media_count=len(post.media),
                signal_id=sig.id if sig else None,
                status=sig.status if sig else None,
                reviewed_by=sig.reviewed_by if sig else None,
            )
            for post, aid, sig in rows[:n]
        ],
        next=rows[n - 1][0].id if len(rows) > n else 0,
    )


def snapshot(s, pid):
    post = s.get(SocialPost, pid)
    if not post or post.availability_status != "available":
        raise ValueError
    account = s.get(SocialAccount, post.account_id)
    if not account or account.status != "confirmed":
        raise ValueError
    aid = account.author_id
    sig = s.scalar(select(ReleaseSignal).where(ReleaseSignal.primary_post_id == pid))
    if sig and sig.author_id != aid:
        raise ValueError
    items = [
        dict(
            asset_id=a.id,
            media_index=a.media_index,
            width=a.width,
            height=a.height,
            sha256=a.content_hash,
        )
        for a in s.scalars(
            select(SocialMediaAsset)
            .where(SocialMediaAsset.post_id == pid)
            .order_by(SocialMediaAsset.media_index)
        )
        if valid_asset(post, a)
    ]
    plans = [
        dict(
            plan_id=x.id,
            title=x.title,
            status=x.status,
            release_date=x.release_date.isoformat() if x.release_date else None,
            event_code=x.event_code,
            booth=x.booth,
            linked_group_id=x.linked_group_id,
            suggested_group_id=x.suggested_group_id,
            updated_at=x.updated_at.isoformat(),
        )
        for x in s.scalars(
            select(PlannedRelease)
            .where(PlannedRelease.author_id == aid)
            .order_by(PlannedRelease.id)
        )
    ]
    signal = (
        None
        if not sig
        else dict(
            id=sig.id,
            kind=sig.kind,
            title=sig.title,
            plan_id=sig.planned_release_id,
            status=sig.status,
            confidence=sig.confidence,
            reviewed_by=sig.reviewed_by,
            linked_group_id=sig.linked_group_id,
            event_code=sig.event_code,
            booth=sig.booth,
            release_date=sig.release_date.isoformat() if sig.release_date else None,
            evidence=str(sig.evidence)[:650],
            counter=str(sig.counter_evidence)[:500],
            updated_at=sig.updated_at.isoformat(),
        )
    )
    reviews = (
        select(SocialAgentReview)
        .where(SocialAgentReview.post_id == pid)
        .order_by(SocialAgentReview.id.desc())
    )
    prev = s.scalar(reviews.where(SocialAgentReview.prompt_version == VERSION))
    ai = s.scalar(reviews.where(SocialAgentReview.prompt_version != VERSION))
    thread = []
    if post.conversation_id:
        thread = [
            dict(post_id=x.id, text=x.text[:460])
            for x in s.scalars(
                select(SocialPost)
                .where(
                    SocialPost.account_id == account.id,
                    SocialPost.conversation_id == post.conversation_id,
                    SocialPost.id != pid,
                    SocialPost.availability_status == "available",
                )
                .order_by(SocialPost.id)
                .limit(12)
            )
        ]
    info = dict(
        post_id=pid,
        author_id=aid,
        author=s.get(Author, aid).name,
        post_type=post.post_type,
        text=post.text[:4000],
        posted_at=post.posted_at.isoformat(),
        post_hash=post.content_hash,
        link_hosts=[
            urlsplit(x).hostname
            for x in post.links[:12]
            if isinstance(x, str) and x.startswith("https://")
        ],
        thread=thread,
        assets=items,
        image_count=sum(x.get("type") == "image" for x in post.media),
        plans=plans,
        signal=signal,
        last_review=prev.verdict if prev else None,
        initial_model=dict(
            status=ai.status, model=ai.model, reason=str(ai.verdict.get("rationale", ""))[:500]
        )
        if ai
        else None,
    )
    info["revision"] = digest(info)
    return info, post, sig


def catalog(s, aid):
    return [
        dict(group_id=g.id, title=g.title, year=g.year, work_id=wid)
        for g, wid in s.execute(
            select(WorkGroup, WorkGroupMember.work_id)
            .join(WorkGroupMember, WorkGroupMember.group_id == WorkGroup.id)
            .join(AuthorWork, AuthorWork.work_id == WorkGroupMember.work_id)
            .where(AuthorWork.author_id == aid)
            .order_by(WorkGroup.id.desc(), WorkGroupMember.work_id)
            .limit(60)
        )
    ]


def review(s, action, values):
    p = values.copy()
    preview = p.pop("preview_hash", None)
    key = digest([VERSION, p])
    old = s.scalar(
        select(SocialAgentReview).where(
            SocialAgentReview.prompt_version == VERSION,
            SocialAgentReview.verdict["request_id"].as_string() == p["request_id"],
        )
    )
    if old:
        if old.verdict["preview_hash"] != key or preview != key:
            raise ValueError
        return dict(applied=True, replayed=True, receipt=old.verdict)
    info, post, sig = snapshot(s, p["post_id"])
    if info["revision"] != p["revision"]:
        raise ValueError
    decision = p["decision"]
    positive = decision in {"announced", "released"}
    if (
        decision not in {*KINDS, "uncertain"}
        or not p["explanation"].strip()
        or len(p["model"]) > 200
    ):
        raise ValueError
    if decision != "uncertain" and len(info["assets"]) != info["image_count"]:
        raise ValueError
    if (post.post_type == "retweet" or (sig and sig.reviewed_by == "human")) and decision not in {
        "uncertain",
        "unrelated",
    }:
        raise ValueError
    aid = info["author_id"]
    pid = p.get("plan_id")
    if sig and sig.planned_release_id and decision != "uncertain":
        if pid and pid != sig.planned_release_id:
            raise ValueError
        pid = sig.planned_release_id
    plan = s.get(PlannedRelease, pid) if pid else None
    if pid and (not plan or plan.author_id != aid):
        raise ValueError
    if decision == "uncertain" and any(
        k in p for k in ("title", "plan_id", "asset_id", "release_date")
    ):
        raise ValueError
    if not positive and not plan and decision in {"delayed", "cancelled"}:
        raise ValueError
    if not positive and ("title" in p or ("release_date" in p and decision != "delayed")):
        raise ValueError
    title = p.get("title", plan.title if plan else "").strip()
    normalized = normalize_identity_text(title)
    if positive:
        if not normalized or (plan and plan.linked_group_id and title != plan.title):
            raise ValueError
        existing = s.scalar(
            select(PlannedRelease).where(
                PlannedRelease.author_id == aid, PlannedRelease.normalized_title == normalized
            )
        )
        if existing and existing != plan:
            raise ValueError
    release_date = (
        datetime.strptime(p["release_date"], "%Y-%m-%d").replace(tzinfo=UTC)
        if "release_date" in p
        else None
    )
    if decision == "released" and release_date and release_date.date() > datetime.now(UTC).date():
        raise ValueError
    asset = None
    if "asset_id" in p:
        if not positive or post.post_type not in {"original", "reply"}:
            raise ValueError
        asset = next((x for x in info["assets"] if x["asset_id"] == p["asset_id"]), None)
        if not asset:
            raise ValueError
    update = (
        decision != "uncertain"
        and post.post_type != "retweet"
        and not (sig and sig.reviewed_by == "human")
    )
    status = plan.status if plan else None
    if update and (not plan or not plan.linked_group_id):
        if positive:
            status = decision
        elif decision == "cancelled":
            status = "cancelled"
        elif decision == "delayed":
            status = "announced"
    verdict = dict(
        request_id=p["request_id"],
        preview_hash=key,
        post_id=post.id,
        decision=decision,
        rationale=p["explanation"],
        plan_id=pid,
        title=title,
        status=status,
        cover=asset,
        release_date=p.get("release_date"),
        has_new_work=positive,
        post_hash=post.content_hash,
        updates_signal=bool(update and (sig or positive or pid)),
    )
    if action == "preview":
        return dict(applied=False, preview_hash=key, proposed=verdict, before=info["signal"])
    if action != "apply" or preview != key:
        raise ValueError
    if update and positive:
        if not plan:
            plan = PlannedRelease(
                author_id=aid, title=title, normalized_title=normalized, status=status
            )
            s.add(plan)
            s.flush()
        plan.title = title
        plan.normalized_title = normalized
    if update and plan and (positive or decision in {"cancelled", "delayed"}):
        plan.status = status
        if release_date or decision == "delayed":
            plan.release_date = release_date
        elif (
            decision == "released"
            and plan.release_date
            and plan.release_date.date() > datetime.now(UTC).date()
        ):
            plan.release_date = None
    if verdict["updates_signal"]:
        if not sig:
            sig = ReleaseSignal(
                author_id=aid,
                primary_post_id=post.id,
                cluster_key=digest(["dot", aid, post.id]),
                kind=KINDS[decision],
                evidence=[p["explanation"]],
            )
            s.add(sig)
            s.flush()
            s.add(ReleaseSignalPost(signal_id=sig.id, post_id=post.id))
        sig.reviewed_by = "dot"
        sig.reviewed_at = datetime.now(UTC)
        sig.kind = KINDS[decision]
        if plan:
            sig.planned_release_id = plan.id
            sig.title = plan.title
            sig.linked_group_id = plan.linked_group_id
            if positive or decision == "delayed":
                sig.release_date = plan.release_date
        if sig.linked_group_id:
            sig.status = "linked"
        elif positive:
            sig.status = "released" if decision == "released" else "confirmed"
        elif decision == "unrelated":
            sig.status = "rejected"
        else:
            sig.status = "supporting" if plan else "rejected"
    if asset:
        image = s.get(SocialMediaAsset, asset["asset_id"])
        image.pinned = True
        image.importance = "critical"
    verdict["plan_id"] = plan.id if plan else None
    entry = SocialAgentReview(
        post_id=post.id,
        signal_id=sig.id if sig else None,
        evidence_hash=info["revision"],
        model=p["model"],
        prompt_version=VERSION,
        status="succeeded",
        verdict=verdict,
        input_snapshot={k: info[k] for k in ("signal", "plans", "assets", "post_hash")},
    )
    s.add(entry)
    s.flush()
    s.expire_all()
    check, _, _ = snapshot(s, p["post_id"])
    if check["last_review"] != verdict:
        raise ValueError
    s.commit()
    return dict(applied=True, receipt=verdict)


def run(action, p):
    path = Path(os.environ["MF_AUDIT_DB"]).resolve(strict=True)
    engine = create_engine(f"sqlite:///{path}")
    with Session(engine) as s:
        if action == "apply":
            if os.getenv("DESK_ALLOW_APPLY") != "1":
                raise ValueError
            s.execute(text("BEGIN IMMEDIATE"))
        else:
            s.execute(text("PRAGMA query_only=ON"))
            s.execute(text("BEGIN"))
        if action == "list_release_posts":
            return feed(s, p)
        if action == "audit_release":
            result = snapshot(s, p["post_id"])[0]
            result["recent_editions"] = catalog(s, result["author_id"])
            return result
        return review(s, action, p)


def apply_cards(session, plans, cards):
    """Use the latest applicable review per post. Never serve mismatched or stale artwork."""
    rows = session.execute(
        select(SocialAgentReview, ReleaseSignal, SocialPost, SocialAccount)
        .join_from(
            SocialAgentReview, ReleaseSignal, ReleaseSignal.id == SocialAgentReview.signal_id
        )
        .join(SocialPost, SocialPost.id == SocialAgentReview.post_id)
        .join(SocialAccount, SocialAccount.id == SocialPost.account_id)
        .where(
            SocialAgentReview.prompt_version == VERSION,
            ReleaseSignal.planned_release_id.in_(plans),
            ReleaseSignal.reviewed_by == "dot",
            SocialPost.availability_status == "available",
            SocialAccount.status == "confirmed",
        )
        .order_by(SocialAgentReview.id.desc())
    )
    seen = set()
    assessed = set()
    covered = set()
    for review_row, signal, post, account in rows:
        verdict = review_row.verdict
        pid = signal.planned_release_id
        if (
            post.id in seen
            or verdict.get("decision") == "uncertain"
            or not verdict.get("updates_signal")
            or verdict.get("plan_id") != pid
            or account.author_id != plans[pid].author_id
            or signal.author_id != account.author_id
            or signal.primary_post_id != post.id
        ):
            continue
        seen.add(post.id)
        if post.content_hash != verdict.get("post_hash"):
            continue
        card = cards[pid]
        decision = verdict["decision"]
        if pid not in assessed:
            assessed.add(pid)
            card["assessment"] = "Dot · " + LABELS[decision]
            card["new_announcement"] = decision == "announced" and plans[pid].status == "announced"
            if post.url.startswith("https://"):
                card["source_url"] = post.url
            if decision == "released" and post.url.startswith("https://"):
                card.update(sale_url=post.url, sale_posted_at=post.posted_at)
            elif plans[pid].status == "announced":
                card.pop("sale_url", None)
                card.pop("sale_posted_at", None)
            if card.get("cover_kind") in {"原帖首图", "作者封面"}:
                card.pop("cover_url", None)
                card.pop("cover_kind", None)
        if pid in covered or not verdict.get("cover") or signal.status == "rejected":
            continue
        choice = verdict["cover"]
        asset = session.get(SocialMediaAsset, choice["asset_id"])
        if (
            asset
            and valid_asset(post, asset)
            and asset.content_hash == choice["sha256"]
            and asset.media_index == choice["media_index"]
        ):
            card.update(
                cover_url=f"/api/social/posts/{post.id}/media/{asset.media_index}",
                cover_kind="Dot 选定封面",
            )
            covered.add(pid)


if __name__ == "__main__":
    try:
        print(json.dumps(run(sys.argv[1], json.load(sys.stdin))))
    except (ValueError, KeyError, TypeError):
        print(json.dumps({"error": 409}))

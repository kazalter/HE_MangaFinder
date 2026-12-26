"""Select changes with original evidence before any summary generation."""

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.time import as_utc
from app.db.models import (
    ActivityItem,
    ActivityItemPost,
    ReleaseSignal,
    ReleaseSignalPost,
    SocialAccount,
    SocialPost,
    SocialPostProcessing,
)
from app.modules.social.release_identity import (
    contains_title,
    listing_keys,
    title_key,
    usable_title,
)

# Most urgent first. Only the author's text can establish an action, not
# OCR, a quoted account's description or a model's verdict.
CHANGES = [
    ("取消／退出", r"辞退|欠席|中止|中断|新刊ありません|取消"),
    ("延期", r"延期|日程変更|発売日変更"),
    ("更正", r"訂正|リンク.{0,8}(?:ミス|間違)|正しいリンク|修正しました"),
    ("售罄", r"完売|売り切れ|在庫切れ"),
    ("余量提醒", r"残り(?:僅|少|わずか)|在庫僅少"),
    ("再版／补货", r"再販開始|再入荷|重版決定"),
    ("发售", r"配信が?開始|販売開始|発売しました|通販を?開始|販売が開始"),
    ("预约", r"予約(?:を?開始|受付|中)|受注開始|通販お[知し]らせ"),
    ("截止提醒", r"締切|締め切り|〆切|受付終了"),
    ("展会清单", r"おしながき|お品書き|頒布物一覧"),
    ("样张", r"試し読み|サンプル.{0,10}公開|本文見本"),
    ("封面", r"表紙(?:を?公開|です|になります|完成)"),
    ("进度", r"入稿|脱稿|原稿.{0,8}(?:完了|完成|作業中|\d+ページ)"),
    ("预告", r"新刊.{0,15}(?:予定|頒布|『|「)|予告ページ|発売予定|配信予定"),
    ("展会", r"配置されました|サークル参加|参加します"),
]
DATE = re.compile(r"(?<!\d)(?:\d{4}年)?\d{1,2}(?:月|/)\d{1,2}日?(?:\s*\d{1,2}[:時]\d{0,2}分?)?")
EVENT = re.compile(r"(?<![a-zA-Z0-9])C\d{2,3}(?!\d)", re.I)
MERCH = re.compile(r"抱き枕|アクスタ|アクリル|フィギュア|ボイスコミック|実写|タペストリー")


@dataclass
class Change:
    post: SocialPost
    rank: int
    identity: tuple
    fact: str

    def line(self, timezone, translation: str | None = None) -> str:
        day = as_utc(self.post.posted_at).astimezone(timezone).strftime("%m/%d")
        link = self.post.url if self.post.url.startswith("https://") else ""
        return f"{day} {translation or self.fact} {link}".strip()


def change_for(post: SocialPost, signal: ReleaseSignal | None) -> Change | None:
    body = unicodedata.normalize("NFKC", re.sub(r"https?://\S+", "", post.text or ""))
    if (
        not body.strip()
        or post.post_type == "retweet"
        or post.availability_status in {"deleted", "unavailable"}
        or (signal and signal.status == "rejected")
    ):
        return None
    match = next(
        ((n, label) for n, (label, pattern) in enumerate(CHANGES) if re.search(pattern, body)), None
    )
    if not match:
        return None
    rank, label = match
    if re.search(r"(?:延期|中止|完売|欠席)(?:では|は|し)ない|(?:延期|中止|完売)していません", body):
        return None
    if label in {"发售", "预约"} and re.search(
        r"開始(?:する)?予定|開始します|開始予定日|明日.{0,12}開始", body
    ):
        label = "预告"
    if MERCH.search(body) and label not in {"展会清单", "取消／退出", "更正", "延期"}:
        if not re.search(r"新刊|同人誌|漫画", body):
            return None
    event = EVENT.search(body)
    dates = list(dict.fromkeys(DATE.findall(body)))[:2]
    title = None
    if (
        signal
        and signal.title
        and signal.title not in {"お知らせ", "告知", "重要", "通販"}
        and usable_title(signal.title, post)
        and contains_title(body, title_key(signal.title))
    ):
        title = signal.title
    elif re.search(r"新刊|発売|配信|同人誌", body):
        quoted = re.search(r"[「『]([^」』\n]{2,100})[」』]", body)
        if quoted and usable_title(quoted[1], post):
            title = quoted[1]
    details = [event[0].upper()] if event else []
    if title:
        details.append(f"《{title}》")
    details.extend(dates)
    if signal and signal.booth and signal.booth in body:
        details.append(signal.booth)
    if label == "更正" and "リンク" in body:
        details.append("链接已更正")
    elif label == "取消／退出" and "辞退" in body:
        details.append("作者宣布退出参展" if event else "作者宣布辞退")
    elif label == "余量提醒" and "特典" in body:
        details.append("特典版余量不多")
    elif not title and label == "预约":
        details.append("新刊开放预约" if "新刊" in body else "预约信息更新")
    elif not title and label == "发售":
        details.append("新刊开始销售" if "新刊" in body else "销售渠道更新")
    elif not title and label != "展会清单":
        details.append(" ".join(body.split())[:64])
    fact = f"【{label}】" + " · ".join(details)
    product = tuple(sorted(listing_keys(post.links)))
    subject = (signal.planned_release_id if signal else None) or title_key(title) or product
    if not subject or label in {"进度", "更正", "截止提醒", "展会清单"}:
        subject = title_key(body), tuple(sorted(post.links)) if label == "更正" else ()
    return Change(post, rank, (subject, label, event[0] if event else "", tuple(dates)), fact)


def changes(session: Session, start: datetime, end: datetime, allowed: list[str]):
    # Catch an evening post first collected after yesterday's cutoff. Exclude
    # old OCR imports and compare with two weeks of earlier source evidence.
    rows = session.execute(
        select(ActivityItem.author_id, SocialPost, ReleaseSignal)
        .join(ActivityItemPost, ActivityItemPost.activity_id == ActivityItem.id)
        .join(SocialPost, SocialPost.id == ActivityItemPost.post_id)
        .join(SocialAccount, SocialAccount.id == SocialPost.account_id)
        .outerjoin(
            ReleaseSignal,
            (ReleaseSignal.primary_post_id == SocialPost.id)
            & (ReleaseSignal.author_id == ActivityItem.author_id),
        )
        .outerjoin(SocialPostProcessing, SocialPostProcessing.post_id == SocialPost.id)
        .where(
            ActivityItem.importance.in_(allowed),
            SocialAccount.author_id == ActivityItem.author_id,
            SocialAccount.status == "confirmed",
            SocialPost.posted_at > start - timedelta(days=14),
            SocialPost.posted_at <= end,
            or_(
                SocialPostProcessing.post_id.is_(None),
                SocialPostProcessing.backfill_only.is_(False),
            ),
        )
        .order_by(SocialPost.posted_at.desc(), SocialPost.id.desc())
    )
    # A signal may combine several posts. Its supporting posts can also
    # have been included in an immediate notification.
    already_sent = set(
        session.scalars(
            select(ReleaseSignalPost.post_id)
            .join(ReleaseSignal, ReleaseSignal.id == ReleaseSignalPost.signal_id)
            .where(ReleaseSignal.notified_at > start, ReleaseSignal.notified_at <= end)
        )
    )
    seen = set()
    pending = {}
    for aid, post, signal in rows:
        item = change_for(post, signal)
        if not item:
            continue
        key = aid, item.identity
        posted, received = as_utc(post.posted_at), as_utc(post.ingested_at)
        if received > end:
            continue
        if posted <= start and not (
            start < received <= end and received - posted <= timedelta(hours=48)
        ):
            seen.add(key)
        elif post.id in already_sent or (
            signal and signal.notified_at and as_utc(signal.notified_at) <= end
        ):
            seen.add(key)
        else:
            pending.setdefault(key, item)
    result = defaultdict(list)
    for key, item in sorted(pending.items(), key=lambda pair: pair[1].rank):
        if key not in seen:
            result[key[0]].append(item)
    return result

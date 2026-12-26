from datetime import UTC, datetime, timedelta
from hashlib import sha256
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.core.time import as_utc
from app.db.models import (
    ActivityItem,
    Author,
    DailyDigestDelivery,
    SocialPostProcessing,
)
from app.modules.social.briefing import changes
from app.modules.social.digest import (
    DigestService,
    format_fallback_highlight,
    localize_known_terms,
)

IMPORTANCE_RANK = {"low": 0, "normal": 1, "high": 2, "critical": 3}


class DailyDigestService:
    def __init__(self, session: Session, settings: Settings) -> None:
        self.session = session
        self.settings = settings

    @property
    def timezone(self) -> ZoneInfo:
        try:
            return ZoneInfo(self.settings.social_daily_digest_timezone)
        except ZoneInfoNotFoundError:
            return ZoneInfo("Asia/Shanghai")

    def local_date(self, now: datetime) -> str:
        return as_utc(now).astimezone(self.timezone).date().isoformat()

    def is_due(self, now: datetime) -> bool:
        if not self.settings.social_daily_digest_enabled:
            return False
        local_now = as_utc(now).astimezone(self.timezone)
        hour = min(23, max(0, self.settings.social_daily_digest_hour))
        if local_now.hour < hour:
            return False
        # Do not send a daily summary while newly collected posts still await
        # analysis. Historical OCR backfills do not block the daily delivery.
        if (
            self.session.scalar(
                select(SocialPostProcessing.post_id)
                .where(
                    SocialPostProcessing.status == "pending",
                    SocialPostProcessing.backfill_only.is_(False),
                )
                .limit(1)
            )
            is not None
        ):
            return False
        return (
            self.session.scalar(
                select(DailyDigestDelivery.id).where(
                    DailyDigestDelivery.local_date == local_now.date().isoformat()
                )
            )
            is None
        )

    async def build(self, *, force: bool = False, now: datetime | None = None) -> dict[str, object]:
        period_end = as_utc(now or datetime.now(UTC))
        local_date = self.local_date(period_end)
        existing = self.session.scalar(
            select(DailyDigestDelivery).where(DailyDigestDelivery.local_date == local_date)
        )
        if existing and existing.status != "skipped":
            return {
                "delivery_id": existing.id,
                "delivery_status": existing.status,
                "authors": len(existing.author_ids),
                "created": False,
            }

        previous = self.session.scalar(
            select(DailyDigestDelivery)
            .where(
                DailyDigestDelivery.local_date < local_date,
                DailyDigestDelivery.status.in_(["delivered", "skipped"]),
            )
            .order_by(DailyDigestDelivery.period_end.desc())
            .limit(1)
        )
        if previous:
            period_start = as_utc(previous.period_end)
        else:
            # The first delivery establishes a useful baseline instead of silently
            # ignoring activities that predate the day the feature was enabled.
            lookback_days = min(
                30,
                max(1, self.settings.social_daily_digest_initial_lookback_days),
            )
            period_start = period_end - timedelta(days=lookback_days)

        minimum = IMPORTANCE_RANK.get(self.settings.social_daily_digest_min_importance, 1)
        allowed = [level for level, rank in IMPORTANCE_RANK.items() if rank >= minimum]
        sections: list[tuple[int, str, list[str]]] = []
        digest_service = DigestService(self.session, self.settings)
        for author_id, updates in changes(self.session, period_start, period_end, allowed).items():
            author = self.session.get(Author, author_id)
            if not author:
                continue
            updates = updates[: self.settings.social_daily_digest_max_items_per_author]
            # Keep rolling summaries for the author page, never mix their
            # multi-day claims into today's briefing.
            await digest_service.refresh(author_id, now=period_end)
            self.session.commit()
            translate = {
                u.post.id
                for u in updates
                if u.fact.startswith(("【进度】", "【样张】")) and "《" not in u.fact
            }
            translations = {}
            if translate and self.settings.social_agent_configured:
                verdict = await digest_service.summarize_period(
                    author_id,
                    period_start,
                    period_end,
                    post_ids=translate,
                    max_items=len(translate),
                    min_importance=self.settings.social_daily_digest_min_importance,
                )
                if verdict:
                    for item in verdict.highlights:
                        if len(item.post_ids) != 1 or item.post_ids[0] not in translate:
                            continue
                        if (
                            item.category in {"release", "creation_progress"}
                            and item.factuality == "fact"
                        ):
                            translations[item.post_ids[0]] = localize_known_terms(item.text)[:130]
            highlights = [u.line(self.timezone, translations.get(u.post.id)) for u in updates]
            if highlights:
                sections.append((author_id, author.name, highlights))
            if len(sections) >= self.settings.social_daily_digest_max_authors:
                break

        if not sections:
            if force and existing is None:
                return {
                    "delivery_id": None,
                    "delivery_status": "empty",
                    "authors": 0,
                    "created": False,
                }
            delivery = existing or DailyDigestDelivery(
                local_date=local_date,
                timezone=self.timezone.key,
                period_start=period_start,
                period_end=period_end,
                author_ids=[],
                content_hash=sha256(f"empty:{local_date}".encode()).hexdigest(),
                payload={},
                status="skipped",
            )
            if existing is None:
                self.session.add(delivery)
            else:
                delivery.period_start = period_start
                delivery.period_end = period_end
            self.session.flush()
            return {
                "delivery_id": delivery.id,
                "delivery_status": "skipped",
                "authors": 0,
                "created": existing is None,
            }

        message = self._message(local_date, sections)
        content_hash = sha256(message.encode("utf-8")).hexdigest()
        delivery = existing or DailyDigestDelivery(
            local_date=local_date,
            timezone=self.timezone.key,
            period_start=period_start,
            period_end=period_end,
            author_ids=[item[0] for item in sections],
            content_hash=content_hash,
            payload={"text": message},
            status="pending",
            next_attempt_at=period_end,
        )
        if existing is None:
            self.session.add(delivery)
        else:
            delivery.timezone = self.timezone.key
            delivery.period_start = period_start
            delivery.period_end = period_end
            delivery.author_ids = [item[0] for item in sections]
            delivery.content_hash = content_hash
            delivery.payload = {"text": message}
            delivery.status = "pending"
            delivery.next_attempt_at = period_end
            delivery.error = None
        self.session.flush()
        return {
            "delivery_id": delivery.id,
            "delivery_status": delivery.status,
            "authors": len(sections),
            "created": True,
        }

    def _activity_fallback(self, activities: list[ActivityItem]) -> list[str]:
        result: list[str] = []
        for item in activities:
            raw = (item.summary or item.headline).strip()
            text = format_fallback_highlight(item.category, raw)
            if text and text not in result:
                result.append(text)
            if len(result) >= self.settings.social_daily_digest_max_items_per_author:
                break
        return result

    def _message(self, local_date: str, sections: list[tuple[int, str, list[str]]]) -> str:
        lines = ["【MangaFinder · 作者近况日报】", f"日期：{local_date} · 仅列新增变化"]
        item_count = 0
        included_authors = 0
        truncated = False
        for _, author_name, highlights in sections:
            author_lines = ["", author_name]
            author_items = 0
            for item in highlights:
                candidate = f"- {item.rstrip('。')}"
                if len("\n".join([*lines, *author_lines, candidate])) > 1680:
                    truncated = True
                    break
                author_lines.append(candidate)
                author_items += 1
            if author_items == 0:
                truncated = True
                break
            lines.extend(author_lines)
            included_authors += 1
            item_count += author_items
            if truncated:
                break
        footer = f"共汇总 {included_authors} 位作者、{item_count} 项近况；纯转推已排除。"
        if truncated:
            omitted = len(sections) - included_authors
            if omitted > 0:
                footer += f"（另有 {omitted} 位作者及部分动态未展开）"
            else:
                footer += "（部分动态因篇幅限制未展开）"
        lines.extend(
            [
                "",
                footer,
                f"详情：{self.settings.public_base_url.rstrip('/')}/?view=social",
            ]
        )
        return "\n".join(lines)[:1900]

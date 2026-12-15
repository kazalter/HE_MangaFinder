from collections import defaultdict
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.db.models import (
    Author,
    CatalogEvent,
    DiscoveryRun,
    MergeSuggestion,
    PlannedRelease,
    ProviderScanRun,
    ReleaseSignal,
    Work,
    WorkGroup,
    WorkGroupMember,
    WorkSource,
)
from app.modules.catalog.discovery_repository import DiscoveryRepository
from app.modules.catalog.group_repository import WorkGroupRepository
from app.modules.dashboard.schemas import (
    CatalogEventRead,
    DashboardRead,
    DashboardSummary,
    SourceHealth,
    TrendPoint,
    UpcomingRelease,
)
from app.modules.dashboard.time import REPORT_TZ
from app.modules.media.urls import _PROXIED_PROVIDERS
from app.providers.errors import classify_provider_error


class DashboardRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def dashboard(self, period_days: int) -> DashboardRead:
        now = datetime.now(UTC)
        start = now.astimezone(REPORT_TZ).date() - timedelta(days=period_days - 1)
        since = datetime.combine(start, datetime.min.time(), tzinfo=REPORT_TZ)
        event_rows = list(
            self.session.execute(
                select(CatalogEvent.created_at, CatalogEvent.event_type).where(
                    CatalogEvent.created_at >= since, CatalogEvent.created_at <= now
                )
            ).all()
        )
        new_works = sum(event_type == "work_discovered" for _, event_type in event_rows)
        new_editions = sum(event_type == "edition_discovered" for _, event_type in event_rows)
        summary = DashboardSummary(
            authors=self._count(Author),
            works=self._count(WorkGroup),
            editions=self._count(Work),
            new_works=new_works,
            new_editions=new_editions,
            unread_discoveries=self._count_where(CatalogEvent, CatalogEvent.state == "unread"),
            pending_merges=self._count_where(MergeSuggestion, MergeSuggestion.status == "pending"),
            pending_signals=self._count_where(ReleaseSignal, ReleaseSignal.status == "pending"),
            failed_provider_scans=self._count_where(
                ProviderScanRun,
                ProviderScanRun.status == "failed",
                ProviderScanRun.started_at >= since,
            ),
            incomplete_works=self._count_where(
                WorkGroup,
                or_(
                    WorkGroup.title.is_(None),
                    func.trim(WorkGroup.title) == "",
                    WorkGroup.cover_url.is_(None),
                    func.trim(WorkGroup.cover_url) == "",
                    WorkGroup.language.is_(None),
                    func.trim(WorkGroup.language) == "",
                ),
            ),
        )
        return DashboardRead(
            period_days=period_days,
            summary=summary,
            trend=self._trend(event_rows, now, period_days),
            source_health=self._source_health(since),
            upcoming=self._upcoming(now),
        )

    def inbox(
        self,
        *,
        state: str | None,
        author_id: int | None,
        limit: int,
        offset: int = 0,
    ) -> list[CatalogEventRead]:
        statement = (
            select(CatalogEvent, Author.name, WorkGroup.cover_url)
            .join(Author, Author.id == CatalogEvent.author_id)
            .outerjoin(WorkGroup, WorkGroup.id == CatalogEvent.group_id)
            .order_by(CatalogEvent.created_at.desc(), CatalogEvent.id.desc())
            .limit(limit)
            .offset(offset)
        )
        if state and state != "all":
            statement = statement.where(CatalogEvent.state == state)
        if author_id is not None:
            statement = statement.where(CatalogEvent.author_id == author_id)
        rows = list(self.session.execute(statement).all())
        if not rows:
            return []

        group_ids = sorted(
            {
                event.group_id
                for event, _, group_cover in rows
                if event.group_id is not None and group_cover
            }
        )
        works_by_group: dict[int, list[tuple[int, str | None]]] = defaultdict(list)
        proxied_work_ids: set[int] = set()
        if group_ids:
            for start in range(0, len(group_ids), 500):
                batch = group_ids[start : start + 500]
                for gid, wid, work_cover in self.session.execute(
                    select(WorkGroupMember.group_id, Work.id, Work.cover_url)
                    .join(Work, Work.id == WorkGroupMember.work_id)
                    .where(WorkGroupMember.group_id.in_(batch))
                    .order_by(WorkGroupMember.group_id, WorkGroupMember.work_id)
                ):
                    works_by_group[gid].append((wid, work_cover))
                for wid in self.session.scalars(
                    select(WorkSource.work_id)
                    .join(WorkGroupMember, WorkGroupMember.work_id == WorkSource.work_id)
                    .where(
                        WorkGroupMember.group_id.in_(batch),
                        WorkSource.provider.in_(_PROXIED_PROVIDERS),
                    )
                    .distinct()
                ):
                    proxied_work_ids.add(wid)

        result: list[CatalogEventRead] = []
        for event, author_name, group_cover in rows:
            cover_url = (
                WorkGroupRepository._resolve_group_cover(
                    group_cover,
                    works_by_group.get(event.group_id, []),
                    proxied_work_ids,
                )
                if event.group_id is not None and group_cover
                else None
            )
            result.append(
                CatalogEventRead(
                    id=event.id,
                    author_id=event.author_id,
                    author_name=author_name,
                    group_id=event.group_id,
                    work_id=event.work_id,
                    provider=event.provider,
                    external_id=event.external_id,
                    event_type=event.event_type,
                    title=event.title,
                    cover_url=cover_url,
                    state=event.state,
                    created_at=event.created_at,
                    read_at=event.read_at,
                )
            )
        return result

    def set_event_state(self, event_id: int, state: str) -> CatalogEvent | None:
        event = self.session.get(CatalogEvent, event_id)
        if event is None:
            return None
        event.state = state
        event.read_at = None if state == "unread" else datetime.now(UTC)
        self.session.flush()
        return event

    def set_all_event_states(
        self, state: str, author_id: int | None = None, ids: list[int] | None = None
    ) -> int:
        statement = select(CatalogEvent).where(CatalogEvent.state == "unread")
        if ids is not None:
            statement = statement.where(CatalogEvent.id.in_(ids))
        if author_id is not None:
            statement = statement.where(CatalogEvent.author_id == author_id)
        events = list(self.session.scalars(statement))
        now = datetime.now(UTC)
        for event in events:
            event.state = state
            event.read_at = now
        self.session.flush()
        return len(events)

    def _source_health(self, since: datetime) -> list[SourceHealth]:
        rows = list(
            self.session.execute(
                select(ProviderScanRun, DiscoveryRun.author_id)
                .join(DiscoveryRun, ProviderScanRun.discovery_run_id == DiscoveryRun.id)
                .where(ProviderScanRun.started_at >= since)
                .order_by(ProviderScanRun.started_at.desc(), ProviderScanRun.id.desc())
            )
        )
        grouped: dict[str, list[ProviderScanRun]] = defaultdict(list)
        current: dict[str, dict[int, ProviderScanRun]] = defaultdict(dict)
        for row, author_id in rows:
            grouped[row.provider].append(row)
            if row.status in {"succeeded", "failed"}:
                current[row.provider].setdefault(author_id, row)
        result: list[SourceHealth] = []
        for provider, scans in sorted(grouped.items()):
            succeeded = [item for item in scans if item.status == "succeeded"]
            failed = [item for item in scans if item.status == "failed"]
            finished = succeeded + failed
            current_scans = list(current[provider].values())
            current_failures = [item for item in current_scans if item.status == "failed"]
            last_error = next((item.error for item in current_failures if item.error), None)
            categories: dict[str, int] = {}
            for item in failed:
                category = classify_provider_error(item.error)
                categories[category] = categories.get(category, 0) + 1
            settings = get_settings()
            pause_until = DiscoveryRepository(self.session).provider_pause_until(
                provider,
                settings.catalog_provider_retry_base_minutes,
                settings.catalog_provider_retry_max_minutes,
            )
            result.append(
                SourceHealth(
                    provider=provider,
                    scans=len(finished),
                    succeeded=len(succeeded),
                    failed=len(failed),
                    success_rate=(len(succeeded) / len(finished)) if finished else 0,
                    new_items=sum(item.new_count for item in scans),
                    average_duration_ms=(
                        round(sum(item.duration_ms for item in finished) / len(finished))
                        if finished
                        else 0
                    ),
                    last_success_at=next(
                        (item.finished_at for item in scans if item.status == "succeeded"),
                        None,
                    ),
                    last_error=last_error,
                    current_failed_authors=len(current_failures),
                    current_checked_authors=len(current_scans),
                    failure_categories=categories,
                    retry_paused_until=pause_until,
                )
            )
        return result

    def _upcoming(self, now: datetime) -> list[UpcomingRelease]:
        rows = self.session.execute(
            select(PlannedRelease, Author)
            .join(Author, Author.id == PlannedRelease.author_id)
            .where(
                PlannedRelease.release_date.is_not(None),
                PlannedRelease.release_date >= now - timedelta(days=1),
                PlannedRelease.status.not_in(["archived", "cancelled"]),
            )
            .order_by(PlannedRelease.release_date, PlannedRelease.id)
            .limit(20)
        )
        return [
            UpcomingRelease(
                id=planned.id,
                author_id=planned.author_id,
                author_name=author.name,
                title=planned.title,
                kind="planned_release",
                status=planned.status,
                release_date=planned.release_date,
                event_code=planned.event_code,
                booth=planned.booth,
                linked_group_id=planned.linked_group_id,
            )
            for planned, author in rows
            if planned.release_date is not None
        ]

    @staticmethod
    def _trend(
        events: list[tuple[datetime, str]], now: datetime, period_days: int
    ) -> list[TrendPoint]:
        today = now.astimezone(REPORT_TZ).date()
        dates = [
            (today - timedelta(days=offset)).isoformat()
            for offset in reversed(range(period_days))
        ]
        values = {date: {"works": 0, "editions": 0} for date in dates}
        for created_at, event_type in events:
            key = created_at.astimezone(REPORT_TZ).date().isoformat()
            if key not in values:
                continue
            field = "works" if event_type == "work_discovered" else "editions"
            values[key][field] += 1
        return [TrendPoint(date=date, **values[date]) for date in dates]

    def _count(self, model: type) -> int:
        return int(self.session.scalar(select(func.count()).select_from(model)) or 0)

    def _count_where(self, model: type, *conditions: object) -> int:
        return int(
            self.session.scalar(select(func.count()).select_from(model).where(*conditions)) or 0
        )

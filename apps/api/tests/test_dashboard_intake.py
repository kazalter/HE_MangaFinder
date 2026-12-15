from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import Author, AuthorWork, CatalogEvent, Work, WorkGroup, WorkGroupMember
from app.modules.dashboard.intake import intake_report
from app.modules.dashboard.repository import DashboardRepository


def test_current_catalog_is_counted_once_per_author_and_globally():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    before = datetime(2026, 7, 31, 15, 59, 59, 999999, tzinfo=UTC)
    after = before + timedelta(microseconds=1)
    with Session(engine) as session:
        first = Author(name="A", created_at=before)
        second = Author(name="B", created_at=after)
        empty = Author(name="C", created_at=after)
        group = WorkGroup(title="Merged later")
        solo = WorkGroup(title="Unsubscribed")
        newer = Work(title="Second edition", created_at=after)
        older = Work(title="Original", created_at=before)
        unassigned = Work(title="Unassigned", created_at=after)
        session.add_all([first, second, empty, group, solo, newer, older, unassigned])
        session.flush()
        session.add_all(
            [
                WorkGroupMember(group_id=group.id, work_id=older.id),
                WorkGroupMember(group_id=group.id, work_id=newer.id),
                WorkGroupMember(group_id=solo.id, work_id=unassigned.id),
                AuthorWork(author_id=first.id, work_id=older.id),
                AuthorWork(author_id=first.id, work_id=newer.id),
                AuthorWork(author_id=second.id, work_id=newer.id),
            ]
        )
        session.flush()
        statements = []
        event.listen(engine, "before_cursor_execute", lambda *args: statements.append(args[2]))
        report = intake_report(session).model_dump()
        assert len(statements) == 2
        assert report["library"] == [
            {"date": "2026-07-31", "works": 1, "editions": 1},
            {"date": "2026-08-01", "works": 1, "editions": 2},
        ]
        a, b, c = report["authors"]
        assert a["subscribed_on"] == "2026-07-31"
        assert b["subscribed_on"] == "2026-08-01"
        assert a["days"] == [
            {"date": "2026-07-31", "works": 1, "editions": 1},
            {"date": "2026-08-01", "works": 0, "editions": 1},
        ]
        assert b["days"] == [{"date": "2026-08-01", "works": 1, "editions": 1}]
        assert c["days"] == []


def test_intake_empty_and_ungrouped_edition():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        assert intake_report(session).library == []
        session.add(Work(title="No group yet"))
        session.flush()
        (day,) = intake_report(session).library
        assert (day.works, day.editions) == (0, 1)


def test_discovery_totals_and_trend_use_the_same_beijing_calendar_days():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    now = datetime(2026, 8, 6, 16, 30, tzinfo=UTC)
    start = datetime(2026, 7, 31, 16, 0, tzinfo=UTC)
    with Session(engine) as session:
        author = Author(name="A")
        session.add(author)
        session.flush()
        for i, when in enumerate([start - timedelta(seconds=1), start, now]):
            session.add(
                CatalogEvent(
                    author_id=author.id,
                    provider="test",
                    external_id=str(i),
                    event_type="work_discovered",
                    title="Entry",
                    created_at=when,
                )
            )
        session.flush()
        with patch("app.modules.dashboard.repository.datetime", wraps=datetime) as clock:
            clock.now.return_value = now
            result = DashboardRepository(session).dashboard(7)
        assert result.summary.new_works == sum(p.works for p in result.trend) == 2
        assert result.trend[0].date == "2026-08-01"
        assert result.trend[-1].date == "2026-08-07"
        assert result.trend[0].works == result.trend[-1].works == 1

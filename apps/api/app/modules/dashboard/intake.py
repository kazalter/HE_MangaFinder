"""Daily intake of the current catalog, independent of discovery inbox retention."""

from collections import Counter, defaultdict
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Author, AuthorWork, Work, WorkGroupMember
from app.modules.dashboard.schemas import AuthorIntake, IntakeReport, TrendPoint
from app.modules.dashboard.time import REPORT_TZ


class _History:
    def __init__(self) -> None:
        self.editions: Counter[str] = Counter()
        self.first_dates: dict[int, str] = {}

    def add(self, day: str, group_id: int | None) -> None:
        self.editions[day] += 1
        if group_id is not None:
            self.first_dates[group_id] = min(day, self.first_dates.get(group_id, day))

    def points(self) -> list[TrendPoint]:
        works = Counter(self.first_dates.values())
        return [
            TrendPoint(date=day, works=works[day], editions=self.editions[day])
            for day in sorted(self.editions)
        ]


def intake_report(session: Session) -> IntakeReport:
    # Stream just the keys and original entry time. A collaborative edition has
    # one row per author, but must contribute only once to the whole library.
    query = (
        select(Work.id, Work.created_at, WorkGroupMember.group_id, AuthorWork.author_id)
        .select_from(Work)
        .outerjoin(WorkGroupMember, WorkGroupMember.work_id == Work.id)
        .outerjoin(AuthorWork, AuthorWork.work_id == Work.id)
        .order_by(Work.id)
        .execution_options(yield_per=1000)
    )
    library = _History()
    histories: dict[int, _History] = defaultdict(_History)
    previous_id = None
    for work_id, created_at, group_id, author_id in session.execute(query):
        day = created_at.astimezone(REPORT_TZ).date().isoformat()
        if work_id != previous_id:
            library.add(day, group_id)
            previous_id = work_id
        if author_id is not None:
            histories[author_id].add(day, group_id)

    authors = session.execute(select(Author.id, Author.name, Author.created_at).order_by(Author.id))
    return IntakeReport(
        today=datetime.now(REPORT_TZ).date().isoformat(),
        library=library.points(),
        authors=[
            AuthorIntake(
                author_id=author_id,
                name=name,
                subscribed_on=created_at.astimezone(REPORT_TZ).date().isoformat(),
                days=histories[author_id].points(),
            )
            for author_id, name, created_at in authors
        ],
    )

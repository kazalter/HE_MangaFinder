import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.base import Base
from app.db.models import Author, AuthorWork, SeriesMember, Work, WorkGroup, WorkGroupMember
from app.modules.catalog.series import SeriesService, parse_numbered_title
from app.modules.catalog.series_router import _series_read


def _group(
    session: Session, author: Author, title: str, source_title: str | None = None
) -> WorkGroup:
    work = Work(title=source_title or title)
    group = WorkGroup(title=title)
    session.add_all([work, group])
    session.flush()
    session.add_all(
        [
            WorkGroupMember(group_id=group.id, work_id=work.id),
            AuthorWork(author_id=author.id, work_id=work.id),
        ]
    )
    session.flush()
    return group


def test_numbered_title_parser_requires_explicit_volume_marker() -> None:
    parsed = parse_numbered_title("夜空 Vol. 3")
    assert parsed is not None
    assert parsed.base == "夜空"
    assert parsed.number == 3
    assert parse_numbered_title("夜空 3") is None


@pytest.mark.parametrize("title", [
    "OrangeMaru Vol. 14 (アズールレーン)",
    "OrangeMaru ＃１４【アズールレーン】",
    "OrangeMaru 第14巻（アズールレーン）",
])
def test_numbered_title_accepts_bracketed_context_after_volume(title: str) -> None:
    parsed = parse_numbered_title(title)
    assert parsed is not None
    assert (parsed.normalized_base, parsed.number) == ("orangemaru", 14)


@pytest.mark.parametrize(("title", "sources"), [
    ("OrangeMaru vol 14 アズールレーン", ()),
    ("OrangeMaru vol 14 アズールレーン", ("OrangeMaru vol.15 (アズールレーン)",)),
    ("OrangeMaru 14 (アズールレーン)", ()),
    ("OrangeMaru (Vol. 14)", ()),
    ("OrangeMaru vol.14 (Chapter 2)", ()),
    ("OrangeMaru vol.14 (サンプル版)", ()),
    ("OrangeMaru vol.14 (アズールレーン) おまけ", ()),
])
def test_numbered_title_does_not_guess_unverified_suffix(
    title: str, sources: tuple[str, ...]
) -> None:
    assert parse_numbered_title(title, *sources) is None


def test_series_uses_original_topic_suffix_and_hides_established_series() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        author = Author(name="YD")
        session.add(author)
        session.flush()
        first = _group(session, author, "orangemaru vol 13")
        second = _group(
            session, author, "orangemaru vol 14 アズールレーン",
            "(C103) [OrangeMaru (YD)] OrangeMaru vol.14 (アズールレーン) [English]",
        )
        third = _group(session, author, "orangemaru vol 15")
        service = SeriesService(session)
        (candidate,) = service.candidates(author.id)
        assert candidate.missing_volumes == ()
        assert [(group_id, number) for group_id, _, number in candidate.groups] == [
            (first.id, 13), (second.id, 14), (third.id, 15),
        ]

        members = [(group_id, number) for group_id, _, number in candidate.groups]
        service.create("OrangeMaru", members, manual=True)
        assert service.candidates(author.id) == []


def test_series_candidates_are_author_scoped_and_report_gaps() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        author = Author(name="作者")
        other = Author(name="別作者")
        session.add_all([author, other])
        session.flush()
        first = _group(session, author, "夜空 Vol. 1")
        third = _group(session, author, "夜空 Vol. 3")
        _group(session, other, "夜空 Vol. 2")

        candidates = SeriesService(session).candidates(author.id)

        assert len(candidates) == 1
        assert candidates[0].missing_volumes == (2,)
        assert [item[0] for item in candidates[0].groups] == [first.id, third.id]


def test_manual_series_correction_and_work_relations() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        author = Author(name="作者")
        session.add(author)
        session.flush()
        first = _group(session, author, "本篇 第1巻")
        third = _group(session, author, "本篇 第3巻")
        side = _group(session, author, "本篇 番外")
        service = SeriesService(session)
        original = service.create(
            "本篇", [(first.id, 1), (third.id, 3)], manual=False
        )
        corrected = service.create("人工系列", [], manual=True)

        service.set_member(corrected.id, third.id, 2, manual=True)
        relation = service.add_relation(first.id, side.id, "side_story")
        session.flush()

        moved = session.get(SeriesMember, (corrected.id, third.id))
        assert moved is not None and moved.is_manual is True
        assert session.get(SeriesMember, (original.id, third.id)) is None
        assert relation in service.relations_for_group(side.id)
        assert _series_read(session, original).missing_volumes == []
        assert [item.group_id for item in _series_read(session, corrected).members] == [
            third.id
        ]


def test_candidate_author_filter_preserves_credits_and_bounds_queries():
    from sqlalchemy import event

    from app.modules.catalog.series_router import list_series

    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as s:
        artist, collaborator = Author(name="Artist"), Author(name="Collaborator")
        s.add_all([artist, collaborator])
        s.flush()
        for volume in (1, 3):
            group = _group(s, artist, f"Shared Vol. {volume}")
            other = Work(title="Second edition")
            s.add(other)
            s.flush()
            s.add(WorkGroupMember(group_id=group.id, work_id=other.id))
            s.add(AuthorWork(author_id=collaborator.id, work_id=other.id))
        author_id, coauthor_id = artist.id, collaborator.id
        s.commit()
    queries = []
    event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
    with Session(engine) as s:
        service = SeriesService(s)
        (candidate,) = service.candidates(author_id)
        assert len(queries) == 2
        assert candidate.author_ids == (author_id, coauthor_id)
        assert candidate.missing_volumes == (2,)
        assert service.candidates(coauthor_id) == [candidate]
        service.create("Shared", [(gid, num) for gid, _, num in candidate.groups], manual=True)
        s.commit()
        queries.clear()
        (row,) = list_series(s)
        assert len(queries) == 2
        assert row.missing_volumes == [2]
        assert [m.title for m in row.members] == ["Shared Vol. 1", "Shared Vol. 3"]
        assert not service.candidates(author_id)

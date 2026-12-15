import html
import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.db.models import (
    AuthorWork,
    Series,
    SeriesMember,
    Work,
    WorkGroup,
    WorkGroupMember,
    WorkRelation,
)
from app.modules.catalog.title_identity import (
    extract_title_semantics,
    iter_top_level_brackets,
    normalize_identity_text,
    normalize_title,
    parse_title_identity,
)

_NUMBERED_TITLE_PATTERNS = (
    re.compile(r"^(?P<base>.+?)\s*(?:vol(?:ume)?\.?|第)\s*(?P<number>\d{1,3})\s*巻?$", re.I),
    re.compile(r"^(?P<base>.+?)\s+(?P<number>\d{1,3})\s*巻$", re.I),
    re.compile(r"^(?P<base>.+?)\s*#\s*(?P<number>\d{1,3})$", re.I),
)
_NUMBERED_SUFFIX = re.compile(
    r"\b(?:ch(?:apter)?|ep(?:isode)?|part|act|vol(?:ume)?)\.?\s*\d+|"
    r"#\s*\d+|第\s*\d+\s*[巻話话回部]|\d+\s*[巻話话回]",
    re.I,
)
RELATION_TYPES = {"prequel", "sequel", "side_story", "compilation"}


@dataclass(frozen=True, slots=True)
class NumberedTitle:
    base: str
    normalized_base: str
    number: int


@dataclass(frozen=True, slots=True)
class SeriesCandidate:
    title: str
    normalized_title: str
    author_ids: tuple[int, ...]
    groups: tuple[tuple[int, str, int], ...]
    missing_volumes: tuple[int, ...]


def _terminal_volume(title: str) -> NumberedTitle | None:
    for pattern in _NUMBERED_TITLE_PATTERNS:
        match = pattern.match(title.strip())
        if not match:
            continue
        base = match.group("base").strip(" -_·:：")
        number = int(match.group("number"))
        normalized = normalize_identity_text(base)
        if normalized and 0 < number <= 999:
            return NumberedTitle(base=base, normalized_base=normalized, number=number)
    return None


def _volume_before_context(
    normalized_title: str, source_title: str
) -> NumberedTitle | None:
    source = unicodedata.normalize("NFKC", html.unescape(source_title)).strip()
    end = len(source)
    for span in reversed(iter_top_level_brackets(source)):
        if source[span.end:end].strip():
            break
        end = span.start
    if end == len(source) or _NUMBERED_SUFFIX.search(source[end:]):
        return None

    prefix = source[:end].rstrip()
    volume = _terminal_volume(prefix)
    if volume is None:
        return None
    semantics = extract_title_semantics(source)
    if "sample" in semantics.edition_kind or semantics.part_markers:
        return None

    # Group titles flatten parentheses. Require the original edition to establish
    # both the volume marker and the context that is trailing the same title.
    identity = parse_title_identity(source, normalized_title)
    core = normalize_title(prefix)
    if identity.identity_core != core or not normalized_title.startswith(f"{core} "):
        return None
    base = normalize_title(volume.base)
    if not base:
        return None
    return NumberedTitle(base, base, volume.number)


def parse_numbered_title(title: str, *source_titles: str) -> NumberedTitle | None:
    title = unicodedata.normalize("NFKC", html.unescape(title)).strip()
    direct = _terminal_volume(title)
    if direct is not None or not any(character.isdecimal() for character in title):
        return direct

    normalized = normalize_title(title)
    matches = {
        candidate
        for source in (title, *source_titles)
        if (candidate := _volume_before_context(normalized, source)) is not None
    }
    return next(iter(matches)) if len(matches) == 1 else None


class SeriesService:
    def __init__(self, session: Session) -> None:
        self.session = session

    def candidates(self, author_id: int | None = None) -> list[SeriesCandidate]:
        # Filter the groups, not the joined editions: a collaborator on a
        # different edition must still be part of the series identity.
        statement = (
            select(WorkGroup.id, WorkGroup.title, Work.title, AuthorWork.author_id)
            .select_from(WorkGroup)
            .join(WorkGroupMember, WorkGroupMember.group_id == WorkGroup.id)
            .join(Work, Work.id == WorkGroupMember.work_id)
            .outerjoin(AuthorWork, AuthorWork.work_id == Work.id)
            .order_by(WorkGroup.first_source_at.desc(), WorkGroup.title, WorkGroup.id)
        )
        if author_id is not None:
            matching = (
                select(WorkGroupMember.group_id)
                .join(AuthorWork, AuthorWork.work_id == WorkGroupMember.work_id)
                .where(AuthorWork.author_id == author_id)
            )
            statement = statement.where(WorkGroup.id.in_(matching))
        titles: dict[int, str] = {}
        editions: dict[int, set[str]] = defaultdict(set)
        credits: dict[int, set[int]] = defaultdict(set)
        for gid, title, source, aid in self.session.execute(statement):
            titles[gid] = title
            editions[gid].add(source)
            if aid is not None:
                credits[gid].add(aid)

        buckets: dict[
            tuple[str, tuple[int, ...]], list[tuple[int, NumberedTitle]]
        ] = defaultdict(list)
        for gid, title in titles.items():
            parsed = parse_numbered_title(title, *editions[gid])
            if not parsed or not credits[gid]:
                continue
            authors = tuple(sorted(credits[gid]))
            buckets[(parsed.normalized_base, authors)].append((gid, parsed))

        assigned_group_ids = set(self.session.scalars(select(SeriesMember.group_id)))
        result: list[SeriesCandidate] = []
        for (normalized, author_ids), items in buckets.items():
            distinct_numbers = {parsed.number for _, parsed in items}
            if (
                len(items) < 2
                or len(distinct_numbers) != len(items)
                or any(gid in assigned_group_ids for gid, _ in items)
            ):
                continue
            ordered = sorted(items, key=lambda item: item[1].number)
            low, high = min(distinct_numbers), max(distinct_numbers)
            missing = tuple(
                number
                for number in range(low, high + 1)
                if number not in distinct_numbers
            )
            result.append(
                SeriesCandidate(
                    title=ordered[0][1].base,
                    normalized_title=normalized,
                    author_ids=author_ids,
                    groups=tuple(
                        (gid, titles[gid], parsed.number) for gid, parsed in ordered
                    ),
                    missing_volumes=missing,
                )
            )
        return sorted(result, key=lambda item: item.normalized_title)

    def create(
        self, title: str, members: list[tuple[int, int | None]], *, manual: bool
    ) -> Series:
        normalized = normalize_identity_text(title)
        if not normalized:
            raise ValueError("系列标题不能为空")
        series = Series(title=title.strip(), normalized_title=normalized)
        self.session.add(series)
        self.session.flush()
        for group_id, volume_number in members:
            self.set_member(series.id, group_id, volume_number, manual=manual)
        self.session.flush()
        return series

    def set_member(
        self,
        series_id: int,
        group_id: int,
        volume_number: int | None,
        *,
        label: str | None = None,
        manual: bool = True,
    ) -> SeriesMember:
        if not self.session.get(Series, series_id):
            raise LookupError("系列不存在")
        if not self.session.get(WorkGroup, group_id):
            raise LookupError("作品不存在")
        existing = self.session.scalar(
            select(SeriesMember).where(SeriesMember.group_id == group_id)
        )
        if existing and existing.series_id != series_id:
            self.session.delete(existing)
            self.session.flush()
            existing = None
        member = existing or SeriesMember(series_id=series_id, group_id=group_id)
        if existing is None:
            self.session.add(member)
        member.volume_number = volume_number
        member.label = label
        member.is_manual = manual
        member.confidence = 1.0 if manual else 0.9
        self.session.flush()
        return member

    def remove_member(self, series_id: int, group_id: int) -> bool:
        member = self.session.get(SeriesMember, (series_id, group_id))
        if not member:
            return False
        self.session.delete(member)
        self.session.flush()
        return True

    def add_relation(
        self, source_group_id: int, target_group_id: int, relation_type: str
    ) -> WorkRelation:
        if relation_type not in RELATION_TYPES:
            raise ValueError("不支持的作品关系")
        if source_group_id == target_group_id:
            raise ValueError("作品不能关联自身")
        if not self.session.get(WorkGroup, source_group_id) or not self.session.get(
            WorkGroup, target_group_id
        ):
            raise LookupError("作品不存在")
        relation = self.session.scalar(
            select(WorkRelation).where(
                WorkRelation.source_group_id == source_group_id,
                WorkRelation.target_group_id == target_group_id,
                WorkRelation.relation_type == relation_type,
            )
        )
        if relation:
            return relation
        relation = WorkRelation(
            source_group_id=source_group_id,
            target_group_id=target_group_id,
            relation_type=relation_type,
        )
        self.session.add(relation)
        self.session.flush()
        return relation

    def relations_for_group(self, group_id: int) -> list[WorkRelation]:
        return list(
            self.session.scalars(
                select(WorkRelation)
                .where(
                    or_(
                        WorkRelation.source_group_id == group_id,
                        WorkRelation.target_group_id == group_id,
                    )
                )
                .order_by(WorkRelation.created_at, WorkRelation.id)
            )
        )

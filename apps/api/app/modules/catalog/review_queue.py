"""Route unresolved pairs using evidence from the same two editions."""

import re
from collections.abc import Iterable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import AgentReview, MergeSuggestion, PairConstraint, Work, WorkGroup
from app.modules.agent_review.candidates import build_candidate_evidence, evidence_hash
from app.modules.agent_review.repository import AgentReviewRepository
from app.modules.catalog.candidate_index import (
    PreparedWorkEntry,
    build_prepared_work_entry,
    compact_text,
    cover_supports_review,
    page_counts_match,
    years_match,
)
from app.modules.catalog.cover_fingerprint import compare_prepared_fingerprints
from app.modules.catalog.group_repository import WorkGroupRepository
from app.modules.catalog.pair_identity import group_anchor_info, is_anchor_pair_constrained

_EXTRA = re.compile(
    r"\d+\s*(?:p(?![a-z])|pages?\b|ページ|頁)|小冊子|おまけ|番外|特典|総集|合集|差分|"
    r"\b(?:trial|sample|omake|bonus|preview|anthology)\b",
    re.IGNORECASE,
)


class MergeReviewQueue:
    def __init__(self, session: Session) -> None:
        self.session = session
        self.constraints = set(
            session.scalars(
                select(PairConstraint.candidate_key).where(
                    PairConstraint.decision == "different_work"
                )
            )
        )
        self.entries: dict[int, list[tuple[Work, PreparedWorkEntry]]] = {}

    def _entries(self, group: WorkGroup) -> list[tuple[Work, PreparedWorkEntry]]:
        if group.id not in self.entries:
            self.entries[group.id] = [
                (member.work, build_prepared_work_entry(member.work, member.work.fingerprint))
                for member in group.members
                if member.work.fingerprint is not None
            ]
        return self.entries[group.id]

    def tier(
        self,
        item: MergeSuggestion,
        left: WorkGroup,
        right: WorkGroup,
        review: AgentReview | None,
        *,
        ev_hash: str | None = None,
        group_cache: dict[int, object] | None = None,
        cover_cache: dict[int, object] | None = None,
    ) -> str:
        left_primary, left_members = group_anchor_info(left)
        right_primary, right_members = group_anchor_info(right)
        if is_anchor_pair_constrained(
            left_primary, left_members, right_primary, right_members, self.constraints
        ):
            return "deferred"
        dissent = review and review.decision in {"different_work", "uncertain"}
        if dissent:
            digest = ev_hash or evidence_hash(
                build_candidate_evidence(
                    item, left, right, group_cache=group_cache, cover_cache=cover_cache  # type: ignore[arg-type]
                )
            )
            if review.evidence_hash == digest:
                if review.decision == "different_work":
                    return "deferred"
            else:
                dissent = False

        left_entries = self._entries(left)
        right_entries = self._entries(right)
        if not left_entries or not right_entries:
            return "deferred"
        # A booklet or excerpt can reuse the main work's title, art, and even a bad page count.
        if any(
            _EXTRA.search(member.work.title)
            for group in (left, right) for member in group.members
        ):
            return "deferred"

        overrides_conflict = any(
            key in (right.manual_metadata or {}) and right.manual_metadata[key] != value
            for key, value in (left.manual_metadata or {}).items()
        )
        tier = "deferred"
        for left_work, left_entry in left_entries:
            for right_work, right_entry in right_entries:
                if not ({a.id for a in left_work.authors} & {a.id for a in right_work.authors}):
                    continue
                if left_entry.semantics.conflicts_with(right_entry.semantics) or not years_match(
                    left_entry.year, right_entry.year
                ):
                    continue
                exact = bool(left_entry.primary_cores & right_entry.primary_cores)
                aliases = (left_entry.primary_cores & right_entry.alias_cores) | (
                    right_entry.primary_cores & left_entry.alias_cores
                )
                alias = any(len(compact_text(name)) >= 6 for name in aliases)
                if (
                    left_entry.number_signature
                    and right_entry.number_signature
                    and left_entry.number_signature != right_entry.number_signature
                ):
                    continue
                cover = (
                    compare_prepared_fingerprints(
                        left_entry.cover, right_entry.cover, max_distance=8
                    )
                    if left_entry.cover and right_entry.cover else None
                )
                if cover_supports_review(left_entry, right_entry, cover):
                    tier = "review"
                if not (exact or alias) or not page_counts_match(
                    left_entry.page_count, right_entry.page_count
                ):
                    continue
                strong_cover = cover and cover.mode != "legacy" and cover.distance <= 3
                if (
                    exact
                    and min(left_entry.page_count, right_entry.page_count) >= 4
                    and abs(left_entry.page_count - right_entry.page_count) <= 2
                    and strong_cover
                    and not dissent
                    and not overrides_conflict
                ):
                    return "high"
                if exact or strong_cover:
                    tier = "review"
        return tier


def refresh_review_queue(
    session: Session, items: Iterable[MergeSuggestion] | None = None
) -> dict[str, int]:
    if items is None:
        items = session.scalars(
            select(MergeSuggestion).where(MergeSuggestion.status.in_(["pending", "deferred"]))
        )
    suggestions = list(items)
    counts = {"high": 0, "review": 0, "deferred": 0}
    if not suggestions:
        return counts
    groups = WorkGroupRepository(session).get_many(
        {gid for row in suggestions for gid in (row.source_group_id, row.target_group_id)}
    )
    reviews = AgentReviewRepository(session).latest_by_suggestion_ids([s.id for s in suggestions])
    queue = MergeReviewQueue(session)
    group_cache: dict[int, object] = {}
    cover_cache: dict[int, object] = {}
    for item in suggestions:
        left, right = groups.get(item.source_group_id), groups.get(item.target_group_id)
        tier = (
            queue.tier(
                item,
                left,
                right,
                reviews.get(item.id),
                group_cache=group_cache,
                cover_cache=cover_cache,
            )
            if left and right
            else "deferred"
        )
        item.status = "deferred" if tier == "deferred" else "pending"
        counts[tier] += 1
    session.flush()
    return counts

from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (
    AuthorWork,
    PlannedRelease,
    ReleaseSignal,
    SocialAgentReview,
    SocialPost,
    Work,
    WorkFingerprint,
    WorkGroup,
    WorkGroupMember,
)
from app.modules.catalog.title_identity import normalize_identity_text
from app.modules.social.release_identity import (
    book_context,
    contains_title,
    establishes_work,
    listing_keys,
    possible_ocr_typo,
    title_key,
    usable_title,
)

_REVIEWED_STATES = {"pending", "confirmed", "linked", "released", "rejected"}
_UPDATES = {"release_preview", "cover_reveal", "preorder", "on_sale"}

_TRACKED_KINDS = {
    "new_release",
    "release_preview",
    "cover_reveal",
    "preorder",
    "on_sale",
    "delay",
    "cancellation",
}


class PlannedReleaseService:
    """Maintains the pre-catalog lifecycle shared by independently collected signals."""

    def __init__(self, session: Session) -> None:
        self.session = session
        self._root_text: dict[tuple[int, str], str] = {}
        self._catalog_names: dict[int, dict[str, set[int]]] = {}

    def thread_text(self, post: SocialPost) -> str:
        if post.post_type != "reply" or not post.conversation_id:
            return ""
        key = (post.account_id, post.conversation_id)
        if key not in self._root_text:
            self._root_text[key] = self.session.scalar(
                select(SocialPost.text).where(
                    SocialPost.account_id == post.account_id,
                    SocialPost.platform_post_id == post.conversation_id,
                )
            ) or ""
        return self._root_text[key]

    def acknowledge_existing_work(self, planned: PlannedRelease, signal: ReleaseSignal) -> None:
        if planned.status in {"archived", "cancelled"} or not planned.normalized_title:
            return
        if planned.linked_group_id:
            signal.linked_group_id = planned.linked_group_id
            if signal.status in {"pending", "confirmed"}:
                signal.status = "linked"
            return
        if planned.author_id not in self._catalog_names:
            names = defaultdict(set)
            for gid, group_title, work_title, normalized, aliases in self.session.execute(
                select(WorkGroup.id, WorkGroup.title, Work.title,
                       WorkFingerprint.normalized_title, WorkFingerprint.title_aliases)
                .join(WorkGroupMember, WorkGroupMember.group_id == WorkGroup.id)
                .join(Work, Work.id == WorkGroupMember.work_id)
                .join(AuthorWork, AuthorWork.work_id == Work.id)
                .outerjoin(WorkFingerprint, WorkFingerprint.work_id == Work.id)
                .where(AuthorWork.author_id == planned.author_id)
            ):
                for name in (group_title, work_title, normalized, *(aliases or [])):
                    key = title_key(name)
                    if len(key) >= 4:
                        names[key].add(gid)
            self._catalog_names[planned.author_id] = names
        ids = self._catalog_names[planned.author_id].get(planned.normalized_title, set())
        if signal.status not in {"pending", "confirmed"} or signal.reviewed_by in {"human", "dot"}:
            return
        if len(ids) == 1:
            self.link(planned, next(iter(ids)))
            signal.status = "linked"
        elif ids and planned.status == "released":
            # Several editions remain in the catalog review queue. No group is chosen here.
            signal.status = "released"


    def absorb_signal(
        self, signal: ReleaseSignal, planned: PlannedRelease | None = None
    ) -> PlannedRelease | None:
        if signal.kind not in _TRACKED_KINDS or not signal.title:
            return None
        normalized = normalize_identity_text(signal.title)
        if not normalized:
            return None
        planned = planned or self.session.scalar(
            select(PlannedRelease).where(
                PlannedRelease.author_id == signal.author_id,
                PlannedRelease.normalized_title == normalized,
            )
        )
        if planned is None:
            planned = PlannedRelease(
                author_id=signal.author_id,
                title=signal.title,
                normalized_title=normalized,
            )
            self.session.add(planned)
            self.session.flush()
        planned.release_date = signal.release_date or planned.release_date
        planned.event_code = signal.event_code or planned.event_code
        planned.booth = signal.booth or planned.booth
        if planned.status == "archived":
            planned.status = "announced"
        if signal.kind == "cancellation":
            planned.status = "cancelled"
        elif signal.kind == "on_sale" and planned.status not in {"cancelled", "linked"}:
            planned.status = "released"
        signal.planned_release_id = planned.id
        self.session.flush()
        return planned

    def route_signal(
        self,
        signal: ReleaseSignal,
        post: SocialPost,
        has_new_work: bool | None,
    ) -> None:
        if signal.reviewed_by in {"human", "dot"} or signal.status in {"rejected", "linked"}:
            return
        rows = list(self.session.execute(
            select(PlannedRelease, ReleaseSignal, SocialPost)
            .join(ReleaseSignal, ReleaseSignal.planned_release_id == PlannedRelease.id)
            .join(SocialPost, SocialPost.id == ReleaseSignal.primary_post_id)
            .where(
                PlannedRelease.author_id == signal.author_id,
                PlannedRelease.status != "archived",
                ReleaseSignal.id != signal.id,
                ReleaseSignal.status != "archived",
            )
        ))
        planned = self._match(signal, post, rows)
        starts = establishes_work(signal, post, has_new_work, self.thread_text(post))
        if planned is None and starts and signal.status in {"pending", "confirmed"}:
            planned = self.absorb_signal(signal)
            if planned:
                self.acknowledge_existing_work(planned, signal)
                self._attach_prior_evidence(planned, signal, post)
            return
        if planned is None:
            signal.planned_release_id = None
            signal.status = "archived"
            return
        signal.planned_release_id = planned.id
        if planned.linked_group_id:
            signal.linked_group_id = planned.linked_group_id
        if (
            (starts or signal.kind in {"delay", "cancellation"})
            and usable_title(signal.title, post)
            and title_key(signal.title) == planned.normalized_title
        ):
            self.absorb_signal(signal, planned)
        if any(
            plan.id == planned.id and other.status in _REVIEWED_STATES
            for plan, other, _ in rows
        ) or not starts:
            signal.status = "supporting"

    def _attach_prior_evidence(
        self, planned: PlannedRelease, signal: ReleaseSignal, post: SocialPost
    ) -> None:
        archived = self.session.execute(
            select(ReleaseSignal, SocialPost)
            .join(SocialPost, SocialPost.id == ReleaseSignal.primary_post_id)
            .where(
                ReleaseSignal.author_id == signal.author_id,
                ReleaseSignal.planned_release_id.is_(None),
                ReleaseSignal.status == "archived",
                ReleaseSignal.kind.in_(["release_preview", "cover_reveal"]),
            )
            .order_by(ReleaseSignal.id.desc())
            .limit(200)
        )
        for earlier, evidence in archived:
            if title_key(earlier.title) == planned.normalized_title and self._match(
                earlier, evidence, [(planned, signal, post)]
            ):
                earlier.planned_release_id = planned.id
                earlier.linked_group_id = planned.linked_group_id
                earlier.status = "supporting"

    def _match(self, signal, post, rows) -> PlannedRelease | None:
        if not book_context(signal, post, self.thread_text(post)):
            return None
        title = title_key(signal.title) if usable_title(signal.title, post) else ""
        exact = {plan.id: plan for plan, _, _ in rows if plan.normalized_title == title}
        if exact:
            return next(iter(exact.values()))

        own_products = listing_keys(post.links)
        own_links = set(post.links)
        matches = {}
        is_ocr = (
            title and not contains_title(post.text, title)
            and contains_title(post.ocr_text or "", title)
        )
        for plan, other, evidence in rows:
            same_thread = (
                post.conversation_id and post.conversation_id == evidence.conversation_id
                and post.account_id == evidence.account_id
            )
            if title and same_thread and title_key(other.title) == title and possible_ocr_typo(
                title, plan.normalized_title
            ):
                matches[plan.id] = plan
            elif (
                is_ocr
                and (same_thread or (
                    signal.event_code and signal.event_code == (other.event_code or plan.event_code)
                ))
                and own_links.intersection(evidence.links)
                and possible_ocr_typo(title, plan.normalized_title)
            ):
                matches[plan.id] = plan
            elif not title and contains_title(post.text, plan.normalized_title):
                matches[plan.id] = plan
            elif not title and signal.kind in _UPDATES:
                if (same_thread or own_products.intersection(listing_keys(evidence.links))
                    or (signal.kind in {"release_preview", "cover_reveal"}
                        and contains_title(post.ocr_text or "", plan.normalized_title))):
                    matches[plan.id] = plan
        return next(iter(matches.values())) if len(matches) == 1 else None

    def suggest_catalog_match(
        self, author_id: int, group: WorkGroup
    ) -> PlannedRelease | None:
        names = {normalize_identity_text(group.title)}
        for member in group.members:
            names.add(normalize_identity_text(member.work.title))
            if member.work.fingerprint:
                names.add(member.work.fingerprint.normalized_title)
                names.update(member.work.fingerprint.title_aliases)
        names.discard("")
        matches = list(
            self.session.scalars(
                select(PlannedRelease).where(
                    PlannedRelease.author_id == author_id,
                    PlannedRelease.normalized_title.in_(names),
                    PlannedRelease.linked_group_id.is_(None),
                    PlannedRelease.status.not_in(["archived", "cancelled", "released"]),
                )
            )
        )
        if len(matches) != 1:
            return None
        planned = matches[0]
        planned.suggested_group_id = group.id
        planned.status = "discovered"
        self.session.flush()
        return planned

    def link(self, planned: PlannedRelease, group_id: int) -> PlannedRelease:
        planned.linked_group_id = group_id
        planned.suggested_group_id = None
        planned.status = "linked"
        for signal in self.session.scalars(
            select(ReleaseSignal).where(ReleaseSignal.planned_release_id == planned.id)
        ):
            signal.linked_group_id = group_id
            if signal.status == "confirmed":
                signal.status = "linked"
        self.session.flush()
        return planned


def backfill_planned_releases(session: Session) -> int:
    """Reclassify stored signals with their original posts and saved verdicts."""
    service = PlannedReleaseService(session)
    rows = list(session.execute(
        select(ReleaseSignal, SocialPost)
        .join(SocialPost, SocialPost.id == ReleaseSignal.primary_post_id)
        .order_by(ReleaseSignal.id)
    ))
    verdicts = {}
    for review in session.scalars(select(SocialAgentReview).order_by(SocialAgentReview.id)):
        verdicts[review.post_id] = (
            review.verdict.get("has_new_work") if review.status == "succeeded" else None
        )
    linked = list(session.scalars(select(PlannedRelease)))
    old_plans = {plan.id: plan for plan in linked}
    source_plan_ids = {signal.planned_release_id for signal, _ in rows if signal.planned_release_id}
    anchors = defaultdict(list)
    by_plan = defaultdict(list)
    effects = 0

    # Establish identities first, so a sample can precede the announcement in storage.
    for signal, post in rows:
        pinned = old_plans.get(signal.planned_release_id)
        protected = signal.reviewed_by in {"human", "dot"} or signal.linked_group_id is not None
        starts = (
            signal.status in {"pending", "confirmed", "supporting", "released"}
            and establishes_work(signal, post, verdicts.get(post.id), service.thread_text(post))
        )
        planned = pinned if protected else None
        if starts and planned is None and not protected:
            planned = service.absorb_signal(signal)
        if planned is not None:
            anchors[signal.author_id].append((planned, signal, post))
            by_plan[planned.id].append((signal, starts or protected))

    attached = {signal.id for signals in by_plan.values() for signal, _ in signals}
    for signal, post in rows:
        if signal.id in attached or signal.reviewed_by in {"human", "dot"} or signal.linked_group_id:
            continue
        planned = service._match(signal, post, anchors[signal.author_id])
        expected = planned.id if planned else None
        if signal.planned_release_id != expected:
            signal.planned_release_id = expected
            effects += 1
        if planned:
            by_plan[planned.id].append((signal, False))
            anchors[signal.author_id].append((planned, signal, post))
        elif signal.status in {"pending", "confirmed", "supporting"}:
            signal.status = "archived"
            effects += 1

    for plan_id, signals in by_plan.items():
        plan = session.get(PlannedRelease, plan_id)
        # Keep explicit human decisions; otherwise prefer the original confirmed announcement.
        leaders = [
            signal for signal, is_anchor in signals
            if is_anchor and (
                signal.status in _REVIEWED_STATES
                or signal.reviewed_by in {"human", "dot"}
            )
        ]
        leader = min(leaders, key=lambda item: (
            item.reviewed_by != "human",
            item.status not in {"confirmed", "linked", "released"},
            item.kind not in {"new_release", "on_sale"},
            item.id,
        ), default=None)
        for signal, _ in signals:
            if signal is leader or signal.reviewed_by in {"human", "dot"} or signal.status == "rejected":
                continue
            if signal.status != "supporting":
                signal.status = "supporting"
                effects += 1
        if plan and leader:
            if plan.status == "archived":
                plan.status = "announced"
                effects += 1
            if leader.reviewed_by != "dot":
                service.acknowledge_existing_work(plan, leader)
            if plan.linked_group_id:
                for signal, _ in signals:
                    signal.linked_group_id = plan.linked_group_id

    for plan in linked:
        if plan.id in by_plan or plan.linked_group_id or plan.status in {"archived", "cancelled"}:
            continue
        # Keep independently created records. The migration only retires plans derived from signals.
        if plan.id in source_plan_ids:
            plan.status = "archived"
            plan.suggested_group_id = None
            effects += 1
    return effects

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import Work, WorkFingerprint, WorkGroup, WorkGroupMember
from app.modules.catalog.cover_fingerprint import (
    compare_prepared_fingerprints,
    prepare_cover_fingerprint,
)


@dataclass(frozen=True, slots=True)
class ImageSearchMatch:
    group_id: int
    group_title: str
    work_id: int
    edition_title: str
    cover_url: str | None
    distance: int
    mode: str
    confidence: str
    evidence: tuple[str, ...]


class LocalImageSearch:
    """Compares an in-memory query only with persisted local cover fingerprints."""

    def __init__(self, session: Session) -> None:
        self.session = session

    def search(
        self, query_fingerprint: dict[str, object], *, limit: int = 20
    ) -> list[ImageSearchMatch]:
        prepared_query = prepare_cover_fingerprint(query_fingerprint)
        rows = self.session.execute(
            select(
                WorkFingerprint.work_id,
                WorkFingerprint.cover_fingerprint,
                WorkFingerprint.cover_hash,
                WorkGroupMember.group_id,
            ).join(WorkGroupMember, WorkGroupMember.work_id == WorkFingerprint.work_id)
        )
        best_hits: dict[int, tuple[int, int, str]] = {}
        for work_id, cover_fp, cover_hash, group_id in rows:
            prepared_candidate = prepare_cover_fingerprint(cover_fp, legacy=cover_hash)
            comparison = compare_prepared_fingerprints(
                prepared_query,
                prepared_candidate,
                max_distance=20,
            )
            if not comparison or comparison.distance > 20:
                continue
            gid = int(group_id)
            current = best_hits.get(gid)
            if current is None or comparison.distance < current[0]:
                best_hits[gid] = (comparison.distance, int(work_id), comparison.mode)

        if not best_hits:
            return []

        matched_work_ids = [work_id for _, work_id, _ in best_hits.values()]
        matched_group_ids = list(best_hits)
        work_meta = {
            int(wid): (title, cover_url)
            for wid, title, cover_url in self.session.execute(
                select(Work.id, Work.title, Work.cover_url).where(Work.id.in_(matched_work_ids))
            )
        }
        group_titles = {
            int(gid): title
            for gid, title in self.session.execute(
                select(WorkGroup.id, WorkGroup.title).where(WorkGroup.id.in_(matched_group_ids))
            )
        }

        matches: list[ImageSearchMatch] = []
        for gid, (distance, work_id, mode) in best_hits.items():
            edition_title, cover_url = work_meta.get(work_id, ("", None))
            confidence = (
                "exact"
                if distance <= 4
                else "strong"
                if distance <= 8
                else "possible"
            )
            evidence = (
                "本地封面指纹匹配",
                f"裁切感知模式：{mode}",
                f"视觉距离：{distance}/64",
                "组合 dHash、pHash 与颜色分布",
            )
            matches.append(
                ImageSearchMatch(
                    group_id=gid,
                    group_title=group_titles.get(gid, ""),
                    work_id=work_id,
                    edition_title=edition_title,
                    cover_url=cover_url,
                    distance=distance,
                    mode=mode,
                    confidence=confidence,
                    evidence=evidence,
                )
            )
        return sorted(matches, key=lambda item: (item.distance, item.group_title))[:limit]

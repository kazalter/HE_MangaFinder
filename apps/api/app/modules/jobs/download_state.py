"""Live completion state by current group, independent of the general job feed."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import Settings
from app.db.models import Job, JobStatus, WorkGroupMember
from app.modules.catalog.downloads import safe_download_path
from app.modules.jobs.repository import DOWNLOAD_CHAPTER


def download_states(session: Session, settings: Settings, groups: list[int]) -> dict[int, dict]:
    rows = session.execute(
        select(WorkGroupMember.group_id, Job)
        .join(Job, Job.payload["work_id"].as_integer() == WorkGroupMember.work_id)
        .where(WorkGroupMember.group_id.in_(groups), Job.kind == DOWNLOAD_CHAPTER)
        .order_by(Job.id.desc())
    )
    rank = {"pending": 3, "running": 3, "succeeded": 2, "failed": 1, "file_missing": 1}
    result = {}
    for gid, job in rows:
        status = job.status.value
        if job.status == JobStatus.SUCCEEDED:
            path = job.payload.get("output_path")
            if not path or not safe_download_path(str(path), settings):
                status = "file_missing"
        # A failed alternative doesn't invalidate another edition already on disk.
        if gid in result and rank[result[gid]["status"]] >= rank[status]:
            continue
        result[gid] = {
            "id": job.id,
            "status": status,
            "work_id": job.payload["work_id"],
            "provider": job.payload.get("provider"),
            "chapter_id": job.payload.get("chapter_id"),
        }
    return result

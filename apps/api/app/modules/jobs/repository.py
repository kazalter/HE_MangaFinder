from datetime import UTC, datetime, timedelta

from sqlalchemy import case, or_, select, update
from sqlalchemy.orm import Session

from app.db.models import DailyDigestDelivery, Job, JobStatus, NotificationOutbox
from app.modules.catalog.operation_history import lock_catalog_write

DISCOVER_AUTHOR = "discover_author"
DOWNLOAD_CHAPTER = "download_chapter"
AGENT_REVIEW_SUGGESTIONS = "agent_review_suggestions"
SOCIAL_SYNC_ACCOUNT = "social_sync_account"
SOCIAL_PROCESS_POST = "social_process_post"
REFRESH_SOCIAL_DIGEST = "refresh_social_digest"
DELIVER_NOTIFICATIONS = "deliver_notifications"
BUILD_DAILY_DIGEST = "build_daily_digest"
REFRESH_COVER_FINGERPRINTS = "refresh_cover_fingerprints"


class JobRepository:
    def __init__(self, session: Session) -> None:
        self.session = session

    def enqueue_discovery(
        self,
        author_id: int,
        *,
        trigger: str = "manual",
        providers: list[str] | None = None,
    ) -> Job:
        # Serialize discovery deduplication with concurrent API/scheduler enqueues.
        lock_catalog_write(self.session)
        active = self.session.scalars(
            select(Job)
            .where(
                Job.kind == DISCOVER_AUTHOR,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
                Job.payload["author_id"].as_integer() == author_id,
            )
            .order_by(Job.id)
            .execution_options(populate_existing=True)
        )
        existing = None
        for job in active:
            if job.status == JobStatus.PENDING:
                existing = job
                continue
            # Running workers have already captured the payload. Only coalesce
            # requests they actually cover. Merge any remainder into a pending job.
            running_trigger = job.payload.get("trigger", "manual")
            if running_trigger != "provider_retry":
                if trigger != "force" or running_trigger == "force":
                    return job
            elif trigger == "provider_retry":
                providers = sorted(set(providers or ()) - set(job.payload.get("providers", ())))
                if not providers:
                    return job
        if existing:
            existing_trigger = str(existing.payload.get("trigger", "manual"))
            if trigger == "provider_retry":
                if existing_trigger == "provider_retry":
                    retry_providers = {
                        str(provider) for provider in existing.payload.get("providers", [])
                    }
                    retry_providers.update(providers or [])
                    existing.payload = {
                        **existing.payload,
                        "providers": sorted(retry_providers),
                    }
            elif existing_trigger == "provider_retry" or trigger != "scheduled":
                existing.payload = {
                    "author_id": author_id,
                    "trigger": trigger,
                }
            return existing
        payload: dict[str, object] = {"author_id": author_id, "trigger": trigger}
        if providers is not None:
            payload["providers"] = sorted(set(providers))
        job = Job(kind=DISCOVER_AUTHOR, payload=payload)
        self.session.add(job)
        self.session.flush()
        return job

    def enqueue_download(self, work_id: int, provider: str, chapter_id: str) -> Job:
        active = self.session.scalars(
            select(Job).where(
                Job.kind == DOWNLOAD_CHAPTER,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
        )
        payload = {"work_id": work_id, "provider": provider, "chapter_id": chapter_id}
        existing = next((job for job in active if job.payload == payload), None)
        if existing:
            return existing
        job = Job(kind=DOWNLOAD_CHAPTER, payload=payload)
        self.session.add(job)
        self.session.flush()
        return job

    def enqueue_agent_reviews(self, maximum: int | None = None) -> Job:
        active = self.session.scalar(
            select(Job)
            .where(
                Job.kind == AGENT_REVIEW_SUGGESTIONS,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
            .limit(1)
        )
        if active:
            return active
        payload = {"max_reviews": maximum} if maximum is not None else {}
        job = Job(kind=AGENT_REVIEW_SUGGESTIONS, payload=payload)
        self.session.add(job)
        self.session.flush()
        return job

    def enqueue_cover_fingerprint_refresh(self, force: bool = False) -> Job:
        active = self.session.scalar(
            select(Job)
            .where(
                Job.kind == REFRESH_COVER_FINGERPRINTS,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
            .limit(1)
        )
        if active:
            if (
                force
                and active.status == JobStatus.PENDING
                and not active.payload.get("force")
            ):
                active.payload = {**active.payload, "force": True}
                self.session.flush()
            return active
        job = Job(kind=REFRESH_COVER_FINGERPRINTS, payload={"force": force})
        self.session.add(job)
        self.session.flush()
        return job

    def enqueue_social_sync(self, account_id: int) -> Job:
        active = self.session.scalars(
            select(Job).where(
                Job.kind == SOCIAL_SYNC_ACCOUNT,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
        )
        existing = next(
            (job for job in active if job.payload.get("account_id") == account_id), None
        )
        if existing:
            return existing
        job = Job(kind=SOCIAL_SYNC_ACCOUNT, payload={"account_id": account_id})
        self.session.add(job)
        self.session.flush()
        return job

    def enqueue_social_post(self, post_id: int) -> Job:
        active = self.session.scalars(
            select(Job).where(
                Job.kind == SOCIAL_PROCESS_POST,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
        )
        existing = next((job for job in active if job.payload.get("post_id") == post_id), None)
        if existing:
            return existing
        job = Job(kind=SOCIAL_PROCESS_POST, payload={"post_id": post_id})
        self.session.add(job)
        self.session.flush()
        return job

    def enqueue_social_digest(self, author_id: int) -> Job:
        active = self.session.scalars(
            select(Job).where(
                Job.kind == REFRESH_SOCIAL_DIGEST,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
        )
        existing = next((job for job in active if job.payload.get("author_id") == author_id), None)
        if existing:
            return existing
        job = Job(kind=REFRESH_SOCIAL_DIGEST, payload={"author_id": author_id})
        self.session.add(job)
        self.session.flush()
        return job

    def enqueue_daily_digest(self, force: bool = False) -> Job:
        active = self.session.scalar(
            select(Job)
            .where(
                Job.kind == BUILD_DAILY_DIGEST,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
            .limit(1)
        )
        if active:
            if force:
                active.payload = {**active.payload, "force": True}
            return active
        job = Job(kind=BUILD_DAILY_DIGEST, payload={"force": force})
        self.session.add(job)
        self.session.flush()
        return job

    def enqueue_notification_delivery_if_needed(self) -> Job | None:
        now = datetime.now(UTC)
        pending = self.session.scalar(
            select(NotificationOutbox.id)
            .where(
                NotificationOutbox.status == "pending",
                or_(
                    NotificationOutbox.next_attempt_at.is_(None),
                    NotificationOutbox.next_attempt_at <= now,
                ),
            )
            .limit(1)
        )
        pending_digest = (
            None
            if pending is not None
            else self.session.scalar(
                select(DailyDigestDelivery.id)
                .where(
                    DailyDigestDelivery.status == "pending",
                    or_(
                        DailyDigestDelivery.next_attempt_at.is_(None),
                        DailyDigestDelivery.next_attempt_at <= now,
                    ),
                )
                .limit(1)
            )
        )
        if pending is None and pending_digest is None:
            return None
        active = self.session.scalar(
            select(Job)
            .where(
                Job.kind == DELIVER_NOTIFICATIONS,
                Job.status.in_([JobStatus.PENDING, JobStatus.RUNNING]),
            )
            .limit(1)
        )
        if active:
            return active
        job = Job(kind=DELIVER_NOTIFICATIONS, payload={})
        self.session.add(job)
        self.session.flush()
        return job

    def claim_next(
        self,
        *,
        kinds: set[str] | None = None,
        exclude_kinds: set[str] | None = None,
        prioritize_notifications: bool = False,
    ) -> Job | None:
        now = datetime.now(UTC)
        statement = select(Job.id).where(
            Job.status == JobStatus.PENDING,
            or_(Job.next_attempt_at.is_(None), Job.next_attempt_at <= now),
        )
        if kinds is not None:
            statement = statement.where(Job.kind.in_(kinds))
        if exclude_kinds:
            statement = statement.where(Job.kind.not_in(exclude_kinds))
        if prioritize_notifications:
            statement = statement.order_by(case((Job.kind == DELIVER_NOTIFICATIONS, 0), else_=1))
        job_id = self.session.scalar(statement.order_by(Job.created_at, Job.id).limit(1))
        if job_id is None:
            return None
        result = self.session.execute(
            update(Job)
            .where(
                Job.id == job_id,
                Job.status == JobStatus.PENDING,
                or_(Job.next_attempt_at.is_(None), Job.next_attempt_at <= now),
            )
            .values(
                status=JobStatus.RUNNING,
                attempts=Job.attempts + 1,
                started_at=now,
                next_attempt_at=None,
                error=None,
            )
        )
        if result.rowcount != 1:
            self.session.rollback()
            return None
        self.session.commit()
        job = self.session.get(Job, job_id)
        if job is not None:
            self.session.refresh(job)
        return job

    def recover_interrupted(self) -> int:
        """Requeue jobs left RUNNING when the previous process stopped unexpectedly."""
        interrupted = list(self.session.scalars(select(Job).where(Job.status == JobStatus.RUNNING)))
        for job in interrupted:
            job.status = JobStatus.PENDING
            job.started_at = None
            job.next_attempt_at = None
            job.error = "上次运行被服务重启中断，已自动重新排队"
        if interrupted:
            self.session.commit()
        return len(interrupted)

    def succeed(self, job: Job) -> None:
        job.status = JobStatus.SUCCEEDED
        job.finished_at = datetime.now(UTC)
        job.next_attempt_at = None
        self.session.commit()

    def fail(self, job: Job, error: str, max_attempts: int) -> None:
        job.error = error[:4000]
        if job.attempts < max_attempts:
            job.status = JobStatus.PENDING
            delay_seconds = min(10 * (2 ** max(job.attempts - 1, 0)), 300)
            job.next_attempt_at = datetime.now(UTC) + timedelta(seconds=delay_seconds)
        else:
            job.status = JobStatus.FAILED
            job.finished_at = datetime.now(UTC)
            job.next_attempt_at = None
        self.session.commit()

    def list_recent(self, limit: int = 20, *, include_internal: bool = True) -> list[Job]:
        statement = select(Job)
        if not include_internal:
            statement = statement.where(
                Job.kind.not_in([SOCIAL_PROCESS_POST, REFRESH_SOCIAL_DIGEST])
            )
        return list(self.session.scalars(statement.order_by(Job.created_at.desc()).limit(limit)))

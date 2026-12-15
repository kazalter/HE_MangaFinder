from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import Settings
from app.db.base import Base
from app.db.models import Author, Job, JobStatus
from app.modules.jobs import worker as worker_module
from app.modules.jobs.repository import JobRepository
from app.modules.jobs.worker import JobWorker
from app.providers.registry import ProviderRegistry


def test_running_jobs_are_requeued_after_restart() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        running = Job(
            kind="social_sync_account",
            payload={"account_id": 1},
            status=JobStatus.RUNNING,
            attempts=1,
            started_at=datetime.now(UTC),
        )
        succeeded = Job(kind="discover_author", status=JobStatus.SUCCEEDED)
        session.add_all([running, succeeded])
        session.commit()

        assert JobRepository(session).recover_interrupted() == 1
        session.refresh(running)
        session.refresh(succeeded)
        assert running.status == JobStatus.PENDING
        assert running.started_at is None
        assert running.attempts == 1
        assert "自动重新排队" in (running.error or "")
        assert succeeded.status == JobStatus.SUCCEEDED


def test_provider_retry_jobs_merge_and_full_scan_takes_precedence() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        repository = JobRepository(session)
        job = repository.enqueue_discovery(
            1, trigger="provider_retry", providers=["broken-b"]
        )
        merged = repository.enqueue_discovery(
            1, trigger="provider_retry", providers=["broken-a"]
        )

        assert merged.id == job.id
        assert merged.payload == {
            "author_id": 1,
            "trigger": "provider_retry",
            "providers": ["broken-a", "broken-b"],
        }

        scheduled = repository.enqueue_discovery(1, trigger="scheduled")
        assert scheduled.id == job.id
        assert scheduled.payload == {"author_id": 1, "trigger": "scheduled"}


def test_failed_job_is_retried_after_backoff() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        repository = JobRepository(session)
        job = repository.enqueue_discovery(1)
        session.commit()

        claimed = repository.claim_next()
        assert claimed is not None
        repository.fail(claimed, "临时连接失败", max_attempts=3)

        session.refresh(job)
        assert job.status == JobStatus.PENDING
        assert job.next_attempt_at is not None
        assert job.next_attempt_at > datetime.now(UTC)
        assert repository.claim_next() is None

        job.next_attempt_at = datetime.now(UTC)
        session.commit()
        assert repository.claim_next() is not None


@pytest.mark.asyncio
async def test_failed_job_rolls_back_uncommitted_business_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    with factory() as session:
        author = Author(name="原作者")
        session.add(author)
        session.flush()
        job = JobRepository(session).enqueue_discovery(author.id)
        job_id = job.id
        session.commit()

    async def failing_discovery(service, _author_id):
        service.session.add(Author(name="不应提交的半成品"))
        service.session.flush()
        raise RuntimeError("发现任务中途失败")

    monkeypatch.setattr(worker_module, "SessionLocal", factory)
    monkeypatch.setattr(
        worker_module.DiscoveryService, "discover_author", failing_discovery
    )
    worker = JobWorker(Settings(max_job_attempts=1), ProviderRegistry([]))

    assert await worker.run_once() is True

    with factory() as session:
        failed = session.get(Job, job_id)
        assert failed is not None
        assert failed.status == JobStatus.FAILED
        assert failed.error == "发现任务中途失败"
        names = set(session.scalars(select(Author.name)))
        assert names == {"原作者"}


def test_manual_refresh_during_run_queues_one_followup(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'jobs.db'}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    with factory() as worker, factory() as api:
        jobs = JobRepository(worker)
        jobs.enqueue_discovery(1, trigger="provider_retry", providers=["a"])
        worker.commit()
        running = jobs.claim_next()
        requests = JobRepository(api)
        same = requests.enqueue_discovery(1, trigger="provider_retry", providers=["a"])
        assert same.id == running.id
        follow = requests.enqueue_discovery(1, trigger="provider_retry", providers=["a", "b"])
        assert follow.payload["providers"] == ["b"]
        assert requests.enqueue_discovery(1).id == follow.id != running.id
        api.commit()
        assert requests.enqueue_discovery(1).id == follow.id
        api.commit()
        worker.refresh(running)
        assert running.payload["trigger"] == "provider_retry"
        jobs.succeed(running)
        assert jobs.claim_next().payload == {"author_id": 1, "trigger": "manual"}
        assert jobs.claim_next() is None
    engine.dispose()

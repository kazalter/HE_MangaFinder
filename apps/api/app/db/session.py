from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from sqlalchemy import Engine, create_engine, delete, event, inspect, or_, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.config import get_settings
from app.db.base import Base

settings = get_settings()

if settings.database_url.startswith("sqlite:///"):
    database_path = Path(settings.database_url.removeprefix("sqlite:///"))
    database_path.parent.mkdir(parents=True, exist_ok=True)


def configure_sqlite_engine(target_engine: Engine) -> None:
    @event.listens_for(target_engine, "connect")
    def _configure_sqlite_connection(dbapi_connection: object, _: object) -> None:
        cursor = dbapi_connection.cursor()  # type: ignore[attr-defined]
        try:
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA busy_timeout=30000")
            mode_row = cursor.execute("PRAGMA journal_mode").fetchone()
            mode = str(mode_row[0]).lower() if mode_row else ""
            if mode not in {"wal", "memory"}:
                cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA temp_store=MEMORY")
            cursor.execute("PRAGMA cache_size=-8000")
        finally:
            cursor.close()


connect_args = (
    {"check_same_thread": False, "timeout": 30.0}
    if settings.database_url.startswith("sqlite")
    else {}
)
engine = create_engine(settings.database_url, connect_args=connect_args)

if settings.database_url.startswith("sqlite"):
    configure_sqlite_engine(engine)

SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


def init_db() -> None:
    Base.metadata.create_all(bind=engine)
    _apply_additive_migrations()
    # Additive, idempotent migration: legacy source records remain untouched.
    from app.db.models import Work, WorkFingerprint
    from app.modules.agent_review.repairs import repair_historical_rationales
    from app.modules.catalog.aggregation import (
        AggregationService,
        backfill_work_groups,
        prune_invalid_suggestions,
    )
    from app.modules.catalog.discovery_links import repair_discovery_groups
    from app.modules.catalog.repairs import (
        remove_retired_provider_sources,
        repair_wnacg_upload_years,
    )
    from app.modules.catalog.review_queue import refresh_review_queue
    from app.modules.jobs.repository import JobRepository
    from app.modules.social.events import seed_event_registry
    from app.modules.social.planned_releases import backfill_planned_releases

    with Session(engine) as session:
        remove_retired_provider_sources(session)
        repair_wnacg_upload_years(session)
        backfill_work_groups(session)
        if repair_discovery_groups(session):
            session.commit()
        AggregationService(session).refresh_title_fingerprints()
        prune_invalid_suggestions(session)
        refresh_review_queue(session)
        if repair_historical_rationales(session):
            session.commit()
        seed_event_registry(session)
        if backfill_planned_releases(session):
            session.commit()
        now = datetime.now(UTC)
        if session.scalar(
            select(WorkFingerprint.work_id)
            .join(Work, Work.id == WorkFingerprint.work_id)
            .where(
                Work.cover_url.is_not(None),
                Work.cover_url != "",
                WorkFingerprint.cover_fingerprint.is_(None),
                or_(
                    WorkFingerprint.cover_next_retry_at.is_(None),
                    WorkFingerprint.cover_next_retry_at <= now,
                    WorkFingerprint.cover_failed_url.is_(None),
                    WorkFingerprint.cover_failed_url != Work.cover_url,
                ),
            )
            .limit(1)
        ) is not None:
            JobRepository(session).enqueue_cover_fingerprint_refresh()
            session.commit()
        run_periodic_maintenance(session, now)


def run_periodic_maintenance(session: Session, now: datetime | None = None) -> None:
    """Prune derivable stale rows and refresh SQLite query planner statistics."""
    ts = now or datetime.now(UTC)
    _prune_stale_rows(session, ts)
    session.commit()
    bind = session.get_bind()
    if bind is not None and bind.dialect.name == "sqlite":
        session.execute(text("PRAGMA optimize"))


def _prune_stale_rows(session: Session, now: datetime) -> None:
    """Trim derivable historical bloat while keeping recent history and active references."""
    from app.db.models import AdminSession, AgentReview, Job, JobStatus, PairConstraint

    session.execute(delete(AdminSession).where(AdminSession.expires_at <= now))
    referenced_reviews = select(PairConstraint.review_id).where(
        PairConstraint.review_id.is_not(None)
    )
    session.execute(
        delete(AgentReview).where(
            AgentReview.suggestion_id.is_(None),
            AgentReview.status.in_(["blocked", "failed", "invalidated"]),
            AgentReview.id.not_in(referenced_reviews),
        )
    )
    cutoff = now - timedelta(days=14)
    recent_job_ids = select(Job.id).order_by(Job.id.desc()).limit(200)
    session.execute(
        delete(Job).where(
            Job.status.in_([JobStatus.SUCCEEDED, JobStatus.FAILED]),
            Job.kind != "download_chapter",
            Job.created_at < cutoff,
            Job.id.not_in(recent_job_ids),
        )
    )


def _apply_additive_migrations() -> None:
    """Keep existing SQLite installations compatible without destructive migrations."""
    author_columns = {item["name"] for item in inspect(engine).get_columns("authors")}
    author_additions = {
        "aliases": "JSON NOT NULL DEFAULT '[]'",
        "circle_names": "JSON NOT NULL DEFAULT '[]'",
        "provider_query_names": "JSON NOT NULL DEFAULT '{}'",
        "identity_note": "TEXT",
    }
    with engine.begin() as connection:
        for column, declaration in author_additions.items():
            if column not in author_columns:
                connection.exec_driver_sql(
                    f"ALTER TABLE authors ADD COLUMN {column} {declaration}"
                )

    fingerprint_columns = {
        item["name"] for item in inspect(engine).get_columns("work_fingerprints")
    }
    fingerprint_additions = {
        "cover_fingerprint": "JSON",
        "cover_failure_count": "INTEGER NOT NULL DEFAULT 0",
        "cover_next_retry_at": "DATETIME",
        "cover_failed_url": "TEXT",
    }
    with engine.begin() as connection:
        for column, declaration in fingerprint_additions.items():
            if column not in fingerprint_columns:
                connection.exec_driver_sql(
                    f"ALTER TABLE work_fingerprints ADD COLUMN {column} {declaration}"
                )

    group_columns = {item["name"] for item in inspect(engine).get_columns("work_groups")}
    if "manual_metadata" not in group_columns:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE work_groups ADD COLUMN manual_metadata JSON NOT NULL DEFAULT '{}'"
            )
    if "first_source_at" not in group_columns:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE work_groups ADD COLUMN first_source_at DATETIME"
            )
    with engine.begin() as connection:
        has_null_first_source = connection.exec_driver_sql(
            "SELECT 1 FROM work_groups WHERE first_source_at IS NULL LIMIT 1"
        ).fetchone()
        if has_null_first_source is not None:
            connection.exec_driver_sql(
                "UPDATE work_groups SET first_source_at = ("
                "SELECT MIN(work_sources.source_updated_at) "
                "FROM work_group_members "
                "JOIN work_sources ON work_sources.work_id = work_group_members.work_id "
                "WHERE work_group_members.group_id = work_groups.id"
                ") WHERE first_source_at IS NULL"
            )

    job_columns = {item["name"] for item in inspect(engine).get_columns("jobs")}
    if "next_attempt_at" not in job_columns:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE jobs ADD COLUMN next_attempt_at DATETIME"
            )
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_jobs_next_attempt_at "
                "ON jobs (next_attempt_at)"
            )

    release_signal_columns = {
        item["name"] for item in inspect(engine).get_columns("release_signals")
    }
    if "planned_release_id" not in release_signal_columns:
        with engine.begin() as connection:
            connection.exec_driver_sql(
                "ALTER TABLE release_signals ADD COLUMN planned_release_id INTEGER "
                "REFERENCES planned_releases(id) ON DELETE SET NULL"
            )
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_release_signals_planned_release_id "
                "ON release_signals (planned_release_id)"
            )

    social_post_columns = {
        item["name"] for item in inspect(engine).get_columns("social_posts")
    }
    social_post_additions = {
        "availability_status": "VARCHAR(30) NOT NULL DEFAULT 'available'",
        "availability_reason": "TEXT",
        "last_availability_checked_at": "DATETIME",
        "unavailable_since": "DATETIME",
        "availability_failure_count": "INTEGER NOT NULL DEFAULT 0",
    }
    with engine.begin() as connection:
        for column, declaration in social_post_additions.items():
            if column not in social_post_columns:
                connection.exec_driver_sql(
                    f"ALTER TABLE social_posts ADD COLUMN {column} {declaration}"
                )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_social_posts_availability_status "
            "ON social_posts (availability_status)"
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_social_posts_last_availability_checked_at "
            "ON social_posts (last_availability_checked_at)"
        )

    work_source_columns = {
        item["name"] for item in inspect(engine).get_columns("work_sources")
    }
    work_source_additions = {
        "list_signature": "VARCHAR(64)",
        "detail_fetched_at": "DATETIME",
        "detail_failure_count": "INTEGER NOT NULL DEFAULT 0",
        "detail_next_retry_at": "DATETIME",
        "detail_last_attempted_at": "DATETIME",
    }
    with engine.begin() as connection:
        for column, declaration in work_source_additions.items():
            if column not in work_source_columns:
                connection.exec_driver_sql(
                    f"ALTER TABLE work_sources ADD COLUMN {column} {declaration}"
                )

    provider_scan_run_columns = {
        item["name"] for item in inspect(engine).get_columns("provider_scan_runs")
    }
    provider_scan_run_additions = {
        "scan_mode": "VARCHAR(20)",
        "pages_covered": "INTEGER NOT NULL DEFAULT 0",
        "total_pages_hint": "INTEGER",
        "reached_end": "BOOLEAN NOT NULL DEFAULT 0",
        "budget_truncated": "BOOLEAN NOT NULL DEFAULT 0",
    }
    with engine.begin() as connection:
        for column, declaration in provider_scan_run_additions.items():
            if column not in provider_scan_run_columns:
                connection.exec_driver_sql(
                    f"ALTER TABLE provider_scan_runs ADD COLUMN {column} {declaration}"
                )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_jobs_status_kind_created "
            "ON jobs (status, kind, created_at)"
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_agent_reviews_suggestion_created "
            "ON agent_reviews (suggestion_id, created_at DESC, id DESC)"
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_jobs_created_at "
            "ON jobs (created_at DESC)"
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_release_signals_updated_at "
            "ON release_signals (updated_at DESC)"
        )
        connection.exec_driver_sql(
            "CREATE INDEX IF NOT EXISTS ix_provider_scan_runs_provider_status_finished "
            "ON provider_scan_runs (provider, status, finished_at DESC, id DESC)"
        )


def get_session() -> Generator[Session, None, None]:
    with SessionLocal() as session:
        yield session

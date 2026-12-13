"""Keep durable inbox rows attached to the edition's current group."""

from sqlalchemy import update
from sqlalchemy.orm import Session

from app.db.models import CatalogEvent


def move_discoveries(session: Session, work_ids: list[int], group_id: int) -> None:
    if work_ids:
        session.execute(
            update(CatalogEvent)
            .where(
                CatalogEvent.work_id.in_(work_ids), CatalogEvent.group_id.is_distinct_from(group_id)
            )
            .values(group_id=group_id)
        )


def repair_discovery_groups(session: Session) -> int:
    """Only fix an exact edition/source match. Never infer identity from a title."""
    connection = session.connection()
    if connection.dialect.name != "sqlite":
        return 0
    # Keep the original historical journal immutable. Its strict reference checks
    # need to see the original event links if a pre-repair operation is undone.
    connection.exec_driver_sql("""
        CREATE TABLE IF NOT EXISTS discovery_link_repairs (
            event_id INTEGER PRIMARY KEY, work_id INTEGER NOT NULL, created_at TEXT NOT NULL,
            previous_group INTEGER, repaired_group INTEGER NOT NULL,
            through_operation INTEGER NOT NULL
        )
    """)
    rows = connection.exec_driver_sql("""
        SELECT e.id, e.work_id, e.created_at, e.group_id, m.group_id
        FROM catalog_events e
        JOIN work_group_members m ON m.work_id=e.work_id
        JOIN work_groups g ON g.id=m.group_id
        WHERE e.group_id IS NOT m.group_id
          AND EXISTS (SELECT 1 FROM work_sources s WHERE s.work_id=e.work_id
                      AND s.provider=e.provider AND s.external_id=e.external_id)
    """).fetchall()
    if not rows:
        return 0
    connection.exec_driver_sql(
        """
        INSERT OR IGNORE INTO discovery_link_repairs
            (event_id, work_id, created_at, previous_group, repaired_group, through_operation)
        VALUES (?, ?, ?, ?, ?, (SELECT COALESCE(MAX(id),0) FROM catalog_operations))
    """,
        [tuple(row) for row in rows],
    )
    connection.exec_driver_sql(
        """
        UPDATE catalog_events SET group_id=? WHERE id=? AND work_id=? AND group_id IS ?
    """,
        [(gid, eid, wid, old) for eid, wid, _, old, gid in rows],
    )
    session.expire_all()
    return len(rows)


def restore_legacy_links(connection, operation_id: int, parents: dict) -> list[int]:
    """Reconstruct only this operation's repaired references inside the undo transaction."""
    if not connection.exec_driver_sql(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='discovery_link_repairs'"
    ).first():
        return []
    rows = connection.exec_driver_sql(
        """
        SELECT r.event_id, r.work_id, r.previous_group, r.repaired_group
        FROM discovery_link_repairs r
        JOIN catalog_events e ON e.id=r.event_id AND e.work_id=r.work_id
                             AND e.created_at=r.created_at AND e.group_id=r.repaired_group
        JOIN work_group_members m ON m.work_id=r.work_id AND m.group_id=r.repaired_group
        WHERE r.through_operation>=?
          AND (r.previous_group IS NULL OR EXISTS
               (SELECT 1 FROM work_groups WHERE id=r.previous_group))
    """,
        (operation_id,),
    )
    affected = [
        (old, eid)
        for eid, wid, old, gid in rows
        if wid in parents["works"] or gid in parents["work_groups"] or old in parents["work_groups"]
    ]
    if affected:
        connection.exec_driver_sql("UPDATE catalog_events SET group_id=? WHERE id=?", affected)
    return [eid for _, eid in affected]


def relink_after_undo(connection, event_ids: list[int], work_ids: set[int]) -> None:
    # Old split operations could leave a valid but obsolete group on a discovery.
    # Follow the restored membership even when the original event was never NULL.
    for field, values in (("id", event_ids), ("work_id", work_ids)):
        if values:
            connection.exec_driver_sql(
                f"""
                UPDATE catalog_events SET group_id=(
                    SELECT group_id FROM work_group_members WHERE work_id=catalog_events.work_id
                ) WHERE {field}=? AND EXISTS (
                    SELECT 1 FROM work_group_members m WHERE m.work_id=catalog_events.work_id
                    AND m.group_id IS NOT catalog_events.group_id
                )
            """,
                [(value,) for value in values],
            )

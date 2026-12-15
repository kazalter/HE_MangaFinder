"""Assistant SQLite reader. The caller selects the database, never the model."""

import json
import math
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path

# Only reviewed business fields. New schema columns do not become visible implicitly.
FIELDS = {
    "authors": (
        "id name created_at last_checked_at aliases circle_names provider_query_names identity_note"
    ),
    "works": "id title description cover_url status year language tags created_at updated_at",
    "jobs": "id kind status attempts created_at started_at finished_at next_attempt_at",
    "work_sources": (
        "id work_id provider external_id source_url source_updated_at list_signature "
        "detail_fetched_at detail_failure_count detail_next_retry_at detail_last_attempted_at"
    ),
    "author_works": "author_id work_id discovered_at",
    "work_groups": (
        "id title description cover_url status year language tags latest_source_at created_at "
        "updated_at first_source_at manual_metadata"
    ),
    "work_fingerprints": (
        "work_id normalized_title title_aliases variant_labels page_count cover_hash "
        "updated_at cover_fingerprint cover_failure_count cover_next_retry_at cover_failed_url"
    ),
    "work_group_members": "group_id work_id confidence match_method is_manual created_at",
    "merge_suggestions": (
        "id source_group_id target_group_id confidence reasons status created_at"
    ),
    "agent_reviews": (
        "id suggestion_id candidate_key evidence_hash provider model prompt_version "
        "schema_version status decision confidence relation canonical_title evidence_codes "
        "conflict_codes rationale created_at"
    ),
    "pair_constraints": ("id candidate_key decision origin review_id note created_at updated_at"),
    "social_accounts": (
        "id author_id platform handle platform_user_id display_name profile_url avatar_url "
        "account_type status match_score evidence last_post_id last_synced_at next_sync_at "
        "created_at updated_at"
    ),
    "events": "code name aliases starts_at ends_at venue timezone source_url updated_at",
    "social_posts": (
        "id account_id platform_post_id post_type text url conversation_id replied_to_post_id "
        "quoted_post_id media links ocr_text content_hash posted_at edited_at ingested_at "
        "updated_at availability_status availability_reason last_availability_checked_at "
        "unavailable_since availability_failure_count"
    ),
    "release_signals": (
        "id author_id primary_post_id cluster_key kind title event_code booth release_date "
        "store_urls confidence status is_read evidence counter_evidence missing_information "
        "linked_group_id reviewed_by reviewed_at notified_at created_at updated_at "
        "planned_release_id"
    ),
    "release_signal_posts": "signal_id post_id relation created_at",
    "social_agent_reviews": (
        "id signal_id post_id evidence_hash model prompt_version status verdict created_at"
    ),
    "activity_items": (
        "id author_id primary_post_id cluster_key category headline summary importance "
        "confidence is_read started_at ended_at created_at updated_at"
    ),
    "author_digests": (
        "id author_id period_type period_start period_end summary highlights uncertainties "
        "evidence_post_ids content_hash generated_by model prompt_version created_at "
        "updated_at"
    ),
    "activity_item_posts": "activity_id post_id relation created_at",
    "social_media_assets": (
        "id post_id media_index source_url local_path content_hash mime_type byte_size width "
        "height status importance pinned last_accessed_at created_at updated_at"
    ),
    "author_work_exclusions": (
        "id author_id provider external_id title source_url reason created_at"
    ),
    "discovery_runs": (
        "id author_id trigger status found_count new_count updated_count excluded_count "
        "started_at finished_at"
    ),
    "catalog_events": (
        "id author_id group_id work_id provider external_id event_type title state created_at "
        "read_at"
    ),
    "provider_scan_runs": (
        "id discovery_run_id provider query_name status found_count new_count updated_count "
        "excluded_count duration_ms started_at finished_at scan_mode pages_covered "
        "total_pages_hint reached_end budget_truncated"
    ),
    "series": "id title normalized_title created_at updated_at",
    "work_relations": "id source_group_id target_group_id relation_type is_manual created_at",
    "planned_releases": (
        "id author_id title normalized_title status release_date event_code booth "
        "linked_group_id suggested_group_id created_at updated_at"
    ),
    "series_members": "series_id group_id volume_number label confidence is_manual created_at",
    "catalog_operations": (
        "id kind group_ids before_group_ids after_group_ids summary created_at undone_at"
    ),
    "author_identity_suggestions": "id author_id provider name created_at",
    "social_sync_progress": (
        "account_id handle since_id newest_post_id newest_posted_at backfill_cutoff"
    ),
    "social_post_processing": ("post_id content_hash status ocr_status backfill_only updated_at"),
    "provider_author_identities": (
        "id author_id provider normalized_query author_config_signature rule_version "
        "resolved_identity resolved_name confirmed_at expires_at last_verified_at"
    ),
    "provider_scan_states": (
        "id author_id provider identity_key config_signature last_recent_scan_at "
        "last_deep_scan_at runs_since_deep_scan total_pages_hint deep_completed_once "
        "updated_at"
    ),
    "author_aggregation_states": (
        "author_id input_revision completed_revision needs_full_reconcile algorithm_version "
        "dirty_reason last_aggregated_at updated_at"
    ),
    "cover_maintenance_state": (
        "mode cursor_work_id max_work_id phase retry_work_ids round_started_at updated_at"
    ),
}


def describe():
    return "\n".join(f"{t}({', '.join(fields.split())})" for t, fields in FIELDS.items())


def _guard(db):
    # Resolve built-ins before installing the authorizer. No application UDFs.
    safe = {row[0].lower() for row in db.execute("PRAGMA function_list") if row[1]}
    safe -= {
        "load_extension",
        "readfile",
        "writefile",
        "fts3_tokenizer",
        "sqlite_log",
        "edit",
        "eval",
        "shell",
        "sqlite_compileoption_get",
        "sqlite_compileoption_used",
        "sqlite_source_id",
    }
    for table in ("json_each", "json_tree"):
        db.execute(f"SELECT * FROM {table}('[]') LIMIT 0")
    # SQLite also reports count(*) over a CTE as a columnless READ.
    # Distinguish such aliases from physical tables (including private ones).
    physical = {row[1].lower() for row in db.execute("PRAGMA table_list")}
    physical.update({"sqlite_master", "sqlite_temp_master", "sqlite_schema", "sqlite_temp_schema"})
    allowed = {table: set(fields.split()) | {""} for table, fields in FIELDS.items()}

    def authorize(code, table, column, database, source):
        if code in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if code == sqlite3.SQLITE_FUNCTION and (column or "").lower() in safe:
            return sqlite3.SQLITE_OK
        if code == sqlite3.SQLITE_READ:
            if (
                database is None
                and column == ""
                and table
                and table.lower() not in physical
                and not table.lower().startswith(("sqlite_", "pragma_"))
            ):
                return sqlite3.SQLITE_OK
            if table in ("json_each", "json_tree"):
                return sqlite3.SQLITE_OK
            if database in (None, "main") and column in allowed.get(table, ()):
                return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    db.set_authorizer(authorize)


def _cell(value):
    if isinstance(value, bytes):
        return f"[binary {len(value)} bytes]"
    if isinstance(value, float) and not math.isfinite(value):
        return str(value)
    return value


def _error(message):
    return {"columns": [], "rows": [], "has_more": False, "error": message}


def query(path, sql):
    """Execute exactly one SELECT with a fresh OS-level read-only handle."""
    if not path or path == ":memory:":
        return _error("只读数据库不可用")
    if not sql or not sql.strip():
        return {
            "columns": ["table", "columns"],
            "rows": [[k, v] for k, v in FIELDS.items()],
            "has_more": False,
            "error": "",
        }
    if not re.match(r"^\s*(SELECT|WITH|VALUES)\b", sql, re.I):
        return _error("仅支持单条 SQLite SELECT、WITH 或 VALUES 查询")
    try:
        uri = Path(path).resolve(strict=True).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=1, cached_statements=0)) as db:
            db.execute("PRAGMA query_only=ON")
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("PRAGMA temp_store=MEMORY")
            db.execute("PRAGMA cache_size=-2048")
            if hasattr(db, "setlimit"):
                for category, value in (
                    (sqlite3.SQLITE_LIMIT_LENGTH, 1024 * 1024),
                    (sqlite3.SQLITE_LIMIT_SQL_LENGTH, 32768),
                    (sqlite3.SQLITE_LIMIT_EXPR_DEPTH, 100),
                    (sqlite3.SQLITE_LIMIT_COMPOUND_SELECT, 40),
                    (sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 100),
                    (sqlite3.SQLITE_LIMIT_LIKE_PATTERN_LENGTH, 1024),
                    (sqlite3.SQLITE_LIMIT_ATTACHED, 0),
                ):
                    db.setlimit(category, value)
            _guard(db)
            deadline = time.monotonic() + 5
            db.set_progress_handler(lambda: int(time.monotonic() > deadline), 2000)
            cur = db.execute(sql)
            columns = [col[0] for col in cur.description]
            size = len(json.dumps(columns, ensure_ascii=False).encode())
            rows = []
            more = False
            for row in cur:
                cells = [_cell(v) for v in row]
                size += len(json.dumps(cells, ensure_ascii=False).encode()) + 2
                if size > 30000 or len(rows) >= 200:
                    if not rows:
                        return _error("单行过大，请减少字段或用 substr 分段读取")
                    more = True
                    break
                rows.append(cells)
            return {"columns": columns, "rows": rows, "has_more": more, "error": ""}
    except (sqlite3.Error, OSError, ValueError, OverflowError) as exc:
        text = str(exc)
        if text == "interrupted":
            return _error("查询超时，请按范围拆分或优化联接")
        if text.startswith(
            (
                "no such column:",
                "ambiguous column name:",
                "near ",
                "incomplete input",
                "misuse of",
                "wrong number of arguments",
            )
        ):
            return _error(text[:150])
        return _error("只允许单条只读查询。请核对可用表、字段、函数与语法")

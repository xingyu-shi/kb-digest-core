"""Unified monthly-rotated, crash-idempotent SQLite KB write audit trail.

Shared by BOTH local `kb-digest-core` runs and team chat gateway Team KB / local-admin UI.
Design highlights:
- Hidden UTC-monthly SQLite files `.kb-audit-YYYY-MM.sqlite3` (0600, symlink-refusing, WAL mode).
- Transparent read + automatic migration of legacy single-file `.kb-audit.sqlite3` (including reduced older schemas).
- Idempotent `UNIQUE(batch_id, article_id, revision)` + `INSERT OR IGNORE` for crash-replay safety.
- Full-body SHA-256 alongside bounded body snapshots + `body_truncated` flag (eliminating hash/snapshot mismatch).
- Automatic `ALTER TABLE` schema migrations for forward/backward compatibility.
- Short-circuiting `load_recent()` across monthly DBs once `limit + offset` rows are collected.
"""
from __future__ import annotations

import calendar
import difflib
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
from pathlib import Path
from typing import Any

AUDIT_LEGACY_FILENAME = ".kb-audit.sqlite3"
AUDIT_PREFIX = ".kb-audit-"
AUDIT_SUFFIX = ".sqlite3"
AUDIT_MONTH_RE = re.compile(r"^(\d{4})-(0[1-9]|1[0-2])$")
MAX_META_TEXT = 512
MAX_BODY_TEXT = 32_000
MAX_QUERY_LIMIT = 500
MAX_SEARCH_TEXT = 200
MAX_DIFF_CHARS = 60_000

KNOWN_TRIGGERS = (
    "team_kb_digest_tool",
    "kb_digest_command",
    "kb_archive_command",
    "background_group_digest",
    "cairn_sync",
    "manual_digest",
    "local_auto_digest",
    "local_manual_digest",
    "kb_write",
)


class AuditError(RuntimeError):
    """Raised when audit storage fails safety or integrity checks."""


# Backwards-compatible alias used by team gateway & local-admin
KbAuditError = AuditError

_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_writes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    recorded_at REAL NOT NULL,
    batch_id TEXT NOT NULL,
    trigger TEXT NOT NULL,
    actor_id TEXT NOT NULL,
    actor_name TEXT NOT NULL,
    chat_id TEXT NOT NULL,
    chat_type TEXT NOT NULL,
    chat_name TEXT NOT NULL,
    trigger_message_id TEXT NOT NULL,
    focus TEXT NOT NULL,
    note TEXT NOT NULL,
    article_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    previous_revision INTEGER NOT NULL,
    action TEXT NOT NULL,
    title TEXT NOT NULL,
    previous_title TEXT,
    description TEXT NOT NULL,
    previous_description TEXT,
    body TEXT,
    previous_body TEXT,
    body_sha256 TEXT NOT NULL,
    previous_body_sha256 TEXT,
    tags_json TEXT NOT NULL,
    previous_tags_json TEXT,
    status TEXT NOT NULL,
    previous_status TEXT,
    folder TEXT NOT NULL,
    previous_folder TEXT,
    open_kind TEXT,
    previous_open_kind TEXT,
    followup_state TEXT,
    previous_followup_state TEXT,
    changed_fields_json TEXT NOT NULL,
    source_message_ids_json TEXT NOT NULL,
    body_truncated INTEGER NOT NULL DEFAULT 0,
    UNIQUE(batch_id, article_id, revision)
)
"""

_INDEXES = (
    "CREATE INDEX IF NOT EXISTS idx_kb_writes_time ON kb_writes(recorded_at)",
    "CREATE INDEX IF NOT EXISTS idx_kb_writes_actor ON kb_writes(actor_id)",
    "CREATE INDEX IF NOT EXISTS idx_kb_writes_article ON kb_writes(article_id)",
    "CREATE INDEX IF NOT EXISTS idx_kb_writes_trigger ON kb_writes(trigger, recorded_at DESC)",
)

_MIGRATIONS = (
    ("open_kind", "TEXT"),
    ("previous_open_kind", "TEXT"),
    ("followup_state", "TEXT"),
    ("previous_followup_state", "TEXT"),
    ("body_truncated", "INTEGER NOT NULL DEFAULT 0"),
)

_META_FIELDS = (
    "trigger",
    "actor_id",
    "actor_name",
    "chat_id",
    "chat_type",
    "chat_name",
    "trigger_message_id",
    "focus",
    "note",
)

_COLUMNS = (
    "recorded_at", "batch_id", "trigger", "actor_id", "actor_name", "chat_id",
    "chat_type", "chat_name", "trigger_message_id", "focus", "note", "article_id",
    "revision", "previous_revision", "action", "title", "previous_title",
    "description", "previous_description", "body", "previous_body", "body_sha256",
    "previous_body_sha256", "tags_json", "previous_tags_json", "status",
    "previous_status", "folder", "previous_folder", "open_kind", "previous_open_kind",
    "followup_state", "previous_followup_state", "changed_fields_json",
    "source_message_ids_json", "body_truncated",
)

_INSERT_SQL = (
    f"INSERT OR IGNORE INTO kb_writes ({', '.join(_COLUMNS)}) "
    f"VALUES ({','.join('?' for _ in _COLUMNS)})"
)

_NOT_NULL_TEXT_COLUMNS = frozenset({
    "batch_id", "trigger", "actor_id", "actor_name", "chat_id", "chat_type",
    "chat_name", "trigger_message_id", "focus", "note", "article_id", "action",
    "title", "description", "body_sha256", "tags_json", "status", "folder",
    "changed_fields_json", "source_message_ids_json",
})

_COMPARED_FIELDS = (
    "title",
    "description",
    "body",
    "tags",
    "status",
    "folder",
    "open_kind",
    "followup_state",
    "sources",
)


def _meta_text(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.replace("\x00", " ").split())[:MAX_META_TEXT]


def _clip_body(value: Any) -> tuple[str | None, bool]:
    if not isinstance(value, str):
        return None, False
    clean = value.replace("\x00", "")
    if len(clean) <= MAX_BODY_TEXT:
        return clean, False
    return clean[:MAX_BODY_TEXT], True


def _body_text(value: Any) -> str | None:
    text, _ = _clip_body(value)
    return text


def _sha(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    return hashlib.sha256(value.encode("utf-8", errors="replace")).hexdigest()


def normalize_meta(raw: Any) -> dict[str, Any]:
    source = raw if isinstance(raw, dict) else {}
    meta: dict[str, Any] = {field: _meta_text(source.get(field, "")) for field in _META_FIELDS}
    meta["trigger"] = meta["trigger"] or "kb_write"
    recorded = source.get("recorded_at")
    meta["recorded_at"] = float(recorded) if isinstance(recorded, (int, float)) and recorded > 0 else time.time()
    return meta


def month_key(timestamp: float) -> str:
    return time.strftime("%Y-%m", time.gmtime(float(timestamp)))


def month_bounds(month: str) -> tuple[float, float]:
    match = AUDIT_MONTH_RE.fullmatch(str(month or ""))
    if not match:
        raise AuditError("invalid_month")
    year, mon = int(match.group(1)), int(match.group(2))
    start = float(calendar.timegm((year, mon, 1, 0, 0, 0, 0, 0, 0)))
    next_year, next_mon = (year + 1, 1) if mon == 12 else (year, mon + 1)
    end = float(calendar.timegm((next_year, next_mon, 1, 0, 0, 0, 0, 0, 0)))
    return start, end


def month_path(root: str | Path, month: str) -> Path:
    if not AUDIT_MONTH_RE.fullmatch(str(month or "")):
        raise AuditError("invalid_month")
    return Path(root) / f"{AUDIT_PREFIX}{month}{AUDIT_SUFFIX}"


def legacy_path(root: str | Path) -> Path:
    return Path(root) / AUDIT_LEGACY_FILENAME


def _infer_open_kind(folder: Any) -> str | None:
    if not isinstance(folder, str):
        return None
    parts = folder.split("/")
    if len(parts) >= 2 and parts[0] in {"open", "archive"}:
        if parts[1] == "tasks":
            return "task"
        if parts[1] == "discussions":
            return "discussion"
    return None


def _field_value(article: dict[str, Any], field: str) -> Any:
    if field == "open_kind":
        value = article.get("open_kind")
        return value if value else _infer_open_kind(article.get("folder"))
    return article.get(field)


def make_change(
    old: dict[str, Any] | None,
    new: dict[str, Any],
    *,
    include_bodies: bool = True,
) -> dict[str, Any]:
    """Build one journal-safe audit change record comparing `old` and `new`."""
    changed: list[str] = []
    values: dict[str, tuple[Any, Any]] = {}
    for field in _COMPARED_FIELDS:
        before = _field_value(old, field) if isinstance(old, dict) else None
        after = _field_value(new, field)
        values[field] = (before, after)
        if before != after:
            changed.append(field)

    old_tags = values["tags"][0] if isinstance(values["tags"][0], list) else []
    new_tags = values["tags"][1] if isinstance(values["tags"][1], list) else []
    old_sources = values["sources"][0] if isinstance(values["sources"][0], list) else []
    new_sources = values["sources"][1] if isinstance(values["sources"][1], list) else []
    old_ids = {s.get("id") for s in old_sources if isinstance(s, dict)} if old_sources else set()
    added_source_ids = [
        s["id"]
        for s in new_sources
        if isinstance(s, dict) and isinstance(s.get("id"), str) and s["id"] and s["id"] not in old_ids
    ]

    old_status = old.get("status") if isinstance(old, dict) else None
    new_status = str(new.get("status") or "confirmed")
    if old is None:
        action = "created"
    elif old_status != "archived" and new_status == "archived":
        action = "archived"
    elif old_status == "archived" and new_status != "archived":
        action = "reopened"
    elif old_status == "open" and new_status == "confirmed":
        action = "promoted"
    elif old_status == "confirmed" and new_status == "open":
        action = "demoted"
    else:
        action = "updated"

    old_body = old.get("body") if isinstance(old, dict) else None
    new_body = new.get("body")
    if include_bodies:
        body_snap, t_new = _clip_body(new_body)
        prev_snap, t_old = _clip_body(old_body)
        truncated = bool(t_new or t_old)
    else:
        body_snap, prev_snap, truncated = None, None, False

    return {
        "article_id": str(new.get("article_id") or (old or {}).get("article_id") or ""),
        "revision": int(new.get("revision") or 0),
        "previous_revision": int(old.get("revision") or 0) if isinstance(old, dict) else 0,
        "action": action,
        "title": str(new.get("title") or ""),
        "previous_title": old.get("title") if isinstance(old, dict) else None,
        "description": str(new.get("description") or ""),
        "previous_description": old.get("description") if isinstance(old, dict) else None,
        "body": body_snap,
        "previous_body": prev_snap,
        "body_sha256": _sha(new_body) or "",
        "previous_body_sha256": _sha(old_body),
        "body_truncated": truncated,
        "tags": list(new_tags),
        "previous_tags": list(old_tags) if isinstance(old, dict) else None,
        "status": new_status,
        "previous_status": old_status,
        "folder": str(new.get("folder") or ""),
        "previous_folder": old.get("folder") if isinstance(old, dict) else None,
        "open_kind": values["open_kind"][1],
        "previous_open_kind": values["open_kind"][0] if isinstance(old, dict) else None,
        "followup_state": values["followup_state"][1],
        "previous_followup_state": values["followup_state"][0] if isinstance(old, dict) else None,
        "changed_fields": changed,
        "source_message_ids": added_source_ids,
    }


def validate_audit_job(audit_job: Any, article_count: int | None = None) -> None:
    if not isinstance(audit_job, dict):
        raise AuditError("invalid_audit_job")
    if not isinstance(audit_job.get("meta"), dict) or not isinstance(audit_job.get("changes"), list):
        raise AuditError("invalid_audit_job")
    changes = audit_job["changes"]
    if article_count is not None and len(changes) != article_count:
        raise AuditError("invalid_audit_job")
    for change in changes:
        if (
            not isinstance(change, dict)
            or not isinstance(change.get("article_id"), str)
            or not change["article_id"]
            or type(change.get("revision")) is not int
            or type(change.get("previous_revision")) is not int
            or not isinstance(change.get("changed_fields"), list)
        ):
            raise AuditError("invalid_audit_job")


def _row(meta: dict[str, Any], batch_id: str, change: dict[str, Any]) -> tuple[Any, ...]:
    body_snap, t_new = _clip_body(change.get("body"))
    prev_snap, t_old = _clip_body(change.get("previous_body"))
    truncated = int(bool(change.get("body_truncated")) or t_new or t_old)
    return (
        meta["recorded_at"],
        batch_id,
        meta["trigger"],
        meta["actor_id"],
        meta["actor_name"],
        meta["chat_id"],
        meta["chat_type"],
        meta["chat_name"],
        meta["trigger_message_id"],
        meta["focus"],
        meta["note"],
        _meta_text(change.get("article_id")),
        int(change.get("revision") or 0),
        int(change.get("previous_revision") or 0),
        _meta_text(change.get("action")),
        _meta_text(change.get("title")),
        _meta_text(change.get("previous_title")) or None,
        _meta_text(change.get("description")),
        _meta_text(change.get("previous_description")) or None,
        body_snap,
        prev_snap,
        _meta_text(change.get("body_sha256")),
        _meta_text(change.get("previous_body_sha256")) or None,
        json.dumps(change.get("tags") or [], ensure_ascii=False),
        json.dumps(change["previous_tags"], ensure_ascii=False) if isinstance(change.get("previous_tags"), list) else None,
        _meta_text(change.get("status")),
        _meta_text(change.get("previous_status")) or None,
        _meta_text(change.get("folder")),
        _meta_text(change.get("previous_folder")) or None,
        _meta_text(change.get("open_kind")) or None,
        _meta_text(change.get("previous_open_kind")) or None,
        _meta_text(change.get("followup_state")) or None,
        _meta_text(change.get("previous_followup_state")) or None,
        json.dumps(change.get("changed_fields") or [], ensure_ascii=False),
        json.dumps(change.get("source_message_ids") or [], ensure_ascii=False),
        truncated,
    )


def _check_existing_file(path: Path) -> None:
    if not path.exists():
        return
    if path.is_symlink():
        raise AuditError("symlink_forbidden")
    try:
        info = path.stat()
    except OSError as exc:
        raise AuditError("audit_db_unavailable") from exc
    if not stat.S_ISREG(info.st_mode):
        raise AuditError("audit_permissions")
    if os.name != "nt" and (info.st_uid != os.geteuid() or (stat.S_IMODE(info.st_mode) & 0o077)):
        raise AuditError("audit_permissions")


def _connect_write(path: Path) -> sqlite3.Connection:
    if path.is_symlink() or path.parent.is_symlink():
        raise AuditError("symlink_forbidden")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_existing_file(path)
    if not path.exists():
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
            os.close(fd)
        except FileExistsError:
            _check_existing_file(path)
        except OSError as exc:
            raise AuditError("audit_db_unavailable") from exc
    try:
        conn = sqlite3.connect(str(path), timeout=20.0)
    except sqlite3.Error as exc:
        raise AuditError("audit_db_unavailable") from exc
    try:
        if os.name != "nt":
            os.chmod(path, 0o600)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA busy_timeout=20000")
        conn.execute(_SCHEMA)
        cols = {row[1] for row in conn.execute("PRAGMA table_info(kb_writes)").fetchall()}
        for col, spec in _MIGRATIONS:
            if col not in cols:
                conn.execute(f"ALTER TABLE kb_writes ADD COLUMN {col} {spec}")
        for sql in _INDEXES:
            conn.execute(sql)
    except (sqlite3.Error, OSError) as exc:
        conn.close()
        raise AuditError("audit_write_failed") from exc
    return conn


def _connect_read(path: Path) -> sqlite3.Connection:
    if path.is_symlink():
        raise AuditError("symlink_forbidden")
    _check_existing_file(path)
    try:
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5.0)
    except sqlite3.Error as exc:
        raise AuditError("audit_db_unavailable") from exc
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
    except sqlite3.Error as exc:
        conn.close()
        raise AuditError("audit_db_unavailable") from exc
    return conn


def _legacy_values(item: dict[str, Any]) -> tuple[Any, ...]:
    values: list[Any] = []
    for col in _COLUMNS:
        value = item.get(col)
        if value is None:
            if col == "recorded_at":
                value = 0.0
            elif col in ("revision", "previous_revision", "body_truncated"):
                value = 0
            elif col in _NOT_NULL_TEXT_COLUMNS:
                value = ""
        values.append(value)
    return tuple(values)


def _migrate_legacy(root: Path) -> None:
    legacy = legacy_path(root)
    if not legacy.exists():
        return
    if legacy.is_symlink():
        raise AuditError("symlink_forbidden")
    source = _connect_read(legacy)
    try:
        rows = source.execute("SELECT * FROM kb_writes ORDER BY recorded_at, id").fetchall()
    except sqlite3.Error as exc:
        source.close()
        raise AuditError("audit_migration_failed") from exc
    source.close()
    if not rows:
        try:
            legacy.unlink(missing_ok=True)
        except OSError as exc:
            raise AuditError("audit_migration_failed") from exc
        return
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        try:
            recorded = float(item.get("recorded_at") or 0)
        except (TypeError, ValueError):
            recorded = 0.0
        grouped.setdefault(month_key(recorded), []).append(item)
    for month, items in grouped.items():
        target = month_path(root, month)
        conn = _connect_write(target)
        try:
            with conn:
                conn.executemany(_INSERT_SQL, [_legacy_values(item) for item in items])
        except (sqlite3.Error, OSError) as exc:
            conn.close()
            raise AuditError("audit_migration_failed") from exc
        conn.close()
    try:
        legacy.unlink(missing_ok=True)
    except OSError as exc:
        raise AuditError("audit_migration_failed") from exc


def record_audit(root: str | Path, batch_id: str, audit_job: dict[str, Any]) -> None:
    """Persist idempotent audit rows in the UTC month database for this batch."""
    kb_root = Path(root)
    validate_audit_job(audit_job)
    _migrate_legacy(kb_root)
    meta = normalize_meta(audit_job.get("meta"))
    path = month_path(kb_root, month_key(meta["recorded_at"]))
    conn = _connect_write(path)
    try:
        with conn:
            conn.executemany(
                _INSERT_SQL,
                [_row(meta, batch_id, change) for change in audit_job["changes"]],
            )
    except (sqlite3.Error, OSError) as exc:
        raise AuditError("audit_write_failed") from exc
    finally:
        conn.close()


def _audit_files(root: Path) -> list[tuple[str, Path]]:
    files: list[tuple[str, Path]] = []
    if root.is_dir():
        for entry in root.iterdir():
            name = entry.name
            if name.startswith(AUDIT_PREFIX) and name.endswith(AUDIT_SUFFIX):
                month = name[len(AUDIT_PREFIX) : -len(AUDIT_SUFFIX)]
                if AUDIT_MONTH_RE.fullmatch(month):
                    files.append((month, entry))
    files.sort(key=lambda item: item[0], reverse=True)
    return files


def available_months(root: str | Path) -> list[str]:
    """Return months with audit databases, newest first (includes legacy rows)."""
    kb_root = Path(root)
    months = {month for month, _ in _audit_files(kb_root)}
    legacy = legacy_path(kb_root)
    if legacy.is_file() and not legacy.is_symlink():
        try:
            conn = _connect_read(legacy)
            try:
                for row in conn.execute(
                    "SELECT DISTINCT strftime('%Y-%m', recorded_at, 'unixepoch') AS m FROM kb_writes"
                ):
                    if isinstance(row["m"], str) and AUDIT_MONTH_RE.fullmatch(row["m"]):
                        months.add(row["m"])
            finally:
                conn.close()
        except (AuditError, sqlite3.Error):
            pass
    return sorted(months, reverse=True)


def _like_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _query_file(
    path: Path,
    *,
    month: str | None,
    trigger: str,
    article_id: str,
    search: str,
    limit: int,
    include_bodies: bool = True,
    since: float | None = None,
    row_id: int | None = None,
) -> list[dict[str, Any]]:
    conditions: list[str] = []
    params: list[Any] = []
    if month is not None:
        start, end = month_bounds(month)
        conditions.append("recorded_at >= ? AND recorded_at < ?")
        params.extend([start, end])
    if since is not None:
        conditions.append("recorded_at >= ?")
        params.append(float(since))
    if row_id is not None:
        conditions.append("id = ?")
        params.append(int(row_id))
    if trigger:
        conditions.append("trigger = ?")
        params.append(trigger)
    if article_id:
        conditions.append("article_id = ?")
        params.append(article_id)
    if search:
        pattern = f"%{_like_escape(search)}%"
        fields = (
            "trigger", "actor_id", "actor_name", "chat_id", "chat_name", "article_id",
            "title", "focus", "note", "changed_fields_json", "action", "status", "folder",
        )
        conditions.append("(" + " OR ".join(f"{field} LIKE ? ESCAPE '\\'" for field in fields) + ")")
        params.extend([pattern] * len(fields))
    where = (" WHERE " + " AND ".join(conditions)) if conditions else ""
    conn = _connect_read(path)
    try:
        actual_cols = {row[1] for row in conn.execute("PRAGMA table_info(kb_writes)").fetchall()}
        if include_bodies:
            select = "*"
        else:
            summary_columns = ["id"] + [c for c in _COLUMNS if c in actual_cols and c not in ("body", "previous_body")]
            summary_columns += ["length(body) AS body_chars", "length(previous_body) AS previous_body_chars"]
            select = ", ".join(summary_columns)
        sql = f"SELECT {select} FROM kb_writes{where} ORDER BY recorded_at DESC, id DESC LIMIT ?"
        params.append(limit)
        rows = [dict(row) for row in conn.execute(sql, params).fetchall()]
        for r in rows:
            r.setdefault("open_kind", None)
            r.setdefault("previous_open_kind", None)
            r.setdefault("followup_state", None)
            r.setdefault("previous_followup_state", None)
            r.setdefault("body_truncated", 0)
        return rows
    except sqlite3.Error as exc:
        raise AuditError("audit_read_failed") from exc
    finally:
        conn.close()


def load_recent(
    root: str | Path,
    limit: int = 50,
    *,
    month: str | None = None,
    offset: int = 0,
    search: str = "",
    trigger: str = "",
    article_id: str = "",
    include_bodies: bool = True,
    since: float | None = None,
    row_id: int | None = None,
) -> list[dict[str, Any]]:
    """Return audit rows newest-first across monthly databases, short-circuiting once `limit + offset` satisfied."""
    kb_root = Path(root)
    if limit <= 0 or limit > MAX_QUERY_LIMIT:
        limit = min(max(1, int(limit)), MAX_QUERY_LIMIT)
    if offset < 0:
        offset = 0
    if month is not None and not AUDIT_MONTH_RE.fullmatch(str(month)):
        raise AuditError("invalid_month")
    search = _meta_text(search)[:MAX_SEARCH_TEXT]
    trigger = _meta_text(trigger)
    article_id = _meta_text(article_id)
    fetch_limit = limit + offset
    rows: list[dict[str, Any]] = []
    seen_keys: set[tuple[Any, Any, Any]] = set()
    files = _audit_files(kb_root)
    if month is not None:
        files = [(m, p) for m, p in files if m == month]

    legacy = legacy_path(kb_root)
    has_legacy = legacy.is_file() and not legacy.is_symlink()

    for m_key, path in files:
        if since is not None:
            _m_start, m_end = month_bounds(m_key)
            if m_end <= float(since):
                break
        # Short-circuit older monthly files when no unmigrated legacy file exists and we already have enough newest rows
        if not has_legacy and len(rows) >= fetch_limit:
            break
        if path.is_file():
            need = fetch_limit if has_legacy else (fetch_limit - len(rows))
            for item in _query_file(
                path,
                month=month,
                trigger=trigger,
                article_id=article_id,
                search=search,
                limit=need,
                include_bodies=include_bodies,
                since=since,
                row_id=row_id,
            ):
                key = (item.get("batch_id"), item.get("article_id"), item.get("revision"))
                if key not in seen_keys:
                    seen_keys.add(key)
                    rows.append(item)
    if has_legacy:
        try:
            for item in _query_file(
                legacy,
                month=month,
                trigger=trigger,
                article_id=article_id,
                search=search,
                limit=fetch_limit,
                include_bodies=include_bodies,
                since=since,
                row_id=row_id,
            ):
                key = (item.get("batch_id"), item.get("article_id"), item.get("revision"))
                if key not in seen_keys:
                    seen_keys.add(key)
                    rows.append(item)
        except AuditError:
            pass
    rows.sort(key=lambda row: (float(row.get("recorded_at") or 0), int(row.get("id") or 0)), reverse=True)
    return rows[offset : offset + limit]


def load_detail(root: str | Path, month: str, row_id: int) -> dict[str, Any] | None:
    kb_root = Path(root)
    if type(row_id) is not int or row_id <= 0:
        raise AuditError("invalid_row_id")
    if not AUDIT_MONTH_RE.fullmatch(str(month or "")):
        raise AuditError("invalid_month")
    start, end = month_bounds(month)
    candidates = [month_path(kb_root, month), legacy_path(kb_root)]
    for path in candidates:
        if not path.is_file() or path.is_symlink():
            continue
        conn = _connect_read(path)
        try:
            row = conn.execute(
                "SELECT * FROM kb_writes WHERE id = ? AND recorded_at >= ? AND recorded_at < ?",
                (row_id, start, end),
            ).fetchone()
        except sqlite3.Error as exc:
            raise AuditError("audit_read_failed") from exc
        finally:
            conn.close()
        if row is not None:
            out = dict(row)
            out.setdefault("body_truncated", 0)
            return out
    return None


def body_diff(previous: str | None, body: str | None) -> str:
    """Return a bounded unified diff between previous and current body snapshots."""
    before = str(previous or "").splitlines()
    after = str(body or "").splitlines()
    lines: list[str] = []
    total = 0
    for line in difflib.unified_diff(before, after, fromfile="previous", tofile="current", lineterm=""):
        lines.append(line)
        total += len(line) + 1
        if total > MAX_DIFF_CHARS:
            lines.append("... diff truncated ...")
            break
    return "\n".join(lines)


def public_row(row: dict[str, Any], *, include_bodies: bool = False) -> dict[str, Any]:
    """Shape an audit row for operator console APIs and CLI output."""
    def _json(value: Any, default: Any) -> Any:
        if not isinstance(value, str):
            return default
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return default

    body = row.get("body")
    previous_body = row.get("previous_body")
    body_chars = row.get("body_chars") if "body_chars" in row else (len(body) if isinstance(body, str) else None)
    previous_body_chars = (
        row.get("previous_body_chars")
        if "previous_body_chars" in row
        else (len(previous_body) if isinstance(previous_body, str) else None)
    )
    shaped: dict[str, Any] = {
        "month": month_key(float(row.get("recorded_at") or 0)),
        "id": row.get("id"),
        "recorded_at": row.get("recorded_at"),
        "batch_id": row.get("batch_id", ""),
        "trigger": row.get("trigger", ""),
        "actor_id": row.get("actor_id", ""),
        "actor_name": row.get("actor_name", ""),
        "chat_id": row.get("chat_id", ""),
        "chat_type": row.get("chat_type", ""),
        "chat_name": row.get("chat_name", ""),
        "trigger_message_id": row.get("trigger_message_id", ""),
        "focus": row.get("focus", ""),
        "note": row.get("note", ""),
        "article_id": row.get("article_id", ""),
        "revision": row.get("revision", 0),
        "previous_revision": row.get("previous_revision", 0),
        "action": row.get("action", ""),
        "title": row.get("title", ""),
        "previous_title": row.get("previous_title"),
        "description": row.get("description", ""),
        "previous_description": row.get("previous_description"),
        "status": row.get("status", ""),
        "previous_status": row.get("previous_status"),
        "folder": row.get("folder", ""),
        "previous_folder": row.get("previous_folder"),
        "open_kind": row.get("open_kind"),
        "previous_open_kind": row.get("previous_open_kind"),
        "followup_state": row.get("followup_state"),
        "previous_followup_state": row.get("previous_followup_state"),
        "tags": _json(row.get("tags_json"), []),
        "previous_tags": _json(row.get("previous_tags_json"), []),
        "changed_fields": _json(row.get("changed_fields_json"), []),
        "source_message_ids": _json(row.get("source_message_ids_json"), []),
        "body_sha256": row.get("body_sha256", ""),
        "previous_body_sha256": row.get("previous_body_sha256"),
        "body_chars": body_chars,
        "previous_body_chars": previous_body_chars,
        "body_truncated": bool(row.get("body_truncated")),
    }
    if include_bodies:
        shaped["body"] = body
        shaped["previous_body"] = previous_body
        shaped["body_diff"] = body_diff(previous_body, body)
    return shaped


class MonthlyAuditStore:
    """Ergonomic OOP facade over the unified monthly-rotated audit DB functions."""

    def __init__(self, audit_dir: str | Path):
        self.root = Path(audit_dir).expanduser().resolve()

    def list_months(self) -> list[str]:
        return available_months(self.root)

    def record_local_writes(
        self,
        *,
        batch_id: str,
        recorded_at: float,
        trigger: str,
        session_key: str,
        writes: list[dict[str, Any]],
        actor_name: str = "",
        focus: str = "",
    ) -> int:
        if not writes:
            return 0
        changes: list[dict[str, Any]] = []
        for w in writes:
            created = bool(w.get("created"))
            before = None if created else str(w.get("before") or "")
            after = str(w.get("after") or "")
            ref = str(w.get("ref") or "")
            ns, _, rel = ref.partition(":")
            folder = str(Path(rel).parent) if rel and Path(rel).parent != Path(".") else ns
            old_doc = None if created else {
                "article_id": ref,
                "revision": 1,
                "title": Path(rel).stem if rel else ref,
                "description": "",
                "body": before,
                "tags": [],
                "status": "confirmed",
                "folder": folder,
                "sources": [],
            }
            new_doc = {
                "article_id": ref,
                "revision": 1 if created else 2,
                "title": Path(rel).stem if rel else ref,
                "description": str(w.get("summary") or "")[:200],
                "body": after,
                "tags": [str(w.get("channel") or "kb")],
                "status": "confirmed",
                "folder": folder,
                "sources": [{"id": session_key}],
            }
            changes.append(make_change(old_doc, new_doc, include_bodies=True))
        record_audit(
            self.root,
            batch_id,
            {
                "meta": {
                    "trigger": trigger,
                    "actor_id": "",
                    "actor_name": actor_name or "kb-digest-core",
                    "chat_id": session_key,
                    "chat_type": "agent_session",
                    "chat_name": session_key,
                    "focus": focus,
                    "recorded_at": recorded_at,
                },
                "changes": changes,
            },
        )
        return len(changes)

    def query(
        self,
        *,
        month: str | None = None,
        trigger: str = "",
        article_id: str = "",
        search: str = "",
        limit: int = 30,
        offset: int = 0,
        include_bodies: bool = False,
        since: float | None = None,
        row_id: int | None = None,
    ) -> list[dict[str, Any]]:
        raw = load_recent(
            self.root,
            limit=limit,
            month=month,
            offset=offset,
            search=search,
            trigger=trigger,
            article_id=article_id,
            include_bodies=include_bodies,
            since=since,
            row_id=row_id,
        )
        return [public_row(r, include_bodies=include_bodies) for r in raw]

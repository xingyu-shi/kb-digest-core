"""Private transactional SQLite store: prefix-hash cursors, dual-trigger `pending_since`, crash recovery, backoff & idempotent batches."""
from __future__ import annotations

import json
import os
import sqlite3
import stat
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]

try:
    import msvcrt
except ImportError:
    msvcrt = None  # type: ignore[assignment]

from .common import Deferred, encode

RETRY_DELAYS = (300.0, 1200.0)
MAX_COMMITTED_BATCHES = 2000


def ensure_private(path: Path, *, directory: bool, create: bool = False) -> Path:
    path = path.expanduser().absolute()
    if create and directory:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        info = path.lstat()
    except FileNotFoundError:
        if create:
            return path
        raise
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if stat.S_ISLNK(info.st_mode) or not kind(info.st_mode):
        raise Deferred("state-must-be-private-and-not-a-symlink")
    if os.name != "nt" and (info.st_uid != os.getuid() or (info.st_mode & 0o077)):
        raise Deferred("state-must-be-private-and-not-a-symlink")
    return path


@contextmanager
def writer_lock(state_dir: Path):
    ensure_private(state_dir, directory=True, create=True)
    path = state_dir / "writer.lock"
    if path.is_symlink():
        raise Deferred("state-must-be-private-and-not-a-symlink")
    flags = (
        os.O_RDWR
        | os.O_CREAT
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(path, flags, 0o600)
    win_locked = False
    try:
        ensure_private(path, directory=False)
        if fcntl is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Deferred("writer-busy") from None
        elif msvcrt is not None:
            if os.fstat(fd).st_size == 0:
                os.write(fd, b"1")
            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                win_locked = True
            except OSError:
                raise Deferred("writer-busy") from None
        yield
    finally:
        if win_locked and msvcrt is not None:
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        os.close(fd)


class Store:
    def __init__(self, state_dir: Path, *, write: bool = False):
        self.conn: sqlite3.Connection | None = None
        ensure_private(state_dir, directory=True, create=write)
        path = state_dir / "state.sqlite3"
        if write:
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
                os.close(fd)
            except FileExistsError:
                pass
        try:
            ensure_private(path, directory=False)
        except FileNotFoundError:
            return
        self.conn = sqlite3.connect(path.as_uri() + ("?mode=rw" if write else "?mode=ro"), uri=True, timeout=5)
        try:
            ver = self.conn.execute("PRAGMA user_version").fetchone()[0]
            if write:
                self.conn.execute("PRAGMA synchronous=FULL")
                with self.conn:
                    self.conn.execute(
                        "CREATE TABLE IF NOT EXISTS sessions (key TEXT PRIMARY KEY, updated REAL, record TEXT NOT NULL)"
                    )
                    self.conn.execute(
                        "CREATE TABLE IF NOT EXISTS publications (key TEXT PRIMARY KEY, record TEXT NOT NULL)"
                    )
                    self.conn.execute(
                        "CREATE TABLE IF NOT EXISTS receipts (job TEXT PRIMARY KEY, session TEXT, origin TEXT, record TEXT NOT NULL)"
                    )
                    self.conn.execute(
                        "CREATE TABLE IF NOT EXISTS committed_batches (batch_id TEXT PRIMARY KEY, committed_at REAL NOT NULL)"
                    )
                    cols = {r[1] for r in self.conn.execute("PRAGMA table_info(receipts)").fetchall()}
                    if "origin" not in cols:
                        self.conn.execute("ALTER TABLE receipts ADD COLUMN origin TEXT NOT NULL DEFAULT 'auto'")
                    if ver == 0:
                        self.conn.execute("PRAGMA user_version=3")
            elif ver not in (0, 1, 2, 3):
                raise Deferred(f"unsupported-state-version:{ver}")
        except BaseException:
            self.conn.close()
            raise

    def __enter__(self) -> Store:
        return self

    def __exit__(self, *_) -> None:
        if self.conn is not None:
            self.conn.close()

    def _has_origin_col(self) -> bool:
        if self.conn is None:
            return False
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(receipts)").fetchall()}
        return "origin" in cols

    def get_session(self, key: str) -> dict:
        if self.conn is None:
            return {}
        row = self.conn.execute("SELECT record FROM sessions WHERE key=?", (key,)).fetchone()
        return json.loads(row[0]) if row else {}

    def recent_sessions(self, limit: int = 30) -> list[dict]:
        if self.conn is None:
            return []
        rows = self.conn.execute("SELECT record FROM sessions ORDER BY updated DESC, key LIMIT ?", (limit,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def all_sessions(self) -> list[dict]:
        if self.conn is None:
            return []
        rows = self.conn.execute("SELECT record FROM sessions ORDER BY updated DESC, key").fetchall()
        return [json.loads(r[0]) for r in rows]

    def pending_map(self) -> dict[str, float]:
        """Return `{session_key: pending_since}` for all sessions currently tracking `max_age_seconds`."""
        if self.conn is None:
            return {}
        out: dict[str, float] = {}
        for (raw,) in self.conn.execute("SELECT record FROM sessions").fetchall():
            try:
                rec = json.loads(raw)
            except ValueError:
                continue
            ps = float(rec.get("pending_since") or 0.0)
            key = rec.get("key")
            if isinstance(key, str) and ps > 0.0:
                out[key] = ps
        return out

    def has_committed_batch(self, batch_id: str) -> bool:
        if self.conn is None or not batch_id:
            return False
        has_tbl = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='committed_batches'").fetchone()
        if not has_tbl:
            return False
        return self.conn.execute("SELECT 1 FROM committed_batches WHERE batch_id=?", (batch_id,)).fetchone() is not None

    def record_committed_batch(self, batch_id: str, now: float) -> None:
        assert self.conn is not None
        with self.conn:
            self.conn.execute("INSERT OR IGNORE INTO committed_batches VALUES (?, ?)", (batch_id, now))
            self.conn.execute(
                """
                DELETE FROM committed_batches WHERE batch_id NOT IN (
                    SELECT batch_id FROM committed_batches ORDER BY committed_at DESC LIMIT ?
                )
                """,
                (MAX_COMMITTED_BATCHES,),
            )

    def note_pending(self, key: str, *, pending_since: float, now: float) -> float:
        """Persist `pending_since` (earliest unprocessed turn timestamp) for dual-trigger `max_age_seconds`."""
        assert self.conn is not None
        prev = self.get_session(key)
        existing_ps = float(prev.get("pending_since") or 0.0)
        eff = existing_ps if (0.0 < existing_ps <= pending_since) else pending_since
        if existing_ps == eff and key in (prev.get("key"),):
            return eff
        updated = {**prev, "key": key, "pending_since": eff}
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO sessions VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET updated=COALESCE(sessions.updated, excluded.updated), record=excluded.record
                """,
                (key, float(prev.get("updated") or now), encode(updated).decode()),
            )
        return eff

    def clear_pending(self, key: str) -> None:
        """Clear `pending_since` for a session already verified as up-to-date."""
        assert self.conn is not None
        prev = self.get_session(key)
        if not prev or "pending_since" not in prev:
            return
        cleaned = {k: v for k, v in prev.items() if k != "pending_since"}
        with self.conn:
            self.conn.execute(
                "UPDATE sessions SET record=? WHERE key=?",
                (encode(cleaned).decode(), key),
            )

    def is_backed_off(self, key: str, *, boundary: str | None, now: float) -> str | None:
        """Return skip reason ('failure-backoff' or 'paused-after-failures') if a session failed recently on the same boundary."""
        rec = self.get_session(key)
        fail = rec.get("failure")
        if not isinstance(fail, dict):
            return None
        if boundary and fail.get("boundary") and fail.get("boundary") != boundary:
            return None
        if fail.get("paused"):
            return "paused-after-failures"
        retry_after = float(fail.get("retry_after") or 0.0)
        if now < retry_after:
            return "failure-backoff"
        return None

    def record_failure(self, *, session_key: str, boundary: str | None, error: str, now: float) -> dict:
        """Persist per-session failure count & exponential backoff (300s -> 1200s -> paused) without losing coverage."""
        assert self.conn is not None
        prev = self.get_session(session_key)
        old_fail = prev.get("failure") if isinstance(prev.get("failure"), dict) else {}
        same_boundary = (not boundary) or (old_fail.get("boundary") == boundary)
        attempts = (int(old_fail.get("attempts", 0)) if same_boundary else 0) + 1
        paused = attempts > len(RETRY_DELAYS)
        delay = RETRY_DELAYS[attempts - 1] if not paused else 0.0
        fail_info = {
            "attempts": attempts,
            "boundary": boundary,
            "last_error": error[:200],
            "failed_at": now,
            "retry_after": 0.0 if paused else (now + delay),
            "paused": paused,
        }
        updated_rec = {**prev, "key": session_key, "updated": now, "last_status": "paused" if paused else "error", "failure": fail_info}
        with self.conn:
            self.conn.execute(
                """
                INSERT INTO sessions VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET updated=excluded.updated, record=excluded.record
                """,
                (session_key, now, encode(updated_rec).decode()),
            )
            self.conn.execute("DELETE FROM publications WHERE key=?", (session_key,))
        return fail_info

    def clear_failure(self, session_key: str | None = None, *, all_paused: bool = False) -> list[str]:
        """Clear backoff/pause failure state so specified (or all paused/errored) sessions retry on the next tick."""
        assert self.conn is not None
        targets: list[dict] = []
        if all_paused:
            for rec in self.all_sessions():
                fail = rec.get("failure")
                if (isinstance(fail, dict) and (fail.get("paused") or fail.get("attempts"))) or rec.get("last_status") == "error":
                    targets.append(rec)
        elif session_key:
            rec = self.get_session(session_key)
            if rec and (isinstance(rec.get("failure"), dict) or rec.get("last_status") in ("error", "paused")):
                targets.append(rec)
        reset_keys: list[str] = []
        if not targets:
            return reset_keys
        with self.conn:
            for rec in targets:
                key = str(rec.get("key") or "")
                if not key:
                    continue
                cleaned = {k: v for k, v in rec.items() if k != "failure"}
                cleaned["last_status"] = "retry-queued"
                self.conn.execute(
                    "UPDATE sessions SET record=? WHERE key=?",
                    (encode(cleaned).decode(), key),
                )
                reset_keys.append(key)
        return sorted(reset_keys)

    def get_manual_receipts(self, session_key: str, limit: int = 20) -> list[dict]:
        """Return prior manual `/kb-digest` receipts for this session so background runs deduplicate cleanly."""
        if self.conn is None:
            return []
        has_tbl = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='receipts'").fetchone()
        if not has_tbl:
            return []
        if self._has_origin_col():
            rows = self.conn.execute(
                "SELECT record FROM receipts WHERE session=? AND origin='manual' ORDER BY rowid DESC LIMIT ?",
                (session_key, limit),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT record FROM receipts WHERE session=? ORDER BY rowid DESC LIMIT ?",
                (f"manual:{session_key}", limit),
            ).fetchall()
        return [json.loads(r[0]) for r in rows]

    def recent_receipts(self, limit: int = 30) -> list[dict]:
        if self.conn is None:
            return []
        has_tbl = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='receipts'").fetchone()
        if not has_tbl:
            return []
        rows = self.conn.execute("SELECT record FROM receipts ORDER BY rowid DESC LIMIT ?", (limit,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def stage_publication(self, key: str, plan: dict) -> None:
        assert self.conn is not None
        with self.conn:
            self.conn.execute("INSERT OR REPLACE INTO publications VALUES (?, ?)", (key, encode(plan).decode()))

    def pending_publications(self) -> list[tuple[str, dict]]:
        if self.conn is None:
            return []
        has_tbl = self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='publications'").fetchone()
        if not has_tbl:
            return []
        rows = self.conn.execute("SELECT key, record FROM publications").fetchall()
        return [(k, json.loads(rec)) for k, rec in rows]

    def clear_publication(self, key: str) -> None:
        assert self.conn is not None
        with self.conn:
            self.conn.execute("DELETE FROM publications WHERE key=?", (key,))

    def commit_run(
        self,
        *,
        session_key: str,
        updated: float,
        session_record: dict | None,
        receipt: dict,
        origin: str,
    ) -> None:
        """Atomically record receipt, clear pending stage/failures/pending_since, and (for auto runs ONLY) advance cursor."""
        assert self.conn is not None
        with self.conn:
            if origin != "manual" and session_record is not None:
                clean_rec = {k: v for k, v in session_record.items() if k not in ("failure", "pending_since")}
                self.conn.execute(
                    """
                    INSERT INTO sessions VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET updated=excluded.updated, record=excluded.record
                    """,
                    (session_key, updated, encode(clean_rec).decode()),
                )
            self.conn.execute("DELETE FROM publications WHERE key=?", (session_key,))
            self.conn.execute(
                "INSERT OR REPLACE INTO receipts VALUES (?, ?, ?, ?)",
                (receipt["job"], session_key, origin, encode(receipt).decode()),
            )
            self.conn.execute(
                "INSERT OR IGNORE INTO committed_batches VALUES (?, ?)",
                (receipt["job"], updated),
            )

"""Lightweight SQLite persistence for events, meeting plans, prep tasks, and preferences."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

from app.schemas import (
    GeneratedMeetingPlan,
    PrepTask,
    RawCalendarEvent,
    SyncConfig,
    UserPreferences,
)


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


class Database:
    """Thin, deterministic SQLite persistence layer for calprep."""

    def __init__(self, db_path: Path | str) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON;")
        return conn

    def init_db(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS events (
                    uid TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    start_dt TEXT NOT NULL,
                    end_dt TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    location TEXT NOT NULL DEFAULT '',
                    organizer TEXT NOT NULL DEFAULT '',
                    attendees_json TEXT NOT NULL DEFAULT '[]',
                    is_all_day INTEGER NOT NULL DEFAULT 0,
                    is_recurring INTEGER NOT NULL DEFAULT 0,
                    meeting_url TEXT,
                    source TEXT NOT NULL DEFAULT 'ics',
                    is_noise INTEGER NOT NULL DEFAULT 0,
                    noise_reason TEXT,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS meeting_plans (
                    event_uid TEXT PRIMARY KEY,
                    meeting_category TEXT NOT NULL,
                    should_skip INTEGER NOT NULL DEFAULT 0,
                    skip_reason TEXT,
                    recommended_prep_offset_days INTEGER NOT NULL DEFAULT 1,
                    prep_summary TEXT NOT NULL DEFAULT '',
                    prep_items_json TEXT NOT NULL DEFAULT '[]',
                    talking_points_json TEXT NOT NULL DEFAULT '[]',
                    priority TEXT NOT NULL DEFAULT 'medium',
                    estimated_prep_minutes INTEGER NOT NULL DEFAULT 15,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (event_uid) REFERENCES events(uid) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS prep_tasks (
                    id TEXT PRIMARY KEY,
                    event_uid TEXT NOT NULL,
                    task_type TEXT NOT NULL,
                    title TEXT NOT NULL,
                    details TEXT NOT NULL DEFAULT '',
                    due_date TEXT NOT NULL,
                    due_time_label TEXT NOT NULL DEFAULT '',
                    priority TEXT NOT NULL DEFAULT 'medium',
                    estimated_minutes INTEGER NOT NULL DEFAULT 15,
                    is_completed INTEGER NOT NULL DEFAULT 0,
                    is_pinned INTEGER NOT NULL DEFAULT 0,
                    meeting_category TEXT,
                    meeting_url TEXT,
                    updated_at TEXT NOT NULL,
                    FOREIGN KEY (event_uid) REFERENCES events(uid) ON DELETE CASCADE
                );

                CREATE TABLE IF NOT EXISTS preferences (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    prefs_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS daily_briefs (
                    brief_date TEXT PRIMARY KEY,
                    content TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    model TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sync_config (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    feed_url TEXT NOT NULL DEFAULT '',
                    auto_sync_enabled INTEGER NOT NULL DEFAULT 0,
                    sync_interval_minutes INTEGER NOT NULL DEFAULT 15,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sync_state (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    status TEXT NOT NULL DEFAULT 'idle',
                    last_sync_at TEXT,
                    last_summary TEXT NOT NULL DEFAULT '',
                    last_error TEXT,
                    etag TEXT,
                    last_modified TEXT,
                    counts_json TEXT NOT NULL DEFAULT '{}',
                    updated_at TEXT NOT NULL
                );
                """
            )
            # Lightweight idempotent migrations for existing local SQLite databases
            existing_cols = {
                row["name"] for row in conn.execute("PRAGMA table_info(events)").fetchall()
            }
            if "content_hash" not in existing_cols:
                conn.execute("ALTER TABLE events ADD COLUMN content_hash TEXT NOT NULL DEFAULT ''")
            if "schedule_hash" not in existing_cols:
                conn.execute(
                    "ALTER TABLE events ADD COLUMN schedule_hash TEXT NOT NULL DEFAULT ''"
                )

    def health_check(self) -> bool:
        with self._connect() as conn:
            row = conn.execute("SELECT 1 AS ok").fetchone()
            return bool(row and row["ok"] == 1)

    def clear_calendar_data(self) -> None:
        """Delete all stored events, plans, and tasks while preserving user preferences."""
        with self._connect() as conn:
            conn.execute("DELETE FROM prep_tasks")
            conn.execute("DELETE FROM meeting_plans")
            conn.execute("DELETE FROM events")
            conn.execute("DELETE FROM daily_briefs")

    # ------------------------------------------------------------------
    # Events
    # ------------------------------------------------------------------
    def upsert_events(self, events: list[RawCalendarEvent]) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO events (
                    uid, title, start_dt, end_dt, description, location, organizer,
                    attendees_json, is_all_day, is_recurring, meeting_url, source,
                    is_noise, noise_reason, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET
                    title = excluded.title,
                    start_dt = excluded.start_dt,
                    end_dt = excluded.end_dt,
                    description = excluded.description,
                    location = excluded.location,
                    organizer = excluded.organizer,
                    attendees_json = excluded.attendees_json,
                    is_all_day = excluded.is_all_day,
                    is_recurring = excluded.is_recurring,
                    meeting_url = excluded.meeting_url,
                    source = excluded.source,
                    is_noise = excluded.is_noise,
                    noise_reason = excluded.noise_reason,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        ev.uid,
                        ev.title,
                        ev.start_dt.isoformat(),
                        ev.end_dt.isoformat(),
                        ev.description,
                        ev.location,
                        ev.organizer,
                        json.dumps(ev.attendees),
                        int(ev.is_all_day),
                        int(ev.is_recurring),
                        ev.meeting_url,
                        ev.source,
                        int(ev.is_noise),
                        ev.noise_reason,
                        now,
                    )
                    for ev in events
                ],
            )

    def get_event_hashes(
        self, source: str | None = None
    ) -> dict[str, tuple[str, str]]:
        """Return {uid: (content_hash, schedule_hash)} for change detection."""
        with self._connect() as conn:
            if source:
                rows = conn.execute(
                    "SELECT uid, content_hash, schedule_hash FROM events WHERE source = ?",
                    (source,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT uid, content_hash, schedule_hash FROM events"
                ).fetchall()
        return {r["uid"]: (r["content_hash"], r["schedule_hash"]) for r in rows}

    def update_event_hashes(self, hashes: dict[str, tuple[str, str]]) -> None:
        if not hashes:
            return
        with self._connect() as conn:
            conn.executemany(
                "UPDATE events SET content_hash = ?, schedule_hash = ? WHERE uid = ?",
                [(ch, sh, uid) for uid, (ch, sh) in hashes.items()],
            )

    def delete_events(self, uids: list[str]) -> int:
        """Delete removed/cancelled events (cascades to their plans and prep tasks)."""
        if not uids:
            return 0
        with self._connect() as conn:
            placeholders = ",".join("?" for _ in uids)
            cur = conn.execute(f"DELETE FROM events WHERE uid IN ({placeholders})", uids)
            return cur.rowcount

    def get_events(self) -> list[RawCalendarEvent]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM events ORDER BY start_dt ASC").fetchall()
        return [self._row_to_event(r) for r in rows]

    def get_event(self, uid: str) -> RawCalendarEvent | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM events WHERE uid = ?", (uid,)).fetchone()
        return self._row_to_event(row) if row else None

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> RawCalendarEvent:
        return RawCalendarEvent(
            uid=row["uid"],
            title=row["title"],
            start_dt=datetime.fromisoformat(row["start_dt"]),
            end_dt=datetime.fromisoformat(row["end_dt"]),
            description=row["description"],
            location=row["location"],
            organizer=row["organizer"],
            attendees=json.loads(row["attendees_json"]),
            is_all_day=bool(row["is_all_day"]),
            is_recurring=bool(row["is_recurring"]),
            meeting_url=row["meeting_url"],
            source=row["source"],
            is_noise=bool(row["is_noise"]),
            noise_reason=row["noise_reason"],
        )

    # ------------------------------------------------------------------
    # Meeting Plans
    # ------------------------------------------------------------------
    def upsert_meeting_plans(self, plans: list[GeneratedMeetingPlan]) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT INTO meeting_plans (
                    event_uid, meeting_category, should_skip, skip_reason,
                    recommended_prep_offset_days, prep_summary, prep_items_json,
                    talking_points_json, priority, estimated_prep_minutes, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(event_uid) DO UPDATE SET
                    meeting_category = excluded.meeting_category,
                    should_skip = excluded.should_skip,
                    skip_reason = excluded.skip_reason,
                    recommended_prep_offset_days = excluded.recommended_prep_offset_days,
                    prep_summary = excluded.prep_summary,
                    prep_items_json = excluded.prep_items_json,
                    talking_points_json = excluded.talking_points_json,
                    priority = excluded.priority,
                    estimated_prep_minutes = excluded.estimated_prep_minutes,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        plan.event_uid,
                        plan.meeting_category,
                        int(plan.should_skip),
                        plan.skip_reason,
                        plan.recommended_prep_offset_days,
                        plan.prep_summary,
                        json.dumps(plan.prep_items),
                        json.dumps(plan.talking_points),
                        plan.priority,
                        plan.estimated_prep_minutes,
                        now,
                    )
                    for plan in plans
                ],
            )

    def get_meeting_plans(self) -> dict[str, GeneratedMeetingPlan]:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM meeting_plans").fetchall()
        plans: dict[str, GeneratedMeetingPlan] = {}
        for r in rows:
            plan = GeneratedMeetingPlan(
                event_uid=r["event_uid"],
                meeting_category=r["meeting_category"],
                should_skip=bool(r["should_skip"]),
                skip_reason=r["skip_reason"],
                recommended_prep_offset_days=r["recommended_prep_offset_days"],
                prep_summary=r["prep_summary"],
                prep_items=json.loads(r["prep_items_json"]),
                talking_points=json.loads(r["talking_points_json"]),
                priority=r["priority"],
                estimated_prep_minutes=r["estimated_prep_minutes"],
            )
            plans[plan.event_uid] = plan
        return plans

    # ------------------------------------------------------------------
    # Prep Tasks
    # ------------------------------------------------------------------
    def upsert_tasks(self, tasks: list[PrepTask], preserve_state: bool = True) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            existing_states: dict[str, tuple[int, int]] = {}
            if preserve_state:
                for row in conn.execute("SELECT id, is_completed, is_pinned FROM prep_tasks"):
                    existing_states[row["id"]] = (row["is_completed"], row["is_pinned"])

            conn.executemany(
                """
                INSERT INTO prep_tasks (
                    id, event_uid, task_type, title, details, due_date, due_time_label,
                    priority, estimated_minutes, is_completed, is_pinned,
                    meeting_category, meeting_url, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    event_uid = excluded.event_uid,
                    task_type = excluded.task_type,
                    title = excluded.title,
                    details = excluded.details,
                    due_date = excluded.due_date,
                    due_time_label = excluded.due_time_label,
                    priority = excluded.priority,
                    estimated_minutes = excluded.estimated_minutes,
                    is_completed = excluded.is_completed,
                    is_pinned = excluded.is_pinned,
                    meeting_category = excluded.meeting_category,
                    meeting_url = excluded.meeting_url,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        t.id,
                        t.event_uid,
                        t.task_type,
                        t.title,
                        t.details,
                        t.due_date.isoformat(),
                        t.due_time_label,
                        t.priority,
                        t.estimated_minutes,
                        existing_states[t.id][0]
                        if t.id in existing_states
                        else int(t.is_completed),
                        existing_states[t.id][1] if t.id in existing_states else int(t.is_pinned),
                        t.meeting_category,
                        t.meeting_url,
                        now,
                    )
                    for t in tasks
                ],
            )

    def sync_rescheduled_tasks(self, new_tasks: list[PrepTask]) -> list[PrepTask]:
        """Replace uncompleted tasks with freshly scheduled tasks while keeping completed ones."""
        now = _utc_now_iso()
        with self._connect() as conn:
            existing_rows = conn.execute("SELECT * FROM prep_tasks").fetchall()
            completed_ids = {r["id"] for r in existing_rows if r["is_completed"]}
            pinned_ids = {r["id"] for r in existing_rows if r["is_pinned"]}

            # Remove all uncompleted tasks so toggled-off prep/meeting tasks disappear cleanly
            conn.execute("DELETE FROM prep_tasks WHERE is_completed = 0")

            for task in new_tasks:
                if task.id in completed_ids:
                    # Leave completed tasks untouched
                    continue
                is_pinned = 1 if task.id in pinned_ids else int(task.is_pinned)
                conn.execute(
                    """
                    INSERT OR REPLACE INTO prep_tasks (
                        id, event_uid, task_type, title, details, due_date, due_time_label,
                        priority, estimated_minutes, is_completed, is_pinned,
                        meeting_category, meeting_url, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        task.id,
                        task.event_uid,
                        task.task_type,
                        task.title,
                        task.details,
                        task.due_date.isoformat(),
                        task.due_time_label,
                        task.priority,
                        task.estimated_minutes,
                        0,
                        is_pinned,
                        task.meeting_category,
                        task.meeting_url,
                        now,
                    ),
                )
        return self.get_tasks()

    def get_tasks(self) -> list[PrepTask]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM prep_tasks
                ORDER BY
                    due_date ASC,
                    is_pinned DESC,
                    CASE task_type WHEN 'prep' THEN 0 WHEN 'meeting' THEN 1 ELSE 2 END ASC,
                    CASE priority WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END ASC,
                    due_time_label ASC
                """
            ).fetchall()
        return [self._row_to_task(r) for r in rows]

    def get_task(self, task_id: str) -> PrepTask | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM prep_tasks WHERE id = ?", (task_id,)).fetchone()
        return self._row_to_task(row) if row else None

    def toggle_task(self, task_id: str) -> PrepTask | None:
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT is_completed FROM prep_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if not row:
                return None
            new_state = 0 if row["is_completed"] else 1
            conn.execute(
                "UPDATE prep_tasks SET is_completed = ?, updated_at = ? WHERE id = ?",
                (new_state, now, task_id),
            )
        return self.get_task(task_id)

    def toggle_pin(self, task_id: str) -> PrepTask | None:
        now = _utc_now_iso()
        with self._connect() as conn:
            row = conn.execute(
                "SELECT is_pinned FROM prep_tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if not row:
                return None
            new_state = 0 if row["is_pinned"] else 1
            conn.execute(
                "UPDATE prep_tasks SET is_pinned = ?, updated_at = ? WHERE id = ?",
                (new_state, now, task_id),
            )
        return self.get_task(task_id)

    @staticmethod
    def _row_to_task(row: sqlite3.Row) -> PrepTask:
        return PrepTask(
            id=row["id"],
            event_uid=row["event_uid"],
            task_type=row["task_type"],
            title=row["title"],
            details=row["details"],
            due_date=date.fromisoformat(row["due_date"]),
            due_time_label=row["due_time_label"],
            priority=row["priority"],
            estimated_minutes=row["estimated_minutes"],
            is_completed=bool(row["is_completed"]),
            is_pinned=bool(row["is_pinned"]),
            meeting_category=row["meeting_category"],
            meeting_url=row["meeting_url"],
        )

    # ------------------------------------------------------------------
    # Preferences
    # ------------------------------------------------------------------
    def get_preferences(
        self,
        default_offset_days: int = 1,
        default_skip_weekend: bool = True,
    ) -> UserPreferences:
        with self._connect() as conn:
            row = conn.execute("SELECT prefs_json FROM preferences WHERE id = 1").fetchone()
        if not row:
            return UserPreferences(
                global_prep_offset_days=default_offset_days,
                skip_weekend_prep=default_skip_weekend,
            )
        return UserPreferences.model_validate_json(row["prefs_json"])

    def save_preferences(self, prefs: UserPreferences) -> UserPreferences:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO preferences (id, prefs_json, updated_at)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    prefs_json = excluded.prefs_json,
                    updated_at = excluded.updated_at
                """,
                (prefs.model_dump_json(), now),
            )
        return prefs

    # ------------------------------------------------------------------
    # Daily Briefs
    # ------------------------------------------------------------------
    def save_brief(self, brief_date: date, content: str, provider: str, model: str) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO daily_briefs (brief_date, content, provider, model, created_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(brief_date) DO UPDATE SET
                    content = excluded.content,
                    provider = excluded.provider,
                    model = excluded.model,
                    created_at = excluded.created_at
                """,
                (brief_date.isoformat(), content, provider, model, now),
            )

    def get_brief(self, brief_date: date) -> dict[str, str] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM daily_briefs WHERE brief_date = ?", (brief_date.isoformat(),)
            ).fetchone()
        if not row:
            return None
        return {
            "brief_date": row["brief_date"],
            "content": row["content"],
            "provider": row["provider"],
            "model": row["model"],
            "created_at": row["created_at"],
        }

    # ------------------------------------------------------------------
    # Background Sync Config & State
    # ------------------------------------------------------------------
    def get_sync_config(
        self,
        *,
        default_feed_url: str = "",
        default_auto_sync: bool = False,
        default_interval_minutes: int = 15,
    ) -> SyncConfig:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM sync_config WHERE id = 1").fetchone()
        if not row:
            url = default_feed_url.strip()
            return SyncConfig(
                feed_url=url,
                auto_sync_enabled=bool(default_auto_sync or url),
                sync_interval_minutes=max(1, min(1440, default_interval_minutes)),
            )
        return SyncConfig(
            feed_url=row["feed_url"],
            auto_sync_enabled=bool(row["auto_sync_enabled"]),
            sync_interval_minutes=row["sync_interval_minutes"],
        )

    def save_sync_config(self, config: SyncConfig) -> SyncConfig:
        now = _utc_now_iso()
        with self._connect() as conn:
            prev = conn.execute("SELECT feed_url FROM sync_config WHERE id = 1").fetchone()
            conn.execute(
                """
                INSERT INTO sync_config (
                    id, feed_url, auto_sync_enabled, sync_interval_minutes, updated_at
                ) VALUES (1, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    feed_url = excluded.feed_url,
                    auto_sync_enabled = excluded.auto_sync_enabled,
                    sync_interval_minutes = excluded.sync_interval_minutes,
                    updated_at = excluded.updated_at
                """,
                (
                    config.feed_url.strip(),
                    int(config.auto_sync_enabled),
                    config.sync_interval_minutes,
                    now,
                ),
            )
            # Reset HTTP ETag/Last-Modified cache whenever the feed URL changes
            if not prev or prev["feed_url"].strip() != config.feed_url.strip():
                conn.execute(
                    "UPDATE sync_state SET etag = NULL, last_modified = NULL WHERE id = 1"
                )
        return config

    def get_sync_state(self) -> dict[str, object]:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM sync_state WHERE id = 1").fetchone()
        if not row:
            return {
                "status": "idle",
                "last_sync_at": None,
                "last_summary": "",
                "last_error": None,
                "etag": None,
                "last_modified": None,
                "counts": {},
            }
        return {
            "status": row["status"],
            "last_sync_at": row["last_sync_at"],
            "last_summary": row["last_summary"],
            "last_error": row["last_error"],
            "etag": row["etag"],
            "last_modified": row["last_modified"],
            "counts": json.loads(row["counts_json"] or "{}"),
        }

    def save_sync_state(
        self,
        *,
        status: str,
        last_sync_at: str | None = None,
        last_summary: str = "",
        last_error: str | None = None,
        etag: str | None = None,
        last_modified: str | None = None,
        counts: dict[str, int] | None = None,
    ) -> None:
        now = _utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO sync_state (
                    id, status, last_sync_at, last_summary, last_error,
                    etag, last_modified, counts_json, updated_at
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status = excluded.status,
                    last_sync_at = COALESCE(excluded.last_sync_at, sync_state.last_sync_at),
                    last_summary = excluded.last_summary,
                    last_error = excluded.last_error,
                    etag = COALESCE(excluded.etag, sync_state.etag),
                    last_modified = COALESCE(excluded.last_modified, sync_state.last_modified),
                    counts_json = excluded.counts_json,
                    updated_at = excluded.updated_at
                """,
                (
                    status,
                    last_sync_at,
                    last_summary,
                    last_error,
                    etag,
                    last_modified,
                    json.dumps(counts or {}),
                    now,
                ),
            )

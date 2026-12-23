"""Unit tests for SQLite persistence round-trips (events, plans, tasks, toggles, preferences)."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from app.db import Database
from app.schemas import (
    ChecklistItem,
    GeneratedMeetingPlan,
    PrepTask,
    RawCalendarEvent,
    UserPreferences,
)

TZ = ZoneInfo("Africa/Johannesburg")


def test_sqlite_roundtrip_events_plans_tasks_and_toggles(tmp_path: Path) -> None:
    db = Database(tmp_path / "calprep_test.db")
    assert db.health_check() is True

    ev = RawCalendarEvent(
        uid="evt-db-1",
        title="Product Strategy Review",
        start_dt=datetime(2026, 6, 11, 14, 0, tzinfo=TZ),
        end_dt=datetime(2026, 6, 11, 15, 0, tzinfo=TZ),
        description="Review Q3 roadmap priorities.",
        location="Microsoft Teams",
        organizer="pm@company.com",
        attendees=["pm@company.com", "eng@company.com"],
        meeting_url="https://teams.microsoft.com/l/meetup-join/strategy",
    )
    db.upsert_events([ev])
    stored_events = db.get_events()
    assert len(stored_events) == 1
    assert stored_events[0].uid == "evt-db-1"
    assert stored_events[0].attendees == ["pm@company.com", "eng@company.com"]

    plan = GeneratedMeetingPlan(
        event_uid="evt-db-1",
        meeting_category="workshop_demo",
        should_skip=False,
        recommended_prep_offset_days=2,
        prep_summary="Prepare Q3 roadmap slides.",
        prep_items=["Collect feature telemetry", "Outline Q3 trade-offs"],
        talking_points=["Resource allocation for Q3"],
        priority="high",
        estimated_prep_minutes=30,
    )
    db.upsert_meeting_plans([plan])
    plans = db.get_meeting_plans()
    assert "evt-db-1" in plans
    assert plans["evt-db-1"].prep_items == ["Collect feature telemetry", "Outline Q3 trade-offs"]

    task = PrepTask(
        id="prep::evt-db-1",
        event_uid="evt-db-1",
        task_type="prep",
        title="Prep: Product Strategy Review",
        details="Prepare Q3 roadmap slides.",
        due_date=date(2026, 6, 9),
        due_time_label="Prep for Thu 11 Jun · 14:00",
        priority="high",
        estimated_minutes=30,
        meeting_category="workshop_demo",
        meeting_url=ev.meeting_url,
    )
    db.upsert_tasks([task])

    fetched = db.get_task("prep::evt-db-1")
    assert fetched is not None
    assert fetched.is_completed is False
    assert fetched.is_pinned is False

    # Toggle completion on & off
    toggled = db.toggle_task("prep::evt-db-1")
    assert toggled is not None and toggled.is_completed is True

    # Re-upserting task preserves completed state
    db.upsert_tasks([task], preserve_state=True)
    assert db.get_task("prep::evt-db-1").is_completed is True  # type: ignore[union-attr]

    # Toggle pin
    pinned = db.toggle_pin("prep::evt-db-1")
    assert pinned is not None and pinned.is_pinned is True

    # Toggle completion back to False
    toggled_back = db.toggle_task("prep::evt-db-1")
    assert toggled_back is not None and toggled_back.is_completed is False


def test_preferences_and_brief_persistence(tmp_path: Path) -> None:
    db = Database(tmp_path / "prefs_test.db")

    defaults = db.get_preferences(default_offset_days=1, default_skip_weekend=True)
    assert defaults.global_prep_offset_days == 1
    assert defaults.skip_weekend_prep is True

    updated = UserPreferences(
        global_prep_offset_days=2,
        category_offsets={"client_meeting": 3, "standup_sync": 0},
        include_meeting_day_task=False,
        skip_weekend_prep=False,
        hide_solo_blocks=True,
        days_ahead=10,
    )
    db.save_preferences(updated)

    loaded = db.get_preferences()
    assert loaded == updated

    brief_day = date(2026, 6, 10)
    db.save_brief(brief_day, "Line 1\nLine 2\nLine 3", provider="spark", model="ornith-1.5-35b")
    saved_brief = db.get_brief(brief_day)
    assert saved_brief is not None
    assert saved_brief["model"] == "ornith-1.5-35b"
    assert "Line 2" in saved_brief["content"]


def test_subtask_checklist_persistence_and_auto_complete(tmp_path: Path) -> None:
    db = Database(tmp_path / "subtasks.db")
    ev = RawCalendarEvent(
        uid="evt-sub-1",
        title="Client Steering Committee",
        start_dt=datetime(2026, 6, 12, 10, 0, tzinfo=TZ),
        end_dt=datetime(2026, 6, 12, 11, 0, tzinfo=TZ),
    )
    db.upsert_events([ev])

    task = PrepTask(
        id="prep::evt-sub-1",
        event_uid="evt-sub-1",
        task_type="prep",
        title="Prep: Client Steering Committee",
        details="Prepare Q3 numbers.",
        due_date=date(2026, 6, 11),
        due_time_label="Prep for tomorrow · 10:00",
        priority="high",
        estimated_minutes=25,
        checklist_items=[
            ChecklistItem(text="Check Q3 burn rate"),
            ChecklistItem(text="Draft risk slide"),
        ],
        talking_points=["Confirm pilot sign-off"],
    )
    db.upsert_tasks([task])

    # Toggle first sub-item -> task still incomplete
    after_one = db.toggle_subtask("prep::evt-sub-1", 0)
    assert after_one is not None
    assert after_one.checklist_items[0].done is True
    assert after_one.checklist_items[1].done is False
    assert after_one.is_completed is False

    # Rescheduling preserves checked sub-item state!
    moved = task.model_copy(update={"due_date": date(2026, 6, 10)})
    db.sync_rescheduled_tasks([moved])
    after_move = db.get_task("prep::evt-sub-1")
    assert after_move is not None
    assert after_move.due_date == date(2026, 6, 10)
    assert after_move.checklist_items[0].done is True
    assert after_move.checklist_items[1].done is False

    # Toggle second sub-item -> all done auto-completes parent task
    after_two = db.toggle_subtask("prep::evt-sub-1", 1)
    assert after_two is not None
    assert after_two.is_completed is True

    # Uncheck first sub-item -> parent task becomes incomplete again
    after_uncheck = db.toggle_subtask("prep::evt-sub-1", 0)
    assert after_uncheck is not None
    assert after_uncheck.is_completed is False
    assert after_uncheck.checklist_items[0].done is False
    assert after_uncheck.checklist_items[1].done is True


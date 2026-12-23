"""Tests for deterministic prep scheduling, weekend shift, and LLM-free preference rescheduling."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.exporter import export_tasks_to_ics, export_tasks_to_markdown
from app.main import create_app
from app.planner import (
    build_tasks_for_event,
    compute_prep_due_date,
    group_tasks_by_bucket,
    reschedule_all_tasks,
)
from app.schemas import GeneratedMeetingPlan, RawCalendarEvent, UserPreferences

TZ = ZoneInfo("Africa/Johannesburg")


def _sample_event(uid: str, title: str, event_date: date, hour: int = 10) -> RawCalendarEvent:
    return RawCalendarEvent(
        uid=uid,
        title=title,
        start_dt=datetime(event_date.year, event_date.month, event_date.day, hour, 0, tzinfo=TZ),
        end_dt=datetime(event_date.year, event_date.month, event_date.day, hour + 1, 0, tzinfo=TZ),
        attendees=["alice@client.com", "me@company.com"],
        meeting_url="https://teams.microsoft.com/l/meetup-join/test",
    )


def _sample_plan(uid: str, category: str = "client_meeting") -> GeneratedMeetingPlan:
    return GeneratedMeetingPlan(
        event_uid=uid,
        meeting_category=category,  # type: ignore[arg-type]
        should_skip=False,
        recommended_prep_offset_days=1,
        prep_summary="Review milestones and risk register.",
        prep_items=["Check Q3 burn rate", "Prepare executive risk slide"],
        talking_points=["Confirm sign-off timeline"],
        priority="high",
        estimated_prep_minutes=25,
    )


def test_weekend_to_friday_shift() -> None:
    # 2026-06-08 is a Monday
    monday = date(2026, 6, 8)
    assert monday.weekday() == 0

    # 1 day before Monday is Sunday -> shifts to Friday 2026-06-05
    assert compute_prep_due_date(monday, offset_days=1, skip_weekend_prep=True) == date(2026, 6, 5)

    # 2 days before Monday is Saturday -> shifts to Friday 2026-06-05
    assert compute_prep_due_date(monday, offset_days=2, skip_weekend_prep=True) == date(2026, 6, 5)

    # With skip_weekend_prep=False, stays on Sunday
    assert compute_prep_due_date(monday, offset_days=1, skip_weekend_prep=False) == date(2026, 6, 7)

    # Same morning (offset=0) on a weekday stays on Monday
    assert compute_prep_due_date(monday, offset_days=0, skip_weekend_prep=True) == monday


def test_category_offset_overrides_and_disable() -> None:
    wednesday = date(2026, 6, 10)
    client_ev = _sample_event("evt-client", "Apex SteerCo", wednesday)
    standup_ev = _sample_event("evt-standup", "Daily Standup", wednesday, hour=9)

    client_plan = _sample_plan("evt-client", category="client_meeting")
    standup_plan = _sample_plan("evt-standup", category="standup_sync")

    prefs = UserPreferences(
        global_prep_offset_days=1,
        category_offsets={"client_meeting": 2, "standup_sync": -1},
        include_meeting_day_task=True,
        skip_weekend_prep=True,
    )

    client_tasks = build_tasks_for_event(client_ev, client_plan, prefs)
    standup_tasks = build_tasks_for_event(standup_ev, standup_plan, prefs)

    # Client meeting gets prep 2 days early (Monday June 8) + meeting task on Wednesday
    assert len(client_tasks) == 2
    prep_task = next(t for t in client_tasks if t.task_type == "prep")
    meeting_task = next(t for t in client_tasks if t.task_type == "meeting")
    assert prep_task.due_date == date(2026, 6, 8)
    assert meeting_task.due_date == wednesday

    # Standup has offset -1 (disabled prep), so only the meeting-day task is created
    assert len(standup_tasks) == 1
    assert standup_tasks[0].task_type == "meeting"
    assert standup_tasks[0].due_date == wednesday


def test_reschedule_on_preference_change_without_llm(tmp_path: Path) -> None:
    db = Database(tmp_path / "test.db")
    cfg = Settings(
        DATABASE_PATH=tmp_path / "test.db",
        LLM_API_KEY="ej_test_key",
        LLM_PROVIDER="spark",
    )

    # Mock LLM client that must NOT be called during PUT /api/preferences
    mock_llm = AsyncMock()
    mock_llm.complete_structured.side_effect = AssertionError(
        "LLM must not be called on reschedule"
    )

    monday = date(2026, 6, 8)
    ev = _sample_event("evt-mon", "Monday Client Review", monday)
    plan = _sample_plan("evt-mon", category="client_meeting")

    initial_prefs = UserPreferences(global_prep_offset_days=1, skip_weekend_prep=True)
    initial_tasks = reschedule_all_tasks([ev], {ev.uid: plan}, initial_prefs)

    db.upsert_events([ev])
    db.upsert_meeting_plans([plan])
    db.upsert_tasks(initial_tasks)

    # Mark meeting task completed to verify completed state survives preference updates
    db.toggle_task("meeting::evt-mon")

    app = create_app(settings=cfg, db=db, llm_client=mock_llm)
    client = TestClient(app)

    # Change preferences: disable weekend shift and move client_meeting to 2 days ahead (Saturday)
    res = client.put(
        "/api/preferences",
        json={
            "global_prep_offset_days": 1,
            "category_offsets": {"client_meeting": 2},
            "include_meeting_day_task": True,
            "skip_weekend_prep": False,
            "hide_solo_blocks": True,
            "days_ahead": 7,
        },
    )
    assert res.status_code == 200
    assert mock_llm.complete_structured.call_count == 0

    tasks_after = {t.id: t for t in db.get_tasks()}
    # Prep task shifted from Friday June 5 -> Saturday June 6 (Monday - 2 days, no weekend shift)
    assert tasks_after["prep::evt-mon"].due_date == date(2026, 6, 6)
    assert tasks_after["prep::evt-mon"].is_completed is False
    # Completed meeting task stayed completed
    assert tasks_after["meeting::evt-mon"].is_completed is True


def test_task_grouping_and_exporters() -> None:
    today = date(2026, 6, 10)
    ev_today = _sample_event("evt-1", "Architecture Review", today)
    plan = _sample_plan("evt-1", category="technical_review")
    prefs = UserPreferences(global_prep_offset_days=1, include_meeting_day_task=True)

    tasks = build_tasks_for_event(ev_today, plan, prefs)
    groups = group_tasks_by_bucket(tasks, today=today)
    # Prep for today's meeting was due yesterday -> overdue; meeting is today
    assert len(groups.overdue) == 1
    assert len(groups.today) == 1

    md = export_tasks_to_markdown(tasks, today=today)
    assert "# Calendar-to-Prep Plan" in md
    assert "Prep: Architecture Review" in md
    assert "Architecture Review" in md

    ics_out = export_tasks_to_ics(tasks)
    assert "BEGIN:VCALENDAR" in ics_out
    assert "BEGIN:VALARM" in ics_out
    assert "[Prep] Architecture Review" in ics_out


def test_fastapi_demo_import_toggle_brief_and_exports(tmp_path: Path) -> None:
    db = Database(tmp_path / "api_smoke.db")
    cfg = Settings(_env_file=None, DATABASE_PATH=tmp_path / "api_smoke.db")
    app = create_app(settings=cfg, db=db)
    client = TestClient(app)

    # Index HTML serves cleanly
    idx = client.get("/")
    assert idx.status_code == 200
    assert "Calendar-to-Prep" in idx.text

    # State shows Spark focal badge
    state0 = client.get("/api/state")
    assert state0.status_code == 200
    assert state0.json()["provider"]["badge"] == "Spark · ornith-1.5-35b"

    # Import demo week
    demo = client.post("/api/import/demo")
    assert demo.status_code == 200
    demo_data = demo.json()
    assert demo_data["imported_events"] >= 6
    assert demo_data["filtered_noise_events"] == 1
    assert demo_data["generated_tasks"] > 0

    # Toggle a subtask inside a prep card via REST endpoint
    prep_task = next(t for t in db.get_tasks() if t.task_type == "prep" and t.checklist_items)
    sub_res = client.post(f"/api/tasks/{prep_task.id}/subtasks/0/toggle")
    assert sub_res.status_code == 200
    assert sub_res.json()["checklist_items"][0]["done"] is True

    # Toggle a task (including recurring UID containing :: and @)
    tasks = db.get_tasks()
    target_id = tasks[0].id
    toggled = client.post(f"/api/tasks/{target_id}/toggle")
    assert toggled.status_code == 200
    assert toggled.json()["is_completed"] is True

    # Generate daily brief
    brief = client.post("/api/brief", json={})
    assert brief.status_code == 200
    assert len(brief.json()["brief"].splitlines()) == 3

    # Export Markdown & ICS
    md = client.get("/api/export/markdown")
    assert md.status_code == 200
    assert "# Calendar-to-Prep Plan" in md.text

    ics = client.get("/api/export/ics")
    assert ics.status_code == 200
    assert "BEGIN:VCALENDAR" in ics.text


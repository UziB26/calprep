"""Tests for incremental private-calendar sync, ETag caching, and background monitoring."""

from __future__ import annotations

import asyncio
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.llm_client import LLMResponse
from app.main import create_app
from app.schemas import GeneratedMeetingPlan, SyncConfig
from app.sync_engine import (
    CalendarMonitor,
    CalendarSyncEngine,
    mask_feed_url,
    normalize_feed_url,
)


def _build_ics(events_blocks: list[str]) -> str:
    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//Microsoft Corporation//Outlook 16.0 MIMEDIR//EN",
            *events_blocks,
            "END:VCALENDAR",
        ]
    )


def _vevent(
    *,
    uid: str,
    start_utc: str,
    end_utc: str,
    summary: str,
    description: str = "",
    attendees: list[str] | None = None,
) -> str:
    lines = [
        "BEGIN:VEVENT",
        f"UID:{uid}",
        f"DTSTART:{start_utc}",
        f"DTEND:{end_utc}",
        f"SUMMARY:{summary}",
        f"DESCRIPTION:{description}",
        "LOCATION:Microsoft Teams",
        "ORGANIZER:mailto:lead@company.co.za",
    ]
    for att in attendees or []:
        lines.append(f"ATTENDEE;PARTSTAT=ACCEPTED:mailto:{att}")
    lines.append("END:VEVENT")
    return "\r\n".join(lines)


def _fake_llm_client() -> AsyncMock:
    mock_llm = AsyncMock()

    async def _complete_structured(
        messages, *, response_model, json_template, stage, trace_id=None
    ):
        user_msg = messages[-1]["content"]
        # Extract event_uid from JSON payload in prompt
        uid = "unknown"
        for line in user_msg.splitlines():
            if '"event_uid"' in line:
                uid = line.split(":", 1)[1].strip().strip('",')
                break
        plan = GeneratedMeetingPlan(
            event_uid=uid,
            meeting_category="client_meeting",
            should_skip=False,
            recommended_prep_offset_days=1,
            prep_summary=f"Spark plan for {uid}",
            prep_items=[f"Review notes for {uid}", "Prepare key questions"],
            talking_points=["Confirm next steps"],
            priority="high",
            estimated_prep_minutes=20,
        )
        return plan, LLMResponse(content="{}")

    mock_llm.complete_structured.side_effect = _complete_structured
    return mock_llm


def test_url_normalization_and_masking() -> None:
    outlook_webcal = (
        "webcal://outlook.office365.com/owa/calendar/"
        "a1b2c3d4e5f6g7h8i9j0k1l2m3n4o5p6@company.com/"
        "9876543210abcdef9876543210abcdef/reachcalendar.ics"
    )
    normalized = normalize_feed_url(outlook_webcal)
    assert normalized.startswith("https://outlook.office365.com/")

    masked = mask_feed_url(outlook_webcal)
    assert "a1b2c3d4e5f6g7h8" not in masked
    assert "9876543210abcdef" not in masked
    assert masked.endswith("/reachcalendar.ics")
    assert "••••" in masked

    google_private = (
        "https://calendar.google.com/calendar/ical/user%40gmail.com/"
        "private-supersecrettoken12345/basic.ics"
    )
    assert "supersecrettoken" not in mask_feed_url(google_private)
    assert "private-••••" in mask_feed_url(google_private)

    with pytest.raises(ValueError):
        normalize_feed_url("ftp://example.com/cal.ics")


@pytest.mark.asyncio
async def test_incremental_private_outlook_calendar_lifecycle(tmp_path: Path) -> None:
    """Simulate a real private Outlook ICS feed evolving across 4 sync ticks."""
    db = Database(tmp_path / "sync_lifecycle.db")
    cfg = Settings(
        _env_file=None,
        DATABASE_PATH=tmp_path / "sync_lifecycle.db",
        SPARK_API_KEY="ej_test_sync",
    )
    mock_llm = _fake_llm_client()
    ref_today = date(2026, 6, 8)  # Monday June 8, 2026

    # State of our simulated Outlook private calendar HTTP endpoint
    server_state = {"etag": '"v1"', "body": ""}

    def _handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("if-none-match") == server_state["etag"]:
            return httpx.Response(304, headers={"ETag": server_state["etag"]})
        return httpx.Response(
            200,
            text=server_state["body"],
            headers={"ETag": server_state["etag"], "Content-Type": "text/calendar"},
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(_handler))
    outlook_url = (
        "https://outlook.office365.com/owa/calendar/"
        "secret1234567890123456/reachcalendar.ics"
    )
    db.save_sync_config(
        SyncConfig(feed_url=outlook_url, auto_sync_enabled=True, sync_interval_minutes=15)
    )

    engine = CalendarSyncEngine(
        settings=cfg,
        db=db,
        llm_client=mock_llm,
        http_client=http_client,
    )

    try:
        # ------------------------------------------------------------------
        # Tick 1: Initial Outlook private calendar (2 real meetings + 1 Lunch)
        # ------------------------------------------------------------------
        server_state["body"] = _build_ics(
            [
                _vevent(
                    uid="outlook-steerco",
                    start_utc="20260610T080000Z",  # Wed June 10 10:00 SAST
                    end_utc="20260610T090000Z",
                    summary="Apex SteerCo",
                    description="Review Q3 delivery milestones",
                    attendees=["client@apex.co.za"],
                ),
                _vevent(
                    uid="outlook-arch",
                    start_utc="20260611T110000Z",  # Thu June 11 13:00 SAST
                    end_utc="20260611T120000Z",
                    summary="Architecture Review",
                    description="RFC-042 latency discussion",
                    attendees=["eng@company.co.za"],
                ),
                _vevent(
                    uid="outlook-lunch",
                    start_utc="20260610T103000Z",
                    end_utc="20260610T113000Z",
                    summary="Lunch Break",
                ),
            ]
        )

        res1 = await engine.sync_once(reference_date=ref_today)
        assert res1.status == "ok"
        assert res1.added == 3
        assert res1.filtered_noise == 1
        assert res1.llm_calls == 2  # Lunch skipped!
        assert mock_llm.complete_structured.call_count == 2

        # Mark Arch Review prep completed so we can verify it survives future syncs
        db.toggle_task("prep::outlook-arch")

        # ------------------------------------------------------------------
        # Tick 2: Calendar unchanged -> HTTP 304 Not Modified -> 0 LLM calls
        # ------------------------------------------------------------------
        res2 = await engine.sync_once(reference_date=ref_today)
        assert res2.status == "not_modified"
        assert res2.llm_calls == 0
        assert mock_llm.complete_structured.call_count == 2

        # ------------------------------------------------------------------
        # Tick 3: SteerCo moved to Monday June 15 -> 0 LLM calls, Friday shift!
        # ------------------------------------------------------------------
        server_state["etag"] = '"v2"'
        server_state["body"] = _build_ics(
            [
                _vevent(
                    uid="outlook-steerco",
                    start_utc="20260615T080000Z",  # Mon June 15 -> 1d prep shifts to Fri June 12
                    end_utc="20260615T090000Z",
                    summary="Apex SteerCo",
                    description="Review Q3 delivery milestones",
                    attendees=["client@apex.co.za"],
                ),
                _vevent(
                    uid="outlook-arch",
                    start_utc="20260611T110000Z",
                    end_utc="20260611T120000Z",
                    summary="Architecture Review",
                    description="RFC-042 latency discussion",
                    attendees=["eng@company.co.za"],
                ),
                _vevent(
                    uid="outlook-lunch",
                    start_utc="20260610T103000Z",
                    end_utc="20260610T113000Z",
                    summary="Lunch Break",
                ),
            ]
        )

        res3 = await engine.sync_once(reference_date=ref_today)
        assert res3.status == "ok"
        assert res3.rescheduled == 1
        assert res3.added == 0
        assert res3.updated == 0
        assert res3.llm_calls == 0
        assert mock_llm.complete_structured.call_count == 2  # Still 2 total!

        steerco_prep = db.get_task("prep::outlook-steerco")
        assert steerco_prep is not None
        assert steerco_prep.due_date == date(2026, 6, 12)  # Shifted from Sun June 14 -> Fri June 12
        # Completed state on Arch Review survived
        arch_prep = db.get_task("prep::outlook-arch")
        assert arch_prep is not None and arch_prep.is_completed is True

        # ------------------------------------------------------------------
        # Tick 4: SteerCo cancelled, Arch Review agenda updated, New Demo added
        # ------------------------------------------------------------------
        server_state["etag"] = '"v3"'
        server_state["body"] = _build_ics(
            [
                _vevent(
                    uid="outlook-arch",
                    start_utc="20260611T110000Z",
                    end_utc="20260611T120000Z",
                    summary="Architecture Review",
                    description="UPDATED: Include failover drill & Redis cluster sizing",
                    attendees=["eng@company.co.za", "sre@company.co.za"],
                ),
                _vevent(
                    uid="outlook-new-demo",
                    start_utc="20260612T090000Z",
                    end_utc="20260612T100000Z",
                    summary="Spark Pilot Live Demo",
                    description="Walk stakeholders through live prep workflow",
                    attendees=["sponsor@apex.co.za"],
                ),
            ]
        )

        res4 = await engine.sync_once(reference_date=ref_today)
        assert res4.status == "ok"
        assert res4.added == 1
        assert res4.updated == 1
        assert res4.removed == 2  # SteerCo + Lunch removed
        assert res4.llm_calls == 2
        assert mock_llm.complete_structured.call_count == 4  # +2 only!

        assert db.get_event("outlook-steerco") is None
        assert db.get_task("prep::outlook-steerco") is None
        assert db.get_task("prep::outlook-new-demo") is not None
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_background_monitor_watches_private_calendar(tmp_path: Path) -> None:
    """Verify CalendarMonitor automatically polls a private calendar and picks up new meetings."""
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    tz = ZoneInfo("Africa/Johannesburg")
    tomorrow = datetime.now(tz).date() + timedelta(days=1)
    start_utc = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 8, 0, tzinfo=tz).astimezone(
        ZoneInfo("UTC")
    )
    end_utc = start_utc + timedelta(hours=1)
    s_fmt = start_utc.strftime("%Y%m%dT%H%M%SZ")
    e_fmt = end_utc.strftime("%Y%m%dT%H%M%SZ")

    private_ics = tmp_path / "private_outlook.ics"
    private_ics.write_text(
        _build_ics(
            [
                _vevent(
                    uid="bg-evt-1",
                    start_utc=s_fmt,
                    end_utc=e_fmt,
                    summary="Initial Private Meeting",
                    attendees=["colleague@company.co.za"],
                )
            ]
        ),
        encoding="utf-8",
    )

    db = Database(tmp_path / "monitor.db")
    cfg = Settings(_env_file=None, DATABASE_PATH=tmp_path / "monitor.db")
    db.save_sync_config(
        SyncConfig(
            feed_url=private_ics.as_uri(),
            auto_sync_enabled=True,
            sync_interval_minutes=1,
        )
    )

    engine = CalendarSyncEngine(settings=cfg, db=db)
    monitor = CalendarMonitor(engine, interval_seconds_override=0.05)

    monitor.start()
    try:
        # Wait for first automatic background sync
        for _ in range(30):
            if db.get_task("prep::bg-evt-1") is not None:
                break
            await asyncio.sleep(0.03)
        assert db.get_task("prep::bg-evt-1") is not None

        # Simulate a new meeting landing in the user's private Outlook calendar
        private_ics.write_text(
            _build_ics(
                [
                    _vevent(
                        uid="bg-evt-1",
                        start_utc=s_fmt,
                        end_utc=e_fmt,
                        summary="Initial Private Meeting",
                        attendees=["colleague@company.co.za"],
                    ),
                    _vevent(
                        uid="bg-evt-2",
                        start_utc=s_fmt,
                        end_utc=e_fmt,
                        summary="Urgent Client Follow-up",
                        attendees=["client@bank.co.za"],
                    ),
                ]
            ),
            encoding="utf-8",
        )

        # Background agent should automatically pick up bg-evt-2 without manual intervention
        for _ in range(30):
            if db.get_task("prep::bg-evt-2") is not None:
                break
            await asyncio.sleep(0.03)
        assert db.get_task("prep::bg-evt-2") is not None
    finally:
        await monitor.stop()


def test_fastapi_sync_config_and_sync_now_endpoints(tmp_path: Path) -> None:
    from app.calendar_ingest import generate_demo_week_ics

    private_ics = tmp_path / "my_private_outlook.ics"
    private_ics.write_text(generate_demo_week_ics(), encoding="utf-8")

    db = Database(tmp_path / "api_sync.db")
    cfg = Settings(_env_file=None, DATABASE_PATH=tmp_path / "api_sync.db")
    app = create_app(settings=cfg, db=db, enable_monitor=False)
    client = TestClient(app)

    # Sync before configuring returns 400
    assert client.post("/api/sync/now").status_code == 400

    # Save private calendar link & sync immediately
    res = client.put(
        "/api/sync/config",
        json={
            "feed_url": private_ics.as_uri(),
            "auto_sync_enabled": True,
            "sync_interval_minutes": 15,
            "sync_immediately": True,
        },
    )
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "ok"
    assert data["added"] == 9
    assert data["sync"]["enabled"] is True

    # GET /api/sync/status & GET /api/state reflect active monitor config
    status_res = client.get("/api/sync/status")
    assert status_res.status_code == 200
    assert status_res.json()["feed_configured"] is True

    state_res = client.get("/api/state")
    assert state_res.status_code == 200
    assert state_res.json()["sync"]["enabled"] is True

    # Subsequent manual sync finds everything unchanged
    res2 = client.post("/api/sync/now")
    assert res2.status_code == 200
    assert res2.json()["unchanged"] == 9
    assert res2.json()["added"] == 0

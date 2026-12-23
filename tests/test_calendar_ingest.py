"""Tests for .ics calendar ingestion, recurrence expansion, URL extraction, and noise filtering."""

from __future__ import annotations

from datetime import date

from app.calendar_ingest import (
    extract_meeting_url,
    generate_demo_week_ics,
    parse_ics_text,
)


def test_extract_meeting_urls() -> None:
    teams = extract_meeting_url(
        "Join here: https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc123/0?context=foo)."
    )
    assert teams == "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc123/0?context=foo"

    zoom = extract_meeting_url(
        "Location", "Zoom link https://us06web.zoom.us/j/89412345678?pwd=xyz"
    )
    assert zoom == "https://us06web.zoom.us/j/89412345678?pwd=xyz"

    meet = extract_meeting_url("https://meet.google.com/abc-defg-hij")
    assert meet == "https://meet.google.com/abc-defg-hij"

    assert extract_meeting_url("Conference Room B", "No links here") is None


def test_rrule_recurrence_expansion_and_window() -> None:
    ics = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "BEGIN:VEVENT",
            "UID:daily-standup@test",
            "DTSTART:20260601T070000Z",
            "DTEND:20260601T071500Z",
            "RRULE:FREQ=DAILY;BYDAY=MO,TU,WE,TH,FR;COUNT=10",
            "EXDATE:20260603T070000Z",
            "SUMMARY:Engineering Daily Standup",
            "LOCATION:https://meet.google.com/xyz-abcd-efg",
            "ATTENDEE;PARTSTAT=ACCEPTED:mailto:dev@example.com",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )

    # Window: Mon June 1 to Fri June 5, 2026 (5 weekdays minus 1 EXDATE on June 3 = 4)
    events = parse_ics_text(
        ics,
        days_ahead=4,
        timezone_name="Africa/Johannesburg",
        reference_date=date(2026, 6, 1),
    )
    assert len(events) == 4
    assert all(e.is_recurring for e in events)
    assert all(e.meeting_url == "https://meet.google.com/xyz-abcd-efg" for e in events)
    dates = [e.start_dt.date() for e in events]
    assert date(2026, 6, 3) not in dates
    assert dates == [date(2026, 6, 1), date(2026, 6, 2), date(2026, 6, 4), date(2026, 6, 5)]
    # All recurring UIDs must be distinct
    assert len({e.uid for e in events}) == 4


def test_deterministic_noise_filtering() -> None:
    ics = "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            # 1. Lunch block -> noise
            "BEGIN:VEVENT",
            "UID:noise-lunch@test",
            "DTSTART:20260602T100000Z",
            "DTEND:20260602T110000Z",
            "SUMMARY:Lunch Break",
            "END:VEVENT",
            # 2. Focus Time -> noise
            "BEGIN:VEVENT",
            "UID:noise-focus@test",
            "DTSTART:20260602T120000Z",
            "DTEND:20260602T140000Z",
            "SUMMARY:Focus Time - Deep Work",
            "END:VEVENT",
            # 3. Declined invite -> noise
            "BEGIN:VEVENT",
            "UID:noise-declined@test",
            "DTSTART:20260603T080000Z",
            "DTEND:20260603T090000Z",
            "SUMMARY:Optional Vendor Webinar",
            "ORGANIZER:mailto:vendor@external.com",
            "ATTENDEE;PARTSTAT=DECLINED:mailto:me@company.com",
            "END:VEVENT",
            # 4. Zero-attendee all-day block -> noise
            "BEGIN:VEVENT",
            "UID:noise-allday@test",
            "DTSTART;VALUE=DATE:20260604",
            "DTEND;VALUE=DATE:20260605",
            "SUMMARY:Quarterly Planning Day",
            "END:VEVENT",
            # 5. Real client meeting -> keep
            "BEGIN:VEVENT",
            "UID:real-client@test",
            "DTSTART:20260603T110000Z",
            "DTEND:20260603T120000Z",
            "SUMMARY:Client Steering Committee",
            "DESCRIPTION:Join on Teams https://teams.microsoft.com/l/meetup-join/19%3asteerco",
            "ORGANIZER:mailto:lead@company.com",
            "ATTENDEE;PARTSTAT=ACCEPTED:mailto:client@bank.com",
            "ATTENDEE;PARTSTAT=ACCEPTED:mailto:me@company.com",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )

    all_events = parse_ics_text(
        ics,
        days_ahead=7,
        timezone_name="Africa/Johannesburg",
        reference_date=date(2026, 6, 1),
        include_noise=True,
    )
    by_uid = {e.uid: e for e in all_events}

    assert by_uid["noise-lunch@test"].is_noise is True
    assert by_uid["noise-focus@test"].is_noise is True
    assert by_uid["noise-declined@test"].is_noise is True
    assert by_uid["noise-allday@test"].is_noise is True
    assert by_uid["noise-allday@test"].is_all_day is True
    assert by_uid["real-client@test"].is_noise is False
    assert (
        by_uid["real-client@test"].meeting_url
        == "https://teams.microsoft.com/l/meetup-join/19%3asteerco"
    )

    filtered_events = parse_ics_text(
        ics,
        days_ahead=7,
        timezone_name="Africa/Johannesburg",
        reference_date=date(2026, 6, 1),
        include_noise=False,
    )
    assert [e.uid for e in filtered_events] == ["real-client@test"]


def test_demo_week_generator_parses_cleanly() -> None:
    ref = date(2026, 6, 1)
    demo_ics = generate_demo_week_ics(reference_date=ref)
    events = parse_ics_text(demo_ics, days_ahead=7, reference_date=ref)
    # 5 single events + 4 recurring standups = 9 occurrences, with 1 Lunch noise block
    assert len(events) == 9
    assert sum(1 for e in events if e.is_noise) == 1
    assert any(e.meeting_url and "teams.microsoft.com" in e.meeting_url for e in events)
    assert any(e.meeting_url and "meet.google.com" in e.meeting_url for e in events)
    assert any(e.meeting_url and "zoom.us" in e.meeting_url for e in events)

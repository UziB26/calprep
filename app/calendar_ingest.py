"""Deterministic .ics calendar ingestion, recurrence expansion, noise filtering, and OAuth stubs."""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from dateutil.rrule import rrulestr
from icalendar import Calendar

from app.schemas import RawCalendarEvent

# Regex patterns for extracting common conferencing links
MEETING_URL_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"https?://teams\.microsoft\.com/l/meetup-join/[^\s<>\"')]+", re.IGNORECASE),
    re.compile(r"https?://teams\.live\.com/meet/[^\s<>\"')]+", re.IGNORECASE),
    re.compile(r"https?://(?:[\w-]+\.)?zoom\.us/(?:j|w|my)/[^\s<>\"')]+", re.IGNORECASE),
    re.compile(r"https?://meet\.google\.com/[a-z0-9-]+(?:\?[^\s<>\"')]+)?", re.IGNORECASE),
    re.compile(
        r"https?://(?:[\w-]+\.)?webex\.com/(?:meet|join|[\w-]+/j\.php)[^\s<>\"')]+", re.IGNORECASE
    ),
]

# Deterministic title patterns for obvious non-meeting blocks
NOISE_TITLE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(lunch|breakfast|dinner|coffee break)\b", re.IGNORECASE), "Meal / break block"),
    (
        re.compile(
            r"\b(focus time|focus block|deep work|no meetings|do not book|heads down)\b",
            re.IGNORECASE,
        ),
        "Focus time block",
    ),
    (
        re.compile(
            r"\b(ooo|out of office|pto|annual leave|vacation|sick leave|public holiday)\b",
            re.IGNORECASE,
        ),
        "Out of office / leave",
    ),
    (
        re.compile(r"\b(commute|travel time|gym|workout|school run)\b", re.IGNORECASE),
        "Personal / transit block",
    ),
]


def extract_meeting_url(*texts: str) -> str | None:
    """Extract the first Teams, Zoom, Google Meet, or Webex join URL from text fields."""
    for text in texts:
        if not text:
            continue
        for pattern in MEETING_URL_PATTERNS:
            match = pattern.search(text)
            if match:
                return match.group(0).rstrip(".,;)>]}")
    return None


def _clean_attendee(raw_attendee: Any) -> str:
    """Extract clean email/name from an icalendar vCalAddress."""
    value = str(raw_attendee).strip()
    if value.lower().startswith("mailto:"):
        value = value[7:]
    cn = None
    if hasattr(raw_attendee, "params"):
        cn = raw_attendee.params.get("CN")
    if cn and str(cn).strip() and str(cn).strip().lower() != value.lower():
        return f"{str(cn).strip()} <{value}>"
    return value


def _extract_email(raw_attendee: Any) -> str:
    value = str(raw_attendee).strip()
    if value.lower().startswith("mailto:"):
        value = value[7:]
    return value.lower()


def _normalize_dt(value: Any, tz: ZoneInfo) -> tuple[datetime, bool]:
    """Convert an icalendar date or datetime into a timezone-aware datetime + is_all_day flag."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=tz), False
        return value.astimezone(tz), False
    if isinstance(value, date):
        return datetime.combine(value, time.min, tzinfo=tz), True
    raise ValueError(f"Unsupported calendar date value: {value!r}")


def _check_declined(component: Any, organizer_email: str, user_email: str | None) -> bool:
    """Determine if the event was cancelled or declined by the user."""
    status = str(component.get("STATUS", "")).strip().upper()
    if status == "CANCELLED":
        return True

    raw_attendees = component.get("ATTENDEE")
    if not raw_attendees:
        return False
    if not isinstance(raw_attendees, list):
        raw_attendees = [raw_attendees]

    declined_count = 0
    non_organizer_count = 0
    for att in raw_attendees:
        partstat = ""
        if hasattr(att, "params"):
            partstat = str(att.params.get("PARTSTAT", "")).strip().upper()
        email = _extract_email(att)

        if user_email and email == user_email.lower():
            return partstat == "DECLINED"

        if not organizer_email or email != organizer_email:
            non_organizer_count += 1
            if partstat == "DECLINED":
                declined_count += 1
        elif partstat == "DECLINED" and len(raw_attendees) == 1:
            return True

    # Without user_email, treat event as declined if all non-organizer attendees declined
    if non_organizer_count > 0 and declined_count == non_organizer_count:
        return True
    return False


def classify_noise(
    title: str,
    attendees: list[str],
    organizer: str,
    is_all_day: bool,
    is_declined: bool,
) -> tuple[bool, str | None]:
    """Deterministic pre-filter flagging obvious non-meeting blocks."""
    if is_declined:
        return True, "Declined or cancelled event"

    for pattern, reason in NOISE_TITLE_PATTERNS:
        if pattern.search(title):
            return True, reason

    # Count distinct attendees excluding organizer
    org_lower = organizer.lower()
    other_attendees = [a for a in attendees if a and (not org_lower or org_lower not in a.lower())]

    if is_all_day and len(other_attendees) == 0:
        return True, "Zero-attendee all-day block"

    return False, None


def _parse_exdates(component: Any, tz: ZoneInfo) -> set[datetime]:
    exdates: set[datetime] = set()
    raw_exdates = component.get("EXDATE")
    if not raw_exdates:
        return exdates
    if not isinstance(raw_exdates, list):
        raw_exdates = [raw_exdates]
    for item in raw_exdates:
        dts = getattr(item, "dts", [item])
        for entry in dts:
            dt_val = getattr(entry, "dt", entry)
            norm_dt, _ = _normalize_dt(dt_val, tz)
            exdates.add(norm_dt)
    return exdates


def _expand_occurrences(
    component: Any,
    start_dt: datetime,
    duration: timedelta,
    window_start: datetime,
    window_end: datetime,
    tz: ZoneInfo,
) -> tuple[list[tuple[datetime, datetime]], bool]:
    """Return (start, end) occurrences within [window_start, window_end] and is_recurring."""
    rrule_prop = component.get("RRULE")
    if not rrule_prop:
        end_dt = start_dt + duration
        if end_dt >= window_start and start_dt <= window_end:
            return [(start_dt, end_dt)], False
        return [], False

    exdates = _parse_exdates(component, tz)
    rrule_str = rrule_prop.to_ical().decode("utf-8")

    # Normalize UNTIL handling with naive local datetimes to avoid dateutil tz mismatch pitfalls
    dtstart_naive = start_dt.replace(tzinfo=None)
    # Strip trailing Z from UNTIL if dtstart is naive so rrulestr stays consistent
    if "UNTIL=" in rrule_str:
        # Convert UTC UNTIL to local tz naive if needed
        def _convert_until(match: re.Match[str]) -> str:
            raw_until = match.group(1)
            if raw_until.endswith("Z"):
                dt_utc = datetime.strptime(raw_until, "%Y%m%dT%H%M%SZ").replace(
                    tzinfo=ZoneInfo("UTC")
                )
                local_until = dt_utc.astimezone(tz).replace(tzinfo=None)
                return f"UNTIL={local_until.strftime('%Y%m%dT%H%M%S')}"
            return match.group(0)

        rrule_str = re.sub(r"UNTIL=([0-9TZ]+)", _convert_until, rrule_str)

    rule = rrulestr(rrule_str, dtstart=dtstart_naive)
    search_start = (window_start - duration).replace(tzinfo=None)
    search_end = window_end.replace(tzinfo=None)

    occurrences: list[tuple[datetime, datetime]] = []
    for occ_naive in rule.between(search_start, search_end, inc=True):
        occ_start = occ_naive.replace(tzinfo=tz)
        if occ_start in exdates:
            continue
        occ_end = occ_start + duration
        if occ_end >= window_start and occ_start <= window_end:
            occurrences.append((occ_start, occ_end))

    return occurrences, True


def parse_ics_text(
    ics_text: str,
    *,
    days_ahead: int = 7,
    timezone_name: str = "Africa/Johannesburg",
    reference_date: date | None = None,
    user_email: str | None = None,
    include_noise: bool = True,
) -> list[RawCalendarEvent]:
    """Parse raw .ics text into normalized events within [today, today + days_ahead]."""
    if not ics_text or not ics_text.strip():
        return []

    tz = ZoneInfo(timezone_name)
    today = reference_date or datetime.now(tz).date()
    window_start = datetime.combine(today, time.min, tzinfo=tz)
    window_end = datetime.combine(today + timedelta(days=days_ahead), time.max, tzinfo=tz)

    cal = Calendar.from_ical(ics_text)
    events: list[RawCalendarEvent] = []

    for component in cal.walk("VEVENT"):
        dtstart_prop = component.get("DTSTART")
        if not dtstart_prop:
            continue

        start_dt, is_all_day = _normalize_dt(dtstart_prop.dt, tz)

        dtend_prop = component.get("DTEND")
        duration_prop = component.get("DURATION")
        if dtend_prop:
            end_dt, _ = _normalize_dt(dtend_prop.dt, tz)
            duration = max(
                end_dt - start_dt, timedelta(minutes=15) if not is_all_day else timedelta(days=1)
            )
        elif duration_prop:
            duration = duration_prop.dt
        else:
            duration = timedelta(days=1) if is_all_day else timedelta(minutes=30)

        occurrences, is_recurring = _expand_occurrences(
            component=component,
            start_dt=start_dt,
            duration=duration,
            window_start=window_start,
            window_end=window_end,
            tz=tz,
        )
        if not occurrences:
            continue

        base_uid = str(
            component.get("UID", f"evt-{abs(hash(str(component.get('SUMMARY', ''))))}")
        ).strip()
        title = str(component.get("SUMMARY", "(No Title)")).strip()
        description = str(component.get("DESCRIPTION", "")).strip()
        location = str(component.get("LOCATION", "")).strip()

        raw_organizer = component.get("ORGANIZER")
        organizer = _clean_attendee(raw_organizer) if raw_organizer else ""
        organizer_email = _extract_email(raw_organizer) if raw_organizer else ""

        raw_attendees = component.get("ATTENDEE")
        attendees: list[str] = []
        if raw_attendees:
            if not isinstance(raw_attendees, list):
                raw_attendees = [raw_attendees]
            attendees = [_clean_attendee(att) for att in raw_attendees]

        extra_url = str(
            component.get("X-MICROSOFT-SKYPETEAMSMEETINGURL")
            or component.get("X-GOOGLE-CONFERENCE")
            or component.get("URL")
            or ""
        )
        meeting_url = extract_meeting_url(extra_url, location, description)

        is_declined = _check_declined(component, organizer_email, user_email)
        is_noise, noise_reason = classify_noise(
            title=title,
            attendees=attendees,
            organizer=organizer,
            is_all_day=is_all_day,
            is_declined=is_declined,
        )

        if is_noise and not include_noise:
            continue

        for occ_start, occ_end in occurrences:
            uid = f"{base_uid}::{occ_start.strftime('%Y%m%dT%H%M%S')}" if is_recurring else base_uid
            events.append(
                RawCalendarEvent(
                    uid=uid,
                    title=title,
                    start_dt=occ_start,
                    end_dt=occ_end,
                    description=description,
                    location=location,
                    organizer=organizer,
                    attendees=attendees,
                    is_all_day=is_all_day,
                    is_recurring=is_recurring,
                    meeting_url=meeting_url,
                    source="ics",
                    is_noise=is_noise,
                    noise_reason=noise_reason,
                )
            )

    events.sort(key=lambda e: (e.start_dt, e.title))
    return events


def parse_ics_file(
    file_path: Path | str,
    *,
    days_ahead: int = 7,
    timezone_name: str = "Africa/Johannesburg",
    reference_date: date | None = None,
    user_email: str | None = None,
    include_noise: bool = True,
) -> list[RawCalendarEvent]:
    """Read and parse an `.ics` file from disk."""
    content = Path(file_path).read_text(encoding="utf-8")
    return parse_ics_text(
        content,
        days_ahead=days_ahead,
        timezone_name=timezone_name,
        reference_date=reference_date,
        user_email=user_email,
        include_noise=include_noise,
    )


def generate_demo_week_ics(
    reference_date: date | None = None,
    timezone_name: str = "Africa/Johannesburg",
) -> str:
    """Build a realistic 6-event consulting/engineering .ics calendar anchored to today."""
    tz = ZoneInfo(timezone_name)
    today = reference_date or datetime.now(tz).date()

    def _fmt(d: date, hh: int, mm: int) -> str:
        dt = datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz)
        return dt.astimezone(ZoneInfo("UTC")).strftime("%Y%m%dT%H%M%SZ")

    d0 = today
    d1 = today + timedelta(days=1)
    d2 = today + timedelta(days=2)
    d4 = today + timedelta(days=4)

    return "\r\n".join(
        [
            "BEGIN:VCALENDAR",
            "VERSION:2.0",
            "PRODID:-//calprep//Demo Week//EN",
            "CALSCALE:GREGORIAN",
            # 1. Client Steering Committee
            "BEGIN:VEVENT",
            "UID:demo-client-steerco-001@calprep.local",
            f"DTSTART:{_fmt(d1, 10, 0)}",
            f"DTEND:{_fmt(d1, 11, 0)}",
            "SUMMARY:Apex Financial Q3 Steering Committee",
            (
                "DESCRIPTION:Monthly executive steering committee with Apex Financial leadership. "
                "Review Q3 delivery milestones, cloud migration burn rate, Phase 2 risk register, "
                "and sign-off on Spark AI copilot pilot scope. "
                "Join: https://teams.microsoft.com/l/meetup-join/19%3ameeting_apex_steerco_q3"
            ),
            "LOCATION:Microsoft Teams",
            "ORGANIZER;CN=Naledi Khumalo:mailto:naledi@consulting.co.za",
            "ATTENDEE;CN=David van der Merwe;PARTSTAT=ACCEPTED:mailto:david@apexfinancial.co.za",
            "ATTENDEE;CN=Sarah Chen;PARTSTAT=ACCEPTED:mailto:sarah@apexfinancial.co.za",
            "ATTENDEE;CN=You;PARTSTAT=ACCEPTED:mailto:you@consulting.co.za",
            "END:VEVENT",
            # 2. Sprint Standup (Recurring)
            "BEGIN:VEVENT",
            "UID:demo-sprint-standup-002@calprep.local",
            f"DTSTART:{_fmt(d0, 9, 0)}",
            f"DTEND:{_fmt(d0, 9, 15)}",
            "RRULE:FREQ=DAILY;COUNT=4",
            "SUMMARY:Core Platform Sprint Standup",
            (
                "DESCRIPTION:Quick 15-minute sync on Sprint 14 board, PR blockers, "
                "and staging deployment status."
            ),
            "LOCATION:https://meet.google.com/abc-defg-hij",
            "ORGANIZER;CN=Thabo Mokoena:mailto:thabo@consulting.co.za",
            "ATTENDEE;CN=Priya Naidoo;PARTSTAT=ACCEPTED:mailto:priya@consulting.co.za",
            "ATTENDEE;CN=You;PARTSTAT=ACCEPTED:mailto:you@consulting.co.za",
            "END:VEVENT",
            # 3. Architecture Review
            "BEGIN:VEVENT",
            "UID:demo-arch-review-003@calprep.local",
            f"DTSTART:{_fmt(d2, 14, 0)}",
            f"DTEND:{_fmt(d2, 15, 0)}",
            "SUMMARY:Payment Gateway Architecture & Latency Review",
            (
                "DESCRIPTION:Deep-dive on RFC-042: moving settlement webhooks to async queues, "
                "p99 latency benchmarks under 250ms, idempotency key design, and fallback strategy."
            ),
            "LOCATION:https://us06web.zoom.us/j/89412345678",
            "ORGANIZER;CN=Priya Naidoo:mailto:priya@consulting.co.za",
            "ATTENDEE;CN=Liam Botha;PARTSTAT=ACCEPTED:mailto:liam@consulting.co.za",
            "ATTENDEE;CN=You;PARTSTAT=ACCEPTED:mailto:you@consulting.co.za",
            "END:VEVENT",
            # 4. 1:1 Check-in
            "BEGIN:VEVENT",
            "UID:demo-one-on-one-004@calprep.local",
            f"DTSTART:{_fmt(d2, 11, 0)}",
            f"DTEND:{_fmt(d2, 11, 30)}",
            "SUMMARY:1:1 with Engineering Manager (Thabo)",
            (
                "DESCRIPTION:Bi-weekly check-in: Q3 growth goals, Apex client workload balance, "
                "and upcoming tech lead rotation feedback."
            ),
            "LOCATION:https://teams.microsoft.com/l/meetup-join/19%3ameeting_1on1_thabo",
            "ORGANIZER;CN=Thabo Mokoena:mailto:thabo@consulting.co.za",
            "ATTENDEE;CN=You;PARTSTAT=ACCEPTED:mailto:you@consulting.co.za",
            "END:VEVENT",
            # 5. Lunch Block (Noise filter demo)
            "BEGIN:VEVENT",
            "UID:demo-lunch-block-005@calprep.local",
            f"DTSTART:{_fmt(d1, 12, 30)}",
            f"DTEND:{_fmt(d1, 13, 30)}",
            "SUMMARY:Lunch Break",
            "DESCRIPTION:Step away from desk.",
            "END:VEVENT",
            # 6. Workshop & Demo
            "BEGIN:VEVENT",
            "UID:demo-spark-workshop-006@calprep.local",
            f"DTSTART:{_fmt(d4, 13, 30)}",
            f"DTEND:{_fmt(d4, 15, 0)}",
            "SUMMARY:Spark AI Copilot Discovery Workshop & Live Demo",
            (
                "DESCRIPTION:Interactive workshop with product & ops stakeholders to demo "
                "ornith-1.5-35b workflow automation, gather top 3 pain points, and define "
                "success KPIs for the 4-week pilot."
            ),
            "LOCATION:https://teams.microsoft.com/l/meetup-join/19%3ameeting_spark_workshop",
            "ORGANIZER;CN=You:mailto:you@consulting.co.za",
            "ATTENDEE;CN=Naledi Khumalo;PARTSTAT=ACCEPTED:mailto:naledi@consulting.co.za",
            "ATTENDEE;CN=Sarah Chen;PARTSTAT=ACCEPTED:mailto:sarah@apexfinancial.co.za",
            "ATTENDEE;CN=Liam Botha;PARTSTAT=ACCEPTED:mailto:liam@consulting.co.za",
            "END:VEVENT",
            "END:VCALENDAR",
        ]
    )


# =============================================================================
# Optional Read-Only OAuth Calendar Adapter Stubs
# =============================================================================


class CalendarProvider(ABC):
    """Abstract interface for read-only external calendar providers."""

    @abstractmethod
    async def fetch_events(self, start_date: date, end_date: date) -> list[RawCalendarEvent]:
        """Fetch read-only calendar events between start_date and end_date (inclusive)."""


class OutlookGraphProvider(CalendarProvider):
    """Read-only Microsoft Graph Calendar adapter stub (`Calendars.Read`).

    To enable in a future release:
    1. Register an Azure AD app with delegated `Calendars.Read` permission.
    2. Pass a valid OAuth2 bearer `access_token` obtained via MSAL device-code flow.
    3. Query `GET https://graph.microsoft.com/v1.0/me/calendarView?startDateTime=...&endDateTime=...`
       and map each event payload to `RawCalendarEvent(source="outlook_graph", ...)`.
    """

    GRAPH_BASE_URL = "https://graph.microsoft.com/v1.0"

    def __init__(self, access_token: str, timezone_name: str = "Africa/Johannesburg") -> None:
        self.access_token = access_token
        self.timezone_name = timezone_name

    async def fetch_events(self, start_date: date, end_date: date) -> list[RawCalendarEvent]:
        raise NotImplementedError(
            "OutlookGraphProvider is a documented read-only stub. "
            "Export your Outlook calendar as .ics or wire MSAL OAuth2 tokens to enable live sync."
        )


class GoogleCalendarProvider(CalendarProvider):
    """Read-only Google Calendar API v3 adapter stub (`calendar.readonly`).

    To enable in a future release:
    1. Configure a Google Cloud OAuth2 Desktop client with `https://www.googleapis.com/auth/calendar.readonly`.
    2. Pass a valid OAuth2 `access_token` and optional `calendar_id` (default: `"primary"`).
    3. Query `GET https://www.googleapis.com/calendar/v3/calendars/{calendarId}/events?singleEvents=true`
       and map each item to `RawCalendarEvent(source="google_calendar", ...)`.
    """

    API_BASE_URL = "https://www.googleapis.com/calendar/v3"

    def __init__(
        self,
        access_token: str,
        calendar_id: str = "primary",
        timezone_name: str = "Africa/Johannesburg",
    ) -> None:
        self.access_token = access_token
        self.calendar_id = calendar_id
        self.timezone_name = timezone_name

    async def fetch_events(self, start_date: date, end_date: date) -> list[RawCalendarEvent]:
        raise NotImplementedError(
            "GoogleCalendarProvider is a documented read-only stub. "
            "Export your Google Calendar as .ics or wire Google OAuth2 tokens to enable live sync."
        )

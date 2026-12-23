"""Spark-powered meeting prep planner and deterministic date-offset scheduler."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from datetime import date, timedelta

from app.config import Settings
from app.llm_client import AsyncLLMClient
from app.schemas import (
    ChecklistItem,
    GeneratedMeetingPlan,
    MeetingCategory,
    PrepTask,
    PriorityLevel,
    RawCalendarEvent,
    TaskGroups,
    UserPreferences,
)

logger = logging.getLogger(__name__)

# Concrete JSON instance template (kept concrete rather than abstract for reliable Spark output)
MEETING_PLAN_JSON_TEMPLATE = json.dumps(
    {
        "event_uid": "evt-123",
        "meeting_category": "client_meeting",
        "should_skip": False,
        "skip_reason": None,
        "recommended_prep_offset_days": 1,
        "prep_summary": (
            "Align on Q3 delivery milestones, budget burn, and key client decisions before calling."
        ),
        "prep_items": [
            "Review Q3 milestone tracker and highlight any slipped deliverables",
            "Verify current cloud migration spend against forecast",
            "Draft 2-slide decision prompt for Phase 2 pilot sign-off",
        ],
        "talking_points": [
            "Confirm executive sponsor alignment on Phase 2 success metrics",
            "Surface top two delivery risks with proposed mitigations",
        ],
        "priority": "high",
        "estimated_prep_minutes": 25,
    },
    indent=2,
)

PLANNER_SYSTEM_PROMPT = f"""You are Calendar-to-Prep (calprep), an executive productivity assistant.
Given a single upcoming calendar event, produce a concise, concrete preparation plan.

Rules:
1. Derive 2 to 4 concrete action items directly from the title, description, and attendees.
   Never write vague advice like "prepare for the meeting".
2. Classify `meeting_category` as strictly one of:
   "client_meeting", "standup_sync", "technical_review", "one_on_one",
   "workshop_demo", "admin_focus", "personal_other".
3. Set `should_skip` to true ONLY if the event is clearly a solo personal block, lunch,
   focus block, or OOO hold requiring no prep.
4. Set `priority` to strictly one of: "high", "medium", "low".
5. Set `estimated_prep_minutes` to a realistic integer between 5 and 60.
6. Set `recommended_prep_offset_days` to an integer (0 = same morning, 1 = day before, 2 = 2 days).
7. Preserve `event_uid` EXACTLY as provided in the input.
8. Do NOT invent dates or timestamps; scheduling is computed deterministically downstream.
9. Output ONLY a single valid JSON object inside a ```json fenced block matching this structure:

```json
{MEETING_PLAN_JSON_TEMPLATE}
```"""


# =============================================================================
# Deterministic Date-Offset Scheduling (Never let the LLM guess dates)
# =============================================================================


def compute_effective_offset(category: str, prefs: UserPreferences) -> int:
    """Resolve effective prep lead time in days, checking category overrides first."""
    if category in prefs.category_offsets:
        return prefs.category_offsets[category]
    return prefs.global_prep_offset_days


def compute_prep_due_date(
    event_date: date,
    offset_days: int,
    skip_weekend_prep: bool = True,
) -> date:
    """Deterministically compute prep due date, shifting Sat/Sun backward to Friday if enabled."""
    due = event_date - timedelta(days=max(0, offset_days))
    if skip_weekend_prep:
        weekday = due.weekday()
        if weekday == 5:  # Saturday -> Friday
            due = due - timedelta(days=1)
        elif weekday == 6:  # Sunday -> Friday
            due = due - timedelta(days=2)
    return due


def _format_time_range(event: RawCalendarEvent) -> str:
    if event.is_all_day:
        return "All day"
    return f"{event.start_dt.strftime('%H:%M')}–{event.end_dt.strftime('%H:%M')}"


def _format_prep_time_label(event: RawCalendarEvent, prep_due_date: date) -> str:
    event_date = event.start_dt.date()
    start_str = "All day" if event.is_all_day else event.start_dt.strftime("%H:%M")
    delta_days = (event_date - prep_due_date).days
    if delta_days <= 0:
        return f"Same morning · {start_str}"
    if delta_days == 1:
        return f"Prep for tomorrow · {start_str}"
    return f"Prep for {event.start_dt.strftime('%a %d %b')} · {start_str}"


def _format_prep_details(plan: GeneratedMeetingPlan) -> str:
    lines: list[str] = []
    if plan.prep_summary:
        lines.append(plan.prep_summary)
    if plan.prep_items:
        lines.append("")
        lines.append("Action items:")
        for item in plan.prep_items:
            lines.append(f"- {item}")
    if plan.talking_points:
        lines.append("")
        lines.append("Talking points:")
        for pt in plan.talking_points:
            lines.append(f"- {pt}")
    return "\n".join(lines).strip()


def build_tasks_for_event(
    event: RawCalendarEvent,
    plan: GeneratedMeetingPlan,
    prefs: UserPreferences,
) -> list[PrepTask]:
    """Convert an event + GeneratedMeetingPlan into deterministic PrepTask records."""
    if event.is_noise and prefs.hide_solo_blocks:
        return []
    if plan.should_skip:
        return []

    tasks: list[PrepTask] = []
    event_date = event.start_dt.date()
    effective_offset = compute_effective_offset(plan.meeting_category, prefs)

    if effective_offset >= 0:
        prep_due_date = compute_prep_due_date(
            event_date=event_date,
            offset_days=effective_offset,
            skip_weekend_prep=prefs.skip_weekend_prep,
        )
        tasks.append(
            PrepTask(
                id=f"prep::{event.uid}",
                event_uid=event.uid,
                task_type="prep",
                title=f"Prep: {event.title}",
                details=_format_prep_details(plan),
                due_date=prep_due_date,
                due_time_label=_format_prep_time_label(event, prep_due_date),
                priority=plan.priority,
                estimated_minutes=max(5, plan.estimated_prep_minutes),
                is_completed=False,
                is_pinned=False,
                meeting_category=plan.meeting_category,
                meeting_url=event.meeting_url,
                checklist_items=[ChecklistItem(text=item, done=False) for item in plan.prep_items],
                talking_points=list(plan.talking_points),
            )
        )

    if prefs.include_meeting_day_task:
        duration_mins = max(15, int((event.end_dt - event.start_dt).total_seconds() // 60))
        attendee_summary = (
            f"Attendees: {', '.join(event.attendees[:5])}"
            + (f" (+{len(event.attendees) - 5} more)" if len(event.attendees) > 5 else "")
            if event.attendees
            else ""
        )
        meeting_details = plan.prep_summary
        if attendee_summary:
            meeting_details = f"{meeting_details}\n{attendee_summary}".strip()

        tasks.append(
            PrepTask(
                id=f"meeting::{event.uid}",
                event_uid=event.uid,
                task_type="meeting",
                title=event.title,
                details=meeting_details,
                due_date=event_date,
                due_time_label=_format_time_range(event),
                priority=plan.priority,
                estimated_minutes=duration_mins,
                is_completed=False,
                is_pinned=False,
                meeting_category=plan.meeting_category,
                meeting_url=event.meeting_url,
                checklist_items=[ChecklistItem(text=item, done=False) for item in plan.prep_items],
                talking_points=list(plan.talking_points),
            )
        )

    return tasks


def reschedule_all_tasks(
    events: list[RawCalendarEvent],
    plans: dict[str, GeneratedMeetingPlan],
    prefs: UserPreferences,
) -> list[PrepTask]:
    """Deterministically rebuild all tasks from stored events & plans without calling the LLM."""
    all_tasks: list[PrepTask] = []
    for event in events:
        plan = plans.get(event.uid)
        if not plan:
            continue
        all_tasks.extend(build_tasks_for_event(event, plan, prefs))
    return all_tasks


def group_tasks_by_bucket(tasks: list[PrepTask], today: date) -> TaskGroups:
    """Group tasks into Overdue, Today, Tomorrow, and Later This Week."""
    tomorrow = today + timedelta(days=1)
    groups = TaskGroups()
    for task in tasks:
        if task.due_date < today:
            groups.overdue.append(task)
        elif task.due_date == today:
            groups.today.append(task)
        elif task.due_date == tomorrow:
            groups.tomorrow.append(task)
        else:
            groups.later_this_week.append(task)
    return groups


# =============================================================================
# Heuristic Fallback (Used when no API key is configured yet)
# =============================================================================


def build_fallback_plan(event: RawCalendarEvent) -> GeneratedMeetingPlan:
    """Deterministic heuristic meeting plan used only when no LLM API key is configured."""
    if event.is_noise:
        return GeneratedMeetingPlan(
            event_uid=event.uid,
            meeting_category="admin_focus",
            should_skip=True,
            skip_reason=event.noise_reason or "Filtered non-meeting block",
            recommended_prep_offset_days=-1,
            prep_summary="",
            prep_items=[],
            talking_points=[],
            priority="low",
            estimated_prep_minutes=0,
        )

    title_lower = f"{event.title} {event.description}".lower()
    category: MeetingCategory = "personal_other"
    priority: PriorityLevel = "medium"
    offset = 1
    minutes = 15

    if any(
        k in title_lower
        for k in ("steerco", "steering", "client", "executive", "account", "proposal")
    ):
        category = "client_meeting"
        priority = "high"
        offset = 2
        minutes = 30
    elif any(k in title_lower for k in ("standup", "stand-up", "daily sync", "scrum", "huddle")):
        category = "standup_sync"
        priority = "low"
        offset = 0
        minutes = 10
    elif any(
        k in title_lower
        for k in ("architecture", "rfc", "design review", "latency", "technical", "postmortem")
    ):
        category = "technical_review"
        priority = "high"
        offset = 1
        minutes = 25
    elif any(k in title_lower for k in ("1:1", "1-1", "one-on-one", "check-in", "career")):
        category = "one_on_one"
        priority = "medium"
        offset = 1
        minutes = 15
    elif any(k in title_lower for k in ("workshop", "demo", "discovery", "training", "kickoff")):
        category = "workshop_demo"
        priority = "high"
        offset = 2
        minutes = 30
    elif len(event.attendees) <= 1:
        category = "admin_focus"
        priority = "low"
        offset = 0
        minutes = 10

    items = [
        f"Review agenda and notes for '{event.title}'",
        "Confirm open blockers, decisions needed, and owner updates",
    ]
    if event.description:
        snippet = event.description.replace("\n", " ").strip()[:110]
        items.append(f"Prepare context covering: {snippet}")
    if event.meeting_url:
        items.append("Verify conferencing link and screen-share assets ahead of start")

    talking_points = [
        f"Align on desired outcomes for {event.title}",
        "Confirm concrete next steps and owners before wrapping up",
    ]

    return GeneratedMeetingPlan(
        event_uid=event.uid,
        meeting_category=category,
        should_skip=False,
        skip_reason=None,
        recommended_prep_offset_days=offset,
        prep_summary=f"Prepare key updates and decisions for {event.title}.",
        prep_items=items[:4],
        talking_points=talking_points,
        priority=priority,
        estimated_prep_minutes=minutes,
    )


# =============================================================================
# Spark / LLM Planning Orchestrator
# =============================================================================


def _build_event_prompt(event: RawCalendarEvent) -> str:
    payload = {
        "event_uid": event.uid,
        "title": event.title,
        "start_time": event.start_dt.strftime("%A %H:%M"),
        "duration_minutes": max(15, int((event.end_dt - event.start_dt).total_seconds() // 60)),
        "is_all_day": event.is_all_day,
        "is_recurring": event.is_recurring,
        "organizer": event.organizer,
        "attendees": event.attendees[:12],
        "location": event.location,
        "has_meeting_url": bool(event.meeting_url),
        "description": event.description[:1200],
    }
    return (
        "Generate a structured meeting preparation plan for this upcoming calendar event:\n"
        f"```json\n{json.dumps(payload, indent=2)}\n```"
    )


async def plan_single_event(
    event: RawCalendarEvent,
    llm_client: AsyncLLMClient,
    *,
    trace_id: str,
) -> GeneratedMeetingPlan:
    """Call the configured LLM (Spark by default) to plan prep for a single calendar event."""
    messages = [
        {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
        {"role": "user", "content": _build_event_prompt(event)},
    ]
    plan, _ = await llm_client.complete_structured(
        messages=messages,
        response_model=GeneratedMeetingPlan,
        json_template=MEETING_PLAN_JSON_TEMPLATE,
        stage="plan-meetings",
        trace_id=trace_id,
    )
    # Ensure exact UID fidelity
    if plan.event_uid != event.uid:
        plan = plan.model_copy(update={"event_uid": event.uid})
    return plan


async def generate_meeting_plans(
    events: list[RawCalendarEvent],
    *,
    prefs: UserPreferences,
    llm_client: AsyncLLMClient | None = None,
    use_llm: bool = True,
    max_concurrency: int = 4,
) -> tuple[list[GeneratedMeetingPlan], bool, str | None]:
    """Generate meeting plans for all events, skipping noise blocks without wasting LLM tokens.

    Returns (plans, llm_used, notice).
    """
    trace_id = str(uuid.uuid4())
    semaphore = asyncio.Semaphore(max_concurrency)
    plans_by_uid: dict[str, GeneratedMeetingPlan] = {}
    llm_events: list[RawCalendarEvent] = []

    for event in events:
        if event.is_noise and prefs.hide_solo_blocks:
            plans_by_uid[event.uid] = build_fallback_plan(event)
        else:
            llm_events.append(event)

    if not llm_events:
        return [plans_by_uid[e.uid] for e in events], False, None

    if not use_llm or llm_client is None:
        for event in llm_events:
            plans_by_uid[event.uid] = build_fallback_plan(event)
        notice = (
            "No LLM API key configured — generated baseline prep plans locally. "
            "Set SPARK_API_KEY or ELENJICAL_API_KEY in .env to enable Spark (ornith-1.5-35b)."
        )
        return [plans_by_uid[e.uid] for e in events], False, notice

    llm_errors = 0

    async def _worker(ev: RawCalendarEvent) -> None:
        nonlocal llm_errors
        async with semaphore:
            try:
                plans_by_uid[ev.uid] = await plan_single_event(ev, llm_client, trace_id=trace_id)
            except Exception as exc:
                llm_errors += 1
                logger.warning("LLM planning failed for event %s (%s): %s", ev.uid, ev.title, exc)
                plans_by_uid[ev.uid] = build_fallback_plan(ev)

    await asyncio.gather(*(_worker(ev) for ev in llm_events))

    ordered_plans = [plans_by_uid[e.uid] for e in events]
    llm_used = llm_errors < len(llm_events)
    notice: str | None = None
    if llm_errors > 0 and llm_used:
        planned = len(llm_events) - llm_errors
        notice = (
            f"Spark planned {planned}/{len(llm_events)} meetings; "
            f"{llm_errors} fell back locally."
        )
    elif llm_errors == len(llm_events):
        notice = (
            "Could not reach the configured LLM endpoint; generated baseline prep plans locally."
        )
    return ordered_plans, llm_used, notice


async def generate_daily_brief(
    target_date: date,
    tasks: list[PrepTask],
    *,
    llm_client: AsyncLLMClient | None = None,
    settings: Settings | None = None,
) -> tuple[str, bool]:
    """Generate a concise 3-line morning focus note via Spark (`stage='daily-brief'`)."""
    day_tasks = [t for t in tasks if t.due_date == target_date and not t.is_completed]
    prep_tasks = [t for t in day_tasks if t.task_type == "prep"]
    meeting_tasks = [t for t in day_tasks if t.task_type == "meeting"]
    overdue_tasks = [t for t in tasks if t.due_date < target_date and not t.is_completed]

    if not day_tasks and not overdue_tasks:
        day_label = target_date.strftime("%A, %d %b")
        return (
            f"Clear runway on {day_label} — no pending prep or meetings scheduled.\n"
            "Use this open focus window for deep work or reviewing later-week priorities.\n"
            "Import an .ics calendar or load the demo week whenever you're ready to plan ahead.",
            False,
        )

    use_llm = llm_client is not None and (settings is None or settings.is_llm_configured)
    if use_llm and llm_client is not None:
        summary_payload = {
            "date": target_date.isoformat(),
            "day_name": target_date.strftime("%A"),
            "overdue_count": len(overdue_tasks),
            "prep_tasks_today": [
                {
                    "title": t.title,
                    "due_time_label": t.due_time_label,
                    "priority": t.priority,
                    "estimated_minutes": t.estimated_minutes,
                }
                for t in prep_tasks
            ],
            "meetings_today": [
                {
                    "title": t.title,
                    "time": t.due_time_label,
                    "priority": t.priority,
                }
                for t in meeting_tasks
            ],
        }
        messages = [
            {
                "role": "system",
                "content": (
                    "You are Spark, a sharp executive assistant inside Calendar-to-Prep. "
                    "Write a crisp, high-signal morning focus brief in EXACTLY 3 short lines "
                    "(no markdown headers, no bullet prefixes, plain readable lines): "
                    "Line 1: Top prep priority today for upcoming meetings (include total mins). "
                    "Line 2: Key meetings on today's calendar and where to focus energy. "
                    "Line 3: One concrete time-blocking recommendation to stay ahead."
                ),
            },
            {
                "role": "user",
                "content": (
                    "Create a 3-line morning focus note for:\n"
                    f"{json.dumps(summary_payload, indent=2)}"
                ),
            },
        ]
        try:
            resp = await llm_client.complete_text(
                messages=messages,
                stage="daily-brief",
                temperature=0.3,
                max_tokens=220,
            )
            cleaned = resp.content.strip()
            if cleaned:
                return cleaned, True
        except Exception as exc:
            logger.warning("Spark daily brief failed; using deterministic brief: %s", exc)

    # Deterministic 3-line fallback
    total_prep_mins = sum(t.estimated_minutes for t in prep_tasks)
    if prep_tasks:
        top_prep = ", ".join(t.title.replace("Prep: ", "") for t in prep_tasks[:2])
        line1 = (
            f"Prep focus ({total_prep_mins}m total): "
            f"prioritize {top_prep} ahead of upcoming sessions."
        )
    else:
        line1 = "No advance prep tasks due today — you are caught up on upcoming meeting readiness."

    if meeting_tasks:
        mt_names = ", ".join(f"{t.title} ({t.due_time_label})" for t in meeting_tasks[:2])
        plural = "s" if len(meeting_tasks) != 1 else ""
        line2 = f"On today's calendar ({len(meeting_tasks)} meeting{plural}): {mt_names}."
    else:
        line2 = "No meetings scheduled today, giving you uninterrupted execution blocks."

    if overdue_tasks:
        ov_plural = "s" if len(overdue_tasks) != 1 else ""
        line3 = (
            f"Clear {len(overdue_tasks)} overdue prep item{ov_plural} "
            "first thing this morning before diving into new work."
        )
    elif prep_tasks:
        mins = max(15, total_prep_mins)
        line3 = f"Block {mins} minutes before midday to knock out tomorrow's prep calmly."
    else:
        line3 = "Protect a morning deep-work block and scan Tomorrow's tab before signing off."

    return f"{line1}\n{line2}\n{line3}", False

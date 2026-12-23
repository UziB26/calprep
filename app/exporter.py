"""Export daily and weekly prep checklists to Markdown or reminder .ics files."""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from icalendar import Alarm, Calendar, Event

from app.planner import group_tasks_by_bucket
from app.schemas import PrepTask


def export_tasks_to_markdown(tasks: list[PrepTask], today: date) -> str:
    """Export grouped prep and meeting tasks to clean GitHub-flavored Markdown."""
    groups = group_tasks_by_bucket(tasks, today=today)
    lines: list[str] = [
        f"# Calendar-to-Prep Plan ({today.strftime('%A, %d %B %Y')})",
        "",
    ]

    sections: list[tuple[str, list[PrepTask]]] = [
        ("Overdue", groups.overdue),
        ("Today", groups.today),
        ("Tomorrow", groups.tomorrow),
        ("Later This Week", groups.later_this_week),
    ]

    any_tasks = False
    for heading, bucket in sections:
        if not bucket:
            continue
        any_tasks = True
        lines.append(f"## {heading}")
        lines.append("")

        prep_items = [t for t in bucket if t.task_type == "prep"]
        meeting_items = [t for t in bucket if t.task_type != "prep"]

        if prep_items:
            lines.append("### Prep Tasks")
            for task in prep_items:
                box = "x" if task.is_completed else " "
                meta = f"{task.due_time_label} · ~{task.estimated_minutes}m · {task.priority}"
                lines.append(f"- [{box}] **{task.title}** _{meta}_")
                if task.details:
                    for detail_line in task.details.splitlines():
                        if detail_line.strip():
                            lines.append(f"  {detail_line}")
            lines.append("")

        if meeting_items:
            lines.append("### Meetings")
            for task in meeting_items:
                box = "x" if task.is_completed else " "
                link = f" ([Join]({task.meeting_url}))" if task.meeting_url else ""
                lines.append(
                    f"- [{box}] **{task.title}** — {task.due_time_label} "
                    f"({task.due_date.isoformat()}){link}"
                )
            lines.append("")

    if not any_tasks:
        lines.append("_No prep tasks or meetings currently scheduled._")
        lines.append("")

    return "\n".join(lines).strip() + "\n"


def export_tasks_to_ics(
    tasks: list[PrepTask],
    *,
    timezone_name: str = "Africa/Johannesburg",
) -> str:
    """Export uncompleted prep tasks into a reminder .ics calendar file with 15-min alarms."""
    tz = ZoneInfo(timezone_name)
    cal = Calendar()
    cal.add("prodid", "-//calprep//Calendar-to-Prep Reminders//EN")
    cal.add("version", "2.0")
    cal.add("calscale", "GREGORIAN")
    cal.add("x-wr-calname", "Calendar-to-Prep Reminders")

    # Schedule prep blocks sequentially starting at 08:30 on each due_date
    day_cursors: dict[date, datetime] = {}

    for task in tasks:
        if task.is_completed or task.task_type != "prep":
            continue

        cursor = day_cursors.get(
            task.due_date,
            datetime.combine(task.due_date, time(8, 30), tzinfo=tz),
        )
        duration = timedelta(minutes=max(10, task.estimated_minutes))
        end_dt = cursor + duration
        day_cursors[task.due_date] = end_dt + timedelta(minutes=10)

        ev = Event()
        ev.add("uid", f"calprep-reminder-{task.id}@calprep.local")
        ev.add("dtstamp", datetime.now(tz))
        ev.add("dtstart", cursor)
        ev.add("dtend", end_dt)
        ev.add("summary", f"[Prep] {task.title.removeprefix('Prep: ')}")
        desc = f"{task.due_time_label} | Priority: {task.priority.upper()}\n\n{task.details}"
        if task.meeting_url:
            desc += f"\n\nMeeting link: {task.meeting_url}"
        ev.add("description", desc)

        alarm = Alarm()
        alarm.add("action", "DISPLAY")
        alarm.add("description", f"Time to prep: {task.title}")
        alarm.add("trigger", timedelta(minutes=-15))
        ev.add_component(alarm)

        cal.add_component(ev)

    return cal.to_ical().decode("utf-8")

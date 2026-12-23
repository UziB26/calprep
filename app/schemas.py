"""Strict Pydantic v2 schemas for Calendar-to-Prep."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

MeetingCategory = Literal[
    "client_meeting",
    "standup_sync",
    "technical_review",
    "one_on_one",
    "workshop_demo",
    "admin_focus",
    "personal_other",
]

PriorityLevel = Literal["high", "medium", "low"]
TaskType = Literal["prep", "meeting", "followup"]
CalendarSource = Literal["ics", "ics_feed", "outlook_graph", "google_calendar"]
SyncStateLabel = Literal["idle", "syncing", "ok", "not_modified", "error"]


class RawCalendarEvent(BaseModel):
    """Normalized calendar event ingested from .ics or an external calendar adapter."""

    uid: str
    title: str
    start_dt: datetime
    end_dt: datetime
    description: str = ""
    location: str = ""
    organizer: str = ""
    attendees: list[str] = Field(default_factory=list)
    is_all_day: bool = False
    is_recurring: bool = False
    meeting_url: str | None = None
    source: CalendarSource = "ics"
    is_noise: bool = False
    noise_reason: str | None = None


class ChecklistItem(BaseModel):
    """Individual checkable action item inside a meeting prep task."""

    text: str
    done: bool = False


class PrepTask(BaseModel):
    """Actionable prep, meeting, or follow-up item shown on the user's task board."""

    id: str
    event_uid: str
    task_type: TaskType
    title: str
    details: str
    due_date: date
    due_time_label: str
    priority: PriorityLevel
    estimated_minutes: int
    is_completed: bool = False
    is_pinned: bool = False
    meeting_category: MeetingCategory | None = None
    meeting_url: str | None = None
    checklist_items: list[ChecklistItem] = Field(default_factory=list)
    talking_points: list[str] = Field(default_factory=list)


class GeneratedMeetingPlan(BaseModel):
    """Structured LLM meeting preparation plan produced by Spark or another LLM."""

    event_uid: str
    meeting_category: MeetingCategory
    should_skip: bool
    skip_reason: str | None = None
    recommended_prep_offset_days: int
    prep_summary: str
    prep_items: list[str] = Field(default_factory=list)
    talking_points: list[str] = Field(default_factory=list)
    priority: PriorityLevel
    estimated_prep_minutes: int


class UserPreferences(BaseModel):
    """User-configurable timing and filtering preferences."""

    global_prep_offset_days: int = 1
    category_offsets: dict[str, int] = Field(default_factory=dict)
    include_meeting_day_task: bool = True
    skip_weekend_prep: bool = True
    hide_solo_blocks: bool = True
    days_ahead: int = 7


class ProviderInfo(BaseModel):
    """Active LLM provider status surfaced to the UI."""

    provider: str
    display_name: str
    model: str
    badge: str
    base_url: str
    streaming: bool
    configured: bool


class TaskGroups(BaseModel):
    """Tasks grouped into calendar-aware buckets."""

    overdue: list[PrepTask] = Field(default_factory=list)
    today: list[PrepTask] = Field(default_factory=list)
    tomorrow: list[PrepTask] = Field(default_factory=list)
    later_this_week: list[PrepTask] = Field(default_factory=list)


class SyncConfig(BaseModel):
    """User configuration for background private calendar monitoring."""

    feed_url: str = ""
    auto_sync_enabled: bool = False
    sync_interval_minutes: int = Field(default=15, ge=1, le=1440)


class SyncConfigUpdateRequest(SyncConfig):
    """Request payload for PUT /api/sync/config."""

    sync_immediately: bool = True


class SyncStatus(BaseModel):
    """Live background monitor status surfaced to the UI."""

    enabled: bool = False
    feed_configured: bool = False
    masked_feed_url: str = ""
    interval_minutes: int = 15
    status: SyncStateLabel = "idle"
    last_sync_at: str | None = None
    next_sync_at: str | None = None
    last_summary: str = ""
    last_error: str | None = None
    added_count: int = 0
    updated_count: int = 0
    rescheduled_count: int = 0
    removed_count: int = 0
    llm_calls: int = 0


class SyncResultResponse(BaseModel):
    """Response payload returned after a manual or scheduled calendar sync."""

    status: SyncStateLabel
    summary: str
    added: int = 0
    updated: int = 0
    rescheduled: int = 0
    removed: int = 0
    unchanged: int = 0
    filtered_noise: int = 0
    llm_calls: int = 0
    llm_used: bool = False
    notice: str | None = None
    error: str | None = None
    sync: SyncStatus


class AppStateResponse(BaseModel):
    """Full state payload for GET /api/state."""

    today: date
    provider: ProviderInfo
    preferences: UserPreferences
    events: list[RawCalendarEvent]
    plans: dict[str, GeneratedMeetingPlan]
    tasks: TaskGroups
    latest_brief: dict[str, str] | None = None
    sync: SyncStatus = Field(default_factory=SyncStatus)
    sync_config: SyncConfig = Field(default_factory=SyncConfig)


class IcsPasteRequest(BaseModel):
    """Request payload for importing raw pasted .ics text."""

    ics_text: str
    clear_existing: bool = False


class ImportResultResponse(BaseModel):
    """Summary returned after importing and planning a calendar."""

    imported_events: int
    filtered_noise_events: int
    generated_tasks: int
    llm_used: bool
    provider_badge: str
    notice: str | None = None


class BriefRequest(BaseModel):
    """Request payload for generating a Spark daily brief."""

    target_date: date | None = None


class DailyBriefResponse(BaseModel):
    """Response payload for POST /api/brief."""

    target_date: date
    brief: str
    provider: str
    model: str
    llm_used: bool

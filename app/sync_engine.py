"""Incremental calendar sync engine and background monitor for private .ics feeds."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo

import httpx

from app.calendar_ingest import parse_ics_text
from app.config import Settings
from app.db import Database
from app.llm_client import AsyncLLMClient
from app.planner import generate_meeting_plans, reschedule_all_tasks
from app.schemas import RawCalendarEvent, SyncConfig, SyncResultResponse, SyncStatus

logger = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def normalize_feed_url(url: str) -> str:
    """Normalize calendar subscription URLs (e.g. converting webcal:// to https://)."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    lower = cleaned.lower()
    if lower.startswith("webcals://"):
        cleaned = "https://" + cleaned[len("webcals://") :]
    elif lower.startswith("webcal://"):
        cleaned = "https://" + cleaned[len("webcal://") :]

    parsed = urlparse(cleaned)
    if parsed.scheme not in {"https", "http", "file"}:
        raise ValueError(
            "Calendar link must start with https://, http://, or webcal:// "
            "(copy the ICS link from Outlook, Google Calendar, or Apple Calendar)."
        )
    if parsed.scheme in {"https", "http"} and not parsed.netloc:
        raise ValueError("Calendar link is missing a valid host name.")
    return cleaned


def mask_feed_url(url: str) -> str:
    """Redact private secret path segments from a calendar subscription URL for safe display."""
    cleaned = url.strip()
    if not cleaned:
        return ""
    try:
        normalized = normalize_feed_url(cleaned)
    except ValueError:
        return cleaned[:32] + "…" if len(cleaned) > 32 else cleaned

    parsed = urlparse(normalized)
    if parsed.scheme == "file":
        return f"file://…/{Path(unquote(parsed.path)).name}"

    parts = [p for p in parsed.path.split("/") if p]
    masked_parts: list[str] = []
    for idx, segment in enumerate(parts):
        # Keep short structural segments and the final filename; redact long secret tokens
        is_last = idx == len(parts) - 1
        if segment.lower().startswith("private-"):
            masked_parts.append("private-••••")
        elif len(segment) >= 16 and not (is_last and segment.lower().endswith(".ics")):
            masked_parts.append("••••")
        else:
            masked_parts.append(segment)

    path_str = "/" + "/".join(masked_parts) if masked_parts else ""
    return f"{parsed.scheme}://{parsed.netloc}{path_str}"


def compute_event_hashes(event: RawCalendarEvent) -> tuple[str, str]:
    """Compute separate (content_hash, schedule_hash) fingerprints for incremental diffing.

    - `content_hash` changes when title/description/attendees/location/noise change (triggers LLM).
    - `schedule_hash` changes when start/end time moves (triggers deterministic reschedule only).
    """
    content_payload = json.dumps(
        {
            "title": event.title,
            "description": event.description,
            "location": event.location,
            "organizer": event.organizer,
            "attendees": sorted(event.attendees),
            "meeting_url": event.meeting_url,
            "is_noise": event.is_noise,
        },
        sort_keys=True,
    )
    schedule_payload = json.dumps(
        {
            "start_dt": event.start_dt.isoformat(),
            "end_dt": event.end_dt.isoformat(),
            "is_all_day": event.is_all_day,
        },
        sort_keys=True,
    )
    content_hash = hashlib.sha256(content_payload.encode("utf-8")).hexdigest()[:24]
    schedule_hash = hashlib.sha256(schedule_payload.encode("utf-8")).hexdigest()[:24]
    return content_hash, schedule_hash


@dataclass
class FeedFetchResult:
    ics_text: str | None = None
    not_modified: bool = False
    etag: str | None = None
    last_modified: str | None = None


async def fetch_ics_feed(
    url: str,
    *,
    etag: str | None = None,
    last_modified: str | None = None,
    http_client: httpx.AsyncClient | None = None,
) -> FeedFetchResult:
    """Fetch a private .ics calendar subscription URL with conditional HTTP caching."""
    normalized = normalize_feed_url(url)
    parsed = urlparse(normalized)

    if parsed.scheme == "file":
        file_path = Path(unquote(parsed.path))
        if not file_path.exists():
            raise FileNotFoundError(f"Local calendar file not found: {file_path}")
        return FeedFetchResult(ics_text=file_path.read_text(encoding="utf-8"))

    headers: dict[str, str] = {
        "User-Agent": "calprep/0.1 (Calendar-to-Prep)",
        "Accept": "text/calendar, text/plain;q=0.9, */*;q=0.5",
    }
    if etag:
        headers["If-None-Match"] = etag
    if last_modified:
        headers["If-Modified-Since"] = last_modified

    owns_client = http_client is None
    client = http_client or httpx.AsyncClient(follow_redirects=True, timeout=30.0)
    try:
        response = await client.get(normalized, headers=headers)
        if response.status_code == 304:
            return FeedFetchResult(
                not_modified=True,
                etag=response.headers.get("etag") or etag,
                last_modified=response.headers.get("last-modified") or last_modified,
            )
        if response.status_code in {401, 403}:
            raise RuntimeError(
                "Calendar feed returned access denied (HTTP "
                f"{response.status_code}). Check that the private ICS link is still published."
            )
        if response.status_code == 404:
            raise RuntimeError(
                "Calendar feed not found (HTTP 404). Verify your Outlook/Google private ICS link."
            )
        response.raise_for_status()
        return FeedFetchResult(
            ics_text=response.text,
            not_modified=False,
            etag=response.headers.get("etag"),
            last_modified=response.headers.get("last-modified"),
        )
    finally:
        if owns_client:
            await client.aclose()


def _format_sync_summary(
    *,
    added: int,
    updated: int,
    rescheduled: int,
    removed: int,
    unchanged: int,
    not_modified: bool = False,
) -> str:
    if not_modified:
        return "Up to date (no changes since last check)"
    parts: list[str] = []
    if added:
        parts.append(f"+{added} new")
    if updated:
        parts.append(f"{updated} updated")
    if rescheduled:
        parts.append(f"{rescheduled} moved")
    if removed:
        parts.append(f"{removed} removed")
    if not parts:
        return f"Up to date ({unchanged} event{'s' if unchanged != 1 else ''} unchanged)"
    return " · ".join(parts)


class CalendarSyncEngine:
    """Incremental private-calendar sync engine with content/schedule change detection."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: Database,
        llm_client: AsyncLLMClient | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.llm_client = llm_client
        self._http_client = http_client
        self._lock = asyncio.Lock()
        self._next_sync_at: str | None = None

    def get_config(self) -> SyncConfig:
        return self.db.get_sync_config(
            default_feed_url=self.settings.CALENDAR_FEED_URL,
            default_auto_sync=self.settings.AUTO_SYNC_ENABLED,
            default_interval_minutes=self.settings.SYNC_INTERVAL_MINUTES,
        )

    def get_status(self) -> SyncStatus:
        cfg = self.get_config()
        state = self.db.get_sync_state()
        counts = state.get("counts") or {}
        if not isinstance(counts, dict):
            counts = {}

        return SyncStatus(
            enabled=cfg.auto_sync_enabled and bool(cfg.feed_url.strip()),
            feed_configured=bool(cfg.feed_url.strip()),
            masked_feed_url=mask_feed_url(cfg.feed_url),
            interval_minutes=cfg.sync_interval_minutes,
            status=str(state.get("status", "idle")),  # type: ignore[arg-type]
            last_sync_at=state.get("last_sync_at"),  # type: ignore[arg-type]
            next_sync_at=self._next_sync_at if cfg.auto_sync_enabled and cfg.feed_url else None,
            last_summary=str(state.get("last_summary", "")),
            last_error=state.get("last_error"),  # type: ignore[arg-type]
            added_count=int(counts.get("added", 0)),
            updated_count=int(counts.get("updated", 0)),
            rescheduled_count=int(counts.get("rescheduled", 0)),
            removed_count=int(counts.get("removed", 0)),
            llm_calls=int(counts.get("llm_calls", 0)),
        )

    def set_next_sync_at(self, dt: datetime | None) -> None:
        self._next_sync_at = dt.isoformat() if dt else None

    async def sync_once(
        self,
        *,
        reference_date: date | None = None,
        force: bool = False,
    ) -> SyncResultResponse:
        """Fetch the configured private calendar feed and incrementally update events & tasks."""
        async with self._lock:
            cfg = self.get_config()
            if not cfg.feed_url.strip():
                raise ValueError("No private calendar link configured yet.")

            state = self.db.get_sync_state()
            self.db.save_sync_state(
                status="syncing",
                last_summary="Checking calendar for changes…",
                last_error=None,
            )

            now_iso = _utc_now().isoformat()
            try:
                fetched = await fetch_ics_feed(
                    cfg.feed_url,
                    etag=None if force else state.get("etag"),  # type: ignore[arg-type]
                    last_modified=(
                        None if force else state.get("last_modified")  # type: ignore[arg-type]
                    ),
                    http_client=self._http_client,
                )

                if fetched.not_modified:
                    summary = _format_sync_summary(
                        added=0,
                        updated=0,
                        rescheduled=0,
                        removed=0,
                        unchanged=0,
                        not_modified=True,
                    )
                    self.db.save_sync_state(
                        status="not_modified",
                        last_sync_at=now_iso,
                        last_summary=summary,
                        last_error=None,
                        etag=fetched.etag,
                        last_modified=fetched.last_modified,
                        counts={
                            "added": 0,
                            "updated": 0,
                            "rescheduled": 0,
                            "removed": 0,
                            "llm_calls": 0,
                        },
                    )
                    return SyncResultResponse(
                        status="not_modified",
                        summary=summary,
                        sync=self.get_status(),
                    )

                today = reference_date or datetime.now(
                    ZoneInfo(self.settings.DEFAULT_TIMEZONE)
                ).date()
                prefs = self.db.get_preferences(
                    default_offset_days=self.settings.DEFAULT_PREP_OFFSET_DAYS,
                    default_skip_weekend=self.settings.SKIP_WEEKEND_PREP,
                )

                raw_events = parse_ics_text(
                    fetched.ics_text or "",
                    days_ahead=prefs.days_ahead,
                    timezone_name=self.settings.DEFAULT_TIMEZONE,
                    reference_date=today,
                    include_noise=True,
                )
                feed_events = [ev.model_copy(update={"source": "ics_feed"}) for ev in raw_events]

                existing_hashes = self.db.get_event_hashes(source="ics_feed")
                existing_plans = self.db.get_meeting_plans()

                added_events: list[RawCalendarEvent] = []
                content_changed_events: list[RawCalendarEvent] = []
                rescheduled_events: list[RawCalendarEvent] = []
                unchanged_events: list[RawCalendarEvent] = []
                new_hashes: dict[str, tuple[str, str]] = {}

                for ev in feed_events:
                    c_hash, s_hash = compute_event_hashes(ev)
                    new_hashes[ev.uid] = (c_hash, s_hash)

                    if ev.uid not in existing_hashes:
                        added_events.append(ev)
                    else:
                        prev_c_hash, prev_s_hash = existing_hashes[ev.uid]
                        if ev.uid not in existing_plans or prev_c_hash != c_hash:
                            content_changed_events.append(ev)
                        elif prev_s_hash != s_hash:
                            rescheduled_events.append(ev)
                        else:
                            unchanged_events.append(ev)

                current_uids = {ev.uid for ev in feed_events}
                removed_uids = [uid for uid in existing_hashes if uid not in current_uids]

                events_needing_plan = added_events + content_changed_events
                llm_used = False
                notice: str | None = None
                llm_calls = 0

                if events_needing_plan:
                    use_llm = self.settings.is_llm_configured and self.llm_client is not None
                    if use_llm:
                        llm_calls = sum(
                            1
                            for ev in events_needing_plan
                            if not (ev.is_noise and prefs.hide_solo_blocks)
                        )
                    new_plans, llm_used, notice = await generate_meeting_plans(
                        events_needing_plan,
                        prefs=prefs,
                        llm_client=self.llm_client,
                        use_llm=use_llm,
                    )
                else:
                    new_plans = []

                # Persist incremental changes atomically across tables
                if removed_uids:
                    self.db.delete_events(removed_uids)
                if feed_events:
                    self.db.upsert_events(feed_events)
                    self.db.update_event_hashes(new_hashes)
                if new_plans:
                    self.db.upsert_meeting_plans(new_plans)

                # Deterministically rebuild tasks if anything changed (preserves completed state)
                if added_events or content_changed_events or rescheduled_events or removed_uids:
                    all_events = self.db.get_events()
                    all_plans = self.db.get_meeting_plans()
                    rebuilt_tasks = reschedule_all_tasks(all_events, all_plans, prefs)
                    self.db.sync_rescheduled_tasks(rebuilt_tasks)

                filtered_noise = sum(1 for ev in feed_events if ev.is_noise)
                summary = _format_sync_summary(
                    added=len(added_events),
                    updated=len(content_changed_events),
                    rescheduled=len(rescheduled_events),
                    removed=len(removed_uids),
                    unchanged=len(unchanged_events),
                )
                counts = {
                    "added": len(added_events),
                    "updated": len(content_changed_events),
                    "rescheduled": len(rescheduled_events),
                    "removed": len(removed_uids),
                    "llm_calls": llm_calls if llm_used else 0,
                }
                self.db.save_sync_state(
                    status="ok",
                    last_sync_at=now_iso,
                    last_summary=summary,
                    last_error=None,
                    etag=fetched.etag,
                    last_modified=fetched.last_modified,
                    counts=counts,
                )
                return SyncResultResponse(
                    status="ok",
                    summary=summary,
                    added=len(added_events),
                    updated=len(content_changed_events),
                    rescheduled=len(rescheduled_events),
                    removed=len(removed_uids),
                    unchanged=len(unchanged_events),
                    filtered_noise=filtered_noise,
                    llm_calls=counts["llm_calls"],
                    llm_used=llm_used,
                    notice=notice,
                    sync=self.get_status(),
                )
            except Exception as exc:
                err_msg = str(exc)
                logger.warning("Calendar sync failed: %s", err_msg)
                self.db.save_sync_state(
                    status="error",
                    last_sync_at=now_iso,
                    last_summary="Sync failed",
                    last_error=err_msg,
                    counts={},
                )
                return SyncResultResponse(
                    status="error",
                    summary="Sync failed",
                    error=err_msg,
                    sync=self.get_status(),
                )


class CalendarMonitor:
    """Background polling agent that keeps the prep board synced with a private calendar feed."""

    def __init__(
        self,
        engine: CalendarSyncEngine,
        *,
        interval_seconds_override: float | None = None,
    ) -> None:
        self.engine = engine
        self._interval_override = interval_seconds_override
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="calprep-calendar-monitor")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=3.0)
            except TimeoutError:
                self._task.cancel()
            self._task = None
        self.engine.set_next_sync_at(None)

    def notify_config_changed(self) -> None:
        """Wake the background loop immediately after sync settings change."""
        self._wake_event.set()

    async def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._wake_event.clear()
            cfg = self.engine.get_config()

            if not cfg.auto_sync_enabled or not cfg.feed_url.strip():
                self.engine.set_next_sync_at(None)
                await self._wake_event.wait()
                continue

            # Determine wait duration based on last_sync_at so startup doesn't hammer feeds
            interval_sec = (
                self._interval_override
                if self._interval_override is not None
                else float(max(60, cfg.sync_interval_minutes * 60))
            )
            state = self.engine.db.get_sync_state()
            last_sync_raw = state.get("last_sync_at")
            wait_sec = 0.0
            if isinstance(last_sync_raw, str) and last_sync_raw:
                try:
                    last_dt = datetime.fromisoformat(last_sync_raw)
                    elapsed = (_utc_now() - last_dt).total_seconds()
                    wait_sec = max(0.0, interval_sec - elapsed)
                except ValueError:
                    wait_sec = 0.0

            if wait_sec > 0:
                self.engine.set_next_sync_at(_utc_now() + timedelta(seconds=wait_sec))
                try:
                    await asyncio.wait_for(self._wake_event.wait(), timeout=wait_sec)
                    continue
                except TimeoutError:
                    pass

            if self._stop_event.is_set():
                break

            try:
                await self.engine.sync_once()
            except Exception as exc:
                logger.warning("Background calendar monitor tick error: %s", exc)

            next_run = _utc_now() + timedelta(seconds=interval_sec)
            self.engine.set_next_sync_at(next_run)
            try:
                await asyncio.wait_for(self._wake_event.wait(), timeout=interval_sec)
            except TimeoutError:
                pass

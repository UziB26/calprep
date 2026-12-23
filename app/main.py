"""FastAPI backend and REST API for Calendar-to-Prep (calprep)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date, datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles

from app.calendar_ingest import generate_demo_week_ics, parse_ics_text
from app.config import Settings, get_settings
from app.db import Database
from app.exporter import export_tasks_to_ics, export_tasks_to_markdown
from app.llm_client import AsyncLLMClient
from app.planner import (
    generate_daily_brief,
    generate_meeting_plans,
    group_tasks_by_bucket,
    reschedule_all_tasks,
)
from app.schemas import (
    AppStateResponse,
    BriefRequest,
    DailyBriefResponse,
    ImportResultResponse,
    PrepTask,
    ProviderInfo,
    SyncConfig,
    SyncConfigUpdateRequest,
    SyncResultResponse,
    SyncStatus,
    UserPreferences,
)
from app.sync_engine import CalendarMonitor, CalendarSyncEngine, normalize_feed_url

STATIC_DIR = Path(__file__).resolve().parent / "static"


def _local_today(settings: Settings) -> date:
    return datetime.now(ZoneInfo(settings.DEFAULT_TIMEZONE)).date()


def _provider_info(settings: Settings) -> ProviderInfo:
    return ProviderInfo(
        provider=settings.resolved_provider,
        display_name=settings.provider_display_name,
        model=settings.resolved_model,
        badge=settings.provider_badge,
        base_url=settings.resolved_base_url,
        streaming=settings.resolved_stream,
        configured=settings.is_llm_configured,
    )


def create_app(
    *,
    settings: Settings | None = None,
    db: Database | None = None,
    llm_client: AsyncLLMClient | None = None,
    http_client: httpx.AsyncClient | None = None,
    enable_monitor: bool = True,
) -> FastAPI:
    """Create and configure the Calendar-to-Prep FastAPI application."""
    cfg = settings or get_settings()
    database = db or Database(cfg.DATABASE_PATH)
    client = llm_client or AsyncLLMClient(cfg)
    sync_engine = CalendarSyncEngine(
        settings=cfg,
        db=database,
        llm_client=client,
        http_client=http_client,
    )
    monitor = CalendarMonitor(sync_engine)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if enable_monitor:
            monitor.start()
        try:
            yield
        finally:
            if enable_monitor:
                await monitor.stop()

    app = FastAPI(
        title="Calendar-to-Prep (calprep)",
        version="0.1.0",
        description=(
            "Turn upcoming meetings into concrete, prioritized prep checklists powered by Spark."
        ),
        lifespan=lifespan,
    )

    app.state.settings = cfg
    app.state.db = database
    app.state.llm_client = client
    app.state.sync_engine = sync_engine
    app.state.monitor = monitor

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/", include_in_schema=False)
    async def serve_index() -> FileResponse:
        index_path = STATIC_DIR / "index.html"
        if not index_path.exists():
            raise HTTPException(status_code=404, detail="Frontend assets not found.")
        return FileResponse(index_path)

    @app.get("/api/health")
    async def health() -> dict[str, object]:
        return {
            "status": "ok",
            "db_ok": database.health_check(),
            "provider": _provider_info(cfg).model_dump(),
        }

    @app.get("/api/state", response_model=AppStateResponse)
    async def get_state() -> AppStateResponse:
        today = _local_today(cfg)
        prefs = database.get_preferences(
            default_offset_days=cfg.DEFAULT_PREP_OFFSET_DAYS,
            default_skip_weekend=cfg.SKIP_WEEKEND_PREP,
        )
        events = database.get_events()
        plans = database.get_meeting_plans()
        tasks = database.get_tasks()
        grouped = group_tasks_by_bucket(tasks, today=today)
        latest_brief = database.get_brief(today)

        return AppStateResponse(
            today=today,
            provider=_provider_info(cfg),
            preferences=prefs,
            events=events,
            plans=plans,
            tasks=grouped,
            latest_brief=latest_brief,
            sync=sync_engine.get_status(),
            sync_config=sync_engine.get_config(),
        )

    async def _ingest_and_plan(
        ics_content: str, *, clear_existing: bool = False
    ) -> ImportResultResponse:
        today = _local_today(cfg)
        prefs = database.get_preferences(
            default_offset_days=cfg.DEFAULT_PREP_OFFSET_DAYS,
            default_skip_weekend=cfg.SKIP_WEEKEND_PREP,
        )

        try:
            events = parse_ics_text(
                ics_content,
                days_ahead=prefs.days_ahead,
                timezone_name=cfg.DEFAULT_TIMEZONE,
                reference_date=today,
                include_noise=True,
            )
        except Exception as exc:
            raise HTTPException(
                status_code=400, detail=f"Invalid .ics calendar data: {exc}"
            ) from exc

        if clear_existing:
            database.clear_calendar_data()

        if not events:
            return ImportResultResponse(
                imported_events=0,
                filtered_noise_events=0,
                generated_tasks=0,
                llm_used=False,
                provider_badge=cfg.provider_badge,
                notice=f"No events found within the next {prefs.days_ahead} days.",
            )

        plans, llm_used, notice = await generate_meeting_plans(
            events,
            prefs=prefs,
            llm_client=client,
            use_llm=cfg.is_llm_configured,
        )
        plans_map = {p.event_uid: p for p in plans}
        tasks = reschedule_all_tasks(events, plans_map, prefs)

        database.upsert_events(events)
        database.upsert_meeting_plans(plans)
        database.upsert_tasks(tasks, preserve_state=True)

        noise_count = sum(1 for e in events if e.is_noise)
        return ImportResultResponse(
            imported_events=len(events),
            filtered_noise_events=noise_count,
            generated_tasks=len(tasks),
            llm_used=llm_used,
            provider_badge=cfg.provider_badge,
            notice=notice,
        )

    @app.post("/api/import/ics", response_model=ImportResultResponse)
    async def import_ics(
        request: Request,
        file: Annotated[UploadFile | None, File()] = None,
        ics_text: Annotated[str | None, Form()] = None,
        clear_existing: Annotated[bool, Form()] = False,
    ) -> ImportResultResponse:
        raw_content = ""
        clear = clear_existing

        content_type = request.headers.get("content-type", "").lower()
        if "application/json" in content_type:
            body = await request.json()
            raw_content = str(body.get("ics_text", "") or "")
            clear = bool(body.get("clear_existing", False))
        elif file is not None:
            raw_bytes = await file.read()
            raw_content = raw_bytes.decode("utf-8", errors="replace")
        elif ics_text is not None:
            raw_content = ics_text

        if not raw_content.strip():
            raise HTTPException(
                status_code=400,
                detail="Please upload an .ics file or paste valid .ics text.",
            )

        return await _ingest_and_plan(raw_content, clear_existing=clear)

    @app.post("/api/import/demo", response_model=ImportResultResponse)
    async def import_demo_week() -> ImportResultResponse:
        today = _local_today(cfg)
        demo_ics = generate_demo_week_ics(
            reference_date=today,
            timezone_name=cfg.DEFAULT_TIMEZONE,
        )
        return await _ingest_and_plan(demo_ics, clear_existing=True)

    @app.post("/api/tasks/{task_id:path}/subtasks/{index}/toggle", response_model=PrepTask)
    async def toggle_subtask(task_id: str, index: int) -> PrepTask:
        try:
            updated = database.toggle_subtask(task_id, index)
        except IndexError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not updated:
            raise HTTPException(status_code=404, detail=f"Task not found: {task_id}")
        return updated

    @app.post("/api/tasks/{task_id:path}/toggle", response_model=PrepTask)
    async def toggle_task(task_id: str) -> PrepTask:
        updated = database.toggle_task(task_id)
        if not updated:
            raise HTTPException(status_code=404, detail=f"Task not found: {task_id}")
        return updated

    @app.post("/api/tasks/{task_id:path}/pin", response_model=PrepTask)
    async def pin_task(task_id: str) -> PrepTask:
        updated = database.toggle_pin(task_id)
        if not updated:
            raise HTTPException(status_code=404, detail=f"Task not found: {task_id}")
        return updated

    @app.put("/api/preferences", response_model=AppStateResponse)
    async def update_preferences(prefs: UserPreferences) -> AppStateResponse:
        """Save preferences and deterministically reschedule uncompleted tasks without LLM calls."""
        saved_prefs = database.save_preferences(prefs)
        events = database.get_events()
        plans = database.get_meeting_plans()
        rescheduled = reschedule_all_tasks(events, plans, saved_prefs)
        database.sync_rescheduled_tasks(rescheduled)
        return await get_state()

    @app.get("/api/sync/status", response_model=SyncStatus)
    async def get_sync_status() -> SyncStatus:
        return sync_engine.get_status()

    @app.put("/api/sync/config", response_model=SyncResultResponse)
    async def update_sync_config(payload: SyncConfigUpdateRequest) -> SyncResultResponse:
        feed_url = payload.feed_url.strip()
        if feed_url:
            try:
                feed_url = normalize_feed_url(feed_url)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        saved = database.save_sync_config(
            SyncConfig(
                feed_url=feed_url,
                auto_sync_enabled=payload.auto_sync_enabled and bool(feed_url),
                sync_interval_minutes=payload.sync_interval_minutes,
            )
        )
        monitor.notify_config_changed()

        if payload.sync_immediately and saved.feed_url:
            return await sync_engine.sync_once(force=True)

        summary = (
            f"Auto-sync enabled (every {saved.sync_interval_minutes} min)"
            if saved.auto_sync_enabled
            else "Auto-sync paused"
        )
        return SyncResultResponse(
            status="idle",
            summary=summary,
            sync=sync_engine.get_status(),
        )

    @app.post("/api/sync/now", response_model=SyncResultResponse)
    async def sync_now(force: bool = False) -> SyncResultResponse:
        cfg_sync = sync_engine.get_config()
        if not cfg_sync.feed_url.strip():
            raise HTTPException(
                status_code=400,
                detail=(
                    "No private calendar link configured. "
                    "Add your Outlook ICS link in Settings."
                ),
            )
        return await sync_engine.sync_once(force=force)

    @app.post("/api/brief", response_model=DailyBriefResponse)
    async def create_daily_brief(payload: BriefRequest | None = None) -> DailyBriefResponse:
        target = payload.target_date if payload and payload.target_date else _local_today(cfg)
        tasks = database.get_tasks()
        brief_text, llm_used = await generate_daily_brief(
            target_date=target,
            tasks=tasks,
            llm_client=client,
            settings=cfg,
        )
        database.save_brief(
            brief_date=target,
            content=brief_text,
            provider=cfg.resolved_provider,
            model=cfg.resolved_model,
        )
        return DailyBriefResponse(
            target_date=target,
            brief=brief_text,
            provider=cfg.resolved_provider,
            model=cfg.resolved_model,
            llm_used=llm_used,
        )

    @app.get("/api/export/markdown", response_class=PlainTextResponse)
    async def export_markdown() -> Response:
        today = _local_today(cfg)
        tasks = database.get_tasks()
        md = export_tasks_to_markdown(tasks, today=today)
        return Response(
            content=md,
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="calprep-plan.md"'},
        )

    @app.get("/api/export/ics")
    async def export_ics() -> Response:
        tasks = database.get_tasks()
        ics_str = export_tasks_to_ics(tasks, timezone_name=cfg.DEFAULT_TIMEZONE)
        return Response(
            content=ics_str,
            media_type="text/calendar; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="calprep-reminders.ics"'},
        )

    return app


app = create_app()

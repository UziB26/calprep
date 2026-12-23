"""Typer CLI for Calendar-to-Prep (`ui`, `import-ics`, `doctor`)."""

from __future__ import annotations

import asyncio
import threading
import time
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Annotated
from zoneinfo import ZoneInfo

import typer
import uvicorn
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from app.calendar_ingest import generate_demo_week_ics, parse_ics_file, parse_ics_text
from app.config import Settings
from app.db import Database
from app.exporter import export_tasks_to_ics, export_tasks_to_markdown
from app.llm_client import AsyncLLMClient
from app.planner import generate_meeting_plans, reschedule_all_tasks
from app.schemas import SyncConfig
from app.sync_engine import CalendarSyncEngine, mask_feed_url, normalize_feed_url

cli = typer.Typer(
    name="calprep",
    help="Calendar-to-Prep: Turn upcoming meetings into concrete prep checklists powered by Spark.",
    no_args_is_help=True,
)
console = Console()


@cli.command()
def ui(
    port: Annotated[
        int, typer.Option("--port", "-p", help="Local port for the web server.")
    ] = 8085,
    host: Annotated[str, typer.Option("--host", help="Bind host address.")] = "127.0.0.1",
    no_browser: Annotated[
        bool, typer.Option("--no-browser", help="Do not auto-open the browser.")
    ] = False,
) -> None:
    """Launch the Calendar-to-Prep local web app and open it in the browser."""
    settings = Settings()
    url = f"http://{host}:{port}"
    console.print(
        Panel.fit(
            f"[bold]Calendar-to-Prep (calprep)[/bold]\n"
            f"URL: [cyan]{url}[/cyan]\n"
            f"LLM: [magenta]{settings.provider_badge}[/magenta] "
            f"({'configured' if settings.is_llm_configured else 'no API key — local fallback'})",
            border_style="blue",
        )
    )

    if not no_browser:

        def _open_browser() -> None:
            time.sleep(0.8)
            webbrowser.open(url)

        threading.Thread(target=_open_browser, daemon=True).start()

    uvicorn.run("app.main:app", host=host, port=port, reload=False)


@cli.command("import-ics")
def import_ics(
    file: Annotated[
        Path,
        typer.Argument(exists=True, readable=True, help="Path to an .ics calendar file."),
    ],
    offset_days: Annotated[
        int | None,
        typer.Option(
            "--offset-days",
            help="Override global prep lead time in days (0=same morning, 1=day before, 2=2 days).",
        ),
    ] = None,
    out_md: Annotated[
        Path | None,
        typer.Option("--out-md", help="Write the generated prep checklist to a Markdown file."),
    ] = None,
    out_ics: Annotated[
        Path | None,
        typer.Option("--out-ics", help="Write reminder prep blocks to an .ics file."),
    ] = None,
    days_ahead: Annotated[
        int | None,
        typer.Option("--days-ahead", help="Lookahead window in days."),
    ] = None,
    no_llm: Annotated[
        bool,
        typer.Option("--no-llm", help="Skip LLM calls and use deterministic local planner."),
    ] = False,
) -> None:
    """Headless CLI: import an .ics calendar, generate Spark prep plans, and optionally export."""
    settings = Settings()
    db = Database(settings.DATABASE_PATH)
    prefs = db.get_preferences(
        default_offset_days=settings.DEFAULT_PREP_OFFSET_DAYS,
        default_skip_weekend=settings.SKIP_WEEKEND_PREP,
    )
    if offset_days is not None:
        prefs = prefs.model_copy(update={"global_prep_offset_days": offset_days})
        db.save_preferences(prefs)
    if days_ahead is not None:
        prefs = prefs.model_copy(update={"days_ahead": days_ahead})
        db.save_preferences(prefs)

    today = datetime.now(ZoneInfo(settings.DEFAULT_TIMEZONE)).date()
    events = parse_ics_file(
        file,
        days_ahead=prefs.days_ahead,
        timezone_name=settings.DEFAULT_TIMEZONE,
        reference_date=today,
        include_noise=True,
    )
    if not events:
        console.print(
            f"[yellow]No upcoming events found in {file} within "
            f"the next {prefs.days_ahead} days.[/yellow]"
        )
        raise typer.Exit(code=0)

    use_llm = (not no_llm) and settings.is_llm_configured

    async def _run() -> tuple[list, bool, str | None]:
        client = AsyncLLMClient(settings)
        try:
            return await generate_meeting_plans(
                events,
                prefs=prefs,
                llm_client=client,
                use_llm=use_llm,
            )
        finally:
            await client.close()

    with console.status(
        f"Planning {len(events)} calendar events with {settings.provider_badge}..."
    ):
        plans, llm_used, notice = asyncio.run(_run())

    plans_map = {p.event_uid: p for p in plans}
    tasks = reschedule_all_tasks(events, plans_map, prefs)

    db.upsert_events(events)
    db.upsert_meeting_plans(plans)
    db.upsert_tasks(tasks, preserve_state=True)

    table = Table(title=f"Calendar-to-Prep Plan ({settings.provider_badge})")
    table.add_column("Due Date", style="cyan", no_wrap=True)
    table.add_column("Type", style="magenta", no_wrap=True)
    table.add_column("Task", style="bold")
    table.add_column("Timing", style="yellow")
    table.add_column("Est.", justify="right")

    for t in sorted(tasks, key=lambda item: (item.due_date, item.task_type)):
        table.add_row(
            t.due_date.isoformat(),
            t.task_type.upper(),
            t.title,
            t.due_time_label,
            f"~{t.estimated_minutes}m",
        )

    console.print(table)
    if notice:
        console.print(f"[yellow]Note:[/yellow] {notice}")
    elif llm_used:
        console.print(f"[green]✓ Planned with {settings.provider_badge}[/green]")

    if out_md:
        md = export_tasks_to_markdown(tasks, today=today)
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(md, encoding="utf-8")
        console.print(f"[green]✓ Wrote Markdown plan to {out_md}[/green]")

    if out_ics:
        ics_str = export_tasks_to_ics(tasks, timezone_name=settings.DEFAULT_TIMEZONE)
        out_ics.parent.mkdir(parents=True, exist_ok=True)
        out_ics.write_text(ics_str, encoding="utf-8")
        console.print(f"[green]✓ Wrote reminder .ics to {out_ics}[/green]")


@cli.command()
def sync(
    feed_url: Annotated[
        str | None,
        typer.Option(
            "--feed-url",
            help="Outlook/Google private .ics link (saved for future syncs).",
        ),
    ] = None,
    watch: Annotated[
        bool,
        typer.Option("--watch", help="Keep monitoring the calendar on an interval."),
    ] = False,
    interval: Annotated[
        int,
        typer.Option("--interval", help="Polling interval in minutes when --watch is set."),
    ] = 15,
    force: Annotated[
        bool,
        typer.Option("--force", help="Ignore ETag cache and re-parse the feed."),
    ] = False,
) -> None:
    """Sync from a private calendar link (Outlook/Google/Apple ICS) once or continuously."""
    settings = Settings()
    db = Database(settings.DATABASE_PATH)

    if feed_url:
        try:
            normalized = normalize_feed_url(feed_url)
        except ValueError as exc:
            console.print(f"[red]Invalid calendar link:[/red] {exc}")
            raise typer.Exit(code=1) from exc
        db.save_sync_config(
            SyncConfig(
                feed_url=normalized,
                auto_sync_enabled=True,
                sync_interval_minutes=max(1, min(1440, interval)),
            )
        )

    async def _run_sync() -> None:
        client = AsyncLLMClient(settings)
        engine = CalendarSyncEngine(settings=settings, db=db, llm_client=client)
        cfg = engine.get_config()
        if not cfg.feed_url:
            console.print(
                "[yellow]No calendar link configured.[/yellow] Pass --feed-url "
                "or set CALENDAR_FEED_URL in .env."
            )
            raise typer.Exit(code=1)

        try:
            while True:
                console.print(f"Checking [cyan]{mask_feed_url(cfg.feed_url)}[/cyan]...")
                result = await engine.sync_once(force=force)
                if result.status == "error":
                    console.print(f"[red]Sync failed:[/red] {result.error}")
                else:
                    console.print(
                        f"[green]✓ {result.summary}[/green] "
                        f"(AI calls: {result.llm_calls})"
                    )
                if not watch:
                    break
                console.print(f"Next check in {interval} minute(s). Press Ctrl+C to stop.")
                await asyncio.sleep(max(60, interval * 60))
        finally:
            await client.close()

    try:
        asyncio.run(_run_sync())
    except KeyboardInterrupt:
        console.print("\n[yellow]Calendar monitor stopped.[/yellow]")


@cli.command()
def doctor() -> None:
    """Verify SQLite persistence, .ics parsing, and live Spark/LLM connectivity."""
    settings = Settings()
    table = Table(title="calprep doctor")
    table.add_column("Check", style="bold")
    table.add_column("Status")
    table.add_column("Details")

    all_ok = True

    # 1. SQLite check
    try:
        db = Database(settings.DATABASE_PATH)
        ok = db.health_check()
        table.add_row(
            "SQLite DB",
            "[green]PASS[/green]" if ok else "[red]FAIL[/red]",
            str(settings.DATABASE_PATH),
        )
        all_ok = all_ok and ok
    except Exception as exc:
        all_ok = False
        table.add_row("SQLite DB", "[red]FAIL[/red]", str(exc))

    # 2. ICS parser & recurrence self-test
    try:
        demo_ics = generate_demo_week_ics(timezone_name=settings.DEFAULT_TIMEZONE)
        parsed = parse_ics_text(demo_ics, days_ahead=7, timezone_name=settings.DEFAULT_TIMEZONE)
        noise_count = sum(1 for e in parsed if e.is_noise)
        table.add_row(
            ".ics Parser",
            "[green]PASS[/green]",
            f"Parsed {len(parsed)} demo occurrences ({noise_count} noise block filtered)",
        )
    except Exception as exc:
        all_ok = False
        table.add_row(".ics Parser", "[red]FAIL[/red]", str(exc))

    # 3. Spark / LLM connectivity check
    if not settings.is_llm_configured:
        all_ok = False
        table.add_row(
            "LLM Connectivity",
            "[yellow]WARN[/yellow]",
            (
                f"{settings.provider_badge} — No API key configured "
                "(set SPARK_API_KEY / ELENJICAL_API_KEY / LLM_API_KEY)"
            ),
        )
    else:

        async def _ping() -> tuple[bool, str]:
            client = AsyncLLMClient(settings, max_retry_attempts=1)
            try:
                resp = await client.health_check()
                return True, (
                    f"{settings.provider_badge} @ {settings.resolved_base_url} "
                    f"(stream={settings.resolved_stream}, reply={resp.content.strip()[:40]!r})"
                )
            except Exception as exc:
                return False, f"{settings.provider_badge} @ {settings.resolved_base_url}: {exc}"
            finally:
                await client.close()

        ok, msg = asyncio.run(_ping())
        all_ok = all_ok and ok
        table.add_row("LLM Connectivity", "[green]PASS[/green]" if ok else "[red]FAIL[/red]", msg)

    console.print(table)
    if not all_ok:
        raise typer.Exit(code=1)


if __name__ == "__main__":
    cli()

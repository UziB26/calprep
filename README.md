# Calendar-to-Prep (`calprep`)

A lightweight, production-grade local web app that turns upcoming calendar meetings into concrete, prioritized preparation checklists — powered by **Spark by Elenjical (`ornith-1.5-35b`)** as the primary focal LLM, with seamless provider-agnostic fallback to OpenAI, Gemini, and Groq.

## Features

- **Spark-First Provider Layer**: Auto-detects Spark by Elenjical (`ej_*` keys, `ELENJICAL_API_KEY`/`SPARK_API_KEY`, Spark URLs, or `ornith*`/`elenjical/` models), enables SSE streaming by default, and injects `X-Elenjical-*` telemetry headers (`calprep:plan-meetings`, `calprep:daily-brief`, `calprep:healthcheck`).
- **Deterministic `.ics` Ingestion**: Upload or paste `.ics` calendars with `RRULE` recurrence expansion, Teams/Zoom/Google Meet join-link extraction, and automatic filtering of solo/noise blocks (Lunch, Focus Time, OOO, declined invitations).
- **Outlook / Private Calendar Auto-Sync Agent**: Connect a private `.ics` / `webcal://` subscription link (Outlook Web, Google Calendar, or Apple Calendar) to monitor your calendar in the background with conditional HTTP caching (`ETag`), incremental change detection (zero LLM calls when a meeting simply moves time or hasn't changed), automatic removal of cancelled events, and a **Sync Now** trigger.
- **Deterministic Date-Offset Scheduling**: Never lets the LLM guess calendar dates. Customize global and per-category prep lead times (`Same Morning`, `1 Day Before`, `2 Days Before`, `Off`) plus automatic weekend-to-Friday shifting. Updating preferences reschedules all uncompleted tasks instantaneously with zero extra LLM calls.
- **Zero-Build Fast UI**: Responsive light/dark Vanilla HTML/CSS/JS frontend with Today / Tomorrow / This Week / Calendar Events tabs, Spark 3-line Morning Focus Brief, built-in **Load Demo Week** button, and Markdown / reminder `.ics` export.
- **Typer CLI**: Run the web app (`ui`), process `.ics` files headlessly (`import-ics`), or verify connectivity (`doctor`).

## Quick Start

```bash
cd calprep
cp .env.example .env
# Add your SPARK_API_KEY (or ELENJICAL_API_KEY / LLM_API_KEY) to .env

# Verify SQLite, .ics parsing, and Spark connectivity
uv run python cli.py doctor

# Launch the local web app (opens http://127.0.0.1:8085)
uv run python cli.py ui
```

## Headless CLI Mode

```bash
uv run python cli.py import-ics path/to/calendar.ics --offset-days 1 --out-md todo.md --out-ics reminders.ics
```

## Development & Tests

```bash
uv run pytest
uv run ruff check .
```

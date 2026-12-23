# Calendar-to-Prep (`calprep`)

**Turn upcoming meetings into concrete, prioritized preparation checklists — automatically.**

Powered by **Spark by Elenjical (`ornith-1.5-35b`)** as the primary focal AI engine (with drop-in fallback to OpenAI, Gemini, or Groq), `calprep` runs locally on your machine, monitors your Outlook or private calendar in the background, and schedules actionable prep checklists *before* meetings happen.

---

## What It Does

- **Monitors your calendar automatically**: Connect a private Outlook, Google, or Apple `.ics` / `webcal://` link once — or import any `.ics` file manually. A quiet background monitor checks for changes on your chosen schedule.
- **Saves AI calls with smart change detection**:
  - **New meeting** or **updated agenda** → Spark generates 2–4 specific action items, talking points, priority, and estimated prep time for *only* that meeting.
  - **Meeting moved to a new day/time** → Prep tasks automatically reschedule with **zero extra AI calls**.
  - **Meeting cancelled** → Stale tasks are removed automatically while completed items stay checked off.
  - **Clutter auto-filtered** → Lunch, Focus Time, Out of Office, and declined invites are skipped before touching the LLM.
- **You control *when* prep appears**: Pick a global lead time (`Same Morning`, `1 Day Before`, `2 Days Before`, `Off`) and override lead times per meeting category (e.g. *Client Meetings: 2 days before*, *Standups: same morning*). Weekend prep automatically shifts back to Friday.
- **Fast, zero-build executive UI**: At-a-glance daily stats strip, interactive sub-checklists inside every prep card, 3-line **Spark Focus Brief** with one-click copy, direct Teams/Zoom/Meet join links, light/dark theme, and Markdown / reminder `.ics` exports.

---

## 60-Second Demo Setup

Requires Python 3.12+ and [`uv`](https://docs.astral.sh/uv/).

```bash
git clone https://github.com/UziB26/calprep.git
cd calprep
cp .env.example .env
# Add your SPARK_API_KEY (or ELENJICAL_API_KEY) to .env

# 1. Verify database, calendar parser, and Spark connectivity
uv run python cli.py doctor

# 2. Launch the local web app (auto-opens http://127.0.0.1:8085)
uv run python cli.py ui
```

Once open:
1. Click **Load Demo Week** to immediately see 6 realistic consulting & engineering meetings turned into interactive prep checklists (with the Lunch block filtered out automatically).
2. Click **Generate Brief** for Spark's 3-line morning focus note.
3. Open **Settings** to adjust lead times and watch tasks reschedule instantaneously with zero extra LLM calls.

---

## Connecting Your Outlook Calendar (Auto-Sync)

1. In **Outlook Web**, go to **Settings → Calendar → Shared calendars → Publish a calendar** and copy the **ICS** link.
2. In `calprep`, click **Connect Outlook** in the top bar (or open **Settings**).
3. Paste the link, pick your check interval (e.g. every 15 minutes), and click **Save & Sync Now**.

> **Enterprise Note (Phase 2 Ready):** If your corporate Microsoft 365 tenant disables published ICS links, `app/calendar_ingest.py` already includes the `OutlookGraphProvider` read-only interface ready to wire into the same incremental sync engine via Microsoft Graph OAuth (`Calendars.Read`).

---

## CLI Commands

```bash
# Launch web UI
uv run python cli.py ui --port 8085

# Monitor an Outlook / private calendar link continuously from the terminal
uv run python cli.py sync --feed-url "https://outlook.office365.com/.../reachcalendar.ics" --watch --interval 15

# Headless one-off .ics import + Markdown & reminder .ics export
uv run python cli.py import-ics calendar.ics --offset-days 1 --out-md todo.md --out-ics reminders.ics

# Health & connectivity diagnostics
uv run python cli.py doctor
```

---

## Development & Verification

```bash
uv run pytest -v
uv run ruff check .
```

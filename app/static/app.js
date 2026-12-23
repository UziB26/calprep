/* Calendar-to-Prep (calprep) — Zero-Build Vanilla JS Client */

const CATEGORY_LABELS = {
  client_meeting: "Client Meeting",
  standup_sync: "Standup / Sync",
  technical_review: "Tech Review",
  one_on_one: "1:1 Check-in",
  workshop_demo: "Workshop / Demo",
  admin_focus: "Admin / Focus",
  personal_other: "Other",
};

const EDITABLE_CATEGORIES = [
  "client_meeting",
  "standup_sync",
  "technical_review",
  "one_on_one",
  "workshop_demo",
];

let appState = null;
let activeTab = "today";
let toastTimer = null;
let lastKnownSyncAt = null;
let pollIntervalHandle = null;

// ---------------------------------------------------------------------------
// Theme Management
// ---------------------------------------------------------------------------
function initTheme() {
  const saved = localStorage.getItem("calprep-theme");
  const prefersDark = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  const theme = saved || (prefersDark ? "dark" : "light");
  document.documentElement.setAttribute("data-theme", theme);
}

function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme") || "light";
  const next = current === "dark" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", next);
  localStorage.setItem("calprep-theme", next);
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------
function escapeHtml(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function showToast(message) {
  const el = document.getElementById("toast");
  el.textContent = message;
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
}

function showNotice(message) {
  const banner = document.getElementById("notice-banner");
  const text = document.getElementById("notice-text");
  if (!message) {
    banner.classList.add("hidden");
    return;
  }
  text.textContent = message;
  banner.classList.remove("hidden");
}

function formatRelativeTime(isoString) {
  if (!isoString) return "";
  const diffSec = Math.max(0, Math.floor((Date.now() - new Date(isoString).getTime()) / 1000));
  if (diffSec < 45) return "just now";
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  return `${hrs}h ago`;
}

function formatIsoDate(isoDate) {
  if (!isoDate) return "";
  const [y, m, d] = isoDate.split("-").map(Number);
  const dt = new Date(y, m - 1, d);
  return dt.toLocaleDateString(undefined, {
    weekday: "long",
    month: "short",
    day: "numeric",
  });
}

function renderDetailsHtml(details) {
  if (!details) return "";
  const lines = details.split("\n");
  let html = "";
  let inList = false;

  for (const raw of lines) {
    const line = raw.trim();
    if (!line) {
      if (inList) {
        html += "</ul>";
        inList = false;
      }
      continue;
    }
    if (line === "Action items:" || line === "Talking points:") {
      if (inList) {
        html += "</ul>";
        inList = false;
      }
      html += `<div class="details-subhead">${escapeHtml(line.replace(":", ""))}</div>`;
      continue;
    }
    if (line.startsWith("- ")) {
      if (!inList) {
        html += "<ul>";
        inList = true;
      }
      html += `<li>${escapeHtml(line.slice(2))}</li>`;
      continue;
    }
    if (inList) {
      html += "</ul>";
      inList = false;
    }
    html += `<p>${escapeHtml(line)}</p>`;
  }
  if (inList) html += "</ul>";
  return html;
}

// ---------------------------------------------------------------------------
// API Calls
// ---------------------------------------------------------------------------
async function fetchState() {
  const res = await fetch("/api/state");
  if (!res.ok) throw new Error("Failed to load application state.");
  appState = await res.json();
  if (appState.sync && appState.sync.last_sync_at) {
    lastKnownSyncAt = appState.sync.last_sync_at;
  }
  renderAll();
}

async function triggerSyncNow() {
  if (!appState || !appState.sync || !appState.sync.feed_configured) {
    openSettingsDrawer();
    const urlInput = document.getElementById("sync-feed-url");
    if (urlInput) urlInput.focus();
    return;
  }
  const btn = document.getElementById("btn-sync-now");
  const label = document.getElementById("sync-btn-label");
  btn.disabled = true;
  label.textContent = "Syncing…";
  try {
    const res = await fetch("/api/sync/now", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Sync failed");
    await fetchState();
    if (data.status === "error") {
      showNotice(`Calendar sync error: ${data.error}`);
    } else {
      showToast(data.summary);
      if (data.notice) showNotice(data.notice);
    }
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    renderSyncControls();
  }
}

async function saveSyncConfig() {
  const btn = document.getElementById("btn-save-sync");
  const feedUrl = document.getElementById("sync-feed-url").value.trim();
  const autoEnabled = document.getElementById("sync-auto-enabled").checked;
  const intervalMins = Number(document.getElementById("sync-interval").value);

  btn.disabled = true;
  btn.textContent = feedUrl ? "Syncing…" : "Saving…";
  try {
    const res = await fetch("/api/sync/config", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        feed_url: feedUrl,
        auto_sync_enabled: autoEnabled,
        sync_interval_minutes: intervalMins,
        sync_immediately: Boolean(feedUrl),
      }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Could not save calendar link");
    await fetchState();
    renderSyncStatusBox();
    if (data.status === "error") {
      showToast(`Sync failed: ${data.error}`);
    } else {
      showToast(data.summary);
      if (data.notice) showNotice(data.notice);
    }
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Save & Sync Now";
  }
}

async function pollBackgroundSync() {
  if (!appState || !appState.sync || !appState.sync.enabled) return;
  try {
    const res = await fetch("/api/sync/status");
    if (!res.ok) return;
    const sync = await res.json();
    if (sync.last_sync_at && sync.last_sync_at !== lastKnownSyncAt) {
      lastKnownSyncAt = sync.last_sync_at;
      await fetchState();
      if (sync.status === "ok" && sync.last_summary && !sync.last_summary.startsWith("Up to date")) {
        showToast(`Auto-sync: ${sync.last_summary}`);
      }
    } else {
      appState.sync = sync;
      renderSyncControls();
    }
  } catch {
    // Ignore transient background poll errors
  }
}

async function toggleTask(taskId) {
  const encoded = taskId.split("/").map(encodeURIComponent).join("/");
  const res = await fetch(`/api/tasks/${encoded}/toggle`, { method: "POST" });
  if (!res.ok) {
    showToast("Could not update task.");
    return;
  }
  await fetchState();
}

async function toggleSubtask(taskId, index) {
  const encoded = taskId.split("/").map(encodeURIComponent).join("/");
  const res = await fetch(`/api/tasks/${encoded}/subtasks/${index}/toggle`, {
    method: "POST",
  });
  if (!res.ok) {
    showToast("Could not update checklist item.");
    return;
  }
  await fetchState();
}

async function copyBrief() {
  const text = appState?.latest_brief?.content;
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    showToast("Morning brief copied to clipboard.");
  } catch {
    showToast("Could not access clipboard.");
  }
}

async function loadDemoWeek() {
  const btn = document.getElementById("btn-demo");
  const prevLabel = btn.textContent;
  btn.disabled = true;
  btn.textContent = "Planning demo…";
  try {
    const res = await fetch("/api/import/demo", { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Demo import failed");
    await fetchState();
    showToast(`Imported ${data.imported_events} events → ${data.generated_tasks} tasks`);
    if (data.notice) showNotice(data.notice);
    else showNotice("");
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = prevLabel;
  }
}

async function submitImport() {
  const fileInput = document.getElementById("ics-file-input");
  const textarea = document.getElementById("ics-textarea");
  const clearBox = document.getElementById("ics-clear-existing");
  const submitBtn = document.getElementById("btn-submit-import");

  const file = fileInput.files && fileInput.files[0];
  const pasted = textarea.value.trim();

  if (!file && !pasted) {
    showToast("Select an .ics file or paste iCalendar text first.");
    return;
  }

  submitBtn.disabled = true;
  submitBtn.textContent = "Planning…";
  try {
    let res;
    if (file) {
      const form = new FormData();
      form.append("file", file);
      form.append("clear_existing", clearBox.checked ? "true" : "false");
      res = await fetch("/api/import/ics", { method: "POST", body: form });
    } else {
      res = await fetch("/api/import/ics", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          ics_text: pasted,
          clear_existing: clearBox.checked,
        }),
      });
    }

    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Import failed");

    closeImportModal();
    fileInput.value = "";
    textarea.value = "";
    document.getElementById("file-drop-label").textContent = "Choose an .ics file or drop it here";

    await fetchState();
    showToast(`Imported ${data.imported_events} events → ${data.generated_tasks} tasks`);
    if (data.notice) showNotice(data.notice);
    else showNotice("");
  } catch (err) {
    showToast(err.message);
  } finally {
    submitBtn.disabled = false;
    submitBtn.textContent = "Import & Plan with Spark";
  }
}

async function generateBrief() {
  const btn = document.getElementById("btn-brief");
  btn.disabled = true;
  btn.textContent = "Thinking…";
  try {
    const res = await fetch("/api/brief", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ target_date: appState?.today || null }),
    });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || "Brief generation failed");
    renderBrief({
      content: data.brief,
      provider: data.provider,
      model: data.model,
      brief_date: data.target_date,
    });
    showToast(data.llm_used ? `Brief generated by ${data.model}` : "Generated local daily brief");
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "Generate Brief";
  }
}

async function savePreferences() {
  const saveBtn = document.getElementById("btn-save-settings");
  const categoryOffsets = {};
  for (const cat of EDITABLE_CATEGORIES) {
    const val = document.getElementById(`cat-offset-${cat}`).value;
    if (val !== "default") {
      categoryOffsets[cat] = Number(val);
    }
  }

  const payload = {
    global_prep_offset_days: Number(document.getElementById("pref-global-offset").value),
    category_offsets: categoryOffsets,
    include_meeting_day_task: document.getElementById("pref-include-meeting").checked,
    skip_weekend_prep: document.getElementById("pref-skip-weekend").checked,
    hide_solo_blocks: document.getElementById("pref-hide-solo").checked,
    days_ahead: Number(document.getElementById("pref-days-ahead").value),
  };

  saveBtn.disabled = true;
  saveBtn.textContent = "Rescheduling…";
  try {
    const res = await fetch("/api/preferences", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const updatedState = await res.json();
    if (!res.ok) throw new Error(updatedState.detail || "Could not save preferences");
    appState = updatedState;
    renderAll();
    closeSettingsDrawer();
    showToast("Preferences saved — tasks rescheduled instantly.");
  } catch (err) {
    showToast(err.message);
  } finally {
    saveBtn.disabled = false;
    saveBtn.textContent = "Save & Reschedule";
  }
}

// ---------------------------------------------------------------------------
// Rendering
// ---------------------------------------------------------------------------
function renderAll() {
  if (!appState) return;

  // Header date & provider badge
  document.getElementById("today-label").textContent = formatIsoDate(appState.today);
  document.getElementById("provider-text").textContent = appState.provider.badge;
  const dot = document.getElementById("provider-dot");
  dot.classList.toggle("unconfigured", !appState.provider.configured);
  document.getElementById("provider-badge").title = appState.provider.configured
    ? `${appState.provider.badge} · Connected (${appState.provider.base_url})`
    : `${appState.provider.badge} · No API key set (using local baseline planner)`;

  // Tab counters
  const overduePending = appState.tasks.overdue.filter((t) => !t.is_completed).length;
  const todayCount = appState.tasks.today.length + overduePending;
  const tomorrowCount = appState.tasks.tomorrow.length;
  const weekCount =
    appState.tasks.today.length +
    appState.tasks.tomorrow.length +
    appState.tasks.later_this_week.length;

  document.getElementById("count-today").textContent = String(todayCount);
  document.getElementById("count-tomorrow").textContent = String(tomorrowCount);
  document.getElementById("count-week").textContent = String(weekCount);
  document.getElementById("count-events").textContent = String(appState.events.length);

  renderSyncControls();
  renderStats();
  renderBrief(appState.latest_brief);
  renderBoard();
}

function renderStats() {
  if (!appState) return;
  const todayTasks = appState.tasks.today || [];
  const overdueTasks = appState.tasks.overdue || [];

  const todayPrep = [...overdueTasks.filter((t) => !t.is_completed && t.task_type === "prep"), ...todayTasks.filter((t) => t.task_type === "prep")];
  const prepDone = todayPrep.filter((t) => t.is_completed).length;
  const prepRemainingMins = todayPrep
    .filter((t) => !t.is_completed)
    .reduce((acc, t) => acc + (t.estimated_minutes || 0), 0);

  document.getElementById("stat-prep-value").textContent = `${prepDone} / ${todayPrep.length}`;
  document.getElementById("stat-prep-sub").textContent =
    todayPrep.length === 0
      ? "No prep due today"
      : prepRemainingMins === 0
      ? "All prepped for today"
      : `~${prepRemainingMins}m remaining`;

  const todayMeetings = todayTasks.filter((t) => t.task_type === "meeting");
  const nextMeeting = todayMeetings.find((t) => !t.is_completed);
  document.getElementById("stat-meetings-value").textContent = String(todayMeetings.length);
  document.getElementById("stat-meetings-sub").textContent = nextMeeting
    ? `Next: ${nextMeeting.due_time_label}`
    : todayMeetings.length > 0
    ? "All meetings wrapped"
    : "Open execution day";

  const noiseEvents = (appState.events || []).filter((e) => e.is_noise);
  document.getElementById("stat-noise-value").textContent = String(noiseEvents.length);
  document.getElementById("stat-noise-sub").textContent =
    noiseEvents.length > 0
      ? "Skipped (0 AI tokens used)"
      : "Lunch, Focus & OOO auto-skipped";

  const sync = appState.sync || {};
  if (sync.enabled) {
    document.getElementById("stat-sync-value").textContent = `Every ${sync.interval_minutes}m`;
    document.getElementById("stat-sync-sub").textContent = sync.last_sync_at
      ? `Checked ${formatRelativeTime(sync.last_sync_at)}`
      : "Background monitor active";
  } else if (sync.feed_configured) {
    document.getElementById("stat-sync-value").textContent = "Paused";
    document.getElementById("stat-sync-sub").textContent = "Click Sync Now anytime";
  } else {
    document.getElementById("stat-sync-value").textContent = "Manual";
    document.getElementById("stat-sync-sub").textContent = "Connect Outlook in Settings";
  }
}

function renderSyncControls() {
  if (!appState || !appState.sync) return;
  const sync = appState.sync;
  const dot = document.getElementById("sync-dot");
  const label = document.getElementById("sync-btn-label");
  const sub = document.getElementById("sync-subtitle");
  const btn = document.getElementById("btn-sync-now");

  dot.classList.remove("active", "error");
  sub.classList.remove("error");

  if (!sync.feed_configured) {
    label.textContent = "Connect Outlook";
    btn.title = "Add your Outlook or private .ics calendar link for automatic monitoring";
    sub.classList.add("hidden");
    return;
  }

  if (sync.status === "error") {
    dot.classList.add("error");
    label.textContent = "Retry Sync";
    sub.classList.add("error");
    sub.textContent = `· Sync error (${sync.last_error || "check link"})`;
    sub.classList.remove("hidden");
  } else if (sync.enabled) {
    dot.classList.add("active");
    label.textContent = `Sync Now (${sync.interval_minutes}m)`;
    const ago = sync.last_sync_at ? `Checked ${formatRelativeTime(sync.last_sync_at)}` : "Monitoring";
    const summaryPart = sync.last_summary ? ` · ${sync.last_summary}` : "";
    sub.textContent = `· Auto-sync on · ${ago}${summaryPart}`;
    sub.classList.remove("hidden");
  } else {
    label.textContent = "Sync Now";
    sub.textContent = sync.last_sync_at
      ? `· Last synced ${formatRelativeTime(sync.last_sync_at)}`
      : "· Auto-sync paused";
    sub.classList.remove("hidden");
  }

  btn.title = sync.masked_feed_url
    ? `Monitoring ${sync.masked_feed_url} — click to sync now`
    : "Click to sync calendar now";
}

function renderSyncStatusBox() {
  const box = document.getElementById("sync-status-box");
  if (!appState || !appState.sync || !appState.sync.feed_configured) {
    box.classList.add("hidden");
    return;
  }
  const sync = appState.sync;
  box.classList.remove("hidden", "error");
  if (sync.status === "error") {
    box.classList.add("error");
    box.textContent = `Error: ${sync.last_error || "Unable to fetch calendar feed."}`;
  } else {
    const when = sync.last_sync_at ? formatRelativeTime(sync.last_sync_at) : "not synced yet";
    box.textContent = `${sync.masked_feed_url} · Last check: ${when}${
      sync.last_summary ? ` · ${sync.last_summary}` : ""
    }`;
  }
}

function renderBrief(briefObj) {
  const body = document.getElementById("brief-body");
  const meta = document.getElementById("brief-meta");
  const copyBtn = document.getElementById("btn-copy-brief");
  if (!briefObj || !briefObj.content) {
    meta.textContent = "3-line daily readiness note";
    copyBtn.classList.add("hidden");
    body.innerHTML = `<p class="brief-placeholder">Click <strong>Generate Brief</strong> for a crisp 3-line summary of what needs prep today for upcoming meetings.</p>`;
    return;
  }
  copyBtn.classList.remove("hidden");
  meta.textContent = `${briefObj.brief_date} · ${briefObj.model}`;
  const lines = briefObj.content
    .split("\n")
    .map((l) => l.trim())
    .filter(Boolean);
  body.innerHTML = `<ul class="brief-lines">${lines.map((l) => `<li>${escapeHtml(l)}</li>`).join("")}</ul>`;
}

function renderInteractivePrepBody(task) {
  const summaryLine = (task.details || "").split("\n")[0]?.trim() || "";
  const items = Array.isArray(task.checklist_items) ? task.checklist_items : [];
  const talkingPoints = Array.isArray(task.talking_points) ? task.talking_points : [];

  if (items.length === 0) {
    return renderDetailsHtml(task.details);
  }

  let html = "";
  if (summaryLine) {
    html += `<p>${escapeHtml(summaryLine)}</p>`;
  }
  html += `<div class="details-subhead">Action items</div>`;
  html += `<div class="subtask-list">${items
    .map(
      (item, idx) => `
      <label class="subtask-item ${item.done ? "done" : ""}">
        <input
          type="checkbox"
          class="subtask-check"
          data-task-id="${escapeHtml(task.id)}"
          data-sub-index="${idx}"
          ${item.done ? "checked" : ""}
        />
        <span>${escapeHtml(item.text)}</span>
      </label>
    `
    )
    .join("")}</div>`;

  if (talkingPoints.length > 0) {
    html += `<div class="details-subhead">Talking points</div>`;
    html += `<ul>${talkingPoints.map((pt) => `<li>${escapeHtml(pt)}</li>`).join("")}</ul>`;
  }
  return html;
}

function renderTaskCard(task) {
  const isPrep = task.task_type === "prep";
  const badgeClass = isPrep ? "badge-prep" : "badge-meeting";
  const primaryLabel = isPrep
    ? `${task.due_time_label} · ~${task.estimated_minutes}m`
    : `${task.due_time_label} · ${task.estimated_minutes}m`;

  const catLabel = task.meeting_category ? CATEGORY_LABELS[task.meeting_category] || task.meeting_category : null;
  const priorityBadge =
    task.priority === "high"
      ? `<span class="badge badge-high">High priority</span>`
      : `<span class="badge badge-neutral">${escapeHtml(task.priority)}</span>`;

  const items = Array.isArray(task.checklist_items) ? task.checklist_items : [];
  const doneCount = items.filter((i) => i.done).length;
  const progressBadge =
    isPrep && items.length > 0
      ? `<span class="badge badge-progress ${doneCount === items.length ? "all-done" : ""}">${
          doneCount === items.length ? "All prepped ✓" : `${doneCount}/${items.length} done`
        }</span>`
      : "";

  const joinBtn =
    !isPrep && task.meeting_url
      ? `<a class="join-link" href="${escapeHtml(task.meeting_url)}" target="_blank" rel="noopener noreferrer">Join call ↗</a>`
      : "";

  const bodyHtml = isPrep ? renderInteractivePrepBody(task) : renderDetailsHtml(task.details);

  return `
    <article class="task-card ${isPrep ? "prep" : "meeting"} ${task.is_completed ? "completed" : ""}">
      <input
        class="task-check"
        type="checkbox"
        data-task-id="${escapeHtml(task.id)}"
        ${task.is_completed ? "checked" : ""}
        aria-label="Mark ${escapeHtml(task.title)} complete"
      />
      <div class="task-main">
        <div class="task-top">
          <h3 class="task-title">${escapeHtml(task.title)}</h3>
          ${joinBtn}
        </div>
        <div class="task-badges">
          <span class="badge ${badgeClass}">${escapeHtml(primaryLabel)}</span>
          ${progressBadge}
          ${priorityBadge}
          ${catLabel ? `<span class="badge badge-neutral">${escapeHtml(catLabel)}</span>` : ""}
        </div>
        <div class="task-details">${bodyHtml}</div>
      </div>
    </article>
  `;
}

function renderSplitSections(tasks, { prepTitle, meetingTitle }) {
  const prepTasks = tasks.filter((t) => t.task_type === "prep");
  const meetingTasks = tasks.filter((t) => t.task_type !== "prep");

  let html = "";
  if (prepTasks.length > 0) {
    html += `
      <div>
        <div class="group-header">
          <h2 class="group-title">${escapeHtml(prepTitle)} (${prepTasks.length})</h2>
        </div>
        <div class="task-list">${prepTasks.map(renderTaskCard).join("")}</div>
      </div>
    `;
  }
  if (meetingTasks.length > 0) {
    html += `
      <div>
        <div class="group-header">
          <h2 class="group-title">${escapeHtml(meetingTitle)} (${meetingTasks.length})</h2>
        </div>
        <div class="task-list">${meetingTasks.map(renderTaskCard).join("")}</div>
      </div>
    `;
  }
  return html;
}

function renderEmptyState(title, body) {
  return `
    <div class="empty-state">
      <h3>${escapeHtml(title)}</h3>
      <p>${escapeHtml(body)}</p>
      <div class="empty-actions">
        <button class="btn btn-secondary" type="button" data-action="demo">Load Demo Week</button>
        <button class="btn btn-primary" type="button" data-action="import">Import Calendar (.ics)</button>
      </div>
    </div>
  `;
}

function renderBoard() {
  const root = document.getElementById("board-root");
  if (!appState) return;

  const { overdue, today, tomorrow, later_this_week } = appState.tasks;
  let html = "";

  if (activeTab === "today") {
    if (overdue.length > 0) {
      html += `
        <div>
          <div class="group-header">
            <h2 class="group-title overdue">Overdue (${overdue.length})</h2>
          </div>
          <div class="task-list">${overdue.map(renderTaskCard).join("")}</div>
        </div>
      `;
    }
    html += renderSplitSections(today, {
      prepTitle: "Prep Tasks Due Today",
      meetingTitle: "Meetings Today",
    });
    if (!html) {
      html = renderEmptyState(
        "Nothing due today",
        "Load the 6-meeting Demo Week or import an .ics calendar to let Spark generate concrete prep checklists."
      );
    }
  } else if (activeTab === "tomorrow") {
    html = renderSplitSections(tomorrow, {
      prepTitle: "Prep Tasks Due Tomorrow",
      meetingTitle: "Meetings Tomorrow",
    });
    if (!html) {
      html = renderEmptyState(
        "Tomorrow is clear",
        "No prep tasks or meetings scheduled for tomorrow. Adjust your lead times in Settings or import an .ics calendar."
      );
    }
  } else if (activeTab === "week") {
    const allWeek = [...today, ...tomorrow, ...later_this_week];
    if (allWeek.length === 0) {
      html = renderEmptyState(
        "Your week is wide open",
        "Import an .ics file or click Load Demo Week to build your weekly prep roadmap."
      );
    } else {
      const byDate = new Map();
      for (const t of allWeek) {
        if (!byDate.has(t.due_date)) byDate.set(t.due_date, []);
        byDate.get(t.due_date).push(t);
      }
      for (const [d, list] of byDate.entries()) {
        html += `
          <div>
            <div class="group-header">
              <h2 class="group-title">${escapeHtml(formatIsoDate(d))} (${list.length})</h2>
            </div>
            <div class="task-list">${list.map(renderTaskCard).join("")}</div>
          </div>
        `;
      }
    }
  } else if (activeTab === "events") {
    if (appState.events.length === 0) {
      html = renderEmptyState(
        "No calendar events imported yet",
        "Import an .ics calendar or load the sample consulting/engineering week."
      );
    } else {
      html = `<div class="task-list">${appState.events
        .map((ev) => {
          const plan = appState.plans[ev.uid];
          const dt = new Date(ev.start_dt);
          const dateLabel = dt.toLocaleString(undefined, {
            weekday: "short",
            month: "short",
            day: "numeric",
            hour: "2-digit",
            minute: "2-digit",
          });
          const statusBadge = ev.is_noise
            ? `<span class="badge badge-neutral">Filtered: ${escapeHtml(ev.noise_reason || "Noise")}</span>`
            : plan
            ? `<span class="badge badge-prep">${escapeHtml(CATEGORY_LABELS[plan.meeting_category] || plan.meeting_category)}</span>`
            : "";
          return `
            <div class="event-card ${ev.is_noise ? "noise" : ""}">
              <div>
                <strong>${escapeHtml(ev.title)}</strong>
                <div class="brand-subtitle">${escapeHtml(dateLabel)} · ${ev.attendees.length} attendee${ev.attendees.length === 1 ? "" : "s"}</div>
              </div>
              <div class="task-badges">
                ${statusBadge}
                ${ev.meeting_url ? `<a class="join-link" href="${escapeHtml(ev.meeting_url)}" target="_blank" rel="noopener noreferrer">Join ↗</a>` : ""}
              </div>
            </div>
          `;
        })
        .join("")}</div>`;
    }
  }

  root.innerHTML = html;

  // Bind checkbox listeners
  root.querySelectorAll(".task-check").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      toggleTask(e.target.getAttribute("data-task-id"));
    });
  });

  root.querySelectorAll(".subtask-check").forEach((cb) => {
    cb.addEventListener("change", (e) => {
      toggleSubtask(
        e.target.getAttribute("data-task-id"),
        Number(e.target.getAttribute("data-sub-index"))
      );
    });
  });

  // Bind empty-state shortcut buttons
  root.querySelectorAll("[data-action='demo']").forEach((b) => b.addEventListener("click", loadDemoWeek));
  root.querySelectorAll("[data-action='import']").forEach((b) => b.addEventListener("click", openImportModal));
}

// ---------------------------------------------------------------------------
// Modals & Drawers
// ---------------------------------------------------------------------------
function openImportModal() {
  document.getElementById("import-modal").classList.remove("hidden");
}

function closeImportModal() {
  document.getElementById("import-modal").classList.add("hidden");
}

function openSettingsDrawer() {
  if (!appState) return;
  const prefs = appState.preferences;
  const syncCfg = appState.sync_config || {
    feed_url: "",
    auto_sync_enabled: false,
    sync_interval_minutes: 15,
  };

  document.getElementById("sync-feed-url").value = syncCfg.feed_url || "";
  document.getElementById("sync-auto-enabled").checked = Boolean(
    syncCfg.auto_sync_enabled || !syncCfg.feed_url
  );
  const intervalSelect = document.getElementById("sync-interval");
  const validIntervals = ["5", "15", "30", "60"];
  intervalSelect.value = validIntervals.includes(String(syncCfg.sync_interval_minutes))
    ? String(syncCfg.sync_interval_minutes)
    : "15";
  renderSyncStatusBox();

  document.getElementById("pref-global-offset").value = String(prefs.global_prep_offset_days);
  document.getElementById("pref-days-ahead").value = String(prefs.days_ahead);
  document.getElementById("days-ahead-val").textContent = String(prefs.days_ahead);
  document.getElementById("pref-skip-weekend").checked = Boolean(prefs.skip_weekend_prep);
  document.getElementById("pref-include-meeting").checked = Boolean(prefs.include_meeting_day_task);
  document.getElementById("pref-hide-solo").checked = Boolean(prefs.hide_solo_blocks);

  const container = document.getElementById("category-overrides");
  container.innerHTML = EDITABLE_CATEGORIES.map((cat) => {
    const val = prefs.category_offsets && cat in prefs.category_offsets ? String(prefs.category_offsets[cat]) : "default";
    return `
      <div class="cat-row">
        <label for="cat-offset-${cat}">${escapeHtml(CATEGORY_LABELS[cat])}</label>
        <select id="cat-offset-${cat}">
          <option value="default" ${val === "default" ? "selected" : ""}>Use Global Default</option>
          <option value="0" ${val === "0" ? "selected" : ""}>Same Morning (0d)</option>
          <option value="1" ${val === "1" ? "selected" : ""}>1 Day Before</option>
          <option value="2" ${val === "2" ? "selected" : ""}>2 Days Before</option>
          <option value="3" ${val === "3" ? "selected" : ""}>3 Days Before</option>
          <option value="-1" ${val === "-1" ? "selected" : ""}>Off (No prep)</option>
        </select>
      </div>
    `;
  }).join("");

  document.getElementById("settings-drawer").classList.remove("hidden");
}

function closeSettingsDrawer() {
  document.getElementById("settings-drawer").classList.add("hidden");
}

// ---------------------------------------------------------------------------
// Init
// ---------------------------------------------------------------------------
document.addEventListener("DOMContentLoaded", () => {
  initTheme();

  document.getElementById("btn-theme").addEventListener("click", toggleTheme);
  document.getElementById("btn-sync-now").addEventListener("click", triggerSyncNow);
  document.getElementById("btn-save-sync").addEventListener("click", saveSyncConfig);
  document.getElementById("btn-demo").addEventListener("click", loadDemoWeek);
  document.getElementById("btn-brief").addEventListener("click", generateBrief);
  document.getElementById("btn-copy-brief").addEventListener("click", copyBrief);
  document.getElementById("notice-close").addEventListener("click", () => showNotice(""));

  // Import modal events
  document.getElementById("btn-open-import").addEventListener("click", openImportModal);
  document.getElementById("btn-close-import").addEventListener("click", closeImportModal);
  document.getElementById("btn-cancel-import").addEventListener("click", closeImportModal);
  document.getElementById("btn-submit-import").addEventListener("click", submitImport);
  document.getElementById("ics-file-input").addEventListener("change", (e) => {
    const f = e.target.files && e.target.files[0];
    document.getElementById("file-drop-label").textContent = f
      ? `Selected: ${f.name}`
      : "Choose an .ics file or drop it here";
  });

  // Settings drawer events
  document.getElementById("btn-open-settings").addEventListener("click", openSettingsDrawer);
  document.getElementById("btn-close-settings").addEventListener("click", closeSettingsDrawer);
  document.getElementById("btn-save-settings").addEventListener("click", savePreferences);
  document.getElementById("btn-reset-overrides").addEventListener("click", () => {
    for (const cat of EDITABLE_CATEGORIES) {
      const sel = document.getElementById(`cat-offset-${cat}`);
      if (sel) sel.value = "default";
    }
  });
  document.getElementById("pref-days-ahead").addEventListener("input", (e) => {
    document.getElementById("days-ahead-val").textContent = e.target.value;
  });

  // Tabs
  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((t) => {
        t.classList.remove("active");
        t.setAttribute("aria-selected", "false");
      });
      tab.classList.add("active");
      tab.setAttribute("aria-selected", "true");
      activeTab = tab.getAttribute("data-tab");
      renderBoard();
    });
  });

  // Close overlays on backdrop click
  document.getElementById("import-modal").addEventListener("click", (e) => {
    if (e.target.id === "import-modal") closeImportModal();
  });
  document.getElementById("settings-drawer").addEventListener("click", (e) => {
    if (e.target.id === "settings-drawer") closeSettingsDrawer();
  });

  fetchState().catch((err) => showNotice(`Failed to connect to calprep API: ${err.message}`));
  pollIntervalHandle = setInterval(pollBackgroundSync, 20000);
});

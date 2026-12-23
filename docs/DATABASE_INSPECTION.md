# Database Inspection

Storage is a single SQLite file - durable, easy to back up, and inspectable without running
another service.

Default path: `.agent_control/agent_control.db`

While YBM runs, the newest writes are in `agent_control.db-wal` next to it. To copy the database, use `ybm backup`, which gives one complete
file. To put a copy back, stop YBM and delete `agent_control.db-wal` and `agent_control.db-shm` first; they belong to the old file.

## Inspect

```powershell
.\scripts\ybm.ps1 db inspect     # Windows: row counts + task status breakdown
```
```bash
ybm db-inspect                   # cross-platform equivalent
ybm db-clean --days 30           # prune tasks + child records older than N days
ybm db-reset --yes               # wipe everything
```

The admin API exposes the same summary at `GET /admin/api/database/summary` (path, table counts,
recent activity).

## Tables

```mermaid
erDiagram
    conversations ||--o{ messages : holds
    conversations ||--o| conversation_memory : "rolling summary"
    tasks ||--o{ tool_invocations : "ran"
    tasks ||--o{ approvals : "requested"
    tasks ||--o{ artifacts : "produced"
    tasks ||--o{ task_signals : "pause/cancel"
    tasks ||--o{ llm_calls : "cost + latency"
    schedules ||--o{ tasks : "spawns"
```

| Table | Contents |
|---|---|
| `tasks` | Objective, status, metadata (`operator_history`, budgets, `synthesized_answer`) |
| `tool_invocations` | Every tool request and its result |
| `approvals` | Pending and decided approval requests |
| `approval_grants` | "Allow for this task" grants |
| `audit_events` | Policy decisions, classifications, access checks, failures - redacted |
| `llm_calls` | Per-call tokens, cost, and latency |
| `messages` | Normalized inbound messages |
| `conversations` | One per chat/channel |
| `conversation_memory` | Rolling per-chat summary |
| `artifacts` | Files produced by tasks |
| `schedules` | Recurring job definitions |
| `memory_facts` | Structured facts with category, confidence, provenance |
| `task_signals` | Pause/cancel/resume signals |
| `goals` | What a person wants, with each attempt (task or job) and what was declined |
| `background_jobs` | Long jobs (research, survey, investigation, watch) and their saved state |
| `project_plans`, `project_plan_steps` | Plans and their steps |
| `projects`, `project_notes` | Projects and their notebooks |
| `episodes` | What was said and answered, for searching past chats |
| `workflows` | Completed tasks saved as reusable workflows |
| `folder_watch_files` | Files a folder trigger has seen |
| `coding_session_notifications` | Which coding-agent progress messages were sent |

Start with `tasks`, `tool_invocations`, and `audit_events` - that trio explains almost any run.
For a single task, `ybm trace-task <task_id>` is faster than reading tables by hand.

## Browse in VS Code

Install `qwtel.sqlite-viewer` (VS Code suggests it from `.vscode/extensions.json`), then open
`.agent_control/agent_control.db` directly.

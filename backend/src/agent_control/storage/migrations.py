SCHEMA_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id TEXT PRIMARY KEY,
        channel TEXT NOT NULL,
        external_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(channel, external_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY,
        conversation_id TEXT,
        channel TEXT NOT NULL,
        kind TEXT NOT NULL,
        sender_id TEXT NOT NULL,
        chat_id TEXT NOT NULL,
        text TEXT,
        attachments_json TEXT NOT NULL,
        raw_json TEXT,
        correlation_id TEXT NOT NULL,
        received_at TEXT NOT NULL,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_memory (
        conversation_id TEXT PRIMARY KEY,
        summary TEXT NOT NULL,
        facts_json TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tasks (
        id TEXT PRIMARY KEY,
        objective TEXT NOT NULL,
        status TEXT NOT NULL,
        conversation_id TEXT,
        metadata_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS task_signals (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        signal TEXT NOT NULL,
        actor TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(task_id) REFERENCES tasks(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS coding_session_notifications (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        status TEXT NOT NULL CHECK(status IN ('unknown', 'not-sent', 'send-returned')),
        created_at TEXT NOT NULL,
        observed_at TEXT,
        FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS ix_coding_session_notifications_task_id ON coding_session_notifications(task_id, id DESC)",
    """
    CREATE TABLE IF NOT EXISTS approvals (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        capability TEXT NOT NULL,
        risk_level TEXT NOT NULL,
        summary TEXT NOT NULL,
        action_payload_json TEXT NOT NULL,
        status TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(task_id) REFERENCES tasks(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tool_invocations (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        capability TEXT NOT NULL,
        request_json TEXT NOT NULL,
        result_json TEXT,
        status TEXT NOT NULL,
        created_at TEXT NOT NULL,
        completed_at TEXT,
        FOREIGN KEY(task_id) REFERENCES tasks(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS artifacts (
        id TEXT PRIMARY KEY,
        task_id TEXT,
        artifact_type TEXT NOT NULL,
        uri TEXT,
        content_preview TEXT,
        metadata_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(task_id) REFERENCES tasks(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS schedules (
        id TEXT PRIMARY KEY,
        source_channel TEXT NOT NULL,
        source_chat_id TEXT,
        objective TEXT NOT NULL,
        cadence TEXT NOT NULL,
        timezone TEXT NOT NULL,
        status TEXT NOT NULL,
        next_run_at TEXT NOT NULL,
        last_run_at TEXT,
        last_task_id TEXT,
        metadata_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_events (
        id TEXT PRIMARY KEY,
        event_type TEXT NOT NULL,
        actor TEXT NOT NULL,
        task_id TEXT,
        correlation_id TEXT,
        payload_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS approval_grants (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        capability TEXT NOT NULL,
        granted_from_approval_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        scope TEXT,
        max_operations INTEGER,
        operations_used INTEGER NOT NULL DEFAULT 0,
        revoked INTEGER NOT NULL DEFAULT 0,
        FOREIGN KEY(task_id) REFERENCES tasks(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS llm_calls (
        id TEXT PRIMARY KEY,
        task_id TEXT NOT NULL,
        source TEXT NOT NULL,
        model TEXT,
        step_index INTEGER,
        step_id TEXT,
        messages_json TEXT NOT NULL,
        response_text TEXT,
        prompt_tokens INTEGER,
        completion_tokens INTEGER,
        total_tokens INTEGER,
        latency_ms REAL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(task_id) REFERENCES tasks(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS memory_facts (
        id TEXT PRIMARY KEY,
        category TEXT NOT NULL,
        content TEXT NOT NULL,
        source TEXT NOT NULL,
        confidence REAL NOT NULL,
        task_id TEXT,
        supersedes_id TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        FOREIGN KEY(task_id) REFERENCES tasks(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS episodes (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        conversation_id TEXT,
        task_id TEXT,
        project_id TEXT,
        text TEXT NOT NULL,
        at TEXT NOT NULL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_episodes_answer ON episodes(task_id) WHERE kind = 'answer'",
    "CREATE INDEX IF NOT EXISTS idx_episodes_at ON episodes(at)",
    """
    CREATE TABLE IF NOT EXISTS project_notes (
        id TEXT PRIMARY KEY,
        project_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        text TEXT NOT NULL,
        task_id TEXT,
        at TEXT NOT NULL,
        FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_project_notes ON project_notes(project_id, at)",
    "CREATE VIRTUAL TABLE IF NOT EXISTS episodes_fts USING fts5(text, content='episodes', content_rowid='rowid', tokenize='porter unicode61')",
    """
    CREATE TRIGGER IF NOT EXISTS episodes_ai AFTER INSERT ON episodes BEGIN
        INSERT INTO episodes_fts(rowid, text) VALUES (new.rowid, new.text);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS episodes_ad AFTER DELETE ON episodes BEGIN
        INSERT INTO episodes_fts(episodes_fts, rowid, text) VALUES ('delete', old.rowid, old.text);
    END
    """,
    """
    CREATE TABLE IF NOT EXISTS workflows (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        source_task_id TEXT NOT NULL,
        objective_template TEXT NOT NULL,
        plan_json TEXT NOT NULL,
        parameters_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        FOREIGN KEY(source_task_id) REFERENCES tasks(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS projects (
        id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        instructions TEXT NOT NULL,
        root_paths_json TEXT NOT NULL,
        criteria_json TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS folder_watch_files (
        schedule_id TEXT NOT NULL,
        path TEXT NOT NULL,
        signature TEXT NOT NULL,
        stable_since TEXT NOT NULL,
        delivered_signature TEXT,
        delivered_digest TEXT,
        PRIMARY KEY(schedule_id, path),
        FOREIGN KEY(schedule_id) REFERENCES schedules(id) ON DELETE CASCADE
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project_plans (
        id TEXT PRIMARY KEY,
        conversation_id TEXT,
        goal TEXT NOT NULL,
        summary TEXT NOT NULL,
        status TEXT NOT NULL,
        source_task_id TEXT,
        routing_json TEXT NOT NULL DEFAULT '{}',
        notes TEXT NOT NULL DEFAULT '',
        check_in_days INTEGER NOT NULL DEFAULT 0,
        last_check_in_at TEXT,
        revision INTEGER NOT NULL DEFAULT 0,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS project_plan_steps (
        id TEXT PRIMARY KEY,
        plan_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        title TEXT NOT NULL,
        detail TEXT NOT NULL,
        owner TEXT NOT NULL,
        choice_only INTEGER NOT NULL DEFAULT 0,
        needs_json TEXT NOT NULL,
        depends_json TEXT NOT NULL,
        ability TEXT NOT NULL,
        due TEXT,
        status TEXT NOT NULL,
        task_id TEXT,
        result TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        FOREIGN KEY(plan_id) REFERENCES project_plans(id) ON DELETE CASCADE
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_project_plan_steps_plan ON project_plan_steps(plan_id, position)",
    "CREATE INDEX IF NOT EXISTS idx_project_plan_steps_task ON project_plan_steps(task_id)",
    """
    CREATE TABLE IF NOT EXISTS background_jobs (
        id TEXT PRIMARY KEY,
        kind TEXT NOT NULL,
        goal TEXT NOT NULL,
        status TEXT NOT NULL,
        state_json TEXT NOT NULL DEFAULT '{}',
        routing_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_background_jobs_status ON background_jobs(status, updated_at)",
    """
    CREATE TABLE IF NOT EXISTS goals (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        objective TEXT NOT NULL,
        words TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL,
        waiting_json TEXT NOT NULL DEFAULT '{}',
        declined_json TEXT NOT NULL DEFAULT '[]',
        attempts_json TEXT NOT NULL DEFAULT '[]',
        evidence_json TEXT NOT NULL DEFAULT '[]',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        revision INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_goals_conversation ON goals(conversation_id, status, updated_at)",
    # The tables that grow with every task. The worker asks for tasks and approvals by status once a second, and the rest are read by task on every step and
    # every receipt; without these each of those reads went through the whole table (tests/test_database.py holds the polls to it).
    "CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_approvals_status ON approvals(status, expires_at)",
    "CREATE INDEX IF NOT EXISTS idx_approvals_task ON approvals(task_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_approval_grants_task ON approval_grants(task_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_task_signals_task ON task_signals(task_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_tool_invocations_task ON tool_invocations(task_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_artifacts_task ON artifacts(task_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_llm_calls_task ON llm_calls(task_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_events_task ON audit_events(task_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_audit_events_type ON audit_events(event_type, created_at)",
]


# Additive migrations that need to run on existing databases (idempotent).
# Use sqlite_master inspection to add columns only if they're missing.
ADDITIVE_MIGRATIONS = [
    # Atomic-claim columns on `tasks` so the worker can serialize concurrent
    # workers via UPDATE...RETURNING. Without this, two workers can both
    # SELECT the same row and race on it (the cause of duplicate-worker
    # symptoms we hit earlier).
    ("tasks", "claimed_by",        "ALTER TABLE tasks ADD COLUMN claimed_by TEXT"),
    ("tasks", "claim_expires_at",  "ALTER TABLE tasks ADD COLUMN claim_expires_at TEXT"),
    ("tasks", "revision",          "ALTER TABLE tasks ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"),
    # step_id (docs/archive/UI_UX_AUDIT.md Phase 14e) landed one commit after
    # llm_calls itself - a database created between those two commits (this
    # machine's own included) has the table but not the column yet.
    ("llm_calls", "step_id",       "ALTER TABLE llm_calls ADD COLUMN step_id TEXT"),
    # approval_grants gained scope/usage/revocation after the table first
    # shipped (Release gate + Proof v2), with the new columns added only to the
    # CREATE TABLE above. CREATE TABLE IF NOT EXISTS never alters an existing
    # table, so a database from before that change kept the old seven columns
    # and every grant lookup (ApprovalGrantRepository.find_matching, which runs
    # before each tool call) failed with "no such column: revoked".
    ("approval_grants", "scope",             "ALTER TABLE approval_grants ADD COLUMN scope TEXT"),
    ("approval_grants", "max_operations",    "ALTER TABLE approval_grants ADD COLUMN max_operations INTEGER"),
    ("approval_grants", "operations_used",   "ALTER TABLE approval_grants ADD COLUMN operations_used INTEGER NOT NULL DEFAULT 0"),
    ("approval_grants", "revoked",           "ALTER TABLE approval_grants ADD COLUMN revoked INTEGER NOT NULL DEFAULT 0"),
    # Plans gained days on steps, notes and check-ins after they first shipped.
    ("project_plan_steps", "due",              "ALTER TABLE project_plan_steps ADD COLUMN due TEXT"),
    ("project_plan_steps", "choice_only",      "ALTER TABLE project_plan_steps ADD COLUMN choice_only INTEGER NOT NULL DEFAULT 0"),
    ("project_plan_steps", "revision",         "ALTER TABLE project_plan_steps ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"),
    ("project_plans", "revision",              "ALTER TABLE project_plans ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"),
    ("project_plans", "notes",                 "ALTER TABLE project_plans ADD COLUMN notes TEXT NOT NULL DEFAULT ''"),
    ("project_plans", "check_in_days",         "ALTER TABLE project_plans ADD COLUMN check_in_days INTEGER NOT NULL DEFAULT 0"),
    ("project_plans", "last_check_in_at",      "ALTER TABLE project_plans ADD COLUMN last_check_in_at TEXT"),
    # Controls and unit completion must compare a durable generation, including pause/resume ABA races.
    ("background_jobs", "revision", "ALTER TABLE background_jobs ADD COLUMN revision INTEGER NOT NULL DEFAULT 0"),
    # Facts that change over time: what a fact is about, when it became true, when it stopped.
    ("memory_facts", "about", "ALTER TABLE memory_facts ADD COLUMN about TEXT"),
    ("memory_facts", "valid_from", "ALTER TABLE memory_facts ADD COLUMN valid_from TEXT"),
    ("memory_facts", "valid_to", "ALTER TABLE memory_facts ADD COLUMN valid_to TEXT"),
    ("projects", "hooks_json", "ALTER TABLE projects ADD COLUMN hooks_json TEXT NOT NULL DEFAULT '[]'"),
    ("projects", "status", "ALTER TABLE projects ADD COLUMN status TEXT NOT NULL DEFAULT 'active'"),
]


#: Tables that an older schema made and no code reads or writes any more (plans of a task, its subtasks and their steps; unused since P3). Dropped when empty, children first;
#: one that still holds rows is left as it is. A new database never has them.
LEGACY_TABLES = ("plan_steps", "subtasks", "plans")


def drop_empty_legacy_tables(connection) -> list[str]:
    dropped = []
    for table in LEGACY_TABLES:
        if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone() is None:
            continue
        if connection.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is None:
            connection.execute(f"DROP TABLE {table}")
            dropped.append(table)
    return dropped


def apply_additive_migrations(connection) -> None:
    """Run each additive migration if its column is missing.

    Called from ``Database.initialize`` AFTER ``SCHEMA_STATEMENTS`` so the
    table exists. Idempotent.
    """
    for table, column, statement in ADDITIVE_MIGRATIONS:
        rows = connection.execute(f"PRAGMA table_info({table})").fetchall()
        existing = {row[1] for row in rows}
        if column not in existing:
            connection.execute(statement)
    # Here and not in SCHEMA_STATEMENTS: a database from before the claim columns gets them only now.
    connection.execute("CREATE INDEX IF NOT EXISTS idx_tasks_claimed ON tasks(claimed_by, claim_expires_at) WHERE claimed_by IS NOT NULL")
    drop_empty_legacy_tables(connection)
    backfill_episodes(connection)


def backfill_episodes(connection) -> None:
    """Once, when the episodes table is first made: what the owner has already said (every message kept so far) becomes searchable."""
    if connection.execute("SELECT 1 FROM episodes LIMIT 1").fetchone() is not None:
        return
    connection.execute(
        "INSERT INTO episodes (id, kind, conversation_id, task_id, project_id, text, at) "
        "SELECT 'ep_' || id, 'said', conversation_id, NULL, NULL, text, received_at FROM messages WHERE text IS NOT NULL AND length(trim(text)) > 0"
    )

-- One Core DB; original business keys retain their source namespace.
CREATE TABLE IF NOT EXISTS qq_scheduled_tasks (
    origin_source TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    group_id TEXT NOT NULL,
    creator_id TEXT NOT NULL,
    -- Historical import provenance only; new schedules store an empty value.
    -- Ownership and dispatch must not depend on an execution backend.
    agent TEXT NOT NULL,
    state TEXT NOT NULL,
    active_version INTEGER,
    draft_version INTEGER,
    next_due_at REAL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY(origin_source,plan_id)
);
CREATE INDEX IF NOT EXISTS qq_idx_scheduled_tasks_due ON qq_scheduled_tasks(origin_source,state, next_due_at, plan_id);
CREATE TABLE IF NOT EXISTS qq_scheduled_taskbooks (
    origin_source TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    version INTEGER NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    schedule_kind TEXT NOT NULL,
    timezone TEXT NOT NULL,
    once_at REAL,
    local_time TEXT,
    weekday INTEGER,
    status TEXT NOT NULL,
    source_task_id TEXT,
    source_message_id TEXT,
    confirmed_task_id TEXT,
    confirmed_message_id TEXT,
    created_at REAL NOT NULL,
    confirmed_at REAL,
    execution_model TEXT NOT NULL DEFAULT 'ordinary_visible',
    model_choice_json TEXT,
    PRIMARY KEY(origin_source,plan_id, version)
);
CREATE TABLE IF NOT EXISTS qq_scheduled_runs (
    origin_source TEXT NOT NULL,
    run_id TEXT NOT NULL,
    plan_id TEXT NOT NULL,
    taskbook_version INTEGER NOT NULL,
    scheduled_for REAL NOT NULL,
    state TEXT NOT NULL,
    execution_task_id TEXT,
    outcome TEXT,
    error_json TEXT,
    final_message_id TEXT,
    created_at REAL NOT NULL,
    queued_at REAL,
    started_at REAL,
    completed_at REAL,
    UNIQUE(origin_source,plan_id, scheduled_for),
    PRIMARY KEY(origin_source,run_id)
);
CREATE INDEX IF NOT EXISTS qq_idx_scheduled_runs_state ON qq_scheduled_runs(origin_source,state, created_at, run_id);
CREATE TABLE IF NOT EXISTS qq_pr_jobs (
    origin_source TEXT NOT NULL,
    job_key TEXT NOT NULL,
    repository TEXT NOT NULL,
    pr_number INTEGER NOT NULL,
    head_sha TEXT NOT NULL,
    head_ref TEXT NOT NULL,
    base_ref TEXT NOT NULL,
    state TEXT NOT NULL,
    repair_count INTEGER NOT NULL DEFAULT 0,
    platform_failure_count INTEGER NOT NULL DEFAULT 0,
    next_attempt_at REAL,
    data_json TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    UNIQUE(origin_source,repository, pr_number, head_sha),
    PRIMARY KEY(origin_source,job_key)
);
CREATE INDEX IF NOT EXISTS qq_idx_pr_jobs_state ON qq_pr_jobs(origin_source,state, next_attempt_at, created_at);
CREATE TABLE IF NOT EXISTS qq_pr_effects (
    origin_source TEXT NOT NULL,
    effect_key TEXT NOT NULL,
    job_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    request_json TEXT NOT NULL,
    response_json TEXT,
    attempts INTEGER NOT NULL DEFAULT 1,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY(origin_source,effect_key)
);
CREATE INDEX IF NOT EXISTS qq_idx_pr_effects_job ON qq_pr_effects(origin_source,job_key, created_at);
CREATE TABLE IF NOT EXISTS qq_pr_notices (
    origin_source TEXT NOT NULL,
    notice_key TEXT NOT NULL,
    job_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    message_id TEXT,
    detail_json TEXT NOT NULL,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    PRIMARY KEY(origin_source,notice_key)
);
CREATE INDEX IF NOT EXISTS qq_idx_pr_notices_job ON qq_pr_notices(origin_source,job_key, created_at);
CREATE TABLE IF NOT EXISTS qq_pr_decisions (
    origin_source TEXT NOT NULL,
    notice_message_id TEXT NOT NULL,
    job_key TEXT NOT NULL,
    group_id TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    head_sha TEXT NOT NULL,
    state TEXT NOT NULL,
    response_message_id TEXT,
    response_text TEXT,
    created_at REAL NOT NULL,
    resolved_at REAL,
    PRIMARY KEY(origin_source,notice_message_id)
);
CREATE INDEX IF NOT EXISTS qq_idx_pr_decisions_job ON qq_pr_decisions(origin_source,job_key, state);
CREATE TABLE IF NOT EXISTS qq_pr_worker_liveness (
    origin_source TEXT NOT NULL,
    worker_id TEXT NOT NULL,
    state TEXT NOT NULL,
    generation INTEGER NOT NULL DEFAULT 0,
    heartbeat_at REAL NOT NULL,
    last_error_json TEXT,
    updated_at REAL NOT NULL,
    PRIMARY KEY(origin_source,worker_id)
);

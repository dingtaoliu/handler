CREATE TABLE IF NOT EXISTS task_outcomes (
 id TEXT PRIMARY KEY,
 thread_key TEXT NOT NULL,
 report TEXT NOT NULL DEFAULT '{}',
 updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS task_run_links (
 run_id TEXT PRIMARY KEY,
 task_id TEXT NOT NULL REFERENCES task_outcomes(id)
);
CREATE INDEX IF NOT EXISTS task_run_links_task ON task_run_links(task_id);
CREATE TABLE IF NOT EXISTS task_receipts (
 id TEXT PRIMARY KEY,
 task_id TEXT NOT NULL REFERENCES task_outcomes(id),
 run_id TEXT NOT NULL,
 tool TEXT NOT NULL,
 operation TEXT NOT NULL,
 status TEXT NOT NULL,
 facts TEXT NOT NULL,
 created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS task_receipts_task ON task_receipts(task_id, created_at, id);
CREATE TABLE IF NOT EXISTS task_job_links (
 task_id TEXT NOT NULL REFERENCES task_outcomes(id),
 resource_key TEXT NOT NULL,
 state TEXT NOT NULL,
 receipt_id TEXT NOT NULL,
 PRIMARY KEY(task_id, resource_key)
);
CREATE INDEX IF NOT EXISTS task_job_links_resource ON task_job_links(resource_key);
-- Source events (communications) each run of a task processed: one row per attempt.
CREATE TABLE IF NOT EXISTS task_sources (
 event_id TEXT NOT NULL,
 run_id TEXT NOT NULL,
 task_id TEXT NOT NULL REFERENCES task_outcomes(id),
 event_type TEXT NOT NULL,
 created_at TEXT NOT NULL,
 PRIMARY KEY(event_id, run_id)
);
CREATE INDEX IF NOT EXISTS task_sources_task ON task_sources(task_id);
-- Findings per source event (record_outcome), one per (event, finding key).
CREATE TABLE IF NOT EXISTS task_dispositions (
 id TEXT PRIMARY KEY,
 event_id TEXT NOT NULL,
 finding TEXT NOT NULL,
 task_id TEXT NOT NULL,
 run_id TEXT NOT NULL,
 disposition TEXT NOT NULL,
 verification TEXT NOT NULL,
 tool TEXT,
 receipt_id TEXT UNIQUE,
 entity TEXT,
 unresolved TEXT NOT NULL DEFAULT '[]',
 reason TEXT,
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 UNIQUE(event_id, finding)
);

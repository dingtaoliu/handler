CREATE TABLE IF NOT EXISTS event_rules (
    id TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    enabled INTEGER NOT NULL,
    prompt TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS event_rules_selector ON event_rules(owner_id, source, kind);
CREATE TABLE IF NOT EXISTS managed_email (
    owner_id TEXT NOT NULL,
    source TEXT NOT NULL,
    PRIMARY KEY (owner_id, source)
);
-- #19: a rule may run a catalog skill and be scoped to one mailbox or schedule.
ALTER TABLE event_rules ADD COLUMN IF NOT EXISTS skill TEXT;
ALTER TABLE event_rules ADD COLUMN IF NOT EXISTS scope TEXT;

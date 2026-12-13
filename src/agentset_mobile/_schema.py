from secrets import token_bytes
import sqlite3
from uuid import uuid4


BASELINE_PIN_VERSION = 5
PRIVATE_API_VERSION = 6


MIGRATIONS = (
    (
        """CREATE TABLE host (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            id TEXT NOT NULL
        )""",
        """CREATE TABLE projects (
            id TEXT PRIMARY KEY NOT NULL,
            generation INTEGER NOT NULL,
            enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
            FOREIGN KEY (id, generation) REFERENCES project_versions (project_id, generation)
                DEFERRABLE INITIALLY DEFERRED
        )""",
        """CREATE TABLE project_versions (
            project_id TEXT NOT NULL REFERENCES projects (id),
            generation INTEGER NOT NULL,
            initial_adapter TEXT NOT NULL,
            config TEXT NOT NULL,
            repository_identity TEXT NOT NULL,
            PRIMARY KEY (project_id, generation)
        )""",
        """CREATE TABLE tasks (
            creation_seq INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            device_id TEXT NOT NULL,
            project_id TEXT NOT NULL,
            project_generation INTEGER NOT NULL,
            base_commit TEXT NOT NULL,
            parent_task_id TEXT REFERENCES tasks (id),
            parent_text TEXT,
            text TEXT NOT NULL,
            state TEXT NOT NULL CHECK (state IN (
                'queued', 'running', 'waiting_input', 'cancel_requested',
                'interrupted', 'failed', 'succeeded', 'canceled'
            )),
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            last_event_seq INTEGER NOT NULL DEFAULT 0,
            FOREIGN KEY (project_id, project_generation)
                REFERENCES project_versions (project_id, generation)
        )""",
        """CREATE TABLE task_events (
            task_id TEXT NOT NULL REFERENCES tasks (id),
            seq INTEGER NOT NULL,
            at TEXT NOT NULL,
            type TEXT NOT NULL,
            data TEXT NOT NULL,
            PRIMARY KEY (task_id, seq)
        )""",
        """CREATE TABLE operation_receipts (
            device_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            method TEXT NOT NULL,
            route TEXT NOT NULL,
            body TEXT NOT NULL,
            task_id TEXT NOT NULL REFERENCES tasks (id),
            receipt TEXT NOT NULL,
            PRIMARY KEY (device_id, request_id)
        )""",
        """CREATE TABLE task_queue (
            admission_seq INTEGER PRIMARY KEY AUTOINCREMENT,
            task_id TEXT NOT NULL UNIQUE REFERENCES tasks (id)
        )""",
    ),
    (
        "ALTER TABLE tasks ADD COLUMN fence INTEGER NOT NULL DEFAULT 0",
        """CREATE TABLE worker_rounds (
            id TEXT PRIMARY KEY NOT NULL,
            task_id TEXT NOT NULL REFERENCES tasks (id),
            attempt_id TEXT NOT NULL,
            workspace_intent TEXT NOT NULL,
            scope_id TEXT NOT NULL UNIQUE,
            start_generation INTEGER NOT NULL,
            fence INTEGER NOT NULL,
            owner_id TEXT NOT NULL,
            deadline_ms INTEGER NOT NULL,
            lease_expires_ms INTEGER NOT NULL,
            launch_stage TEXT NOT NULL CHECK (launch_stage IN ('prelaunch', 'launch_possible')),
            closed_at TEXT
        )""",
        """CREATE UNIQUE INDEX open_round_by_task ON worker_rounds (task_id)
            WHERE closed_at IS NULL""",
        """CREATE INDEX open_round_by_expiry ON worker_rounds (lease_expires_ms, id)
            WHERE closed_at IS NULL""",
    ),
    (
        # Existing wall-clock values have no boot ID and require recovery.
        "ALTER TABLE worker_rounds ADD COLUMN lease_boot_id TEXT",
        "ALTER TABLE worker_rounds ADD COLUMN deadline_boot_id TEXT",
    ),
    (
        "ALTER TABLE tasks ADD COLUMN checkpoint TEXT",
        "ALTER TABLE tasks ADD COLUMN next_start_ms INTEGER",
        "ALTER TABLE tasks ADD COLUMN next_start_boot_id TEXT",
        "ALTER TABLE worker_rounds ADD COLUMN input_seq INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE worker_rounds ADD COLUMN adapter_index INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE worker_rounds ADD COLUMN round_number INTEGER NOT NULL DEFAULT 1",
        "ALTER TABLE worker_rounds ADD COLUMN check_result TEXT",
        "ALTER TABLE worker_rounds ADD COLUMN budget_ms INTEGER",
        "ALTER TABLE worker_rounds ADD COLUMN staged_result TEXT",
        "ALTER TABLE worker_rounds ADD COLUMN staged_remaining_ms INTEGER",
        "ALTER TABLE worker_rounds ADD COLUMN scope_empty INTEGER NOT NULL DEFAULT 0",
        # A legacy closed prelaunch round could never have started a process.
        """UPDATE worker_rounds SET scope_empty = 1
        WHERE closed_at IS NOT NULL AND launch_stage = 'prelaunch'""",
        # Older interrupted tasks have no scope-emptiness evidence.
        """UPDATE worker_rounds SET closed_at = NULL, lease_boot_id = NULL
        WHERE closed_at IS NOT NULL AND launch_stage = 'launch_possible'
            AND task_id IN (SELECT id FROM tasks WHERE state = 'interrupted')""",
        """CREATE TABLE task_messages (
            task_id TEXT NOT NULL REFERENCES tasks (id),
            seq INTEGER NOT NULL,
            id TEXT NOT NULL UNIQUE,
            kind TEXT NOT NULL CHECK (kind IN ('guidance', 'answer')),
            decision_id TEXT,
            text TEXT NOT NULL,
            PRIMARY KEY (task_id, seq)
        )""",
        """CREATE TABLE task_decisions (
            id TEXT PRIMARY KEY NOT NULL,
            task_id TEXT NOT NULL REFERENCES tasks (id),
            question TEXT NOT NULL,
            choices TEXT NOT NULL,
            closed_at TEXT
        )""",
        """CREATE UNIQUE INDEX open_decision_by_task ON task_decisions (task_id)
        WHERE closed_at IS NULL""",
        """CREATE INDEX uncleared_scope_by_task ON worker_rounds (task_id)
        WHERE scope_empty = 0""",
    ),
    (
        """CREATE TABLE pending_baselines (
            task_id TEXT PRIMARY KEY NOT NULL REFERENCES tasks (id),
            retry_boot_id TEXT NOT NULL,
            retry_after_ms INTEGER NOT NULL
        )""",
        """CREATE INDEX pending_baseline_retry ON pending_baselines (retry_after_ms, task_id)""",
    ),
    (
        """CREATE TABLE private_api (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            signing_key BLOB NOT NULL,
            visibility_revision INTEGER NOT NULL DEFAULT 0,
            intake_enabled INTEGER NOT NULL DEFAULT 1 CHECK (intake_enabled IN (0, 1)),
            checked_at_ms INTEGER,
            coordinator TEXT NOT NULL DEFAULT 'unknown',
            agent_readiness TEXT NOT NULL DEFAULT '{}'
        )""",
        """CREATE TABLE devices (
            id TEXT PRIMARY KEY NOT NULL,
            label TEXT NOT NULL,
            revoked INTEGER NOT NULL DEFAULT 0 CHECK (revoked IN (0, 1))
        )""",
        """CREATE TABLE device_grants (
            device_id TEXT NOT NULL REFERENCES devices (id),
            project_id TEXT NOT NULL REFERENCES projects (id),
            ceiling INTEGER NOT NULL,
            permissions INTEGER NOT NULL,
            own_since INTEGER,
            shared_since INTEGER,
            PRIMARY KEY (device_id, project_id)
        )""",
        """CREATE TABLE task_shares (
            task_id TEXT NOT NULL REFERENCES tasks (id),
            device_id TEXT NOT NULL REFERENCES devices (id),
            can_control INTEGER NOT NULL CHECK (can_control IN (0, 1)),
            visible_since INTEGER NOT NULL,
            PRIMARY KEY (task_id, device_id)
        )""",
        """CREATE TABLE device_sessions (
            token_digest BLOB PRIMARY KEY NOT NULL,
            device_id TEXT NOT NULL REFERENCES devices (id),
            expires_ms INTEGER NOT NULL,
            confirmed INTEGER NOT NULL DEFAULT 0 CHECK (confirmed IN (0, 1))
        )""",
        "CREATE INDEX sessions_by_device ON device_sessions (device_id)",
        """CREATE TABLE invites (
            invite_digest BLOB PRIMARY KEY NOT NULL,
            expires_ms INTEGER NOT NULL,
            ceiling TEXT NOT NULL,
            reclaim_device_id TEXT REFERENCES devices (id),
            pairing_id TEXT UNIQUE,
            proof_digest BLOB,
            label TEXT,
            approved_grants TEXT,
            session_digest BLOB,
            denied INTEGER NOT NULL DEFAULT 0 CHECK (denied IN (0, 1))
        )""",
        "CREATE INDEX invites_by_expiry ON invites (expires_ms)",
        "CREATE INDEX attempts_by_task ON worker_rounds (task_id, attempt_id)",
    ),
    (
        "ALTER TABLE invites ADD COLUMN selector TEXT",
        "CREATE UNIQUE INDEX invites_by_selector ON invites (selector)",
        "ALTER TABLE tasks ADD COLUMN parent_summary TEXT",
    ),
    (
        """CREATE TABLE artifacts (
            id TEXT PRIMARY KEY NOT NULL,
            task_id TEXT NOT NULL REFERENCES tasks (id),
            round_id TEXT NOT NULL REFERENCES worker_rounds (id),
            ordinal INTEGER NOT NULL,
            name TEXT NOT NULL,
            media_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            payload BLOB,
            published INTEGER NOT NULL DEFAULT 0 CHECK (published IN (0, 1)),
            CHECK (payload IS NULL OR length(payload) = size_bytes),
            UNIQUE (round_id, ordinal)
        )""",
        """CREATE INDEX artifacts_by_task ON artifacts (task_id, ordinal) WHERE published = 1""",
        """CREATE TABLE cleanup_jobs (
            id INTEGER PRIMARY KEY,
            kind TEXT NOT NULL CHECK (kind IN ('scope_output', 'workspace')),
            target TEXT NOT NULL,
            failures INTEGER NOT NULL DEFAULT 0,
            retry_boot_id TEXT,
            retry_after_ms INTEGER,
            UNIQUE (kind, target)
        )""",
    ),
    (
        """ALTER TABLE tasks ADD COLUMN network_mode TEXT
        CHECK (network_mode IN ('strict', 'standard'))""",
    ),
)


def migrate(connection: sqlite3.Connection) -> str:
    """Apply migrations under the caller's write transaction and return the host ID."""
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if version > len(MIGRATIONS):
        raise RuntimeError("The database schema is newer than this application.")
    for number, statements in enumerate(MIGRATIONS[version:], start=version + 1):
        for statement in statements:
            connection.execute(statement)
        if number == 1:
            connection.execute("INSERT INTO host VALUES (1, ?)", (f"host_{uuid4().hex}",))
        elif number == PRIVATE_API_VERSION:
            connection.execute(
                "INSERT INTO private_api (singleton, signing_key) VALUES (1, ?)", (token_bytes(32),)
            )
        connection.execute(f"PRAGMA user_version = {number}")
    return connection.execute("SELECT id FROM host WHERE singleton = 1").fetchone()["id"]

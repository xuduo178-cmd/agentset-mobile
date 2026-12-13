"""The host's SQLite project registry, task store and persistent queue."""

from collections.abc import Callable, Collection, Iterator
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import time
from uuid import UUID, uuid4

from . import _schema
from ._artifacts import Artifact
from ._repository import (
    BaselineUnavailable, RepositoryIdentity, pin_baseline, resolve_baseline,
    retain_legacy_baseline, unpin_baseline,
)
from ._results import safe_summary


class StoreError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


class LeaseLost(Exception):
    """The caller no longer owns a live lease for the round."""


class PublicationRequired(Exception):
    """The round is ready for the host to collect its publishable evidence."""


@dataclass(frozen=True)
class ProjectConfig:
    name: str
    repository: str
    baseline_ref: str
    adapters: tuple[str, ...]
    timeout_seconds: int
    storage_bytes: int
    compute_seconds: int
    validation_command: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Project:
    id: str
    generation: int
    enabled: bool
    config: ProjectConfig
    repository_identity: RepositoryIdentity


@dataclass(frozen=True)
class ExecutionPolicy:
    adapters: tuple[str, ...]
    validation: tuple[str, ...] | None
    validation_revoked: bool
    storage_bytes: int

    @classmethod
    def narrow(cls, frozen: ProjectConfig, current: ProjectConfig) -> "ExecutionPolicy":
        adapters = []
        for original, allowed in zip(frozen.adapters, current.adapters):
            if original != allowed:
                break
            adapters.append(original)
        revoked = (
            frozen.validation_command is not None
            and frozen.validation_command != current.validation_command
        )
        return cls(
            tuple(adapters), current.validation_command, revoked,
            min(frozen.storage_bytes, current.storage_bytes),
        )

    def permits(self, claim: "Claim") -> bool:
        return (
            claim.adapter_index < len(self.adapters)
            and not self.validation_revoked
            and (claim.check_result is None or self.validation is not None)
        )


@dataclass(frozen=True)
class Task:
    id: str
    device_id: str
    project_id: str
    project_generation: int
    base_commit: str
    parent_task_id: str | None
    parent_text: str | None
    text: str
    state: str
    created_at: str
    updated_at: str
    last_event_seq: int
    parent_summary: str | None = None


@dataclass(frozen=True)
class TaskReceipt:
    request_id: str
    task_id: str
    state: str
    created_at: str
    event_seq: int
    status_code: int


@dataclass(frozen=True)
class TaskEvent:
    seq: int
    at: str
    type: str
    data: dict


@dataclass(frozen=True)
class EventPage:
    items: tuple[TaskEvent, ...]
    next_cursor: int
    has_more: bool


@dataclass(frozen=True)
class Claim:
    """A round whose expiry and deadline are measured in their respective boots."""

    task_id: str
    fence: int
    owner_id: str
    attempt_id: str
    workspace_intent: str
    round_id: str
    scope_id: str
    start_generation: int
    deadline_ms: int
    lease_expires_ms: int
    launch_stage: str
    lease_boot_id: str | None
    deadline_boot_id: str | None
    input_seq: int = 0
    adapter_index: int = 0
    round_number: int = 1
    check_result: str | None = None
    budget_ms: int | None = None
    scope_empty: bool = False


@dataclass(frozen=True)
class OperationReceipt:
    request_id: str
    task_id: str
    state: str
    event_seq: int
    message_id: str | None = None


@dataclass(frozen=True)
class Decision:
    id: str
    question: str
    choices: tuple[str, ...]


@dataclass(frozen=True)
class Message:
    seq: int
    kind: str
    decision_id: str | None
    text: str
    question: str | None


# The access check reads authorization data using the supplied transaction.
AuthorizeCreate = Callable[[sqlite3.Connection, str, str, str | None], None]
AuthorizeControl = Callable[[sqlite3.Connection, str, str], None]
CheckIntake = Callable[[sqlite3.Connection], None]
MAX_ROUNDS = 8
_BASELINE_RETRY_MS = 30_000
_CREATE_ROUTE = "/v1/tasks"
_TASK_COLUMNS = ", ".join(Task.__dataclass_fields__)
_CLAIM_COLUMNS = (
    "task_id, fence, owner_id, attempt_id, workspace_intent, id AS round_id, "
    "scope_id, start_generation, deadline_ms, lease_expires_ms, launch_stage, "
    "lease_boot_id, deadline_boot_id, input_seq, adapter_index, round_number, check_result, budget_ms, "
    "scope_empty"
)
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _at(now_ms: int) -> str:
    return (_EPOCH + timedelta(milliseconds=now_ms)).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def _id(prefix: str) -> str:
    return f"{prefix}_{uuid4().hex}"


def _json(value: object) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _validate_text(value: str, limit: int) -> None:
    try:
        valid = isinstance(value, str) and value.strip() and len(value.encode("utf-8")) <= limit
    except UnicodeEncodeError:
        valid = False
    if not valid:
        raise StoreError("INVALID_REQUEST")


def _positive(value: int) -> bool:
    return type(value) is int and 0 < value <= 2**53 - 1


def _request_id(value: str) -> str:
    try:
        canonical = str(UUID(value))
    except (AttributeError, TypeError, ValueError):
        raise StoreError("INVALID_REQUEST") from None
    if canonical != value.lower():
        raise StoreError("INVALID_REQUEST")
    return canonical


def _read_project(
    connection: sqlite3.Connection, project_id: str, generation: int | None = None
) -> Project:
    row = connection.execute(
        """SELECT p.id, p.enabled, v.generation, v.config, v.repository_identity
        FROM projects p JOIN project_versions v ON v.project_id = p.id
        WHERE p.id = ? AND v.generation = COALESCE(?, p.generation)""",
        (project_id, generation),
    ).fetchone()
    if row is None:
        raise StoreError("NOT_FOUND")
    return _decode_project(row)


def _decode_project(row: sqlite3.Row) -> Project:
    config = json.loads(row["config"])
    config["adapters"] = tuple(config["adapters"])
    if config["validation_command"] is not None:
        config["validation_command"] = tuple(config["validation_command"])
    return Project(
        row["id"], row["generation"], bool(row["enabled"]), ProjectConfig(**config),
        RepositoryIdentity(**json.loads(row["repository_identity"])),
    )


def _append_event(
    connection: sqlite3.Connection, task_id: str, at: str, event_type: str, data: dict
) -> int:
    seq = connection.execute(
        """UPDATE tasks SET last_event_seq = last_event_seq + 1, updated_at = ?
        WHERE id = ? RETURNING last_event_seq""",
        (at, task_id),
    ).fetchone()[0]
    connection.execute(
        "INSERT INTO task_events (task_id, seq, at, type, data) VALUES (?, ?, ?, ?, ?)",
        (task_id, seq, at, event_type, _json(data)),
    )
    return seq


def _change_state(
    connection: sqlite3.Connection, task_id: str, at: str, state: str, **event_fields: object
) -> int:
    connection.execute("UPDATE tasks SET state = ? WHERE id = ?", (state, task_id))
    return _append_event(connection, task_id, at, "state_changed", {"state": state, **event_fields})


def _enqueue(connection: sqlite3.Connection, task_id: str, at: str) -> int:
    connection.execute("INSERT INTO task_queue (task_id) VALUES (?)", (task_id,))
    return _change_state(connection, task_id, at, "queued")


class Store:
    """Trusted host code opens this store on a service-owned local disk."""

    def __init__(
        self, path: Path | str, *, monotonic_ms: Callable[[], int] | None = None,
        utc_ms: Callable[[], int] | None = None, boot_id: str | None = None,
        max_projects: int = 100, max_tasks: int = 10_000,
    ):
        if not _positive(max_projects) or not _positive(max_tasks):
            raise ValueError("Store limits must be positive integers.")
        self.path = Path(path).resolve()
        self._monotonic_ms = monotonic_ms if monotonic_ms is not None else (
            lambda: time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 1_000_000
        )
        self._utc_ms = utc_ms if utc_ms is not None else lambda: time.time_ns() // 1_000_000
        self._boot_id = boot_id if boot_id is not None else str(UUID(
            Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip()
        ))
        self._max_projects = max_projects
        self._max_tasks = max_tasks
        with self._transaction(write=True) as connection:
            previous = connection.execute("PRAGMA user_version").fetchone()[0]
            self.host_id = _schema.migrate(connection)
            if 0 < previous < _schema.BASELINE_PIN_VERSION <= len(_schema.MIGRATIONS):
                self._retain_legacy_baselines(connection)

    def _retain_legacy_baselines(self, connection: sqlite3.Connection) -> None:
        # Commit retention or its pending record with the schema upgrade.
        # Git pins can be reused if the SQLite transaction rolls back.
        rows = connection.execute(
            """SELECT t.id, t.state, t.base_commit, v.config, v.repository_identity
            FROM tasks t JOIN project_versions v ON
                v.project_id = t.project_id AND v.generation = t.project_generation"""
        )
        for row in rows:
            if self._try_retain_baseline(row):
                continue
            connection.execute(
                "INSERT INTO pending_baselines VALUES (?, ?, ?)",
                (row["id"], self._boot_id, self._monotonic_ms() + _BASELINE_RETRY_MS),
            )
            if row["state"] in ("queued", "running"):
                _append_event(connection, row["id"], _at(self._utc_ms()), "start_deferred", {
                    "reasonCode": "BASELINE_UNAVAILABLE",
                })

    @staticmethod
    def _try_retain_baseline(row: sqlite3.Row) -> bool:
        try:
            return retain_legacy_baseline(
                Path(json.loads(row["config"])["repository"]), row["id"], row["base_commit"],
                RepositoryIdentity(**json.loads(row["repository_identity"])),
            )
        except BaselineUnavailable:
            return False

    def baseline_pending(self, task_id: str) -> bool:
        with self._transaction() as connection:
            return connection.execute(
                "SELECT 1 FROM pending_baselines WHERE task_id = ?", (task_id,),
            ).fetchone() is not None

    def retain_next_pending_baseline(self) -> None:
        """Attempt one due pin outside the SQLite transaction."""
        with self._transaction() as connection:
            row = connection.execute(
                """SELECT t.id, t.base_commit, v.config, v.repository_identity
                FROM pending_baselines b JOIN tasks t ON t.id = b.task_id
                JOIN project_versions v ON
                    v.project_id = t.project_id AND v.generation = t.project_generation
                WHERE b.retry_boot_id IS NOT ? OR b.retry_after_ms <= ?
                ORDER BY b.retry_after_ms, b.task_id LIMIT 1""",
                (self._boot_id, self._monotonic_ms()),
            ).fetchone()
        if row is None:
            return
        retained = self._try_retain_baseline(row)
        with self._transaction(write=True) as connection:
            if retained:
                connection.execute("DELETE FROM pending_baselines WHERE task_id = ?", (row["id"],))
            else:
                connection.execute(
                    """UPDATE pending_baselines SET retry_boot_id = ?, retry_after_ms = ?
                    WHERE task_id = ?""",
                    (self._boot_id, self._monotonic_ms() + _BASELINE_RETRY_MS, row["id"]),
                )

    @contextmanager
    def _transaction(self, *, write: bool = False) -> Iterator[sqlite3.Connection]:
        with closing(sqlite3.connect(self.path, timeout=10, autocommit=True)) as connection:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA synchronous = EXTRA")
            connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            try:
                yield connection
                connection.execute("COMMIT")
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise

    def register_project(self, config: ProjectConfig, *, project_id: str | None = None) -> Project:
        """Register a Git repository or save a new generation of an existing project."""
        _validate_text(config.name, 256)
        if (not 1 <= len(config.adapters) <= 2
                or any(adapter not in ("claude_code", "codex") for adapter in config.adapters)
                or len(set(config.adapters)) != len(config.adapters)
                or not all(map(_positive, (config.timeout_seconds, config.storage_bytes,
                                           config.compute_seconds)))):
            raise StoreError("INVALID_REQUEST")
        command = config.validation_command
        if command is not None and (
            not command or not command[0].strip() or any("\x00" in arg for arg in command)
        ):
            raise StoreError("INVALID_REQUEST")
        try:
            config = replace(config, repository=str(Path(config.repository).resolve(strict=True)))
        except (OSError, ValueError):
            raise BaselineUnavailable("The approved Git repository is unavailable.") from None
        identity, _ = resolve_baseline(Path(config.repository), config.baseline_ref)
        with self._transaction(write=True) as connection:
            enabled = True
            generation = 1
            if project_id is None:
                if connection.execute("SELECT COUNT(*) FROM projects").fetchone()[0] >= self._max_projects:
                    raise StoreError("CAPACITY_UNAVAILABLE")
                project_id = _id("proj")
                connection.execute("INSERT INTO projects VALUES (?, ?, 1)", (project_id, generation))
            else:
                current = _read_project(connection, project_id)
                if current.repository_identity != identity:
                    raise BaselineUnavailable("The approved Git repository identity changed.")
                enabled = current.enabled
                generation = current.generation + 1
                connection.execute(
                    "UPDATE projects SET generation = ? WHERE id = ?", (generation, project_id)
                )
            connection.execute(
                "INSERT INTO project_versions VALUES (?, ?, ?, ?, ?)",
                (project_id, generation, config.adapters[0], _json(asdict(config)),
                 _json(asdict(identity))),
            )
        return Project(project_id, generation, enabled, config, identity)

    def get_project(self, project_id: str, *, generation: int | None = None) -> Project:
        with self._transaction() as connection:
            return _read_project(connection, project_id, generation)

    def list_projects(self) -> tuple[Project, ...]:
        with self._transaction() as connection:
            rows = connection.execute(
                """SELECT p.id, p.enabled, v.generation, v.config, v.repository_identity
                FROM projects p JOIN project_versions v
                ON v.project_id = p.id AND v.generation = p.generation
                ORDER BY p.id"""
            )
            return tuple(_decode_project(row) for row in rows)

    def set_project_enabled(self, project_id: str, enabled: bool) -> None:
        with self._transaction(write=True) as connection:
            updated = connection.execute(
                "UPDATE projects SET enabled = ? WHERE id = ?", (enabled, project_id)
            )
            if not updated.rowcount:
                raise StoreError("NOT_FOUND")

    def admit_task(
        self, *, device_id: str, request_id: str, project_id: str, text: str,
        authorize: AuthorizeCreate, parent_task_id: str | None = None,
        check_intake: CheckIntake | None = None,
    ) -> TaskReceipt:
        """Durably admit a task or return its original receipt after a fresh access check."""
        request_key = _request_id(request_id)
        _validate_text(text, 16 * 1024)
        body = _json({"projectId": project_id, "text": text, "parentTaskId": parent_task_id})

        def check_admission(
            connection: sqlite3.Connection,
        ) -> TaskReceipt | tuple[Project, sqlite3.Row | None]:
            authorize(connection, device_id, project_id, parent_task_id)
            previous = connection.execute(
                """SELECT method, route, body, receipt FROM operation_receipts
                WHERE device_id = ? AND request_id = ?""",
                (device_id, request_key),
            ).fetchone()
            if previous is not None:
                if (previous["method"], previous["route"], previous["body"]) != (
                    "POST", _CREATE_ROUTE, body
                ):
                    raise StoreError("IDEMPOTENCY_CONFLICT")
                return TaskReceipt(**json.loads(previous["receipt"]))

            project = _read_project(connection, project_id)
            if not project.enabled:
                raise StoreError("PROJECT_DISABLED")
            if check_intake is not None:
                check_intake(connection)
            if not self._has_capacity(connection):
                raise StoreError("CAPACITY_UNAVAILABLE")
            parent = None
            if parent_task_id is not None:
                parent = connection.execute(
                    "SELECT text, state FROM tasks WHERE id = ? AND project_id = ?",
                    (parent_task_id, project_id),
                ).fetchone()
                if parent is None:
                    raise StoreError("NOT_FOUND")
                if parent["state"] not in ("succeeded", "failed", "canceled"):
                    raise StoreError("STATE_CONFLICT")
            return project, parent

        while True:
            with self._transaction() as connection:
                candidate = check_admission(connection)
                if isinstance(candidate, TaskReceipt):
                    return candidate
            project = candidate[0]

            # Git can block. Release the SQLite transaction before resolving the ref.
            task_id = _id("tsk")
            repository = Path(project.config.repository)
            baseline: str | BaselineUnavailable
            try:
                identity, baseline = resolve_baseline(
                    repository, project.config.baseline_ref
                )
                if identity != project.repository_identity:
                    raise BaselineUnavailable("The approved Git repository identity changed.")
                pin_baseline(repository, task_id, baseline, identity)
            except BaselineUnavailable as error:
                baseline = error

            retain_pin = False
            try:
                with self._transaction(write=True) as connection:
                    current = check_admission(connection)
                    if isinstance(current, TaskReceipt):
                        return current
                    current_project, parent = current
                    if current_project.generation != project.generation:
                        continue
                    if isinstance(baseline, BaselineUnavailable):
                        raise baseline

                    retain_pin = True  # Preserve the pin if commit is interrupted.
                    at = _at(self._utc_ms())
                    parent_text = parent["text"] if parent is not None else None
                    connection.execute(
                        """INSERT INTO tasks (
                            id, device_id, project_id, project_generation, base_commit, parent_task_id,
                            parent_text, text, state, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
                        (task_id, device_id, project_id, current_project.generation, baseline,
                         parent_task_id, parent_text, text, at, at),
                    )
                    if parent is not None and parent["state"] == "succeeded":
                        result = self._result_event(connection, parent_task_id)
                        if result is not None:
                            summary = safe_summary(json.loads(result["data"]).get("summary"))
                            connection.execute(
                                "UPDATE tasks SET parent_summary = ? WHERE id = ?", (summary, task_id),
                            )
                    _append_event(connection, task_id, at, "state_changed", {"state": "accepted"})
                    seq = _enqueue(connection, task_id, at)
                    receipt = TaskReceipt(request_id, task_id, "queued", at, seq, status_code=202)
                    connection.execute(
                        """INSERT INTO operation_receipts (device_id, request_id, method, route, body,
                                                            task_id, receipt)
                        VALUES (?, ?, 'POST', ?, ?, ?, ?)""",
                        (device_id, request_key, _CREATE_ROUTE, body, task_id, _json(asdict(receipt))),
                    )
                return receipt
            finally:
                if not retain_pin and isinstance(baseline, str):
                    # A failed cleanup can leave an unreachable admission's pin for local review.
                    try:
                        unpin_baseline(repository, task_id, baseline, identity)
                    except (OSError, subprocess.SubprocessError):
                        pass

    def _has_capacity(self, connection: sqlite3.Connection) -> bool:
        return connection.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] < self._max_tasks

    @staticmethod
    def _result_event(connection: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
        return connection.execute(
            """SELECT seq, data FROM task_events WHERE task_id = ? AND type = 'result'
            ORDER BY seq DESC LIMIT 1""",
            (task_id,),
        ).fetchone()

    def get_task(self, task_id: str) -> Task:
        with self._transaction() as connection:
            row = connection.execute(
                f"SELECT {_TASK_COLUMNS} FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if row is None:
                raise StoreError("NOT_FOUND")
            return Task(**dict(row))

    def get_events(self, task_id: str, *, after: int = 0, limit: int = 25) -> EventPage:
        if type(after) is not int or after < 0 or not _positive(limit) or limit > 100:
            raise StoreError("INVALID_CURSOR")
        with self._transaction() as connection:
            task = connection.execute(
                "SELECT last_event_seq FROM tasks WHERE id = ?", (task_id,)
            ).fetchone()
            if task is None:
                raise StoreError("NOT_FOUND")
            return self._event_page(connection, task_id, task["last_event_seq"], after, limit)

    @staticmethod
    def _event_page(
        connection: sqlite3.Connection, task_id: str, last_seq: int, after: int, limit: int,
    ) -> EventPage:
        if after > last_seq:
            raise StoreError("INVALID_CURSOR")
        rows = connection.execute(
            """SELECT seq, at, type, data FROM task_events
            WHERE task_id = ? AND seq > ? ORDER BY seq LIMIT ?""",
            (task_id, after, limit),
        )
        events = tuple(
            TaskEvent(row["seq"], row["at"], row["type"], json.loads(row["data"]))
            for row in rows
        )
        cursor = events[-1].seq if events else after
        return EventPage(events, cursor, cursor < last_seq)

    @staticmethod
    def _attempt_number(connection: sqlite3.Connection, task_id: str) -> int:
        return connection.execute(
            "SELECT COUNT(DISTINCT attempt_id) FROM worker_rounds WHERE task_id = ?", (task_id,)
        ).fetchone()[0]

    def claim_next(
        self, *, owner_id: str, ready_projects: Collection[str], lease_seconds: int,
        max_running: int | None = None, skip_tasks: Collection[str] = (),
    ) -> Claim | None:
        """Claim the oldest admission among enabled projects ready to start."""
        _validate_text(owner_id, 256)
        if not _positive(lease_seconds):
            raise ValueError("Leases must have a positive duration.")
        ready = tuple(ready_projects)
        if not ready:
            return None
        placeholders = ", ".join("?" for _ in ready)
        skipped = tuple(skip_tasks)
        exclusions = f"AND t.id NOT IN ({', '.join('?' for _ in skipped)})" if skipped else ""
        with self._transaction(write=True) as connection:
            if self._slots_full(connection, max_running):
                return None
            task = connection.execute(
                f"""SELECT t.id, t.project_id, t.project_generation, t.fence, t.checkpoint
                FROM task_queue q JOIN tasks t ON t.id = q.task_id
                JOIN projects p ON p.id = t.project_id
                JOIN project_versions frozen
                    ON frozen.project_id = p.id AND frozen.generation = t.project_generation
                JOIN project_versions current
                    ON current.project_id = p.id AND current.generation = p.generation
                WHERE p.enabled = 1 AND p.id IN ({placeholders})
                    AND frozen.initial_adapter = current.initial_adapter
                    AND NOT EXISTS (SELECT 1 FROM pending_baselines b WHERE b.task_id = t.id)
                    AND NOT EXISTS (SELECT 1 FROM worker_rounds r WHERE r.task_id = t.id AND r.closed_at IS NULL)
                    AND (t.next_start_boot_id IS NOT ? OR t.next_start_ms <= ?)
                    {exclusions}
                ORDER BY q.admission_seq LIMIT 1""",
                (*ready, self._boot_id, self._monotonic_ms(), *skipped),
            ).fetchone()
            if task is None:
                return None
            frozen = _read_project(connection, task["project_id"], task["project_generation"])
            current = _read_project(connection, task["project_id"])
            now = self._monotonic_ms()
            checkpoint = json.loads(task["checkpoint"]) if task["checkpoint"] else {}
            duration = min(
                frozen.config.timeout_seconds, current.config.timeout_seconds,
                frozen.config.compute_seconds, current.config.compute_seconds,
            ) * 1000
            attempt_id = checkpoint.get("attempt_id") or _id("att")
            # Time spent waiting for owner input does not consume the execution budget.
            remaining = min(duration, checkpoint.get("remaining_ms", duration))
            deadline = now + max(0, remaining)
            round_id = _id("rnd")
            claim = Claim(
                task_id=task["id"], fence=task["fence"] + 1, owner_id=owner_id,
                attempt_id=attempt_id, workspace_intent=attempt_id, round_id=round_id,
                scope_id=f"scope_{round_id}", start_generation=current.generation,
                deadline_ms=deadline, lease_expires_ms=now + lease_seconds * 1000,
                launch_stage="prelaunch", lease_boot_id=self._boot_id, deadline_boot_id=self._boot_id,
                adapter_index=checkpoint.get("adapter_index", 0),
                round_number=checkpoint.get("round_number", 1),
                check_result=checkpoint.get("check_result"), input_seq=checkpoint.get("input_seq", 0),
                budget_ms=remaining,
            )
            connection.execute("DELETE FROM task_queue WHERE task_id = ?", (claim.task_id,))
            connection.execute(
                """UPDATE tasks SET fence = ?, checkpoint = NULL,
                next_start_ms = NULL, next_start_boot_id = NULL WHERE id = ?""",
                (claim.fence, claim.task_id),
            )
            connection.execute(
                """INSERT INTO worker_rounds (
                    task_id, fence, owner_id, attempt_id, workspace_intent, id, scope_id, start_generation,
                    deadline_ms, lease_expires_ms, launch_stage, lease_boot_id, deadline_boot_id,
                    adapter_index, round_number, check_result, input_seq, budget_ms
                ) VALUES (:task_id, :fence, :owner_id, :attempt_id, :workspace_intent, :round_id,
                          :scope_id, :start_generation, :deadline_ms, :lease_expires_ms,
                          :launch_stage, :lease_boot_id, :deadline_boot_id,
                          :adapter_index, :round_number, :check_result, :input_seq, :budget_ms)""",
                asdict(claim),
            )
            _change_state(
                connection, claim.task_id, _at(self._utc_ms()), "running",
                attemptNumber=self._attempt_number(connection, claim.task_id),
            )
            return claim

    @staticmethod
    def _slots_full(connection: sqlite3.Connection, max_running: int | None) -> bool:
        if max_running is None:
            return False
        if not _positive(max_running):
            raise ValueError("The execution slot limit must be a positive integer.")
        return connection.execute(
            """SELECT 1 FROM worker_rounds
            WHERE scope_empty = 0 AND closed_at IS NULL AND launch_stage = 'launch_possible'
            LIMIT 1 OFFSET ?""",
            (max_running - 1,),
        ).fetchone() is not None

    def expired_claims(self, *, limit: int = 100) -> tuple[Claim, ...]:
        """List durable recovery candidates without changing ownership or queue state."""
        if not _positive(limit) or limit > 100:
            raise ValueError("The recovery batch size must be between 1 and 100.")
        with self._transaction() as connection:
            rows = connection.execute(
                f"""SELECT {_CLAIM_COLUMNS} FROM worker_rounds
                WHERE closed_at IS NULL AND (lease_boot_id IS NOT ? OR lease_expires_ms <= ?)
                ORDER BY lease_expires_ms, id LIMIT ?""",
                (self._boot_id, self._monotonic_ms(), limit),
            )
            return tuple(Claim(**dict(row)) for row in rows)

    def take_over_expired(self, claim: Claim, *, owner_id: str, lease_seconds: int) -> Claim:
        """Fence an expired owner and reserve its recorded round for reconciliation."""
        _validate_text(owner_id, 256)
        if not _positive(lease_seconds):
            raise ValueError("Leases must have a positive duration.")
        with self._transaction(write=True) as connection:
            now = self._monotonic_ms()
            current = self._owned_round(connection, claim, now, expired=True)
            updated = replace(
                current, fence=current.fence + 1, owner_id=owner_id,
                lease_expires_ms=now + lease_seconds * 1000, lease_boot_id=self._boot_id,
            )
            connection.execute(
                """UPDATE worker_rounds
                SET fence = ?, owner_id = ?, lease_expires_ms = ?, lease_boot_id = ? WHERE id = ?""",
                (updated.fence, owner_id, updated.lease_expires_ms, updated.lease_boot_id,
                 updated.round_id),
            )
            connection.execute(
                "UPDATE tasks SET fence = ? WHERE id = ?", (updated.fence, updated.task_id)
            )
            return updated

    def renew_lease(self, claim: Claim, *, lease_seconds: int, renew_owner: bool = False) -> Claim:
        if not _positive(lease_seconds):
            raise ValueError("Leases must have a positive duration.")
        with self._transaction(write=True) as connection:
            now = self._monotonic_ms()
            current = self._owned_round(connection, claim, now)
            expires = now + lease_seconds * 1000
            if renew_owner:
                self._extend_owner_leases(connection, current.owner_id, now, expires)
            else:
                connection.execute(
                    "UPDATE worker_rounds SET lease_expires_ms = MAX(lease_expires_ms, ?) WHERE id = ?",
                    (expires, current.round_id),
                )
            return replace(current, lease_expires_ms=max(current.lease_expires_ms, expires))

    def renew_owner_leases(self, owner_id: str, *, lease_seconds: int) -> None:
        """Extend unexpired leases without acquiring the host operations lock."""
        _validate_text(owner_id, 256)
        if not _positive(lease_seconds):
            raise ValueError("Leases must have a positive duration.")
        with self._transaction(write=True) as connection:
            now = self._monotonic_ms()
            self._extend_owner_leases(connection, owner_id, now, now + lease_seconds * 1000)

    def _extend_owner_leases(
        self, connection: sqlite3.Connection, owner_id: str, now: int, expires: int,
    ) -> None:
        connection.execute(
            """UPDATE worker_rounds SET lease_expires_ms = ?
            WHERE owner_id = ? AND closed_at IS NULL AND lease_boot_id = ?
                AND lease_expires_ms > ? AND lease_expires_ms < ?""",
            (expires, owner_id, self._boot_id, now, expires),
        )

    def mark_launch_possible(
        self, claim: Claim, *, max_running: int | None = None, network_mode: str | None = None,
    ) -> Claim:
        """Persist launch intent before a supervisor can start the process scope."""
        with self._transaction(write=True) as connection:
            now = self._monotonic_ms()
            current = self._owned_round(connection, claim, now)
            if (current.launch_stage != "prelaunch"
                    or current.deadline_boot_id != self._boot_id
                    or now >= current.deadline_ms):
                raise StoreError("STATE_CONFLICT")
            project = connection.execute(
                """SELECT p.enabled, p.generation
                FROM tasks t JOIN projects p ON p.id = t.project_id WHERE t.id = ?""",
                (current.task_id,),
            ).fetchone()
            if not project["enabled"]:
                raise StoreError("PROJECT_DISABLED")
            if project["generation"] != current.start_generation:
                raise StoreError("STATE_CONFLICT")
            task = connection.execute(
                """SELECT state, last_event_seq, EXISTS (
                    SELECT 1 FROM pending_baselines b WHERE b.task_id = tasks.id
                ) AS baseline_pending FROM tasks WHERE id = ?""",
                (claim.task_id,),
            ).fetchone()
            if task["state"] != "running" or task["baseline_pending"]:
                raise StoreError("STATE_CONFLICT")
            if self._slots_full(connection, max_running):
                raise StoreError("CAPACITY_UNAVAILABLE")
            input_seq = current.input_seq if current.check_result else task["last_event_seq"]
            connection.execute(
                """UPDATE worker_rounds SET launch_stage = 'launch_possible', input_seq = ?
                WHERE id = ?""",
                (input_seq, current.round_id),
            )
            if network_mode is not None:
                # Keep the unrestricted-network warning across later rounds,
                # retries and host configuration changes.
                connection.execute(
                    """UPDATE tasks SET network_mode = ? WHERE id = ?
                    AND (network_mode IS NULL OR network_mode = 'strict')""",
                    (network_mode, current.task_id),
                )
            return replace(current, launch_stage="launch_possible", input_seq=input_seq)

    def record_progress(self, claim: Claim, summary: str) -> int:
        _validate_text(summary, 4 * 1024)
        with self._transaction(write=True) as connection:
            self._owned_round(connection, claim, self._monotonic_ms())
            return _append_event(
                connection, claim.task_id, _at(self._utc_ms()), "progress", {"summary": summary}
            )

    def requeue_prelaunch(self, claim: Claim) -> None:
        """Re-admit a reconciled round whose launch was never possible."""
        with self._transaction(write=True) as connection:
            current = self._owned_round(connection, claim, self._monotonic_ms())
            if current.launch_stage != "prelaunch" or self._state(connection, claim) != "running":
                raise StoreError("STATE_CONFLICT")
            at = _at(self._utc_ms())
            self._close_round(connection, claim, at)
            _enqueue(connection, claim.task_id, at)

    def record_interruption(self, claim: Claim) -> None:
        """Record uncertainty while retaining the round for scope reconciliation."""
        self.settle_scope(claim, empty=False)

    def _owned_round(
        self, connection: sqlite3.Connection, claim: Claim, now: int, *, expired: bool = False
    ) -> Claim:
        row = connection.execute(
            f"""SELECT {_CLAIM_COLUMNS} FROM worker_rounds
            WHERE id = ? AND task_id = ? AND fence = ? AND owner_id = ? AND closed_at IS NULL""",
            (claim.round_id, claim.task_id, claim.fence, claim.owner_id),
        ).fetchone()
        if row is not None:
            is_expired = row["lease_boot_id"] != self._boot_id or row["lease_expires_ms"] <= now
            if is_expired == expired:
                return Claim(**dict(row))
        raise LeaseLost("The round lease is no longer available to this owner.")

    def get_decision(self, task_id: str) -> Decision | None:
        with self._transaction() as connection:
            return self._open_decision_for(connection, task_id)

    @staticmethod
    def _open_decision_for(connection: sqlite3.Connection, task_id: str) -> Decision | None:
        row = connection.execute(
            "SELECT id, question, choices FROM task_decisions WHERE task_id = ? AND closed_at IS NULL",
            (task_id,),
        ).fetchone()
        return Decision(row["id"], row["question"], tuple(json.loads(row["choices"]))) if row else None

    def add_message(
        self, *, device_id: str, request_id: str, task_id: str, authorize: AuthorizeControl,
        text: str, kind: str = "guidance", decision_id: str | None = None,
    ) -> OperationReceipt:
        _validate_text(text, 16 * 1024)
        if kind == "answer":
            _validate_text(decision_id, 256)
        elif kind != "guidance" or decision_id is not None:
            raise StoreError("INVALID_REQUEST")
        return self._operate(
            device_id, request_id, task_id, authorize, "messages",
            {"kind": kind, "text": text, "decisionId": decision_id},
        )

    def cancel_task(
        self, *, device_id: str, request_id: str, task_id: str, authorize: AuthorizeControl,
    ) -> OperationReceipt:
        return self._operate(device_id, request_id, task_id, authorize, "cancel", {})

    def retry_task(
        self, *, device_id: str, request_id: str, task_id: str, authorize: AuthorizeControl,
    ) -> OperationReceipt:
        return self._operate(device_id, request_id, task_id, authorize, "retry", {})

    def _operate(
        self, device_id: str, request_id: str, task_id: str, authorize: AuthorizeControl,
        operation: str, fields: dict,
    ) -> OperationReceipt:
        request_key = _request_id(request_id)
        route = f"{_CREATE_ROUTE}/{task_id}/{operation}"
        body = _json(fields)
        with self._transaction(write=True) as connection:
            authorize(connection, device_id, task_id)
            previous = connection.execute(
                """SELECT method, route, body, receipt FROM operation_receipts
                WHERE device_id = ? AND request_id = ?""",
                (device_id, request_key),
            ).fetchone()
            if previous is not None:
                if (previous["method"], previous["route"], previous["body"]) != ("POST", route, body):
                    raise StoreError("IDEMPOTENCY_CONFLICT")
                return OperationReceipt(**json.loads(previous["receipt"]))
            task = connection.execute(
                "SELECT * FROM tasks WHERE id = ?", (task_id,),
            ).fetchone()
            if task is None:
                raise StoreError("NOT_FOUND")
            at = _at(self._utc_ms())
            state, seq = task["state"], task["last_event_seq"]
            message_id = None
            if operation == "messages":
                state, seq, message_id = self._add_message(connection, task_id, at, state, fields)
            elif operation == "cancel" and state not in ("cancel_requested", "canceled"):
                if state in ("succeeded", "failed"):
                    raise StoreError("STATE_CONFLICT")
                scope_may_run = state == "running" or self._uncleared_scope(connection, task_id)
                connection.execute("DELETE FROM task_queue WHERE task_id = ?", (task_id,))
                connection.execute(
                    "UPDATE task_decisions SET closed_at = ? WHERE task_id = ? AND closed_at IS NULL",
                    (at, task_id),
                )
                state = "cancel_requested" if scope_may_run else "canceled"
                seq = _change_state(connection, task_id, at, state)
            elif operation == "retry":
                self._check_retry(connection, task)
                connection.execute("UPDATE tasks SET checkpoint = NULL WHERE id = ?", (task_id,))
                state, seq = "queued", _enqueue(connection, task_id, at)
            receipt = OperationReceipt(request_id, task_id, state, seq, message_id)
            connection.execute(
                """INSERT INTO operation_receipts (device_id, request_id, method, route, body,
                                                    task_id, receipt)
                VALUES (?, ?, 'POST', ?, ?, ?, ?)""",
                (device_id, request_key, route, body, task_id, _json(asdict(receipt))),
            )
            return receipt

    @staticmethod
    def _uncleared_scope(connection: sqlite3.Connection, task_id: str) -> bool:
        return connection.execute(
            "SELECT 1 FROM worker_rounds WHERE task_id = ? AND scope_empty = 0 LIMIT 1",
            (task_id,),
        ).fetchone() is not None

    def _check_retry(self, connection: sqlite3.Connection, task: sqlite3.Row) -> None:
        if task["state"] not in ("failed", "interrupted"):
            raise StoreError("STATE_CONFLICT")
        unsafe_round = connection.execute(
            """SELECT 1 FROM worker_rounds
            WHERE task_id = ? AND (closed_at IS NULL OR scope_empty = 0) LIMIT 1""",
            (task["id"],),
        ).fetchone()
        if unsafe_round is not None:
            raise StoreError("RETRY_UNSAFE")
        current = _read_project(connection, task["project_id"])
        if not current.enabled:
            raise StoreError("PROJECT_DISABLED")
        frozen = _read_project(connection, task["project_id"], task["project_generation"])
        policy = ExecutionPolicy.narrow(frozen.config, current.config)
        if not policy.adapters or policy.validation_revoked:
            raise StoreError("STATE_CONFLICT")

    @staticmethod
    def _add_message(
        connection: sqlite3.Connection, task_id: str, at: str, state: str, fields: dict,
    ) -> tuple[str, int, str]:
        message_id = _id("msg")
        data = {"messageId": message_id, "text": fields["text"]}
        if fields["kind"] == "answer":
            changed = connection.execute(
                """UPDATE task_decisions SET closed_at = ?
                WHERE id = ? AND task_id = ? AND closed_at IS NULL AND ? = 'waiting_input'""",
                (at, fields["decisionId"], task_id, state),
            )
            if not changed.rowcount:
                raise StoreError("DECISION_STALE")
            data.update(decisionId=fields["decisionId"], state="queued")
            seq = _append_event(connection, task_id, at, "decision_answered", data)
            state = "queued"
            connection.execute("UPDATE tasks SET state = 'queued' WHERE id = ?", (task_id,))
            connection.execute("INSERT INTO task_queue (task_id) VALUES (?)", (task_id,))
        else:
            if state not in ("queued", "running", "waiting_input"):
                raise StoreError("STATE_CONFLICT")
            seq = _append_event(connection, task_id, at, "message_added", data)
        connection.execute(
            "INSERT INTO task_messages VALUES (?, ?, ?, ?, ?, ?)",
            (task_id, seq, message_id, fields["kind"], fields["decisionId"], fields["text"]),
        )
        return state, seq, message_id

    def round_messages(self, claim: Claim, *, max_bytes: int = 48 * 1024) -> tuple[Message, ...]:
        """Provide bounded recent context through the launch's frozen input sequence."""
        with self._transaction() as connection:
            current = self._owned_round(connection, claim, self._monotonic_ms())
            rows = connection.execute(
                """SELECT m.seq, m.kind, m.decision_id, m.text, d.question
                FROM task_messages m LEFT JOIN task_decisions d ON d.id = m.decision_id
                WHERE m.task_id = ? AND m.seq <= ? ORDER BY m.seq LIMIT 101""",
                (current.task_id, current.input_seq),
            ).fetchall()
            if len(rows) > 100:
                raise StoreError("GUIDANCE_NOT_APPLIED")
            messages = []
            for row in rows:
                cost = len(row["text"].encode("utf-8")) + len((row["question"] or "").encode("utf-8"))
                if cost > max_bytes:
                    raise StoreError("GUIDANCE_NOT_APPLIED")
                max_bytes -= cost
                messages.append(Message(**dict(row)))
            return tuple(messages)

    def remaining_ms(self, claim: Claim, *, now_ms: int | None = None) -> int:
        if claim.deadline_boot_id != self._boot_id:
            return 0
        now = self._monotonic_ms() if now_ms is None else now_ms
        return max(0, claim.deadline_ms - now)

    def round_state(self, claim: Claim) -> str:
        with self._transaction() as connection:
            self._owned_round(connection, claim, self._monotonic_ms())
            return self._state(connection, claim)

    @staticmethod
    def _state(connection: sqlite3.Connection, claim: Claim) -> str:
        return connection.execute(
            "SELECT state FROM tasks WHERE id = ?", (claim.task_id,),
        ).fetchone()[0]

    def postpone_prelaunch(self, claim: Claim, reason: str | None = None) -> None:
        """Preserve preparation for a new fenced round and back off transient readiness failures."""
        with self._transaction(write=True) as connection:
            current = self._owned_round(connection, claim, self._monotonic_ms())
            if current.launch_stage != "prelaunch" or self._state(connection, claim) != "running":
                raise StoreError("STATE_CONFLICT")
            at = _at(self._utc_ms())
            self._checkpoint(connection, current, advance=False)
            if reason:
                _append_event(connection, claim.task_id, at, "start_deferred", {"reasonCode": reason})
                connection.execute(
                    "UPDATE tasks SET next_start_ms = ?, next_start_boot_id = ? WHERE id = ?",
                    (self._monotonic_ms() + 30_000, self._boot_id, claim.task_id),
                )
            self._close_round(connection, claim, at)
            _enqueue(connection, claim.task_id, at)

    def stage_result(self, claim: Claim, result: dict) -> None:
        """Record a trusted result after the supervisor has verified scope emptiness."""
        with self._transaction(write=True) as connection:
            now = self._monotonic_ms()
            current = self._owned_round(connection, claim, now)
            if not current.scope_empty or self._state(connection, claim) != "running":
                raise StoreError("STATE_CONFLICT")
            previous = connection.execute(
                "SELECT staged_result, staged_remaining_ms FROM worker_rounds WHERE id = ?",
                (claim.round_id,),
            ).fetchone()
            payload = _json(result)
            if previous["staged_result"] is not None and previous["staged_result"] != payload:
                raise StoreError("STATE_CONFLICT")
            if previous["staged_result"] is None:
                remaining = previous["staged_remaining_ms"]
                if remaining is None:
                    # Older rounds did not record a budget when confirming exit.
                    remaining = self.remaining_ms(current, now_ms=now)
                connection.execute(
                    "UPDATE worker_rounds SET staged_result = ?, staged_remaining_ms = ? WHERE id = ?",
                    (payload, remaining, claim.round_id),
                )

    def confirm_scope_empty(self, claim: Claim) -> Claim:
        """Release the slot and freeze the budget while the round awaits finalization."""
        with self._transaction(write=True) as connection:
            now = self._monotonic_ms()
            current = self._owned_round(connection, claim, now)
            if current.launch_stage != "launch_possible":
                raise StoreError("STATE_CONFLICT")
            connection.execute(
                """UPDATE worker_rounds
                SET scope_empty = 1, staged_remaining_ms = COALESCE(staged_remaining_ms, ?)
                WHERE id = ? AND scope_empty = 0""",
                (self.remaining_ms(current, now_ms=now), claim.round_id),
            )
            return replace(current, scope_empty=True)

    def staged_result(self, claim: Claim) -> dict | None:
        with self._transaction() as connection:
            self._owned_round(connection, claim, self._monotonic_ms())
            payload = connection.execute(
                "SELECT staged_result FROM worker_rounds WHERE id = ?", (claim.round_id,),
            ).fetchone()[0]
            return json.loads(payload) if payload else None

    def implementation_result(self, claim: Claim) -> dict | None:
        """Read the verified implementation in this attempt for its second adapter."""
        with self._transaction() as connection:
            row = connection.execute(
                """SELECT staged_result FROM worker_rounds WHERE task_id = ? AND attempt_id = ?
                AND adapter_index = 0 AND round_number < ? AND closed_at IS NOT NULL
                AND json_extract(staged_result, '$.outcome') = 'complete'
                ORDER BY round_number DESC LIMIT 1""",
                (claim.task_id, claim.attempt_id, claim.round_number),
            ).fetchone()
        return json.loads(row["staged_result"]) if row else None

    def stage_artifacts(self, claim: Claim, artifacts: list[Artifact]) -> None:
        """Durably copy a whole manifest and its bytes before they can become visible."""
        with self._transaction(write=True) as connection:
            current = self._owned_round(connection, claim, self._monotonic_ms())
            if not current.scope_empty or self._state(connection, claim) != "running":
                raise StoreError("STATE_CONFLICT")
            if connection.execute(
                "SELECT 1 FROM artifacts WHERE round_id = ? LIMIT 1", (claim.round_id,),
            ).fetchone() is None:
                connection.executemany(
                    """INSERT INTO artifacts (id, task_id, round_id, ordinal, name, media_type,
                                               size_bytes, sha256, payload)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        (_id("art"), claim.task_id, claim.round_id, ordinal, artifact.name,
                         artifact.media_type, len(artifact.data), sha256(artifact.data).hexdigest(),
                         artifact.data)
                        for ordinal, artifact in enumerate(artifacts)
                    ),
                )

    def finish_staged(self, claim: Claim, *, publication_error: str | None = None) -> None:
        """Apply a verified result with the current policy, cancellation and guidance."""
        with self._transaction(write=True) as connection:
            current = self._owned_round(connection, claim, self._monotonic_ms())
            if not current.scope_empty or self._state(connection, claim) != "running":
                raise StoreError("STATE_CONFLICT")
            round_result = connection.execute(
                "SELECT staged_result, staged_remaining_ms FROM worker_rounds WHERE id = ?",
                (claim.round_id,),
            ).fetchone()
            if round_result["staged_result"] is None:
                raise StoreError("STATE_CONFLICT")
            result = json.loads(round_result["staged_result"])
            remaining = round_result["staged_remaining_ms"]
            at = _at(self._utc_ms())
            if "verification" in result:
                _append_event(connection, claim.task_id, at, "verification", result["verification"])
            if result["outcome"] == "failed":
                _change_state(connection, claim.task_id, at, "failed", reasonCode=result["reason"])
            else:
                self._finish_verified(connection, current, at, result, remaining, publication_error)
            self._close_round(connection, claim, at)

    def _finish_verified(
        self, connection: sqlite3.Connection, claim: Claim, at: str, result: dict,
        remaining_ms: int, publication_error: str | None,
    ) -> None:
        task = connection.execute(
            "SELECT project_id, project_generation FROM tasks WHERE id = ?", (claim.task_id,),
        ).fetchone()
        frozen = _read_project(connection, task["project_id"], task["project_generation"])
        current = _read_project(connection, task["project_id"])
        policy = ExecutionPolicy.narrow(frozen.config, current.config)
        check_changed = claim.check_result is not None and (
            _read_project(connection, task["project_id"], claim.start_generation)
            .config.validation_command != policy.validation
        )
        if not policy.permits(claim) or check_changed:
            _change_state(connection, claim.task_id, at, "failed", reasonCode="EXECUTION_POLICY_CHANGED")
        elif result["outcome"] == "needs_input":
            if claim.round_number >= MAX_ROUNDS:
                _change_state(connection, claim.task_id, at, "failed", reasonCode="ROUND_LIMIT")
            else:
                self._checkpoint(connection, claim, remaining_ms=remaining_ms)
                self._open_decision(connection, claim, at, result)
        else:
            self._finish_complete(
                connection, claim, at, result, policy, remaining_ms, publication_error,
            )

    def _finish_complete(
        self, connection: sqlite3.Connection, claim: Claim, at: str, result: dict,
        policy: ExecutionPolicy, remaining_ms: int, publication_error: str | None,
    ) -> None:
        newer = connection.execute(
            "SELECT 1 FROM task_messages WHERE task_id = ? AND seq > ? LIMIT 1",
            (claim.task_id, claim.input_seq),
        ).fetchone()
        adapters = len(policy.adapters)
        next_adapter = claim.adapter_index if newer else claim.adapter_index + 1
        check = not newer and next_adapter >= adapters and policy.validation and claim.check_result is None
        if newer or next_adapter < adapters or check:
            if claim.round_number >= MAX_ROUNDS:
                reason = "GUIDANCE_NOT_APPLIED" if newer else "ROUND_LIMIT"
                _change_state(connection, claim.task_id, at, "failed", reasonCode=reason)
                return
            self._checkpoint(
                connection, claim, adapter_index=min(next_adapter, adapters - 1),
                check_result=_json(result) if check else None, remaining_ms=remaining_ms,
            )
            _enqueue(connection, claim.task_id, at)
        else:
            self._publish(connection, claim, at, result, policy.storage_bytes, publication_error)

    @staticmethod
    def _publish(
        connection: sqlite3.Connection, claim: Claim, at: str, result: dict, budget: int,
        error: str | None,
    ) -> None:
        artifacts = connection.execute(
            "SELECT id, name, size_bytes FROM artifacts WHERE round_id = ? ORDER BY ordinal",
            (claim.round_id,),
        ).fetchall()
        if not artifacts and error is None:
            raise PublicationRequired
        if sum(row["size_bytes"] for row in artifacts) > budget:
            error = "STORAGE_LIMIT"
        if error:
            _change_state(connection, claim.task_id, at, "failed", reasonCode=error)
            return
        connection.execute("UPDATE artifacts SET published = 1 WHERE round_id = ?", (claim.round_id,))
        _append_event(connection, claim.task_id, at, "result", {
            "summary": result["summary"], "changed": any(row["name"] == "changes.patch" for row in artifacts),
            **({"reviewAgent": result["reviewAgent"]} if "reviewAgent" in result else {}),
        })
        _append_event(connection, claim.task_id, at, "artifacts_published", {
            "artifactIds": [row["id"] for row in artifacts],
        })
        _change_state(connection, claim.task_id, at, "succeeded")
        connection.execute(
            """INSERT INTO cleanup_jobs (kind, target)
            SELECT 'scope_output', scope_id FROM worker_rounds
            WHERE task_id = ? AND attempt_id = ? AND launch_stage = 'launch_possible'
            ORDER BY round_number""",
            (claim.task_id, claim.attempt_id),
        )
        connection.execute(
            "INSERT INTO cleanup_jobs (kind, target) VALUES ('workspace', ?)", (claim.workspace_intent,),
        )

    def remove_artifact(self, task_id: str, artifact_id: str) -> None:
        """Remove an attachment locally while keeping the published manifest."""
        with self._transaction(write=True) as connection:
            artifact = connection.execute(
                """SELECT payload IS NOT NULL AS available FROM artifacts
                WHERE task_id = ? AND id = ? AND published = 1""",
                (task_id, artifact_id),
            ).fetchone()
            if artifact is None:
                raise StoreError("NOT_FOUND")
            if artifact["available"]:
                connection.execute("UPDATE artifacts SET payload = NULL WHERE id = ?", (artifact_id,))
                _append_event(connection, task_id, _at(self._utc_ms()), "artifact_removed", {
                    "artifactIds": [artifact_id],
                })

    def next_cleanup(self) -> sqlite3.Row | None:
        with self._transaction() as connection:
            return connection.execute(
                """SELECT id, kind, target, failures FROM cleanup_jobs
                WHERE retry_boot_id IS NOT ? OR retry_after_ms <= ?
                ORDER BY id LIMIT 1""",
                (self._boot_id, self._monotonic_ms()),
            ).fetchone()

    def finish_cleanup(self, job: sqlite3.Row, *, failed: bool) -> None:
        with self._transaction(write=True) as connection:
            if failed:
                delay = min(60, 2 ** min(job["failures"], 6)) * 1000
                connection.execute(
                    """UPDATE cleanup_jobs SET failures = failures + 1,
                    retry_boot_id = ?, retry_after_ms = ? WHERE id = ?""",
                    (self._boot_id, self._monotonic_ms() + delay, job["id"]),
                )
            else:
                connection.execute("DELETE FROM cleanup_jobs WHERE id = ?", (job["id"],))

    def _checkpoint(
        self, connection: sqlite3.Connection, claim: Claim, *, advance: bool = True,
        adapter_index: int | None = None, check_result: str | None = None,
        remaining_ms: int | None = None,
    ) -> None:
        if not advance:
            check_result = claim.check_result
            remaining_ms = claim.budget_ms
        checkpoint = {
            "attempt_id": claim.attempt_id,
            "adapter_index": claim.adapter_index if adapter_index is None else adapter_index,
            "round_number": claim.round_number + advance,
            "check_result": check_result,
            "input_seq": claim.input_seq if check_result else 0,
        }
        if remaining_ms is not None:
            checkpoint["remaining_ms"] = remaining_ms
        connection.execute(
            "UPDATE tasks SET checkpoint = ? WHERE id = ?", (_json(checkpoint), claim.task_id),
        )

    @staticmethod
    def _open_decision(connection: sqlite3.Connection, claim: Claim, at: str, result: dict) -> None:
        decision_id = _id("dec")
        connection.execute(
            "INSERT INTO task_decisions VALUES (?, ?, ?, ?, NULL)",
            (decision_id, claim.task_id, result["question"], _json(result["choices"])),
        )
        connection.execute("UPDATE tasks SET state = 'waiting_input' WHERE id = ?", (claim.task_id,))
        _append_event(connection, claim.task_id, at, "decision_opened", {
            "state": "waiting_input", "decisionId": decision_id,
            "question": result["question"], "choices": result["choices"],
        })

    def settle_scope(
        self, claim: Claim, *, empty: bool, reason: str = "RUN_INTERRUPTED",
        terminal_state: str = "interrupted",
    ) -> bool:
        """Record a stopped scope or keep the round recoverable while stop is uncertain."""
        with self._transaction(write=True) as connection:
            current = self._owned_round(connection, claim, self._monotonic_ms())
            empty = empty or current.scope_empty
            at = _at(self._utc_ms())
            state = self._state(connection, claim)
            if state not in ("running", "cancel_requested", "interrupted"):
                if empty:
                    self._close_round(connection, claim, at)
                return empty
            if state == "cancel_requested":
                next_state = "canceled" if empty else state
                reason = "SCOPE_STOP_UNCONFIRMED" if not empty else None
            elif not empty:
                next_state = "interrupted"
                reason = "SCOPE_STOP_UNCONFIRMED"
            else:
                next_state = terminal_state
            if state != next_state:
                fields = {"reasonCode": reason} if reason else {}
                _change_state(connection, claim.task_id, at, next_state, **fields)
            elif state == "cancel_requested":
                latest = connection.execute(
                    "SELECT data FROM task_events WHERE task_id = ? ORDER BY seq DESC LIMIT 1",
                    (claim.task_id,),
                ).fetchone()[0]
                if json.loads(latest).get("reasonCode") != reason:
                    _append_event(connection, claim.task_id, at, "stop_pending", {"reasonCode": reason})
            if empty:
                self._close_round(connection, claim, at)
                if state == "interrupted" and next_state == state:
                    _append_event(connection, claim.task_id, at, "scope_stopped", {"canRetry": True})
            return empty

    @staticmethod
    def _close_round(connection: sqlite3.Connection, claim: Claim, at: str) -> None:
        connection.execute(
            "DELETE FROM artifacts WHERE round_id = ? AND published = 0", (claim.round_id,),
        )
        connection.execute(
            "UPDATE worker_rounds SET closed_at = ?, scope_empty = 1 WHERE id = ?",
            (at, claim.round_id),
        )

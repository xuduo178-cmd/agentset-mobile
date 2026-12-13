"""Poll the durable queue and reconcile execution scopes."""

from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from threading import Event
from uuid import uuid4

from ._artifacts import ADAPTER_CHECK_NAMES, CHECK_NAME, collect
from ._claude import ClaudeCodeAdapter, prompt as claude_prompt
from ._codex import CodexAdapter, review_content as review_codex_content
from ._repository import GitOutputLimit, review_path
from ._results import ResultError, failure, parse_projection, parse_result, review_artifact
from .store import Claim, ExecutionPolicy, LeaseLost, PublicationRequired, Store, StoreError
from .supervisor import OUTPUT_LIMIT, Scope, Supervisor, SupervisorError, SystemdSupervisor
from .workspace import PatchUnavailable, Workspace, WorkspaceError, Workspaces, private_root


@dataclass(frozen=True)
class Adapter:
    """A host-configured synthetic adapter command receiving JSON through stdin."""

    command: tuple[str, ...]

    def available(self) -> bool:
        return bool(self.command) and Path(self.command[0]).is_absolute() and os.access(
            self.command[0], os.X_OK,
        )


@dataclass(frozen=True)
class PendingResult:
    claim: Claim
    scope: Scope | None


def _retryable_storage(error: sqlite3.Error) -> bool:
    return (getattr(error, "sqlite_errorcode", 0) & 255) in (
        sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL, sqlite3.SQLITE_IOERR,
        sqlite3.SQLITE_READONLY,
    )


class Coordinator:
    # Renew between rounds so one lease covers bounded calls for one round.
    LEASE_SECONDS = 60

    def __init__(
        self, store: Store, runtime: Path, adapters: Mapping[str, Adapter | ClaudeCodeAdapter | CodexAdapter], *,
        supervisor: Supervisor | None = None, max_running: int = 1,
    ):
        if type(max_running) is not int or not 0 < max_running <= 2**53 - 1:
            raise ValueError("The execution slot limit must be a positive integer.")
        self.store = store
        self.runtime = private_root(runtime)
        self.workspaces = Workspaces(self.runtime / "attempts")
        self.supervisor = supervisor if supervisor is not None else SystemdSupervisor(
            self.runtime / "scopes",
        )
        self.adapters = dict(adapters)
        self.max_running = max_running
        self.owner_id = f"coordinator_{uuid4().hex}"
        self._claims: dict[str, tuple[Claim, bool]] = {}
        self._pending_results: dict[str, PendingResult] = {}
        self._publisher = ThreadPoolExecutor(max_workers=1, thread_name_prefix="task-publication")
        self._publishing: tuple[PendingResult, Future[bool]] | None = None
        self._maintenance = ThreadPoolExecutor(max_workers=1, thread_name_prefix="task-cleanup")
        self._cleanup = None

    def close(self) -> None:
        """Finish outstanding publication and maintenance before relinquishing this coordinator."""
        self._publisher.shutdown()
        self._maintenance.shutdown()

    def run(self, stop: Event, *, poll_seconds: float = 1) -> None:
        """Run the host loop independently of clients and notifications."""
        if not 0 < poll_seconds <= 5:
            raise ValueError("The poll interval must be between zero and five seconds.")
        while not stop.is_set():
            try:
                self.tick(wait_for_results=False)
            except sqlite3.Error as error:
                # Publication and queue state share a database. A storage outage
                # can also temporarily prevent scheduler writes such as lease renewal.
                if not _retryable_storage(error):
                    raise
            stop.wait(poll_seconds)

    @contextmanager
    def _host_lock(self, name: str = "coordinator.lock"):
        # All coordinators for this store share a runtime directory. The lock
        # serializes host-side effects while SQLite fences durable writes.
        fd = os.open(
            self.runtime / name, os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
        )
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(fd)

    def tick(self, *, wait_for_results: bool = True) -> None:
        if self._publishing is not None and self._publishing[1].done():
            pending, future = self._publishing
            self._publishing = None
            self._record_result_attempt(pending, future.result())
        if self._claims:
            # A peer can hold the host lock during slow supervisor operations.
            self.store.renew_owner_leases(self.owner_id, lease_seconds=self.LEASE_SECONDS)
        with self._host_lock() as acquired:
            if not acquired:
                return
            self._tick()
        # The scope is durably empty. Collecting its result may read files and
        # run Git, so both the queue and peer coordinators must be free to proceed.
        if self._publishing is None and self._pending_results:
            if wait_for_results:
                for pending in tuple(self._pending_results.values()):
                    self._record_result_attempt(pending, self._complete_result(pending))
            else:
                pending = next(iter(self._pending_results.values()))
                self._publishing = (pending, self._publisher.submit(self._complete_result, pending))
        if self._cleanup is None or self._cleanup.done():
            if self._cleanup is not None:
                self._cleanup.result()
            self._cleanup = self._maintenance.submit(self._clean)

    def _tick(self) -> None:
        expired = self.store.expired_claims(limit=1)
        if expired:
            try:
                claim = self.store.take_over_expired(
                    expired[0], owner_id=self.owner_id, lease_seconds=self.LEASE_SECONDS,
                )
            except LeaseLost:
                pass
            else:
                self._pending_results.pop(claim.round_id, None)
                self._claims[claim.round_id] = (claim, True)
        closed_tasks = set()
        for claim, recovering in tuple(self._claims.values()):
            if self._advance_claim(claim, recovering):
                closed_tasks.add(claim.task_id)
        self.store.retain_next_pending_baseline()
        if not self.supervisor.available():
            return
        ready = {
            project.id for project in self.store.list_projects()
            if project.enabled and project.config.adapters[0] in self.adapters
            and self.adapters[project.config.adapters[0]].available()
        }
        # Leave newly queued checkpoints for the next polling pass.
        claim = self.store.claim_next(
            owner_id=self.owner_id, ready_projects=ready, lease_seconds=self.LEASE_SECONDS,
            max_running=self.max_running, skip_tasks=closed_tasks,
        )
        if claim is not None:
            self._advance_claim(claim, False)

    def _advance_claim(self, claim: Claim, recovering: bool) -> bool:
        try:
            claim = self.store.renew_lease(claim, lease_seconds=self.LEASE_SECONDS, renew_owner=True)
            self._claims[claim.round_id] = (claim, recovering)
            if self._advance(claim, recovering):
                self._claims.pop(claim.round_id)
                self._pending_results.pop(claim.round_id, None)
                return True
        except LeaseLost:
            self._claims.pop(claim.round_id, None)
            self._pending_results.pop(claim.round_id, None)
        except StoreError as error:
            if error.code != "STATE_CONFLICT":
                raise
            # A client can cancel during preparation or finalization. Keep the
            # claim so the next tick reconciles cancellation.
        return False

    def _advance(self, claim: Claim, recovering: bool) -> bool:
        state = self.store.round_state(claim)
        if state != "running":
            empty = claim.launch_stage == "prelaunch" or claim.scope_empty or self.supervisor.stop(claim.scope_id)
            return self.store.settle_scope(claim, empty=empty)
        if claim.launch_stage == "prelaunch":
            if recovering and self.store.baseline_pending(claim.task_id):
                self.store.postpone_prelaunch(claim)
                return True
            return self._prepare(claim, recovering)
        if claim.round_id in self._pending_results:
            return False
        if self.store.staged_result(claim) is not None:
            if not claim.scope_empty:
                if not self.supervisor.stop(claim.scope_id):
                    return False
                claim = self.store.confirm_scope_empty(claim)
            self._pending_results[claim.round_id] = PendingResult(claim, None)
            return False
        if recovering or claim.scope_empty:
            empty = claim.scope_empty or self.supervisor.stop(claim.scope_id)
            return self.store.settle_scope(claim, empty=empty)
        scope = self.supervisor.observe(claim.scope_id)
        if scope.missing:
            return self.store.settle_scope(claim, empty=self.supervisor.stop(claim.scope_id))
        if not scope.empty:
            if self.store.remaining_ms(claim) == 0:
                return self.store.settle_scope(
                    claim, empty=self.supervisor.stop(claim.scope_id),
                    reason="TIME_LIMIT", terminal_state="failed",
                )
            return False
        claim = self.store.confirm_scope_empty(claim)
        self._pending_results[claim.round_id] = PendingResult(claim, scope)
        return False

    def _record_result_attempt(self, pending: PendingResult, finished: bool) -> None:
        round_id = pending.claim.round_id
        if self._pending_results.get(round_id) is pending:
            del self._pending_results[round_id]
            if not finished:
                # Give the other stopped rounds a chance before trying again.
                self._pending_results[round_id] = pending

    def _complete_result(self, pending: PendingResult) -> bool:
        claim = pending.claim
        try:
            if self.store.round_state(claim) != "running":
                return True
            if pending.scope is not None and self.store.staged_result(claim) is None:
                self.store.stage_result(claim, self._collect(claim, pending.scope))
            try:
                self.store.finish_staged(claim)
            except PublicationRequired:
                reason = self._stage_publication(claim)
                self.store.finish_staged(claim, publication_error=reason)
        except LeaseLost:
            return True
        except StoreError as error:
            if error.code != "STATE_CONFLICT":
                raise
        except sqlite3.Error as error:
            if not _retryable_storage(error):
                raise
            # The round and workspace remain available to the next polling pass.
            return False
        return True

    def _stage_publication(self, claim: Claim) -> str | None:
        result = self.store.staged_result(claim)
        task = self.store.get_task(claim.task_id)
        frozen = self.store.get_project(task.project_id, generation=task.project_generation)
        current = self.store.get_project(task.project_id)
        start = self.store.get_project(task.project_id, generation=claim.start_generation)
        budget = min(frozen.config.storage_bytes, current.config.storage_bytes, start.config.storage_bytes)
        try:
            workspace = self.workspaces.prepare(task, frozen, claim)
            if not workspace.within_budget(budget):
                return "STORAGE_LIMIT"
            options = {}
            if "codex" in frozen.config.adapters:
                options = {"review_path": review_path, "review_content": review_codex_content}
            artifacts = collect(workspace, task.base_commit, result, budget, **options)
        except ResultError as error:
            return error.code
        except GitOutputLimit:
            return "STORAGE_LIMIT"
        except (OSError, PatchUnavailable, WorkspaceError, subprocess.SubprocessError):
            return "OUTPUT_UNAVAILABLE"
        self.store.stage_artifacts(claim, artifacts)
        return None

    def _clean(self) -> None:
        try:
            with self._host_lock("cleanup.lock") as acquired:
                if not acquired:
                    return
                for _ in range(16):
                    job = self.store.next_cleanup()
                    if job is None:
                        return
                    try:
                        if job["kind"] == "workspace":
                            self.workspaces.remove_published(job["target"])
                        else:
                            self.supervisor.discard_output(job["target"])
                    except OSError:
                        self.store.finish_cleanup(job, failed=True)
                    else:
                        self.store.finish_cleanup(job, failed=False)
        except sqlite3.OperationalError:
            # The durable job will still be eligible when storage recovers.
            return

    def _prepare(self, claim: Claim, recovering: bool) -> bool:
        task = self.store.get_task(claim.task_id)
        frozen = self.store.get_project(task.project_id, generation=task.project_generation)
        current = self.store.get_project(task.project_id)
        if not current.enabled or current.generation != claim.start_generation:
            self.store.postpone_prelaunch(claim)
            return True
        policy = ExecutionPolicy.narrow(frozen.config, current.config)
        if not policy.permits(claim):
            return self.store.settle_scope(
                claim, empty=True, reason="EXECUTION_POLICY_CHANGED", terminal_state="failed",
            )
        try:
            workspace = self.workspaces.prepare(task, frozen, claim)
        except WorkspaceError:
            return self.store.settle_scope(
                claim, empty=True, reason="WORKSPACE_INVALID", terminal_state="failed",
            )
        if recovering:
            self.store.postpone_prelaunch(claim)
            return True
        if self.store.remaining_ms(claim) == 0:
            return self.store.settle_scope(claim, empty=True, reason="TIME_LIMIT", terminal_state="failed")
        command = self._command(policy, claim, workspace)
        if command is None or not self.supervisor.available():
            self.store.postpone_prelaunch(claim, "EXECUTION_UNAVAILABLE")
            return True
        if shutil.disk_usage(self.runtime).free < min(policy.storage_bytes, 1024 * 1024):
            self.store.postpone_prelaunch(claim, "STORAGE_UNAVAILABLE")
            return True
        try:
            within_budget = workspace.within_budget(policy.storage_bytes)
        except OSError:
            within_budget = False
        if not within_budget:
            return self.store.settle_scope(
                claim, empty=True, reason="STORAGE_LIMIT", terminal_state="failed",
            )
        adapter = self.adapters.get(policy.adapters[claim.adapter_index]) if claim.check_result is None else None
        native_options = {}
        if isinstance(adapter, (ClaudeCodeAdapter, CodexAdapter)):
            native_options["codex" if isinstance(adapter, CodexAdapter) else "claude"] = adapter.profile
            if claim.adapter_index:
                native_options["review"] = True
        try:
            claim = self.store.mark_launch_possible(
                claim, max_running=self.max_running,
                network_mode=adapter.profile.network_mode if native_options else None,
            )
        except StoreError as error:
            if error.code not in ("CAPACITY_UNAVAILABLE", "PROJECT_DISABLED", "STATE_CONFLICT"):
                raise
            if self.store.round_state(claim) == "cancel_requested":
                return False
            if self.store.remaining_ms(claim) == 0 and error.code != "PROJECT_DISABLED":
                return self.store.settle_scope(
                    claim, empty=True, reason="TIME_LIMIT", terminal_state="failed",
                )
            self.store.postpone_prelaunch(claim)
            return True
        self._claims[claim.round_id] = (claim, recovering)
        input_data = b""
        if claim.check_result is None:
            try:
                messages = self.store.round_messages(claim)
            except StoreError as error:
                if error.code != "GUIDANCE_NOT_APPLIED":
                    raise
                # Input was frozen, but the supervisor has not been called.
                return self.store.settle_scope(claim, empty=True, reason=error.code, terminal_state="failed")
            context = {
                "task": task.text, "parent": task.parent_text, "parentSummary": task.parent_summary,
                "round": claim.round_number, "baseCommit": task.base_commit,
                "messages": [asdict(message) for message in messages],
            }
            if native_options.get("review"):
                implementation = self.store.implementation_result(claim)
                context["implementationSummary"] = implementation["summary"] if implementation else None
            if isinstance(adapter, ClaudeCodeAdapter):
                input_data = claude_prompt(context, workspace.checkout)
            else:
                input_data = json.dumps(context, ensure_ascii=False).encode("utf-8")
        if self.store.round_state(claim) != "running":
            return False
        try:
            self.supervisor.launch(
                claim.scope_id, workspace, command, input_data,
                remaining_ms=max(1, self.store.remaining_ms(claim)), storage_bytes=policy.storage_bytes,
                **native_options,
            )
        except SupervisorError:
            # The launch request may have been delivered before the error.
            stopped = self.supervisor.stop(claim.scope_id)
            return self.store.settle_scope(claim, empty=stopped)
        return False

    def _command(
        self, policy: ExecutionPolicy, claim: Claim, workspace: Workspace,
    ) -> tuple[str, ...] | None:
        if claim.check_result is not None:
            executable, *args = policy.validation
            if "/" not in executable:
                executable = shutil.which(executable, path="/usr/bin:/bin") or ""
            elif not Path(executable).is_absolute():
                executable = str(workspace.checkout / executable)
            return (executable, *args) if executable and os.access(executable, os.X_OK) else None
        adapter = self.adapters.get(policy.adapters[claim.adapter_index])
        if adapter is None or not adapter.available():
            return None
        if isinstance(adapter, ClaudeCodeAdapter):
            return adapter.command(workspace.output, review=claim.adapter_index > 0)
        return adapter.command

    def _collect(self, claim: Claim, scope: Scope) -> dict:
        if scope.timed_out:
            return failure("TIME_LIMIT")
        if scope.exit_code == 125:
            return failure("ISOLATION_UNAVAILABLE")
        if scope.exit_code != 0:
            if claim.check_result:
                return {
                    **failure("CHECK_FAILED"),
                    "verification": {"name": CHECK_NAME, "outcome": "failed"},
                }
            return failure("ADAPTER_ERROR")
        task = self.store.get_task(claim.task_id)
        project = self.store.get_project(task.project_id, generation=task.project_generation)
        start = self.store.get_project(task.project_id, generation=claim.start_generation)
        try:
            workspace = self.workspaces.prepare(task, project, claim)
            if not workspace.within_budget(min(project.config.storage_bytes, start.config.storage_bytes)):
                return failure("STORAGE_LIMIT")
            if claim.check_result is not None:
                result = json.loads(claim.check_result)
                result["verification"] = {"name": CHECK_NAME, "outcome": "passed"}
            else:
                raw = self.supervisor.output(claim.scope_id)
                name = project.config.adapters[claim.adapter_index]
                adapter = self.adapters.get(name)
                if isinstance(adapter, (ClaudeCodeAdapter, CodexAdapter)):
                    result = parse_projection(raw, OUTPUT_LIMIT)
                    if claim.adapter_index and result["outcome"] == "complete":
                        implementation = self.store.implementation_result(claim)
                        if implementation is None or "report" not in result or result.get("outputs"):
                            return failure("EVIDENCE_MISSING")
                        review_artifact(result["report"])
                        result = {
                            **implementation, "review": result["report"], "reviewAgent": name,
                            "verification": {"name": ADAPTER_CHECK_NAMES[name], "outcome": "passed"},
                        }
                else:
                    result = parse_result(raw, OUTPUT_LIMIT)
            return result
        except ResultError as error:
            return failure(error.code)
        except (OSError, WorkspaceError):
            return failure("WORKSPACE_INVALID")

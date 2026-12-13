from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict, replace
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Event
import unittest
from unittest.mock import patch
from uuid import uuid4

from agentset_mobile import _schema
from agentset_mobile._repository import resolve_baseline
from agentset_mobile.store import BaselineUnavailable, LeaseLost, ProjectConfig, Store, StoreError


def git(repository, *args):
    return subprocess.run(
        [
            "git", "-C", str(repository), "-c", f"core.hooksPath={os.devnull}",
            "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", *args,
        ],
        env={
            "PATH": os.defpath, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
        },
        capture_output=True, check=True, text=True, timeout=10,
    ).stdout.strip()


def allow_create(connection, device_id, project_id, parent_task_id):
    """Stand in for the caller's authorization within the admission transaction."""


class StoreTest(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.database = Path(directory) / "state.sqlite3"
        self.repository = Path(directory) / "repository"
        self.repository.mkdir()
        git(self.repository, "init", "--initial-branch=main", "--template=")
        git(self.repository, "commit", "--allow-empty", "-m", "Initial snapshot")
        self.config = ProjectConfig(
            name="Example project",
            repository=str(self.repository),
            baseline_ref="refs/heads/main",
            adapters=("claude_code", "codex"),
            timeout_seconds=60,
            storage_bytes=1024 * 1024,
            compute_seconds=120,
            validation_command=("python", "-m", "unittest"),
        )
        self.now_ms = 100_000
        self.now_utc_ms = 1_767_268_800_000

    def open_store(self, *, boot_id="boot_fixture", **settings):
        return Store(
            self.database, monotonic_ms=lambda: self.now_ms, utc_ms=lambda: self.now_utc_ms,
            boot_id=boot_id, **settings,
        )

    def admit(self, store, project, **changes):
        return store.admit_task(**{
            "device_id": "dev_fixture",
            "request_id": str(uuid4()),
            "project_id": project.id,
            "text": "检查 café 的排版 🧪",
            "authorize": allow_create,
            **changes,
        })

    def claim(self, store, project, owner_id="worker_fixture", lease_seconds=5):
        return store.claim_next(
            owner_id=owner_id, ready_projects={project.id}, lease_seconds=lease_seconds,
        )

    def assert_store_error(self, code, function, *args, **kwargs):
        with self.assertRaises(StoreError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_duplicate_and_conflicting_request(self):
        store = self.open_store()
        project = store.register_project(self.config)
        request_id = str(uuid4()).upper()
        receipt = self.admit(store, project, request_id=request_id)
        self.assertEqual((receipt.request_id, receipt.status_code, receipt.state, receipt.event_seq),
                         (request_id, 202, "queued", 2))
        self.assertEqual(receipt, self.admit(
            store, project, request_id=request_id.lower(), parent_task_id=None,
        ))
        self.assert_store_error(
            "IDEMPOTENCY_CONFLICT", self.admit, store, project,
            request_id=request_id, text="A different request",
        )

        def deny_create(connection, device_id, project_id, parent_task_id):
            self.assertTrue(connection.in_transaction)
            raise StoreError("FORBIDDEN")

        self.assert_store_error(
            "FORBIDDEN", self.admit, store, project, request_id=request_id, authorize=deny_create,
        )
        self.assert_store_error(
            "FORBIDDEN", self.admit, store, project, request_id=request_id, authorize=deny_create,
            text="A different request",
        )
        first_page = store.get_events(receipt.task_id, limit=1)
        self.assertEqual(first_page.items[0].data, {"state": "accepted"})
        self.assertEqual((first_page.next_cursor, first_page.has_more), (1, True))
        second_page = store.get_events(receipt.task_id, after=first_page.next_cursor)
        self.assertEqual(second_page.items[0].data, {"state": "queued"})
        self.assertEqual((second_page.next_cursor, second_page.has_more), (2, False))
        self.assertEqual(store.get_task(receipt.task_id).text, "检查 café 的排版 🧪")
        self.assertEqual(self.claim(store, project).task_id, receipt.task_id)
        self.assertIsNone(self.claim(store, project))
        self.assertEqual(self.admit(store, project, request_id=request_id), receipt)
        other_device = self.admit(store, project, request_id=request_id, device_id="dev_other")
        self.assertNotEqual(other_device.task_id, receipt.task_id)

    def test_recovers_queue_with_wakeups_suppressed(self):
        producer = self.open_store()
        project = producer.register_project(self.config)
        receipt = self.admit(producer, project)
        del producer

        # Startup polls the database directly, with no notification from the producer.
        consumer = self.open_store()
        claim = self.claim(consumer, project)
        self.assertEqual(claim.task_id, receipt.task_id)
        self.assertEqual(claim.launch_stage, "prelaunch")
        self.assertEqual(consumer.get_task(receipt.task_id).state, "running")

    def test_concurrent_claim_is_exclusive(self):
        store = self.open_store()
        project = store.register_project(self.config)
        receipt = self.admit(store, project)
        contenders = (self.open_store(), self.open_store())
        gate = Barrier(2, timeout=5)

        def claim_at_once(contender, owner_id):
            gate.wait()
            return self.claim(contender, project, owner_id)

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [
                executor.submit(claim_at_once, contender, f"worker_{index}")
                for index, contender in enumerate(contenders)
            ]
            results = [future.result(timeout=15) for future in futures]
        claimed = [claim for claim in results if claim is not None]
        self.assertEqual(len(claimed), 1)
        self.assertEqual((claimed[0].task_id, claimed[0].fence), (receipt.task_id, 1))
        self.assertEqual(
            [event.data["state"] for event in store.get_events(receipt.task_id).items],
            ["accepted", "queued", "running"],
        )

    def test_lease_expiry_rejects_stale_writers_before_and_after_takeover(self):
        store = self.open_store()
        project = store.register_project(self.config)
        receipt = self.admit(store, project)
        original = self.claim(store, project)
        self.now_ms += 1_000
        renewed = store.renew_lease(original, lease_seconds=5)
        self.assertGreater(renewed.lease_expires_ms, original.lease_expires_ms)
        self.now_ms = original.lease_expires_ms
        self.assertEqual(store.expired_claims(), ())
        self.now_ms = renewed.lease_expires_ms
        with self.assertRaises(LeaseLost):
            store.record_progress(original, "Late update")

        restarted = self.open_store()
        (expired,) = restarted.expired_claims()
        recovered = restarted.take_over_expired(expired, owner_id=original.owner_id, lease_seconds=5)
        self.assertEqual(recovered.fence, original.fence + 1)
        self.assertEqual(recovered.round_id, original.round_id)
        self.assertEqual(recovered.scope_id, original.scope_id)
        self.assertEqual(recovered.workspace_intent, original.workspace_intent)
        for stale_write in (
            lambda: store.renew_lease(original, lease_seconds=5),
            lambda: store.take_over_expired(expired, owner_id="worker_other", lease_seconds=5),
            lambda: store.mark_launch_possible(original),
            lambda: store.record_progress(original, "Obsolete update"),
            lambda: store.requeue_prelaunch(original),
            lambda: store.record_interruption(original),
        ):
            with self.assertRaises(LeaseLost):
                stale_write()
        self.assertEqual(restarted.get_task(receipt.task_id).last_event_seq, 3)
        self.assertEqual(restarted.record_progress(recovered, "Preparation verified"), 4)
        restarted.requeue_prelaunch(recovered)
        latest = self.claim(restarted, project)
        self.assertEqual(latest.fence, recovered.fence + 1)
        self.assertNotEqual(latest.attempt_id, recovered.attempt_id)
        with self.assertRaises(LeaseLost):
            store.record_progress(recovered, "Closed round update")

    def test_expiry_never_requeues_a_possible_launch(self):
        store = self.open_store()
        project = store.register_project(self.config)
        receipt = self.admit(store, project)
        claim = store.mark_launch_possible(self.claim(store, project))
        self.now_ms = claim.lease_expires_ms
        restarted = self.open_store()
        self.assertIsNone(self.claim(restarted, project))
        (expired,) = restarted.expired_claims()
        self.assertEqual(expired.launch_stage, "launch_possible")
        recovered = restarted.take_over_expired(expired, owner_id="worker_recovery", lease_seconds=5)
        self.assert_store_error("STATE_CONFLICT", restarted.requeue_prelaunch, recovered)
        self.assert_store_error("STATE_CONFLICT", restarted.mark_launch_possible, recovered)
        restarted.record_interruption(recovered)
        self.assertEqual(restarted.get_task(receipt.task_id).state, "interrupted")
        self.assertEqual(restarted.expired_claims(), ())
        self.assertIsNone(self.claim(restarted, project))

    def test_wall_clock_rollback_keeps_lease_and_deadline_expired_after_reopen(self):
        store = self.open_store()
        project = store.register_project(self.config)
        receipt = self.admit(store, project)
        original = self.claim(store, project)
        self.now_ms = original.lease_expires_ms
        with self.assertRaises(LeaseLost):
            store.record_progress(original, "Expired write")

        self.now_utc_ms -= 1_000
        reopened = self.open_store()
        self.assertEqual(reopened.expired_claims(), (original,))
        with self.assertRaises(LeaseLost):
            reopened.record_progress(original, "Expired write after wall clock rollback")
        self.now_ms = original.deadline_ms
        recovered = reopened.take_over_expired(original, owner_id="worker_recovery", lease_seconds=5)
        self.assert_store_error("STATE_CONFLICT", reopened.mark_launch_possible, recovered)
        seq = reopened.record_progress(recovered, "Preparation inspected")
        event = reopened.get_events(receipt.task_id, after=seq - 1).items[0]
        self.assertEqual(receipt.created_at, "2026-01-01T12:00:00.000Z")
        self.assertEqual(event.at, "2026-01-01T11:59:59.000Z")

    def test_new_boot_exposes_round_for_recovery_with_its_old_deadline(self):
        store = self.open_store()
        project = store.register_project(self.config)
        receipt = self.admit(store, project)
        original = self.claim(store, project)
        self.assertEqual(self.open_store().expired_claims(), ())
        self.now_ms = 10
        rebooted = self.open_store(boot_id="boot_next")
        self.assertEqual(rebooted.host_id, store.host_id)
        self.assertEqual(rebooted.expired_claims(), (original,))
        self.assertIsNone(self.claim(rebooted, project))
        with self.assertRaises(LeaseLost):
            rebooted.renew_lease(original, lease_seconds=5)

        recovered = rebooted.take_over_expired(original, owner_id="worker_recovery", lease_seconds=5)
        self.assertEqual(recovered.fence, original.fence + 1)
        self.assertEqual(recovered.deadline_boot_id, original.deadline_boot_id)
        self.assertEqual(recovered.round_id, original.round_id)
        self.assertEqual(rebooted.expired_claims(), ())
        self.assert_store_error("STATE_CONFLICT", rebooted.mark_launch_possible, recovered)
        rebooted.requeue_prelaunch(recovered)
        fresh = self.claim(rebooted, project)
        self.assertEqual(fresh.task_id, receipt.task_id)
        self.assertEqual(fresh.deadline_boot_id, recovered.lease_boot_id)
        self.assertEqual(rebooted.mark_launch_possible(fresh).launch_stage, "launch_possible")

    def test_system_clock_lease_survives_same_boot_reopen(self):
        store = Store(self.database)
        project = store.register_project(self.config)
        self.admit(store, project)
        claim = self.claim(store, project, lease_seconds=60)
        reopened = Store(self.database)
        self.assertEqual(reopened.expired_claims(), ())
        self.assertEqual(reopened.mark_launch_possible(claim).launch_stage, "launch_possible")

    def test_migration_routes_a_wall_clock_claim_to_recovery(self):
        with patch.object(_schema, "MIGRATIONS", _schema.MIGRATIONS[:2]):
            previous = self.open_store()
            project = previous.register_project(self.config)
            receipt = self.admit(previous, project)
        with closing(sqlite3.connect(self.database, autocommit=True)) as connection:
            connection.execute(
                """INSERT INTO worker_rounds (
                    id, task_id, attempt_id, workspace_intent, scope_id, start_generation, fence,
                    owner_id, deadline_ms, lease_expires_ms, launch_stage
                ) VALUES (?, ?, ?, ?, ?, 1, 1, ?, ?, ?, 'prelaunch')""",
                ("rnd_fixture", receipt.task_id, "att_fixture", "att_fixture", "scope_fixture",
                 "worker_fixture", self.now_utc_ms + 60_000, self.now_utc_ms + 5_000),
            )
            connection.execute(
                "UPDATE tasks SET state = 'running', fence = 1 WHERE id = ?", (receipt.task_id,),
            )
            connection.execute("DELETE FROM task_queue WHERE task_id = ?", (receipt.task_id,))
        reopened = self.open_store()
        (legacy,) = reopened.expired_claims()
        self.assertIsNone(legacy.lease_boot_id)
        self.assertIsNone(legacy.deadline_boot_id)
        self.assertEqual(legacy.round_id, "rnd_fixture")
        with self.assertRaises(LeaseLost):
            reopened.record_progress(legacy, "Old wall-clock lease")
        recovered = reopened.take_over_expired(legacy, owner_id="worker_recovery", lease_seconds=5)
        self.assert_store_error("STATE_CONFLICT", reopened.mark_launch_possible, recovered)

    def test_migration_and_reopen_preserve_host_identity_and_receipt(self):
        with patch.object(_schema, "MIGRATIONS", _schema.MIGRATIONS[:1]):
            previous = self.open_store()
            project = previous.register_project(self.config)
            receipt = self.admit(previous, project)
        with closing(sqlite3.connect(self.database, autocommit=True)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], 1)
            connection.row_factory = sqlite3.Row
            previous_task = dict(connection.execute(
                "SELECT * FROM tasks WHERE id = ?", (receipt.task_id,)
            ).fetchone())
            previous_task.pop("creation_seq")

        upgraded = self.open_store()
        self.assertEqual(upgraded.host_id, previous.host_id)
        self.assertEqual(asdict(upgraded.get_task(receipt.task_id)), {**previous_task, "parent_summary": None})
        self.assertEqual(upgraded.list_projects(), (project,))
        self.assertEqual(self.claim(upgraded, project).task_id, receipt.task_id)
        reopened = self.open_store()
        self.assertEqual(reopened.host_id, previous.host_id)
        self.assertEqual(self.admit(reopened, project, request_id=receipt.request_id), receipt)
        self.assertEqual(reopened.get_task(receipt.task_id).state, "running")
        with closing(sqlite3.connect(self.database, autocommit=True)) as connection:
            self.assertEqual(connection.execute("PRAGMA user_version").fetchone()[0], len(_schema.MIGRATIONS))
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_fifo_skips_unready_and_disabled_projects(self):
        store = self.open_store()
        blocked = store.register_project(self.config)
        ready = store.register_project(replace(self.config, name="Ready project"))
        first = self.admit(store, blocked)
        second = self.admit(store, ready)
        third = self.admit(store, ready)

        store.set_project_enabled(blocked.id, False)
        self.assertEqual(store.claim_next(
            owner_id="worker_fixture", ready_projects={blocked.id, ready.id}, lease_seconds=5,
        ).task_id, second.task_id)
        store.set_project_enabled(blocked.id, True)
        self.assertEqual(self.claim(store, ready).task_id, third.task_id)
        self.assertEqual(self.claim(store, blocked).task_id, first.task_id)

    def test_project_settings_and_commit_are_frozen_at_admission(self):
        store = self.open_store()
        project = store.register_project(self.config)
        baseline = git(self.repository, "rev-parse", "HEAD")
        receipt = self.admit(store, project)
        git(self.repository, "commit", "--allow-empty", "-m", "Advance approved branch")
        current = store.register_project(
            replace(self.config, adapters=("claude_code",), timeout_seconds=10),
            project_id=project.id,
        )
        task = store.get_task(receipt.task_id)
        self.assertEqual((task.project_generation, task.base_commit), (project.generation, baseline))
        self.assertEqual(store.get_project(project.id, generation=task.project_generation), project)
        claim = self.claim(store, current)
        self.assertEqual(claim.deadline_ms - self.now_ms, 10_000)
        store.set_project_enabled(project.id, False)
        self.assert_store_error("PROJECT_DISABLED", store.mark_launch_possible, claim)
        store.set_project_enabled(project.id, True)
        changed = store.register_project(
            replace(self.config, adapters=("codex",)), project_id=project.id,
        )
        self.assert_store_error("STATE_CONFLICT", store.mark_launch_possible, claim)
        store.requeue_prelaunch(claim)
        new_receipt = self.admit(store, changed)
        self.assertEqual(store.get_task(new_receipt.task_id).base_commit, git(
            self.repository, "rev-parse", "HEAD",
        ))
        self.assertEqual(self.claim(store, changed).task_id, new_receipt.task_id)
        self.assertIsNone(self.claim(store, changed))

    def test_slow_baseline_resolution_allows_another_task_to_renew_its_lease(self):
        store = self.open_store()
        project = store.register_project(self.config)
        self.admit(store, project)
        claim = self.claim(store, project, lease_seconds=2)
        worker_store = self.open_store()
        resolving = Event()
        release = Event()

        def resolve_slowly(repository, ref):
            resolving.set()
            if not release.wait(timeout=15):
                raise TimeoutError("Test did not release the baseline resolver")
            return resolve_baseline(repository, ref)

        with patch("agentset_mobile.store.resolve_baseline", resolve_slowly):
            with ThreadPoolExecutor(max_workers=2) as executor:
                admission = executor.submit(self.admit, store, project)
                try:
                    self.assertTrue(resolving.wait(timeout=5))
                    self.now_ms += 1_000
                    renewal = executor.submit(worker_store.renew_lease, claim, lease_seconds=2)
                    renewed = renewal.result(timeout=5)
                    self.now_ms = claim.lease_expires_ms + 1
                    self.assertGreater(renewed.lease_expires_ms, self.now_ms)
                    worker_store.record_progress(renewed, "Lease renewed while intake waits")
                finally:
                    release.set()
                receipt = admission.result(timeout=5)
        self.assertEqual(store.get_task(receipt.task_id).state, "queued")

    def test_admission_resolves_again_after_project_generation_changes(self):
        store = self.open_store()
        project = store.register_project(self.config)
        alternate_ref = "refs/heads/alternate"
        git(self.repository, "branch", "alternate")
        alternate_commit = git(self.repository, "rev-parse", alternate_ref)
        git(self.repository, "commit", "--allow-empty", "-m", "Advance main")

        def resolve_during_update(repository, ref):
            result = resolve_baseline(repository, ref)
            if ref == self.config.baseline_ref:
                store.register_project(
                    replace(self.config, baseline_ref=alternate_ref), project_id=project.id,
                )
            return result

        with patch("agentset_mobile.store.resolve_baseline", resolve_during_update):
            receipt = self.admit(store, project)
        task = store.get_task(receipt.task_id)
        self.assertEqual(task.project_generation, project.generation + 1)
        self.assertEqual(task.base_commit, alternate_commit)

    def test_admission_rechecks_access_and_project_availability_after_git(self):
        store = self.open_store()
        project = store.register_project(self.config)
        request_id = str(uuid4())
        allowed = True

        def authorize(connection, device_id, project_id, parent_task_id):
            if not allowed:
                raise StoreError("FORBIDDEN")

        def resolve_and_revoke(repository, ref):
            nonlocal allowed
            allowed = False
            return resolve_baseline(repository, ref)

        def resolve_and_disable(repository, ref):
            store.set_project_enabled(project.id, False)
            return resolve_baseline(repository, ref)

        for resolver, code in (
            (resolve_and_revoke, "FORBIDDEN"),
            (resolve_and_disable, "PROJECT_DISABLED"),
        ):
            allowed = True
            with patch("agentset_mobile.store.resolve_baseline", resolver):
                self.assert_store_error(
                    code, self.admit, store, project, request_id=request_id, authorize=authorize,
                )
        store.set_project_enabled(project.id, True)
        receipt = self.admit(store, project, request_id=request_id, text="Updated request")
        self.assertEqual(self.claim(store, project).task_id, receipt.task_id)
        self.assertIsNone(self.claim(store, project))

    def test_admission_rechecks_receipt_when_git_resolution_fails(self):
        store = self.open_store()
        project = store.register_project(self.config)
        request_id = str(uuid4())
        competing_receipt = None

        def resolve_with_competing_admission(repository, ref):
            nonlocal competing_receipt
            with patch("agentset_mobile.store.resolve_baseline", resolve_baseline):
                competing_receipt = self.admit(store, project, request_id=request_id)
            raise BaselineUnavailable("Synthetic Git failure")

        with patch("agentset_mobile.store.resolve_baseline", resolve_with_competing_admission):
            receipt = self.admit(store, project, request_id=request_id)
        self.assertEqual(receipt, competing_receipt)
        self.assertEqual(self.claim(store, project).task_id, receipt.task_id)
        self.assertIsNone(self.claim(store, project))

    def test_failed_receipt_insert_rolls_back_task_events_and_queue(self):
        store = self.open_store(max_tasks=1)
        project = store.register_project(self.config)
        request_id = str(uuid4())
        with closing(sqlite3.connect(self.database, autocommit=True)) as connection:
            connection.execute(
                """CREATE TRIGGER reject_receipt BEFORE INSERT ON operation_receipts
                BEGIN SELECT RAISE(ABORT, 'synthetic receipt failure'); END"""
            )
            with self.assertRaises(sqlite3.IntegrityError):
                self.admit(store, project, request_id=request_id)
            for table in ("tasks", "task_events", "task_queue", "operation_receipts"):
                self.assertEqual(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0)
            connection.execute("DROP TRIGGER reject_receipt")
        receipt = self.admit(store, project, request_id=request_id, text="Corrected task")
        self.assertEqual(receipt.event_seq, 2)

    def test_replaced_git_repository_cannot_supply_a_new_baseline(self):
        store = self.open_store()
        project = store.register_project(self.config)
        receipt = self.admit(store, project)
        self.repository.rename(self.repository.with_name("previous"))
        self.repository.mkdir()
        git(self.repository, "init", "--initial-branch=main", "--template=")
        git(self.repository, "commit", "--allow-empty", "-m", "Replacement repository")
        with self.assertRaises(BaselineUnavailable):
            self.admit(store, project)
        self.assertEqual(self.admit(store, project, request_id=receipt.request_id), receipt)

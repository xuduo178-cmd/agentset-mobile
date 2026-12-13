from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
import json
import os
import shutil
import sqlite3
import subprocess
import time
import unittest
from unittest.mock import patch
from uuid import uuid4

from agentset_mobile import _schema
from agentset_mobile._artifacts import collect
from agentset_mobile.coordinator import Adapter, Coordinator
from agentset_mobile.store import LeaseLost, MAX_ROUNDS, ProjectConfig, Store, StoreError
from agentset_mobile.supervisor import Scope, SystemdSupervisor
from agentset_mobile.workspace import Workspaces


def git(path, *args):
    return subprocess.run(
        ["git", "-C", str(path), *args], check=True, capture_output=True, text=True,
        env={
            "PATH": os.defpath, "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
            "GIT_COMMITTER_NAME": "Fixture", "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
        },
    ).stdout.strip()


def authorize(*_args):
    pass


def command(source):
    return ("/usr/bin/python3.12", "-c", source)


class ScopeDouble:
    """Survives coordinator replacement and independently controls scope emptiness."""

    def __init__(self):
        self.launches = []
        self.scopes = {}
        self.outputs = {}
        self.stoppable = True

    def available(self):
        return True

    def launch(self, scope_id, workspace, argv, input_data, **_limits):
        self.launches.append((scope_id, workspace, argv, json.loads(input_data) if input_data else None))
        self.scopes[scope_id] = Scope(False)

    def observe(self, scope_id):
        return self.scopes.get(scope_id, Scope(True, missing=True))

    def stop(self, scope_id):
        if not self.stoppable and not self.observe(scope_id).empty:
            return False
        self.scopes.pop(scope_id, None)
        return True

    def output(self, scope_id):
        return self.outputs[scope_id]

    def discard_output(self, scope_id):
        self.outputs.pop(scope_id, None)

    def exit(self, raw=None, code=0, *, scope_id=None):
        scope_id = scope_id or self.launches[-1][0]
        self.scopes[scope_id] = Scope(True, code)
        if raw is None:
            raw = b'{"outcome":"complete","summary":"Done","report":"Reviewed the fixture."}'
        self.outputs[scope_id] = raw


class Fixture:
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.repo = root / "source"
        self.repo.mkdir()
        git(self.repo, "init", "--initial-branch=main", "--template=")
        (self.repo / "example.txt").write_text("original\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "Initial fixture")
        self.baseline = git(self.repo, "rev-parse", "HEAD")
        self.db = root / "store.sqlite3"
        self.runtime = root / "runtime"
        self.runtime.mkdir(mode=0o700)
        self.now = 1_000
        self.store = self.open_store()
        self.config = ProjectConfig(
            name="Fixture", repository=str(self.repo), baseline_ref="refs/heads/main",
            adapters=("claude_code",), timeout_seconds=40, storage_bytes=10 * 1024 * 1024,
            compute_seconds=40,
        )

    def open_store(self):
        return Store(self.db, monotonic_ms=lambda: self.now, boot_id="fixture-boot")

    def admit(self, **overrides):
        project = self.store.register_project(replace(self.config, **overrides))
        receipt = self.store.admit_task(
            device_id="device_fixture", request_id=str(uuid4()), project_id=project.id,
            text="Review the fixture 文件.", authorize=authorize,
        )
        self.task_id = receipt.task_id
        return project

    def op(self, operation, request_id=None, **fields):
        return operation(
            task_id=self.task_id, device_id="device_fixture", request_id=request_id or str(uuid4()),
            authorize=authorize, **fields,
        )

    def state(self):
        return self.store.get_task(self.task_id).state

    def events(self, kind=None):
        events = []
        cursor = 0
        while True:
            page = self.store.get_events(self.task_id, after=cursor)
            events.extend(event for event in page.items if kind is None or event.type == kind)
            if not page.has_more:
                return events
            cursor = page.next_cursor

    def assert_conflict(self, code, operation, **kwargs):
        with self.assertRaises(StoreError) as captured:
            self.op(operation, **kwargs)
        self.assertEqual(captured.exception.code, code)


class CoordinatorTest(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.supervisor = ScopeDouble()
        executable = shutil.which("true")
        self.adapters = {"claude_code": Adapter((executable,)), "codex": Adapter((executable, "second"))}
        self.coordinator = self.reopen()

    def reopen(self, *, expire=False, **options):
        if expire:
            self.now += Coordinator.LEASE_SECONDS * 1000
        self.store = self.open_store()
        coordinator = Coordinator(self.store, self.runtime, self.adapters, supervisor=self.supervisor, **options)
        self.addCleanup(coordinator.close)
        return coordinator

    def test_polling_runs_task_with_phone_absent(self):
        self.admit()
        launched = Event()
        stop = Event()
        original_launch = self.supervisor.launch

        def complete_on_launch(*args, **kwargs):
            original_launch(*args, **kwargs)
            self.supervisor.exit()
            launched.set()

        with patch.object(self.supervisor, "launch", side_effect=complete_on_launch):
            worker = Thread(target=self.coordinator.run, args=(stop,), kwargs={"poll_seconds": 0.01})
            worker.start()
            try:
                self.assertTrue(launched.wait(5))
                expires = time.monotonic() + 5
                while self.state() != "succeeded" and time.monotonic() < expires:
                    time.sleep(0.01)
                self.assertEqual(self.state(), "succeeded")
                self.assertEqual(len(self.supervisor.launches), 1)
                self.assertEqual(self.supervisor.launches[0][3]["task"], "Review the fixture 文件.")
            finally:
                stop.set()
                worker.join(5)

    def test_capacity_counts_scopes_with_waiting_and_finished_tasks_retained(self):
        limit = 2
        coordinator = self.reopen(max_running=limit)
        question = b'{"outcome":"needs_input","summary":"Paused","question":"Which file?"}'
        retained = []
        for index in range(12):
            self.admit()
            coordinator.tick()
            self.supervisor.exit(question if index % 2 else None)
            coordinator.tick()
            retained.append((self.task_id, "waiting_input" if index % 2 else "succeeded"))

        active = []
        for _ in range(limit):
            self.admit()
            coordinator.tick()
            active.append(self.task_id)
        first_scope = self.supervisor.launches[-limit][0]
        self.admit()
        coordinator.tick()
        self.assertEqual(self.state(), "queued")
        self.assertEqual(len(self.supervisor.launches), len(retained) + limit)
        for task_id in active:
            self.assertEqual(self.store.get_task(task_id).state, "running")

        self.supervisor.exit(scope_id=first_scope)
        coordinator.tick()
        coordinator.tick()
        self.assertEqual(self.state(), "running")
        self.assertEqual(self.store.get_task(active[0]).state, "succeeded")
        self.assertEqual(self.store.get_task(active[1]).state, "running")
        for task_id, state in retained:
            self.assertEqual(self.store.get_task(task_id).state, state)

    def test_unconfirmed_scope_keeps_its_slot_across_takeover(self):
        self.admit()
        self.coordinator.tick()
        first_id = self.task_id
        first_scope = self.supervisor.launches[-1][0]
        self.supervisor.stoppable = False
        self.admit()
        restarted = self.reopen(expire=True, max_running=2)
        restarted.tick()
        restarted.tick()
        self.assertEqual(self.store.get_task(first_id).state, "interrupted")
        self.assertEqual(self.state(), "running")
        self.admit()
        restarted.tick()
        self.assertEqual(self.state(), "queued")
        self.assertEqual(len(self.supervisor.launches), 2)

        self.supervisor.exit(scope_id=first_scope)
        restarted.tick()
        restarted.tick()
        self.assertEqual(self.state(), "running")
        self.assertEqual(len(self.supervisor.launches), 3)

    def test_confirmed_exit_frees_capacity_even_with_result_pending(self):
        self.admit()
        first_id = self.task_id
        self.coordinator.tick()
        self.admit()
        other = self.reopen()
        other.tick()
        self.assertEqual(self.state(), "queued")

        self.supervisor.exit()
        with patch.object(self.coordinator.store, "finish_staged", side_effect=RuntimeError("Synthetic crash")):
            with self.assertRaisesRegex(RuntimeError, "Synthetic crash"):
                self.coordinator.tick()
        self.assertEqual(self.store.get_task(first_id).state, "running")
        other.tick()
        self.assertEqual(self.state(), "running")
        self.assertEqual(len(self.supervisor.launches), 2)

    def test_peer_tick_starts_queued_work_during_artifact_collection(self):
        self.admit()
        first_id = self.task_id
        self.coordinator.tick()
        peer = self.reopen()
        collection_started = Event()
        release_collection = Event()

        def slow_collection(*args):
            collection_started.set()
            self.assertTrue(release_collection.wait(10))
            return collect(*args)

        self.supervisor.exit()
        with (
            patch("agentset_mobile.coordinator.collect", side_effect=slow_collection),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            finalizing = executor.submit(self.coordinator.tick)
            try:
                self.assertTrue(collection_started.wait(10))
                self.admit()
                with self.store._transaction() as connection:
                    self.assertEqual(connection.execute(
                        "SELECT scope_empty FROM worker_rounds WHERE task_id = ?", (first_id,),
                    ).fetchone()[0], 1)
                peer.tick()
                self.assertEqual(self.store.get_task(first_id).state, "running")
                self.assertEqual(self.state(), "running")
                self.assertEqual(len(self.supervisor.launches), 2)
                self.assertFalse(finalizing.done())
            finally:
                release_collection.set()
                finalizing.result(timeout=10)
        self.assertEqual(self.store.get_task(first_id).state, "succeeded")
        with self.store._transaction() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM artifacts WHERE task_id = ? AND published = 1", (first_id,),
            ).fetchone()[0], 1)

    def test_publication_queue_delay_preserves_budget_for_required_check(self):
        self.admit()
        self.coordinator.tick()
        _, first_workspace, _, _ = self.supervisor.launches[-1]
        self.admit(validation_command=("true",))
        second_id = self.task_id
        self.supervisor.exit()

        stop, collection_started, release_collection = Event(), Event(), Event()
        second_launched, second_stopped, check_launched, check_finished = (
            Event(), Event(), Event(), Event(),
        )
        check_budgets = []
        launch = self.supervisor.launch
        confirm_scope_empty = self.store.confirm_scope_empty
        finish_staged = self.store.finish_staged

        def hold_first_collection(workspace, *args):
            if workspace == first_workspace:
                collection_started.set()
                self.assertTrue(release_collection.wait(10))
            return collect(workspace, *args)

        def record_launch(*args, **options):
            launch(*args, **options)
            if len(self.supervisor.launches) == 2:
                second_launched.set()
            elif len(self.supervisor.launches) == 3:
                check_budgets.append(options["remaining_ms"])
                check_launched.set()

        def record_stop(claim):
            confirmed = confirm_scope_empty(claim)
            if claim.task_id == second_id and claim.round_number == 1:
                second_stopped.set()
            return confirmed

        def record_finish(claim, **options):
            finish_staged(claim, **options)
            if claim.task_id == second_id and claim.check_result is not None:
                check_finished.set()

        with (
            patch("agentset_mobile.coordinator.collect", side_effect=hold_first_collection),
            patch.object(self.supervisor, "launch", side_effect=record_launch),
            patch.object(self.store, "confirm_scope_empty", side_effect=record_stop),
            patch.object(self.store, "finish_staged", side_effect=record_finish),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            poller = executor.submit(self.coordinator.run, stop, poll_seconds=0.02)
            try:
                self.assertTrue(collection_started.wait(10))
                self.assertTrue(second_launched.wait(10))
                with self.store._transaction() as connection:
                    deadline = connection.execute(
                        "SELECT deadline_ms FROM worker_rounds WHERE task_id = ?", (second_id,),
                    ).fetchone()[0]
                self.now = deadline - 2_000
                self.supervisor.exit(scope_id=self.supervisor.launches[-1][0])
                self.assertTrue(second_stopped.wait(10))
                with self.store._transaction() as connection:
                    round_row = connection.execute(
                        """SELECT scope_empty, staged_result, staged_remaining_ms
                        FROM worker_rounds WHERE task_id = ?""", (second_id,),
                    ).fetchone()
                self.now += 3_000
                release_collection.set()
                self.assertTrue(check_launched.wait(10), self.events("state_changed"))
                self.assertEqual(tuple(round_row), (1, None, 2_000))
                self.assertEqual(check_budgets, [2_000])
                self.assertIsNone(self.supervisor.launches[-1][3])
                self.supervisor.exit(raw=b"")
                self.assertTrue(check_finished.wait(10))
                self.assertEqual(self.state(), "succeeded")
            finally:
                stop.set()
                release_collection.set()
                poller.result(timeout=10)
                self.coordinator.close()

    def test_poll_loop_retries_publication_after_sqlite_full(self):
        self.admit()
        first_id = self.task_id
        self.coordinator.tick()
        scope_id, workspace, _, _ = self.supervisor.launches[-1]
        evidence = b"Review evidence.\n" * 16_384
        output = workspace.output / "evidence.txt"
        output.write_bytes(evidence)
        self.supervisor.exit(
            b'{"outcome":"complete","summary":"Done","outputs":["evidence.txt"]}', scope_id=scope_id,
        )

        stop, restrict_pages, full, published = Event(), Event(), Event(), Event()
        collection_started, release_collection, second_launched = Event(), Event(), Event()
        transaction = self.store._transaction
        finish_staged = self.store.finish_staged
        launch = self.supervisor.launch

        def hold_first_collection(*args):
            if not collection_started.is_set():
                collection_started.set()
                self.assertTrue(release_collection.wait(10))
            return collect(*args)

        def record_launch(*args, **options):
            launch(*args, **options)
            second_launched.set()

        @contextmanager
        def constrained_transaction(*, write=False):
            with transaction(write=write) as connection:
                if restrict_pages.is_set():
                    pages = connection.execute("PRAGMA page_count").fetchone()[0]
                    connection.execute(f"PRAGMA max_page_count = {pages + 2}")
                try:
                    yield connection
                except sqlite3.Error as error:
                    if error.sqlite_errorcode == sqlite3.SQLITE_FULL:
                        full.set()
                    raise

        def notify_publication(claim, **options):
            finish_staged(claim, **options)
            if claim.task_id == first_id:
                published.set()

        with (
            patch.object(self.store, "_transaction", side_effect=constrained_transaction),
            patch.object(self.store, "finish_staged", side_effect=notify_publication),
            patch.object(self.supervisor, "launch", side_effect=record_launch),
            patch("agentset_mobile.coordinator.collect", side_effect=hold_first_collection),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            poller = executor.submit(self.coordinator.run, stop, poll_seconds=0.02)
            try:
                self.assertTrue(collection_started.wait(10))
                self.admit()
                self.assertTrue(second_launched.wait(10))
                restrict_pages.set()
                release_collection.set()
                self.assertTrue(full.wait(10))
                self.assertFalse(poller.done())
                self.assertEqual(self.store.get_task(first_id).state, "running")
                self.assertEqual(self.state(), "running")
                self.assertEqual(output.read_bytes(), evidence)
                with transaction() as connection:
                    round_row = connection.execute(
                        "SELECT scope_empty, staged_result FROM worker_rounds WHERE task_id = ?",
                        (first_id,),
                    ).fetchone()
                    self.assertTrue(round_row["scope_empty"] and round_row["staged_result"])
                    self.assertEqual(connection.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0], 0)
                restrict_pages.clear()
                self.assertTrue(published.wait(10))
                self.assertFalse(poller.done())
                self.assertEqual(self.store.get_task(first_id).state, "succeeded")
            finally:
                stop.set()
                release_collection.set()
                poller.result(timeout=10)
                self.coordinator.close()
        with transaction() as connection:
            artifact = connection.execute(
                "SELECT payload, published FROM artifacts WHERE task_id = ?", (first_id,),
            ).fetchall()
        self.assertEqual([tuple(row) for row in artifact], [(evidence, 1)])
        self.assertEqual(len(self.supervisor.launches), 2)

    def test_single_poll_loop_admits_before_cleanup(self):
        self.admit()
        first_id = self.task_id
        self.coordinator.tick()
        first_scope, workspace, _, _ = self.supervisor.launches[-1]
        self.admit()
        cleanup = Event()
        release_cleanup = Event()
        stop = Event()
        third_launched = Event()
        discard_output = self.supervisor.discard_output
        launch = self.supervisor.launch

        def block_first_cleanup(scope_id):
            if scope_id == first_scope:
                cleanup.set()
                release_cleanup.wait()
                raise OSError("Synthetic cleanup failure")
            discard_output(scope_id)

        def record_launch(*args, **kwargs):
            launch(*args, **kwargs)
            if len(self.supervisor.launches) == 3:
                third_launched.set()

        self.supervisor.exit()
        with (
            patch.object(self.supervisor, "discard_output", side_effect=block_first_cleanup),
            patch.object(self.supervisor, "launch", side_effect=record_launch),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            poller = executor.submit(self.coordinator.run, stop, poll_seconds=0.01)
            try:
                self.assertTrue(cleanup.wait(5))
                self.assertEqual(self.store.get_task(first_id).state, "succeeded")
                self.assertTrue(workspace.checkout.is_dir())
                self.assertEqual(self.state(), "running")
                self.admit()
                self.supervisor.exit()
                self.assertTrue(third_launched.wait(5))
                self.assertEqual(self.state(), "running")
            finally:
                stop.set()
                release_cleanup.set()
                poller.result(timeout=5)

    def test_failed_workspace_cleanup_retries_after_reopen_without_a_slot(self):
        self.admit()
        first_id = self.task_id
        self.coordinator.tick()
        _, published, _, _ = self.supervisor.launches[-1]
        self.admit()
        unpublished_id = self.task_id
        self.coordinator.tick()
        self.assertEqual(self.state(), "queued")

        cleanup_started = Event()
        release_cleanup = Event()
        third_launched = Event()
        unpublished_finished = Event()
        stop = Event()
        launch = self.supervisor.launch
        finish_staged = self.store.finish_staged

        def fail_workspace_cleanup(attempt_id):
            self.assertEqual(attempt_id, published.checkout.parent.name)
            cleanup_started.set()
            self.assertTrue(release_cleanup.wait(5))
            raise OSError("Synthetic workspace cleanup failure")

        def record_launch(*args, **kwargs):
            launch(*args, **kwargs)
            if len(self.supervisor.launches) == 3:
                third_launched.set()

        def record_finish(claim, **options):
            finish_staged(claim, **options)
            if claim.task_id == unpublished_id:
                unpublished_finished.set()

        self.supervisor.exit()
        with (
            patch.object(self.coordinator.workspaces, "remove_published", side_effect=fail_workspace_cleanup),
            patch.object(self.supervisor, "launch", side_effect=record_launch),
            patch.object(self.store, "finish_staged", side_effect=record_finish),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            poller = executor.submit(self.coordinator.run, stop, poll_seconds=0.01)
            try:
                self.assertTrue(cleanup_started.wait(5))
                self.assertEqual(self.store.get_task(first_id).state, "succeeded")
                self.assertEqual(self.state(), "running")
                scope, unpublished, _, _ = self.supervisor.launches[-1]
                (unpublished.output / "partial.txt").write_text("Unpublished evidence")
                self.admit()
                self.supervisor.exit(b"malformed")
                self.assertTrue(third_launched.wait(5))
                self.assertEqual(self.state(), "running")
                self.assertTrue(unpublished_finished.wait(5))
                self.assertEqual(self.store.get_task(unpublished_id).state, "failed")
                self.assertTrue(published.checkout.is_dir())
            finally:
                stop.set()
                release_cleanup.set()
                poller.result(timeout=5)
                self.coordinator.close()

        with self.store._transaction() as connection:
            job = connection.execute(
                "SELECT failures, retry_after_ms FROM cleanup_jobs WHERE kind = 'workspace'",
            ).fetchone()
        self.assertEqual(tuple(job), (1, self.now + 1_000))
        challenger = self.reopen()
        challenger.tick()
        challenger.close()
        self.assertTrue(published.checkout.is_dir())
        self.now = job["retry_after_ms"]
        challenger = self.reopen()
        challenger.tick()
        challenger.close()
        self.assertFalse(published.checkout.parent.exists())
        self.assertTrue((unpublished.output / "partial.txt").is_file())
        self.assertIn(scope, self.supervisor.outputs)
        self.assertEqual(len(self.supervisor.launches), 3)
        with self.store._transaction() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM cleanup_jobs").fetchone()[0], 0)

    def crash_before_staging_result(self):
        self.admit()
        self.coordinator.tick()
        self.supervisor.exit()
        with patch.object(self.store, "stage_result", side_effect=RuntimeError("Synthetic crash")):
            with self.assertRaisesRegex(RuntimeError, "Synthetic crash"):
                self.coordinator.tick()
        return self.reopen(expire=True)

    def test_retry_after_empty_confirmation_and_crash(self):
        restarted = self.crash_before_staging_result()
        with patch.object(self.supervisor, "stop", return_value=False):
            restarted.tick()
            self.assertEqual(self.state(), "interrupted")
            self.assertEqual(self.op(self.store.retry_task).state, "queued")
            restarted.tick()
        self.assertEqual(self.state(), "running")
        self.assertEqual(len(self.supervisor.launches), 2)

    def test_retry_waits_for_old_round_even_after_confirmed_exit(self):
        restarted = self.crash_before_staging_result()
        # An older coordinator could persist interruption without closing the round.
        with self.store._transaction(write=True) as connection:
            connection.execute("UPDATE tasks SET state = 'interrupted' WHERE id = ?", (self.task_id,))
        self.assert_conflict("RETRY_UNSAFE", self.store.retry_task)
        restarted.tick()
        self.assertEqual(self.op(self.store.retry_task).state, "queued")

    def test_cancel_stays_final_if_recovery_cannot_repeat_confirmation(self):
        restarted = self.crash_before_staging_result()
        request_id = str(uuid4())
        with patch.object(self.supervisor, "stop", return_value=False):
            restarted.tick()
        self.assertEqual(self.state(), "interrupted")

        def cancel_during_stop(_scope_id):
            self.assertEqual(self.op(self.store.cancel_task, request_id).state, "canceled")
            return False

        with patch.object(self.supervisor, "stop", side_effect=cancel_during_stop):
            restarted.tick()
        self.assertEqual(self.op(self.store.cancel_task, request_id).state, "canceled")
        restarted.tick()
        self.assertEqual(self.state(), "canceled")

    def test_unrelated_slow_stops_do_not_expire_a_live_lease(self):
        coordinator = self.reopen(max_running=4)
        self.admit(timeout_seconds=180, compute_seconds=180)
        healthy_id = self.task_id
        coordinator.tick()
        healthy_scope = self.supervisor.launches[-1][0]
        dying = []
        for _ in range(3):
            self.admit(timeout_seconds=20, compute_seconds=20)
            coordinator.tick()
            dying.append(self.supervisor.launches[-1][0])

        observe = self.supervisor.observe
        stop = self.supervisor.stop

        def slow_observe(scope_id):
            if scope_id in dying:
                self.now += 6_000
            return observe(scope_id)

        def slow_stop(scope_id):
            if scope_id in dying:
                self.now += 15_000
            return stop(scope_id)

        self.now += 15_000
        coordinator.tick()
        self.now += 6_000
        before = self.now
        with (
            patch.object(self.supervisor, "observe", side_effect=slow_observe),
            patch.object(self.supervisor, "stop", side_effect=slow_stop),
        ):
            coordinator.tick()
            self.assertEqual(self.now - before, len(dying) * 21_000)
            coordinator.tick()
        self.assertEqual(self.store.get_task(healthy_id).state, "running")
        self.assertFalse(self.supervisor.observe(healthy_scope).empty)

    def test_peer_slow_stops_do_not_expire_a_live_lease(self):
        owner = self.reopen(max_running=4)
        self.admit(timeout_seconds=180, compute_seconds=180)
        healthy_id = self.task_id
        owner.tick()
        healthy_scope = self.supervisor.launches[-1][0]
        peer = self.reopen(max_running=4)
        dying = []
        for _ in range(3):
            self.admit(timeout_seconds=20, compute_seconds=20)
            peer.tick()
            dying.append(self.supervisor.launches[-1][0])

        self.now += 15_000
        peer.tick()
        self.now += 6_000
        owner.tick()
        before = self.now
        observe = self.supervisor.observe
        stop = self.supervisor.stop

        def slow_observe(scope_id):
            if scope_id in dying:
                self.now += 6_000
            return observe(scope_id)

        def slow_stop(scope_id):
            if scope_id in dying:
                self.now += 15_000
                owner.tick()
            return stop(scope_id)

        with (
            patch.object(self.supervisor, "observe", side_effect=slow_observe) as observations,
            patch.object(self.supervisor, "stop", side_effect=slow_stop),
        ):
            peer.tick()
            self.assertEqual(self.now - before, len(dying) * 21_000)
            self.assertNotIn(healthy_scope, [call.args[0] for call in observations.call_args_list])
            peer.tick()
        self.assertEqual(self.store.get_task(healthy_id).state, "running")
        self.assertFalse(self.supervisor.observe(healthy_scope).empty)

        self.now += Coordinator.LEASE_SECONDS * 1000
        with peer._host_lock() as acquired:
            self.assertTrue(acquired)
            owner.tick()  # An expired owner cannot renew even while the lock is busy.
        peer.tick()
        self.assertEqual(self.store.get_task(healthy_id).state, "interrupted")
        self.assertTrue(self.supervisor.observe(healthy_scope).empty)

    def test_restart_prelaunch_reconciles_workspace_and_fences_old_owner(self):
        project = self.admit()
        claim = self.store.claim_next(owner_id="old", ready_projects={project.id}, lease_seconds=1)
        workspace = Workspaces(self.runtime / "attempts").prepare(
            self.store.get_task(self.task_id), project, claim,
        )
        # Simulate a crash with an additional incomplete staging directory.
        partial = workspace.checkout.parent.with_name(f"{claim.workspace_intent}.preparing")
        partial.mkdir()
        restarted = self.reopen(expire=True)
        restarted.tick()
        self.assertEqual(self.state(), "queued")
        self.assertFalse(self.supervisor.launches)
        self.assertFalse(partial.exists())
        self.assertEqual(len(list(partial.parent.glob("*.quarantine-*"))), 1)
        with self.assertRaises(LeaseLost):
            self.store.mark_launch_possible(claim)
        restarted.tick()
        self.assertEqual(self.supervisor.launches[-1][1], workspace)
        self.assertEqual((workspace.checkout / "example.txt").read_text(), "original\n")

    def test_project_disabled_during_workspace_preparation_keeps_polling(self):
        first = self.admit()
        first_id = self.task_id
        self.admit(name="Other ready project")
        prepare = self.coordinator.workspaces.prepare
        launch = self.supervisor.launch
        stop = Event()

        def disable_after_preparation(task, project, claim):
            workspace = prepare(task, project, claim)
            if project.id == first.id:
                self.store.set_project_enabled(first.id, False)
            return workspace

        def complete_on_launch(*args, **kwargs):
            launch(*args, **kwargs)
            self.supervisor.exit()

        with (
            patch.object(self.coordinator.workspaces, "prepare", side_effect=disable_after_preparation),
            patch.object(self.supervisor, "launch", side_effect=complete_on_launch),
            ThreadPoolExecutor(max_workers=1) as executor,
        ):
            poller = executor.submit(self.coordinator.run, stop, poll_seconds=0.01)
            try:
                deadline = time.monotonic() + 5
                while self.state() != "succeeded" and time.monotonic() < deadline:
                    if poller.done():
                        poller.result()
                    time.sleep(0.01)
                self.assertEqual(self.state(), "succeeded")
                self.assertEqual(self.store.get_task(first_id).state, "queued")
                self.assertEqual(len(self.supervisor.launches), 1)
            finally:
                stop.set()
                poller.result(timeout=5)

    def test_restart_prelaunch_quarantines_a_link_without_opening_its_target(self):
        project = self.admit()
        claim = self.store.claim_next(owner_id="old", ready_projects={project.id}, lease_seconds=1)
        root = self.runtime / "attempts"
        (root / claim.workspace_intent).symlink_to(self.repo, target_is_directory=True)
        restarted = self.reopen(expire=True)
        restarted.tick()
        restarted.tick()
        workspace = self.supervisor.launches[-1][1]
        self.assertFalse(workspace.checkout.parent.is_symlink())
        self.assertEqual((self.repo / "example.txt").read_text(), "original\n")
        self.assertTrue(next(root.glob("*.quarantine-*")).is_symlink())

    def test_restart_after_possible_launch_does_not_run_the_round_again(self):
        self.admit()
        self.coordinator.tick()
        self.supervisor.exit()  # Process exited, but the coordinator never staged the outcome.
        restarted = self.reopen(expire=True)
        restarted.tick()
        restarted.tick()
        self.assertEqual(self.state(), "interrupted")
        self.assertEqual(len(self.supervisor.launches), 1)
        self.assertEqual(self.events("state_changed")[-1].data["reasonCode"], "RUN_INTERRUPTED")

    def test_restart_between_launch_marker_and_supervisor_request_is_interrupted(self):
        project = self.admit()
        claim = self.store.claim_next(owner_id="old", ready_projects={project.id}, lease_seconds=1)
        self.store.mark_launch_possible(claim)
        restarted = self.reopen(expire=True)
        restarted.tick()
        self.assertEqual(self.state(), "interrupted")
        self.assertFalse(self.supervisor.launches)

    def test_restart_finishes_staged_result_once(self):
        self.admit()
        self.coordinator.tick()
        self.supervisor.exit()
        with patch.object(self.store, "finish_staged", side_effect=RuntimeError("Synthetic crash")):
            with self.assertRaisesRegex(RuntimeError, "Synthetic crash"):
                self.coordinator.tick()
        self.assertEqual(self.state(), "running")
        restarted = self.reopen(expire=True)
        restarted.tick()
        restarted.tick()
        self.assertEqual(self.state(), "succeeded")
        self.assertEqual(len(self.events("result")), 1)
        self.assertEqual(len(self.supervisor.launches), 1)
        self.assert_conflict("STATE_CONFLICT", self.store.cancel_task)

    def test_restart_waits_for_the_matching_decision_and_replays_answer(self):
        self.admit()
        self.coordinator.tick()
        workspace = self.supervisor.launches[-1][1]
        (workspace.checkout / "example.txt").write_text("edited during the first round\n")
        self.supervisor.exit(
            b'{"outcome":"needs_input","summary":"Paused","question":"Which file?","choices":["A"]}',
        )
        self.coordinator.tick()
        decision = self.store.get_decision(self.task_id)
        restarted = self.reopen(expire=True)
        restarted.tick()
        self.assertEqual(self.state(), "waiting_input")
        self.assertEqual(len(self.supervisor.launches), 1)
        self.assertTrue(self.supervisor.observe(self.supervisor.launches[0][0]).empty)
        self.op(self.store.add_message, text="Follow the existing pattern.")
        self.assertEqual(self.store.get_decision(self.task_id), decision)
        self.assert_conflict(
            "DECISION_STALE", self.store.add_message, kind="answer", decision_id="dec_obsolete",
            text="Use A.",
        )
        request_id = str(uuid4())
        answer = dict(kind="answer", decision_id=decision.id, text="Use A.")
        receipt = self.op(self.store.add_message, request_id, **answer)
        restarted.tick()
        self.assertEqual(self.op(self.store.add_message, request_id, **answer), receipt)
        self.assert_conflict("DECISION_STALE", self.store.add_message, **answer)
        self.assertIsNone(self.store.get_decision(self.task_id))
        _, resumed, _, data = self.supervisor.launches[-1]
        self.assertEqual(resumed, workspace)
        self.assertIn("edited", (resumed.checkout / "example.txt").read_text())
        self.assertEqual([msg["text"] for msg in data["messages"]],
                         ["Follow the existing pattern.", "Use A."])
        self.assertEqual(data["messages"][-1]["question"], "Which file?")
        self.supervisor.exit()
        restarted.tick()
        self.assertEqual(self.state(), "succeeded")

    def test_restart_reconciles_cancel_before_staged_success(self):
        self.admit()
        self.coordinator.tick()
        _, workspace, _, _ = self.supervisor.launches[-1]
        self.supervisor.exit()
        stage = self.store.stage_artifacts

        def crash_after_copy(*args):
            stage(*args)
            raise RuntimeError("Synthetic crash")

        with patch.object(self.store, "stage_artifacts", side_effect=crash_after_copy):
            with self.assertRaises(RuntimeError):
                self.coordinator.tick()
        request_id = str(uuid4())
        receipt = self.op(self.store.cancel_task, request_id)
        self.assertEqual(receipt.state, "cancel_requested")
        restarted = self.reopen(expire=True)
        restarted.tick()
        self.assertEqual(self.state(), "canceled")
        self.assertEqual(self.op(self.store.cancel_task, request_id), receipt)
        self.assertEqual(self.events("result"), [])
        self.assertTrue(workspace.checkout.is_dir())
        with self.store._transaction() as connection:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM artifacts").fetchone()[0], 0)

    def test_retry_waits_for_scope_then_uses_a_fresh_attempt_at_the_pinned_commit(self):
        self.admit()
        self.coordinator.tick()
        old_scope, old_workspace, _, _ = self.supervisor.launches[-1]
        (old_workspace.checkout / "example.txt").write_text("old attempt edit")
        self.supervisor.stoppable = False
        restarted = self.reopen(expire=True)
        restarted.tick()
        self.assertEqual(self.state(), "interrupted")
        self.assertFalse(self.supervisor.observe(old_scope).empty)
        request_id = str(uuid4())
        self.assert_conflict("RETRY_UNSAFE", self.store.retry_task, request_id=request_id)
        restarted.tick()
        self.assertEqual(len(self.supervisor.launches), 1)

        git(self.repo, "checkout", "--orphan", "replacement")
        (self.repo / "example.txt").write_text("new baseline\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "Replace branch history")
        git(self.repo, "branch", "-M", "main")
        git(self.repo, "reflog", "expire", "--expire=now", "--all")
        git(self.repo, "gc", "--prune=now")
        self.assertEqual(
            git(self.repo, "rev-parse", f"refs/agentset/baselines/{self.task_id}"), self.baseline,
        )
        self.supervisor.stoppable = True
        restarted.tick()
        receipt = self.op(self.store.retry_task, request_id)
        restarted.tick()
        self.assertEqual(self.op(self.store.retry_task, request_id), receipt)
        new_scope, new_workspace, _, data = self.supervisor.launches[-1]
        self.assertNotEqual(new_scope, old_scope)
        self.assertNotEqual(new_workspace, old_workspace)
        self.assertEqual(data["baseCommit"], self.baseline)
        self.assertEqual((new_workspace.checkout / "example.txt").read_text(), "original\n")
        self.assertEqual((old_workspace.checkout / "example.txt").read_text(), "old attempt edit")

    def test_upgrade_pins_existing_task_before_branch_rewrite_and_gc(self):
        self.db = self.db.with_name("legacy.sqlite3")
        with (
            patch.object(_schema, "MIGRATIONS", _schema.MIGRATIONS[:3]),
            patch("agentset_mobile.store.pin_baseline"),
        ):
            self.store = self.open_store()
            self.admit()

        restarted = self.reopen()
        git(self.repo, "checkout", "--orphan", "replacement")
        (self.repo / "example.txt").write_text("new baseline\n")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-m", "Replace branch history")
        git(self.repo, "branch", "-M", "main")
        git(self.repo, "reflog", "expire", "--expire=now", "--all")
        git(self.repo, "gc", "--prune=now")

        restarted.tick()
        self.assertEqual(self.state(), "running")
        _, workspace, _, context = self.supervisor.launches[-1]
        self.assertEqual(context["baseCommit"], self.baseline)
        self.assertEqual((workspace.checkout / "example.txt").read_text(), "original\n")
        self.assertEqual(
            git(self.repo, "rev-parse", f"refs/agentset/baselines/{self.task_id}"), self.baseline,
        )

    def test_upgrade_defers_unavailable_legacy_repository_and_recovers_original_identity(self):
        self.db = self.db.with_name("legacy.sqlite3")
        healthy_repo = self.repo.parent / "healthy-source"
        healthy_repo.mkdir()
        git(healthy_repo, "init", "--initial-branch=main", "--template=")
        git(healthy_repo, "commit", "--allow-empty", "-m", "Healthy fixture")

        with (
            patch.object(_schema, "MIGRATIONS", _schema.MIGRATIONS[:3]),
            patch("agentset_mobile.store.pin_baseline"),
        ):
            self.store = self.open_store()
            unavailable = self.admit()
            unavailable_task = self.task_id
            self.store.set_project_enabled(unavailable.id, False)
            self.admit(name="Healthy project", repository=str(healthy_repo))
            healthy_task = self.task_id
        offline = self.repo.with_name("offline-source")
        self.repo.rename(offline)

        self.open_store()  # Upgrade while the disabled repository is unavailable.
        restarted = self.reopen()
        self.assertTrue(self.store.baseline_pending(unavailable_task))
        self.assertFalse(self.store.baseline_pending(healthy_task))
        restarted.tick()
        self.supervisor.exit()
        restarted.tick()
        self.assertEqual(self.store.get_task(healthy_task).state, "succeeded")
        self.assertEqual(self.store.get_task(unavailable_task).state, "queued")

        (offline / "example.txt").write_text("updated branch\n")
        git(offline, "commit", "-am", "Advance the branch while disconnected")
        self.assertNotEqual(git(offline, "rev-parse", "HEAD"), self.baseline)
        # A repository with the same objects and refs still has a different identity.
        shutil.copytree(offline, self.repo)
        self.store.set_project_enabled(unavailable.id, True)
        self.now += 30_000
        restarted.tick()
        self.assertTrue(self.store.baseline_pending(unavailable_task))
        self.assertEqual(self.store.get_task(unavailable_task).state, "queued")
        self.assertEqual(len(self.supervisor.launches), 1)

        self.repo.rename(self.repo.with_name("replacement-source"))
        offline.rename(self.repo)
        self.store.set_project_enabled(unavailable.id, False)
        self.now += 30_000
        restarted.tick()
        self.assertFalse(self.store.baseline_pending(unavailable_task))
        self.assertEqual(self.store.get_task(unavailable_task).state, "queued")
        self.assertEqual(
            git(self.repo, "rev-parse", f"refs/agentset/baselines/{unavailable_task}"), self.baseline,
        )

        self.store.set_project_enabled(unavailable.id, True)
        restarted.tick()
        self.assertEqual(self.store.get_task(unavailable_task).state, "running")
        self.assertEqual(len(self.supervisor.launches), 2)
        _, workspace, _, context = self.supervisor.launches[-1]
        self.assertEqual(context["baseCommit"], self.baseline)
        self.assertEqual((workspace.checkout / "example.txt").read_text(), "original\n")

    def test_guidance_arriving_after_stage_is_applied_next_round(self):
        self.admit()
        self.coordinator.tick()
        receipt = self.op(self.store.add_message, text="Please check formatting.")
        self.supervisor.exit()
        stage = self.store.stage_result

        def add_during_finalization(*args):
            stage(*args)
            self.op(self.store.add_message, text="Also check the wording.")

        with patch.object(self.store, "stage_result", side_effect=add_during_finalization):
            self.coordinator.tick()
        self.assertEqual(self.state(), "queued")
        self.assertFalse(self.events("result"))
        self.coordinator.tick()
        self.assertEqual([msg["text"] for msg in self.supervisor.launches[-1][3]["messages"]],
                         ["Please check formatting.", "Also check the wording."])
        self.assertEqual(self.op(self.store.add_message, receipt.request_id, text="Please check formatting."),
                         receipt)
        self.supervisor.exit()
        self.coordinator.tick()
        self.assertEqual(self.state(), "succeeded")
        self.assert_conflict("STATE_CONFLICT", self.store.add_message, text="Too late.")

    def test_guidance_beyond_round_budget_fails_visibly(self):
        self.admit()
        for index in range(MAX_ROUNDS):
            self.coordinator.tick()
            self.op(self.store.add_message, text=f"Please handle item {index}.")
            self.supervisor.exit()
            self.coordinator.tick()
        self.assertEqual(self.state(), "failed")
        self.assertEqual(self.events("state_changed")[-1].data["reasonCode"], "GUIDANCE_NOT_APPLIED")
        self.assertEqual(len(self.events("message_added")), MAX_ROUNDS)

    def test_guidance_exceeding_context_budget_is_visible_and_never_silently_dropped(self):
        self.admit()
        for index in range(4):
            self.op(self.store.add_message, text=f"{index}" * (16 * 1024))
        self.coordinator.tick()
        self.assertEqual(self.state(), "failed")
        self.assertEqual(self.events("state_changed")[-1].data["reasonCode"], "GUIDANCE_NOT_APPLIED")
        self.assertEqual(len(self.events("message_added")), 4)
        self.assertFalse(self.supervisor.launches)

    def test_checkout_ignores_source_repository_filter_configuration(self):
        marker = self.repo / "filter-ran"
        git(self.repo, "config", "filter.fixture.smudge", f"touch {marker}")
        (self.repo / ".gitattributes").write_text("example.txt filter=fixture\n")
        git(self.repo, "add", ".gitattributes")
        git(self.repo, "commit", "-m", "Fixture attributes")
        self.admit()
        self.coordinator.tick()
        workspace = self.supervisor.launches[-1][1]
        self.assertFalse(marker.exists())
        self.assertEqual((workspace.checkout / "example.txt").read_text(), "original\n")
        self.assertEqual(workspace.baseline_patch(self.store.get_task(self.task_id).base_commit, 4096), b"")

    def test_sequential_policy_and_check_failure(self):
        self.admit(adapters=("claude_code", "codex"), validation_command=("false",))
        self.coordinator.tick()
        self.supervisor.exit()
        self.coordinator.tick()
        self.coordinator.tick()
        self.assertEqual(self.supervisor.launches[-1][2], self.adapters["codex"].command)
        self.supervisor.exit()
        self.coordinator.tick()
        self.coordinator.tick()
        self.assertTrue(self.supervisor.launches[-1][2][0].endswith("/false"))
        self.supervisor.exit(code=1)
        self.coordinator.tick()
        self.assertEqual(self.state(), "failed")
        self.assertEqual(self.events("verification")[-1].data["outcome"], "failed")
        self.assertEqual(self.events("state_changed")[-1].data["reasonCode"], "CHECK_FAILED")

    def test_withdrawn_validation_command_cannot_launch_from_checkpoint(self):
        project = self.admit(validation_command=("false",))
        self.coordinator.tick()
        self.supervisor.exit()
        self.coordinator.tick()
        self.assertEqual(self.state(), "queued")
        self.store.register_project(replace(project.config, validation_command=None), project_id=project.id)

        restarted = self.reopen()
        restarted.tick()
        self.assertEqual(len(self.supervisor.launches), 1)
        self.assertEqual(self.state(), "failed")
        self.assertEqual(self.events("state_changed")[-1].data["reasonCode"], "EXECUTION_POLICY_CHANGED")

    def test_withdrawn_second_adapter_ends_its_queued_checkpoint(self):
        project = self.admit(adapters=("claude_code", "codex"))
        self.coordinator.tick()
        self.supervisor.exit()
        self.coordinator.tick()
        self.assertEqual(self.state(), "queued")
        self.store.register_project(replace(project.config, adapters=("claude_code",)), project_id=project.id)

        restarted = self.reopen()
        restarted.tick()
        self.now += 30_000
        restarted.tick()
        self.assertEqual(len(self.supervisor.launches), 1)
        self.assertEqual(self.state(), "failed")
        self.assertEqual(self.events("state_changed")[-1].data["reasonCode"], "EXECUTION_POLICY_CHANGED")

    def test_recovery_applies_narrowed_policy_before_finalizing_staged_result(self):
        project = self.admit(adapters=("claude_code", "codex"))
        self.coordinator.tick()
        self.supervisor.exit(b'{"outcome":"complete","summary":"Claim without evidence"}')
        with patch.object(self.store, "finish_staged", side_effect=RuntimeError("Synthetic crash")):
            with self.assertRaises(RuntimeError):
                self.coordinator.tick()
        self.store.register_project(replace(project.config, adapters=("claude_code",)), project_id=project.id)

        restarted = self.reopen(expire=True)
        restarted.tick()
        self.assertEqual(len(self.supervisor.launches), 1)
        self.assertEqual(self.state(), "failed")
        self.assertEqual(self.events("state_changed")[-1].data["reasonCode"], "EVIDENCE_MISSING")

    def test_guidance_received_before_validation_is_applied_after_the_check(self):
        self.admit(validation_command=("true",))
        self.coordinator.tick()
        self.supervisor.exit()
        self.coordinator.tick()
        self.op(self.store.add_message, text="Make one more change.")
        self.coordinator.tick()
        self.assertIsNone(self.supervisor.launches[-1][3])
        self.supervisor.exit()
        self.coordinator.tick()
        self.assertEqual(self.state(), "queued")
        self.coordinator.tick()
        self.assertEqual(self.supervisor.launches[-1][3]["messages"][-1]["text"], "Make one more change.")

    def test_invalid_and_credential_like_results_fail_with_safe_events(self):
        for raw, expected in (
            (b"", "RESULT_INVALID"),
            (b'{"outcome":"complete","summary":"Claim without evidence"}', "EVIDENCE_MISSING"),
            (b'{"outcome":"complete","summary":"token=fixture_secret_value"}', "RESULT_WITHHELD"),
            (b'{"outcome":"complete","outcome":"failed","summary":"Duplicate terminal"}', "RESULT_INVALID"),
        ):
            with self.subTest(expected=expected):
                self.admit()
                self.coordinator.tick()
                self.supervisor.exit(raw)
                self.coordinator.tick()
                self.assertEqual(self.state(), "failed")
                self.assertEqual(self.events("state_changed")[-1].data["reasonCode"], expected)
                self.assertEqual(self.events("result"), [])
                self.assertNotIn("fixture_secret_value", repr(self.events()))


class UbuntuContainmentTest(Fixture, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.supervisor = SystemdSupervisor(self.runtime / "scopes")
        if not self.supervisor.available():
            self.skipTest("local containment check requires a user manager, cgroup v2 and Landlock ABI 3")

    def launch_coordinator(self, source):
        coordinator = Coordinator(
            self.store, self.runtime, {"claude_code": Adapter(command(source))}, supervisor=self.supervisor,
        )
        self.addCleanup(coordinator.close)
        coordinator.tick()
        with self.store._transaction() as connection:
            scope_id = connection.execute(
                "SELECT scope_id FROM worker_rounds WHERE task_id = ? AND closed_at IS NULL",
                (self.task_id,),
            ).fetchone()
        self.assertIsNotNone(scope_id, f"Expected a live scope in state {self.state()}")
        scope_id = scope_id[0]
        self.addCleanup(self.supervisor.stop, scope_id)
        return coordinator, scope_id

    def tick_until(self, coordinator, state):
        deadline = time.monotonic() + 8
        while self.state() != state and time.monotonic() < deadline:
            coordinator.tick()
            if self.state() in ("failed", "interrupted"):
                break
            time.sleep(0.05)
        self.assertEqual(self.state(), state, self.events())

    def test_scoped_execution_allows_edits_and_denies_host_access(self):
        self.admit(validation_command=("sh", "-c", "grep -q edited example.txt"))
        canaries = [
            self.repo / "example.txt", self.repo / ".git" / "config",
            self.db, self.runtime / "attempts" / "another-task" / "example.txt",
        ]
        Workspaces(self.runtime / "attempts")
        canaries[-1].parent.mkdir()
        canaries[-1].write_text("neighbor")
        payload = f"""
from pathlib import Path
import json, os, socket
assert json.load(__import__('sys').stdin)['task']
Path('example.txt').write_text('edited in checkout')
Path(os.environ['TMPDIR'], 'scratch').write_text('scratch ok')
Path(os.environ['AGENTSET_OUTPUT'], 'result').write_text('output ok')
Path('escape').symlink_to({str(canaries[0])!r})
for name in {[str(path) for path in canaries]!r} + ['escape', Path.cwd().parent / 'git' / 'index']:
    path = Path(name)
    for operation in (path.read_bytes, lambda: path.write_text('denied'),
                      lambda: path.chmod(0o777), lambda: os.truncate(path, 0),
                      lambda: os.utime(path)):
        try:
            operation()
        except PermissionError:
            pass
        else:
            raise AssertionError('host path was accessible')
for family in (socket.AF_INET, socket.AF_UNIX):
    try:
        socket.socket(family)
    except PermissionError:
        pass
    else:
        raise AssertionError('socket creation was allowed')
Path('escape').unlink()
print(json.dumps({{'outcome':'complete','summary':'Verified through real containment.'}}))
"""
        coordinator, _ = self.launch_coordinator(payload)
        self.tick_until(coordinator, "succeeded")
        self.assertTrue(self.events("result")[0].data["changed"])
        self.assertEqual(self.events("verification")[0].data["outcome"], "passed")
        self.assertEqual(canaries[0].read_text(), "original\n")
        self.assertEqual(canaries[-1].read_text(), "neighbor")

    def test_cancellation_waits_for_detached_descendant(self):
        self.admit()
        payload = """
import os, signal, time
from pathlib import Path
if os.fork() == 0:
    os.setsid()
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    Path('descendant-ready').write_text('ready')
    time.sleep(30)
else:
    print('{"outcome":"complete","summary":"Parent exited","report":"Fixture evidence"}')
"""
        coordinator, scope_id = self.launch_coordinator(payload)
        until = time.monotonic() + 6
        while not list((self.runtime / "attempts").glob("*/checkout/descendant-ready")):
            self.assertLess(time.monotonic(), until)
            time.sleep(0.05)
        self.assertFalse(self.supervisor.observe(scope_id).empty)
        coordinator.tick()
        self.assertEqual(self.state(), "running")
        self.assertFalse(self.events("result"))
        self.assertEqual(self.op(self.store.cancel_task).state, "cancel_requested")
        self.tick_until(coordinator, "canceled")
        self.assertTrue(self.supervisor.observe(scope_id).empty)
        self.assertFalse(self.events("result"))

    def test_descriptor_commands_deny_async_signal_configuration(self):
        self.admit()
        payload = """
import fcntl, os, signal
reader, writer = os.pipe()
try:
    assert fcntl.fcntl(reader, fcntl.F_GETFD) & fcntl.FD_CLOEXEC
    fcntl.fcntl(reader, fcntl.F_SETFD, fcntl.FD_CLOEXEC)
    for command, argument in ((fcntl.F_SETOWN, os.getpid()), (fcntl.F_SETSIG, signal.SIGIO),
                              (fcntl.F_SETFL, os.O_ASYNC)):
        try:
            fcntl.fcntl(reader, command, argument)
        except PermissionError:
            pass
        else:
            raise AssertionError('async descriptor configuration was allowed')
finally:
    os.close(reader)
    os.close(writer)
print('{"outcome":"complete","summary":"Descriptor policy verified","report":"Checked descriptor controls."}')
"""
        coordinator, _ = self.launch_coordinator(payload)
        self.tick_until(coordinator, "succeeded")

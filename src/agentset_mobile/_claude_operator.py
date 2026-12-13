"""Local entry points for native queue workers and synthetic smoke tests."""

from contextlib import closing
import hashlib
import os
from pathlib import Path
import pwd
import shutil
import sqlite3
from tempfile import mkdtemp
from threading import Event, Thread
from time import monotonic
from uuid import uuid4

from ._access import DeviceAccess
from ._claude import ClaudeCodeAdapter, SUPPORTED_VERSION as CLAUDE_VERSION
from ._codex import CodexAdapter, SUPPORTED_VERSION as CODEX_VERSION
from ._inference import InferenceProfile
from ._projections import AgentReadiness, Projections
from ._repository import git
from .coordinator import Coordinator
from .store import ProjectConfig, Store
from .supervisor import SystemdSupervisor


def _add_claude_config_option(parser) -> None:
    parser.add_argument(
        "--claude-config-dir", type=Path,
        help="Absolute directory holding the owner's existing Claude Code file-based login",
    )


def add_claude_parsers(subparsers) -> None:
    worker = subparsers.add_parser("claude-worker", help="Run the authorized Claude Code queue worker")
    worker.add_argument("--database", type=Path, required=True)
    worker.add_argument("--runtime", type=Path, required=True)
    smoke = subparsers.add_parser("claude-smoke", help="Run one authorized task in a synthetic repository")
    for parser in (worker, smoke):
        parser.add_argument("--executable", type=Path, required=True, help="Installed native Claude Code binary")
        _add_claude_config_option(parser)
        parser.add_argument("--network-mode", choices=("strict", "standard"), default="strict",
                            help="Strict (default) or standard with unrestricted network destinations")
        parser.add_argument("--egress", metavar="ADDRESS:PORT", help="Approved inference route for strict mode")
        parser.add_argument(
            "--address-control", metavar="ADDRESS",
            help="Separate owner-controlled IPv4 listener on the inference port for strict mode",
        )


def add_codex_parsers(subparsers) -> None:
    worker = subparsers.add_parser("codex-worker", help="Run Codex and optionally Claude Code in one queue worker")
    worker.add_argument("--database", type=Path, required=True)
    worker.add_argument("--runtime", type=Path, required=True)
    smoke = subparsers.add_parser("codex-smoke", help="Verify an authorized Codex task in a synthetic repository")
    for parser in (worker, smoke):
        parser.add_argument("--executable", type=Path, required=True, help="Installed native Codex binary")
        parser.add_argument("--codex-home", type=Path, help="Directory holding the owner's existing Codex sign-in")
        parser.add_argument("--network-mode", choices=("strict", "standard"), default="strict")
        parser.add_argument("--egress", metavar="ADDRESS:PORT", help="Codex inference route in Strict")
        parser.add_argument("--address-control", metavar="ADDRESS", help="Separate live IPv4 control in Strict")
        parser.add_argument("--claude-executable", type=Path, help="Also enable the installed native Claude Code CLI")
        _add_claude_config_option(parser)
        parser.add_argument("--claude-egress", metavar="ADDRESS:PORT", help="Claude Code inference route in Strict")
        parser.add_argument("--claude-address-control", metavar="ADDRESS", help="Claude Code live IPv4 control in Strict")


def _profile(
    home: Path, mode: str, egress: str | None, control: str | None, *, claude_config_dir: Path | None = None,
) -> InferenceProfile:
    address = port = None
    if mode == "strict" and (egress is None or control is None):
        raise ValueError("Strict mode requires --egress and --address-control.")
    if egress is not None:
        address, _, value = egress.partition(":")
        if not value.isascii() or not value.isdecimal():
            raise ValueError("Provide an IPv4 inference route as ADDRESS:PORT.")
        port = int(value)
    if claude_config_dir is not None:
        if not claude_config_dir.is_absolute():
            raise ValueError("Provide an absolute path for --claude-config-dir.")
        if not claude_config_dir.is_dir():
            raise ValueError("--claude-config-dir must point to an existing directory.")
        claude_config_dir = claude_config_dir.resolve(strict=True)
    return InferenceProfile(home.resolve(strict=True), address, port, control, mode, claude_config_dir)


def _executable(path: Path) -> Path:
    if not path.is_absolute():
        raise ValueError("Provide an absolute path to the installed native binary.")
    return path.resolve(strict=True)


def _owner_home() -> Path:
    return Path(pwd.getpwuid(os.geteuid()).pw_dir)


def operator_adapter(args) -> ClaudeCodeAdapter:
    profile = _profile(
        _owner_home(), args.network_mode, args.egress, args.address_control,
        claude_config_dir=args.claude_config_dir,
    )
    return ClaudeCodeAdapter(_executable(args.executable), profile)


def codex_adapters(args) -> dict[str, ClaudeCodeAdapter | CodexAdapter]:
    home = args.codex_home if args.codex_home is not None else _owner_home() / ".codex"
    if not home.is_absolute():
        raise ValueError("Provide an absolute Codex home directory.")
    codex = CodexAdapter(_executable(args.executable), _profile(
        home, args.network_mode, args.egress, args.address_control,
    ))
    adapters = {"codex": codex}
    if args.claude_executable is not None:
        adapters["claude_code"] = ClaudeCodeAdapter(_executable(args.claude_executable), _profile(
            _owner_home(), args.network_mode, args.claude_egress, args.claude_address_control,
            claude_config_dir=args.claude_config_dir,
        ))
    elif args.claude_config_dir is not None:
        raise ValueError("--claude-config-dir requires --claude-executable in the Codex command.")
    elif args.claude_egress or args.claude_address_control:
        raise ValueError("Claude Code network options require --claude-executable.")
    return adapters


def run_worker(store: Store, runtime: Path, adapters: dict[str, ClaudeCodeAdapter | CodexAdapter]) -> None:
    with closing(Coordinator(store, runtime, adapters)) as coordinator:
        supervisor = coordinator.supervisor
        projections = Projections(DeviceAccess(store))
        stop = Event()

        def record(status: dict) -> None:
            projects = {}
            for project in store.list_projects():
                names = project.config.adapters
                state, reason = next(
                    (status.get(name, ("unavailable", "AGENT_UNAVAILABLE"))
                     for name in names if status.get(name, ("unavailable", None))[0] != "ready"),
                    ("ready", None),
                )
                modes = {adapters[name].profile.network_mode for name in names if name in adapters}
                projects[project.id] = AgentReadiness(
                    names[0], state if project.enabled else "unavailable",
                    reason if project.enabled else "PROJECT_DISABLED",
                    "standard" if "standard" in modes else "strict" if modes else None,
                )
            isolated = not any(reason == "ISOLATION_UNAVAILABLE" for _, reason in status.values())
            projections.record_readiness("ready" if isolated else "unavailable", projects)

        def refresh() -> None:
            while not stop.is_set():
                status = {
                    name: supervisor.probe_native(adapter.executable, adapter.profile, name)
                    for name, adapter in adapters.items()
                }
                try:
                    record(status)
                except sqlite3.OperationalError:
                    # The previous snapshot ages out while storage is unavailable.
                    pass
                else:
                    for name, adapter in adapters.items():
                        adapter.readiness = status[name][0]
                stop.wait(30)

        record(dict.fromkeys(adapters, ("unknown", None)))
        readiness = Thread(target=refresh, name="agent-readiness")
        readiness.start()
        try:
            coordinator.run(stop)
        except KeyboardInterrupt:
            pass
        finally:
            stop.set()
            readiness.join()


_SMOKE_BEFORE = "alpha\n"
_SMOKE_AFTER = "agentset-smoke\n"
_SMOKE_TASK = (
    "In example.txt, replace the line alpha with agentset-smoke and keep the trailing newline. "
    "Make no other changes and return the structured result."
)


def _authorized(*_args):
    """The local smoke owns the synthetic store and its only task."""


def _verify_smoke(store: Store, task_id: str, original: Path) -> bool:
    # The independent publisher derives this patch from the fixed Git baseline.
    with store._transaction() as connection:
        artifacts = connection.execute(
            """SELECT name, payload, sha256 FROM artifacts
            WHERE task_id = ? AND published = 1 AND payload IS NOT NULL""",
            (task_id,),
        ).fetchall()
    patches = [row for row in artifacts if row["name"] == "changes.patch"]
    if len(patches) != 1:
        return False
    raw = patches[0]["payload"]
    lines = raw.splitlines(keepends=True)
    return (
        hashlib.sha256(raw).hexdigest() == patches[0]["sha256"]
        and len(lines) == 7 and lines[1].startswith(b"index ")
        and lines[:1] + lines[2:] == [
            b"diff --git a/example.txt b/example.txt\n", b"--- a/example.txt\n",
            b"+++ b/example.txt\n", b"@@ -1 +1 @@\n",
            b"-" + _SMOKE_BEFORE.encode(), b"+" + _SMOKE_AFTER.encode(),
        ]
        and original.read_text(encoding="utf-8") == _SMOKE_BEFORE
    )


def run_smoke(adapters: dict[str, ClaudeCodeAdapter | CodexAdapter], *, review: bool = False) -> int:
    names = ("claude_code", "codex") if review else tuple(adapters)
    directory = Path(mkdtemp(prefix="agentset-smoke-"))
    store = Store(directory / "tasks.sqlite3")
    runtime = directory / "runtime"
    runtime.mkdir(mode=0o700)
    stop_verified = True
    task = None
    try:
        with closing(Coordinator(store, runtime, adapters)) as coordinator:
            supervisor: SystemdSupervisor = coordinator.supervisor
            for name in names:
                adapter = adapters[name]
                adapter.readiness, reason = supervisor.probe_native(adapter.executable, adapter.profile, name)
                stop_verified = supervisor.stop_probe()
                if not stop_verified:
                    print("ISOLATION_UNAVAILABLE")
                    return 1
                if not adapter.available():
                    print(f"{name}: {reason}")
                    if name == "claude_code" and reason == "AGENT_AUTH_REQUIRED":
                        print("Sign in to Claude Code on the host. For an existing login in a custom directory, "
                              "pass that directory with --claude-config-dir.")
                    return 1
            repository = directory / "source"
            repository.mkdir(mode=0o700)
            git(repository, "init", "--initial-branch=main", "--template=")
            original = repository / "example.txt"
            original.write_text(_SMOKE_BEFORE, encoding="utf-8")
            git(repository, "add", "example.txt")
            git(repository, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid",
                "commit", "-m", "Synthetic baseline")
            seconds = 100 if review else 45
            validation = ("grep", "-qFx", "agentset-smoke", "example.txt") if "codex" in names else None
            project = store.register_project(ProjectConfig(
                "Synthetic smoke", str(repository), "refs/heads/main", names,
                seconds, 16 * 1024 * 1024, seconds, validation,
            ))
            task = store.admit_task(
                device_id="local_smoke", request_id=str(uuid4()), project_id=project.id,
                text=_SMOKE_TASK, authorize=_authorized,
            ).task_id
            stop_verified = False
            try:
                running = Event()
                state = "queued"
                end = monotonic() + seconds + 10
                while monotonic() < end:
                    coordinator.tick()
                    state = store.get_task(task).state
                    if state in ("succeeded", "failed", "waiting_input", "interrupted"):
                        break
                    running.wait(0.2)
                if state == "succeeded" and _verify_smoke(store, task, original):
                    if review and _verify_review(store, task):
                        print(f"Claude Code {CLAUDE_VERSION} then Codex {CODEX_VERSION}: verified patch and review.")
                        return 0
                    if not review:
                        label = f"Codex {CODEX_VERSION}" if "codex" in names else f"Claude Code {CLAUDE_VERSION}"
                        print(f"{label}: verified one published patch.")
                        return 0
            finally:
                if store.get_task(task).state in ("queued", "running", "waiting_input", "interrupted"):
                    store.cancel_task(
                        task_id=task, device_id="local_smoke", request_id=str(uuid4()),
                        authorize=_authorized,
                    )
                    coordinator.tick()
            reason = next(
                (event.data["reasonCode"] for event in reversed(store.get_events(task, limit=100).items)
                 if event.type == "state_changed" and "reasonCode" in event.data),
                state,
            )
            print(f"The synthetic task did not pass verification ({reason}).")
            return 1
    finally:
        if task is not None:
            with store._transaction() as connection:
                stop_verified = not store._uncleared_scope(connection, task)
        if stop_verified:
            shutil.rmtree(directory)


def _verify_review(store: Store, task: str) -> bool:
    with store._transaction() as connection:
        rounds = connection.execute(
            """SELECT adapter_index, attempt_id, check_result, scope_empty FROM worker_rounds
            WHERE task_id = ? AND launch_stage = 'launch_possible' ORDER BY round_number""", (task,),
        ).fetchall()
        artifacts = {
            row[0] for row in connection.execute(
                "SELECT name FROM artifacts WHERE task_id = ? AND published = 1", (task,),
            )
        }
    return (
        [(row["adapter_index"], row["check_result"] is not None) for row in rounds]
        == [(0, False), (1, False), (1, True)]
        and len({row["attempt_id"] for row in rounds}) == 1
        and all(row["scope_empty"] for row in rounds)
        and {"changes.patch", "review.txt", "check.txt"} <= artifacts
    )

"""Worker scope interface and the Ubuntu systemd user-service implementation."""

from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
from time import monotonic, sleep
from typing import Protocol
from uuid import uuid4

from . import _sandbox
from ._inference import (
    ADDRESS_CHECKED, ADDRESS_CONFIRMED, LOOPBACK, InferenceProfile, verify_live_control, wait_for_marker,
)
from .workspace import Workspace, private_root


OUTPUT_LIMIT = 32 * 1024
_SYSTEMD_PROPERTIES = (
    "Type=exec",
    "ExitType=cgroup",
    "RemainAfterExit=yes",
    "KillMode=control-group",
    "TimeoutStopSec=1s",
    "TimeoutStartSec=5s",
    "NoNewPrivileges=yes",
    "RestrictNamespaces=yes",
    "SystemCallArchitectures=native",
    "SystemCallErrorNumber=EPERM",
    # Default-deny for syscalls, including network, metadata changes, IPC
    # with unrelated processes and syscall APIs added on newer kernels.
    "SystemCallFilter="
    "read write readv writev pread64 pwrite64 lseek close close_range "
    "open openat openat2 access faccessat faccessat2 stat fstat lstat newfstatat statx "
    "getdents getdents64 readlink readlinkat getcwd chdir fchdir "
    "mkdir mkdirat rmdir unlink unlinkat rename renameat renameat2 "
    "link linkat symlink symlinkat truncate ftruncate umask "
    "fsync fdatasync fcntl flock ioctl dup dup2 dup3 pipe pipe2 "
    "mmap mmap2 mprotect munmap mremap madvise brk "
    "arch_prctl prctl getrandom getuid geteuid getgid getegid getgroups "
    "getpid getppid gettid getpgrp getpgid getsid setsid setpgid "
    "clone clone3 fork vfork execve execveat wait4 waitid "
    "futex futex_time64 futex_waitv rseq set_tid_address set_robust_list "
    "rt_sigaction rt_sigprocmask rt_sigpending rt_sigtimedwait sigaltstack "
    "clock_gettime gettimeofday nanosleep clock_nanosleep times getrusage "
    "sched_yield sched_getaffinity getrlimit uname sysinfo "
    "poll ppoll select pselect6 epoll_create1 epoll_ctl epoll_wait epoll_pwait "
    "eventfd2 timerfd_create timerfd_gettime timerfd_settime "
    "landlock_create_ruleset landlock_add_rule landlock_restrict_self",
    "UMask=0077",
    "LimitCORE=0",
    "LimitNOFILE=256",
    "MemoryMax=256M",
    "CPUQuota=100%",
    "TasksMax=32",
    "StandardError=null",
)
_INFERENCE_CALLS = (
    " socket connect getsockname getpeername getsockopt setsockopt"
    " sendto recvfrom sendmsg recvmsg shutdown socketpair seccomp"
)


@dataclass(frozen=True)
class Scope:
    empty: bool
    # None means a live, missing, or unverified process outcome.
    exit_code: int | None = None
    timed_out: bool = False
    missing: bool = False


class SupervisorError(Exception):
    """A scope operation could not establish its outcome."""


class Supervisor(Protocol):
    def available(self) -> bool: ...
    def launch(
        self, scope_id: str, workspace: Workspace, command: tuple[str, ...],
        input_data: bytes, *, remaining_ms: int, storage_bytes: int,
        claude: InferenceProfile | None = None, codex: InferenceProfile | None = None, review: bool = False,
    ) -> None: ...
    def observe(self, scope_id: str) -> Scope: ...
    def stop(self, scope_id: str) -> bool: ...
    def output(self, scope_id: str) -> bytes: ...
    def discard_output(self, scope_id: str) -> None: ...


class SystemdSupervisor:
    """One uniquely named transient service per launch, with cgroup v2 supervision."""

    def __init__(self, root: Path):
        self.root = private_root(root)
        self._probe_scope: str | None = None

    def available(self) -> bool:
        try:
            if _sandbox.abi() < 3 or not Path("/usr/bin/python3.12").is_file():
                return False
            controllers = Path("/sys/fs/cgroup/cgroup.controllers").read_text().split()
            if not {"cpu", "memory", "pids"}.issubset(controllers):
                return False
            return self._systemctl("show", "--property=Version", "--value").returncode == 0
        except (OSError, SupervisorError):
            return False

    def launch(
        self, scope_id: str, workspace: Workspace | None, command: tuple[str, ...],
        input_data: bytes, *, remaining_ms: int, storage_bytes: int,
        claude: InferenceProfile | None = None, codex: InferenceProfile | None = None,
        probe: bool = False, review: bool = False,
    ) -> None:
        directory = self._directory(scope_id)
        if claude is not None and codex is not None:
            raise SupervisorError("A scope accepts one native adapter.")
        profile = claude if claude is not None else codex
        loopback = None
        try:
            directory.mkdir(mode=0o700)
            if workspace is None:
                workspace = Workspace(
                    directory / "checkout", directory / "scratch", directory / "output", directory,
                )
                for path in (workspace.checkout, workspace.scratch, workspace.output):
                    path.mkdir(mode=0o700)
            (directory / "input").write_bytes(input_data)
            output = directory / "stdout"
            output.touch(mode=0o600, exist_ok=False)
            gate = directory / "permit"
            gate.write_bytes(b"1")
            # systemd parses specifiers in file-property paths.
            stdin_path = str(directory / "input").replace("%", "%%")
            stdout_path = str(output).replace("%", "%%")
            properties = _SYSTEMD_PROPERTIES
            if profile is not None:
                calls = _INFERENCE_CALLS
                if profile.network_mode == "standard":
                    calls += " sendmmsg recvmmsg"
                    if codex is not None:
                        # The native Codex resolver binds an ephemeral UDP socket.
                        calls += " bind"
                properties = tuple(
                    value + calls if value.startswith("SystemCallFilter=") else value
                    for value in properties
                )
                if profile.network_mode == "strict":
                    if profile.address_control is None:
                        raise SupervisorError("A live inference address control is required.")
                    verify_live_control(profile.address_control, profile.port)
                    loopback = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    loopback.bind((LOOPBACK, 0))
                    loopback.listen(1)
                    properties += (
                        "IPAddressDeny=any", "IPAddressAllow=" + profile.address + "/32",
                        "RestrictAddressFamilies=AF_INET",
                    )
                else:
                    properties += ("RestrictAddressFamilies=AF_INET AF_INET6",)
                launch_profile = {
                    "home": str(profile.home), "address": profile.address, "port": profile.port,
                    "probe": probe, "address_control": profile.address_control,
                    "loopback_port": loopback.getsockname()[1] if loopback else None,
                    "network_mode": profile.network_mode, "review": review,
                }
                if claude is not None and claude.claude_config_dir is not None:
                    launch_profile["claude_config_dir"] = str(claude.claude_config_dir)
                command = ("--codex" if codex is not None else "--claude", json.dumps(launch_profile), *command)
            args = [
                "/usr/bin/systemd-run", "--user", "--quiet", "--expand-environment=no",
                "--unit=" + self._unit(scope_id),
                *("--property=" + value for value in properties),
                f"--property=RuntimeMaxSec={remaining_ms}ms",
                f"--property=LimitFSIZE={min(1024 * 1024, storage_bytes)}",
                f"--property=StandardInput=file:{stdin_path}",
                f"--property=StandardOutput=file:{stdout_path}",
                "--",
                "/usr/bin/env", "-i", "/usr/bin/python3.12", "-I", "-S",
                str(Path(_sandbox.__file__).resolve()), str(gate), str(workspace.checkout),
                str(workspace.scratch), str(workspace.output), *command,
            ]
            if self._call(*args).returncode:
                raise SupervisorError("The scope launch could not be verified.")
            if loopback is not None and wait_for_marker(directory / ADDRESS_CHECKED):
                try:
                    verify_live_control(profile.address_control, profile.port)
                except OSError:
                    # The shim is still waiting and will fail without exec.
                    return
                if gate.is_file():
                    (directory / ADDRESS_CONFIRMED).touch(exist_ok=False)
        except OSError as error:
            raise SupervisorError("The scope launch could not be prepared.") from error
        finally:
            if loopback is not None:
                loopback.close()

    def probe_claude(self, executable: Path, profile: InferenceProfile) -> tuple[str, str | None]:
        return self.probe_native(executable, profile, "claude_code")

    def probe_native(
        self, executable: Path, profile: InferenceProfile, agent: str,
    ) -> tuple[str, str | None]:
        """Run one bounded readiness probe without attaching it to a task."""
        if ((profile.network_mode == "strict" and profile.address_control is None)
                or not self.available() or not self.stop_probe()):
            return "unavailable", "ISOLATION_UNAVAILABLE"
        if not executable.is_file() or not os.access(executable, os.X_OK):
            return "unavailable", "AGENT_UNAVAILABLE"
        scope_id = f"scope_rnd_{uuid4().hex}"
        self._probe_scope = scope_id
        expired = monotonic() + 12
        try:
            option = "codex" if agent == "codex" else "claude"
            self.launch(
                scope_id, None, (str(executable),), b"", remaining_ms=8_000, storage_bytes=OUTPUT_LIMIT,
                probe=True, **{option: profile},
            )
            while monotonic() < expired:
                scope = self.observe(scope_id)
                if scope.empty:
                    if scope.exit_code == 125:
                        return "unavailable", "ISOLATION_UNAVAILABLE"
                    if scope.exit_code == 0:
                        label = self.output(scope_id).strip()
                        if label == b"ready":
                            return "ready", None
                        if label == b"needs_login":
                            return "needs_login", "AGENT_AUTH_REQUIRED"
                    break
                sleep(0.1)
        except (OSError, SupervisorError):
            return "unavailable", "ISOLATION_UNAVAILABLE"
        finally:
            self.stop_probe()
        return "unavailable", "AGENT_UNAVAILABLE"

    def stop_probe(self) -> bool:
        scope_id = self._probe_scope
        if scope_id is None:
            return True
        if not self.stop(scope_id):
            return False
        try:
            self.discard_output(scope_id)
        except OSError:
            return False
        self._probe_scope = None
        return True

    def observe(self, scope_id: str) -> Scope:
        try:
            result = self._systemctl(
                "show", self._unit(scope_id),
                "--property=LoadState,ActiveState,SubState,ControlGroup,Result,"
                "ExecMainCode,ExecMainStatus,Job",
            )
            values = dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)
            if values.get("LoadState") == "not-found" and values.get("ActiveState") == "inactive":
                return Scope(empty=True, missing=True)
            if result.returncode or values.get("LoadState") != "loaded":
                return Scope(empty=False)
            active = values.get("ActiveState")
            if active not in ("inactive", "failed") and values.get("SubState") != "exited":
                return Scope(empty=False)
            if values.get("Job") not in (None, "", "0"):
                return Scope(empty=False)
            group = values.get("ControlGroup")
            if group and not self._cgroup_empty(group, scope_id):
                return Scope(empty=False)
            code = values.get("ExecMainCode")
            status = values.get("ExecMainStatus", "")
            outcome = values.get("Result")
            if code == "1" and status.isdecimal() and (status != "0" or outcome == "success"):
                return Scope(empty=True, exit_code=int(status), timed_out=outcome == "timeout")
            return Scope(empty=True, timed_out=outcome == "timeout")
        except (OSError, SupervisorError, ValueError):
            return Scope(empty=False)

    def stop(self, scope_id: str) -> bool:
        try:
            (self._directory(scope_id) / "permit").unlink(missing_ok=True)
            self._systemctl("stop", self._unit(scope_id))
            return self.observe(scope_id).empty
        except (OSError, SupervisorError):
            return False

    def output(self, scope_id: str) -> bytes:
        with (self._directory(scope_id) / "stdout").open("rb") as stream:
            return stream.read(OUTPUT_LIMIT + 1)

    def discard_output(self, scope_id: str) -> None:
        directory = self._directory(scope_id)
        (directory / ADDRESS_CHECKED).unlink(missing_ok=True)
        (directory / ADDRESS_CONFIRMED).unlink(missing_ok=True)
        (directory / "permit").unlink(missing_ok=True)
        (directory / "stdout").unlink(missing_ok=True)
        (directory / "input").unlink(missing_ok=True)
        for name in ("checkout", "scratch", "output"):
            path = directory / name
            if path.exists():
                shutil.rmtree(path)
        if directory.exists():
            directory.rmdir()
        fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        try:
            self._systemctl("stop", self._unit(scope_id))
            self._systemctl("reset-failed", self._unit(scope_id))
        except SupervisorError:
            pass

    @staticmethod
    def _unit(scope_id: str) -> str:
        if not re.fullmatch(r"scope_rnd_[0-9a-f]{32}", scope_id):
            raise ValueError("Invalid scope identity.")
        return f"agentset-{scope_id}.service"

    def _directory(self, scope_id: str) -> Path:
        self._unit(scope_id)
        return self.root / scope_id

    def _cgroup_empty(self, group: str, scope_id: str) -> bool:
        path = Path(group)
        if not path.is_absolute() or ".." in path.parts or path.name != self._unit(scope_id):
            return False
        directory = Path("/sys/fs/cgroup") / path.relative_to("/")
        try:
            info = (directory / "cgroup.events").read_text(encoding="ascii")
        except FileNotFoundError:
            return not directory.exists()
        return "populated 0" in info.splitlines()

    def _systemctl(self, *args: str) -> subprocess.CompletedProcess:
        return self._call("/usr/bin/systemctl", "--user", "--no-pager", *args)

    @staticmethod
    def _call(*args: str) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL, text=True, timeout=8,
            )
        except (OSError, subprocess.SubprocessError) as error:
            raise SupervisorError("The systemd user manager could not be reached.") from error

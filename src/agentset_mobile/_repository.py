from dataclasses import dataclass
import os
from pathlib import Path
import re
from selectors import DefaultSelector, EVENT_READ
import subprocess
from time import monotonic

from ._results import ResultError


PROTECTED_DIRS = frozenset((".claude", ".codex", ".git", ".ssh", "credentials", "secrets"))
_PROTECTED_FILES = frozenset((
    "auth.json", "config.toml", "config.json", "claude.json", "codex.json", "hooks.json", "mcp.json",
    "requirements.toml", "settings.json", "settings.local.json", "agents.md", "claude.md", "codex.md",
    "id_ed25519", "id_rsa", "kubeconfig", "netrc", "pgpass",
))
_CREDENTIAL_NAME = re.compile(
    r"(?:^|[._-])(?:credentials?|secrets?|tokens?|api[._-]?keys?|private[._-]?keys?)(?:[._-]|$)"
)
_CREDENTIAL_SUFFIXES = frozenset((".jks", ".key", ".kubeconfig", ".p12", ".pem", ".pfx"))


def review_path(name: str) -> None:
    """Keep credential and agent configuration paths out of adapter inputs and artifacts."""
    *parents, leaf = name.casefold().split("/")
    leaf = leaf.lstrip(".")
    if (any(part in PROTECTED_DIRS for part in parents)
            or leaf == "env" or leaf.startswith("env.")
            or any(leaf == reserved or leaf.startswith(reserved + ".") for reserved in _PROTECTED_FILES)
            or _CREDENTIAL_NAME.search(leaf) or Path(leaf).suffix in _CREDENTIAL_SUFFIXES):
        raise ResultError("RESULT_WITHHELD")


@dataclass(frozen=True)
class RepositoryIdentity:
    git_dir: str
    common_dir: str
    common_device: int
    common_inode: int


class BaselineUnavailable(Exception):
    code = "BASELINE_UNAVAILABLE"


def baseline_ref(task_id: str) -> str:
    if not re.fullmatch(r"tsk_[0-9a-f]{32}", task_id):
        raise ValueError("Invalid task ID.")
    return f"refs/agentset/baselines/{task_id}"


def pin_baseline(
    repository: Path, task_id: str, commit: str, identity: RepositoryIdentity,
    *, reuse: bool = False,
) -> None:
    if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
        raise ValueError("Invalid baseline commit.")
    ref = baseline_ref(task_id)
    try:
        common = Path(identity.common_dir)
        info = common.stat()
        if common.resolve(strict=True) != common or (
            info.st_dev, info.st_ino
        ) != (identity.common_device, identity.common_inode):
            raise OSError("The approved Git repository was replaced.")
        directories = [common]
        for name in ref.split("/")[:-1]:
            directory = directories[-1] / name
            directory.mkdir(exist_ok=True)
            if directory.is_symlink():
                raise OSError("The baseline reference namespace contains a link.")
            directories.append(directory)
        git_dir_arg = f"--git-dir={identity.git_dir}"
        previous = "0" * len(commit)
        if reuse:
            existing = git(
                repository, git_dir_arg, "rev-parse", "--verify", "--quiet", "--end-of-options",
                ref, check=False,
            )
            if existing.returncode == 0 and existing.stdout == f"{commit}\n".encode("ascii"):
                previous = commit
            elif existing.returncode != 1:
                raise OSError("The existing baseline reference does not match the task.")
        _git(repository, git_dir_arg, "update-ref", "--no-deref", ref, commit, previous)
        for directory in reversed(directories):
            fd = os.open(directory, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
    except (OSError, subprocess.SubprocessError):
        raise BaselineUnavailable("The approved Git baseline could not be retained.") from None


def unpin_baseline(
    repository: Path, task_id: str, commit: str, identity: RepositoryIdentity,
) -> None:
    _git(repository, f"--git-dir={identity.git_dir}", "update-ref",
         "--no-deref", "-d", baseline_ref(task_id), commit)


def retain_legacy_baseline(
    repository: Path, task_id: str, commit: str, expected: RepositoryIdentity,
) -> bool:
    """Pin a pre-retention task's recorded commit independently of its branch."""
    try:
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
            raise ValueError("Invalid baseline commit.")
        output = _git(
            repository, "rev-parse", "--path-format=absolute",
            "--absolute-git-dir", "--git-common-dir", "--show-prefix",
        )
        git_dir, common_dir, prefix = output.removesuffix("\n").split("\n")
        identity = _identity(git_dir, common_dir, prefix)
        if identity != expected:
            raise ValueError("The approved Git repository identity changed.")
        object_info = git(
            repository, f"--git-dir={identity.git_dir}", "cat-file", "--batch-check",
            input_data=f"{commit}\n".encode("ascii"),
        ).stdout.split()
        if object_info == [commit.encode("ascii"), b"missing"]:
            return False
        if len(object_info) != 3 or object_info[:2] != [commit.encode("ascii"), b"commit"]:
            raise ValueError("The legacy baseline does not identify a commit.")
        pin_baseline(repository, task_id, commit, identity, reuse=True)
        return True
    except (OSError, ValueError, subprocess.SubprocessError):
        raise BaselineUnavailable("The legacy Git baseline could not be retained.") from None


def _identity(git_dir: str, common_dir: str, prefix: str) -> RepositoryIdentity:
    if prefix:
        raise ValueError("Expected a Git root.")
    common = Path(common_dir).resolve(strict=True)
    stat = common.stat()
    return RepositoryIdentity(
        str(Path(git_dir).resolve(strict=True)), str(common), stat.st_dev, stat.st_ino,
    )


def resolve_baseline(repository: Path, ref: str) -> tuple[RepositoryIdentity, str]:
    """Identify the approved Git root and resolve one ref to a local commit."""
    try:
        if ref != "HEAD":
            # Only admit refs, not arbitrary revision expressions.
            if not ref.startswith("refs/"):
                raise ValueError("Expected a full Git ref or HEAD.")
            _git(repository, "check-ref-format", ref)
        output = _git(
            repository, "rev-parse", "--path-format=absolute",
            "--absolute-git-dir", "--git-common-dir", "--show-prefix",
            "--verify", "--end-of-options", f"{ref}^{{commit}}",
        )
        git_dir, common_dir, prefix, commit = output.removesuffix("\n").split("\n")
        if not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", commit):
            raise ValueError("Expected a Git root and a full commit ID.")
        return _identity(git_dir, common_dir, prefix), commit
    except (OSError, ValueError, subprocess.SubprocessError):
        raise BaselineUnavailable("The approved Git baseline is unavailable.") from None


def _git(repository: Path, *args: str) -> str:
    return os.fsdecode(git(repository, *args).stdout)


def git(
    repository: Path, *args: str, check: bool = True, input_data: bytes | None = None,
    index: Path | None = None, output_limit: int | None = None,
) -> subprocess.CompletedProcess:
    command = [
        "git", "--no-replace-objects", "--no-optional-locks", "-c", "core.hooksPath=/dev/null",
        "-c", "core.fsync=reference", "-c", "core.fsmonitor=false",
        "-C", str(repository), *args,
    ]
    env = {
        "PATH": os.defpath,
        "LC_ALL": "C",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_LAZY_FETCH": "1",
        "GIT_ALLOW_PROTOCOL": "",
        "GIT_ATTR_NOSYSTEM": "1",
    }
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    if output_limit is not None:
        return _bounded_git(command, env, output_limit, check)
    return subprocess.run(
        command, env=env,
        input=input_data,
        stdin=subprocess.DEVNULL if input_data is None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=check,
        timeout=3,
    )


class GitOutputLimit(Exception):
    """A Git inspection exceeded its output budget."""


def _bounded_git(command: list[str], env: dict, limit: int, check: bool) -> subprocess.CompletedProcess:
    output = bytearray()
    deadline = monotonic() + 3
    with DefaultSelector() as selector, subprocess.Popen(
        command, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    ) as process:
        selector.register(process.stdout, EVENT_READ)
        try:
            while True:
                remaining = deadline - monotonic()
                if remaining <= 0 or not selector.select(remaining):
                    raise subprocess.TimeoutExpired(command, 3)
                chunk = os.read(process.stdout.fileno(), min(65536, limit + 1 - len(output)))
                if not chunk:
                    break
                output.extend(chunk)
                if len(output) > limit:
                    raise GitOutputLimit
            result = subprocess.CompletedProcess(
                command, process.wait(timeout=max(0, deadline - monotonic())), bytes(output),
            )
            if check:
                result.check_returncode()
            return result
        finally:
            if process.returncode is None:
                process.kill()

"""Host-owned Git metadata and a separate, writable checkout for each attempt."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from io import BytesIO
from itertools import chain
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4

from ._repository import BaselineUnavailable, baseline_ref, git, pin_baseline, resolve_baseline
from .store import Claim, Project, Task


class WorkspaceError(Exception):
    """The recorded workspace cannot safely be used."""


class PatchUnavailable(Exception):
    """The checkout cannot be represented by a reviewable text patch."""


def _review_patch_images(patch: bytes, review: Callable[[str], None]) -> None:
    """Review each side independently so diff markers cannot split a credential."""
    before, after = bytearray(), bytearray()
    in_hunk = False
    try:
        for line in chain(BytesIO(patch), (b"diff --git ",)):
            if line.startswith(b"diff --git "):
                if in_hunk:
                    review(before.decode("utf-8"))
                    review(after.decode("utf-8"))
                    before.clear()
                    after.clear()
                in_hunk = False
            elif line.startswith(b"@@ "):
                if in_hunk:
                    raise PatchUnavailable
                in_hunk = True
            elif in_hunk:
                prefix, content = line[:1], line[1:]
                if prefix in (b" ", b"-"):
                    before.extend(content)
                if prefix in (b" ", b"+"):
                    after.extend(content)
                if prefix not in (b" ", b"-", b"+") and line != b"\\ No newline at end of file\n":
                    raise PatchUnavailable
    except UnicodeError:
        raise PatchUnavailable from None


@dataclass(frozen=True)
class Workspace:
    checkout: Path
    scratch: Path
    output: Path
    git_dir: Path

    def baseline_patch(
        self, baseline: str, limit: int, *, review_path: Callable[[str], None] | None = None,
        review_content: Callable[[str], None] | None = None,
    ) -> bytes:
        # Use a fresh index so cached stat data cannot hide changes and adding
        # untracked paths cannot alter the index used to verify recovery.
        with TemporaryDirectory(dir=self.git_dir.parent) as temporary:
            index = Path(temporary) / "index"
            self._git("read-tree", baseline, index=index).check_returncode()
            untracked = self._git(
                "ls-files", "--others", "--exclude-standard", "-z", index=index,
                output_limit=limit,
            )
            untracked.check_returncode()
            if untracked.stdout:
                for name in untracked.stdout.removesuffix(b"\x00").split(b"\x00"):
                    relative = os.fsdecode(name)
                    if review_path is not None:
                        review_path(relative)
                    info = (self.checkout / relative).lstat()
                    if name.endswith(b"/") or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise PatchUnavailable
                self._git(
                    "add", "--intent-to-add", "--pathspec-from-file=-", "--pathspec-file-nul",
                    index=index, input_data=untracked.stdout,
                ).check_returncode()
            options = (
                "diff", "--no-ext-diff", "--no-textconv", "--no-renames", "--ignore-submodules=all",
                "--ita-invisible-in-index", "--no-color",
            )
            raw = self._git(*options, "--raw", "-z", baseline, "--", index=index, output_limit=limit)
            raw.check_returncode()
            records = raw.stdout.split(b"\x00")[:-1]
            for header, name in zip(records[::2], records[1::2], strict=True):
                relative = os.fsdecode(name)
                if review_path is not None:
                    review_path(relative)
                old_mode, new_mode = header[1:].split()[:2]
                if not {old_mode, new_mode} <= {b"000000", b"100644", b"100755"}:
                    raise PatchUnavailable
                if new_mode != b"000000":
                    info = (self.checkout / relative).lstat()
                    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                        raise PatchUnavailable
            stats = self._git(
                *options, "--numstat", "-z", baseline, "--", index=index, output_limit=limit,
            )
            stats.check_returncode()
            if any(entry.startswith(b"-\t-\t") for entry in stats.stdout.split(b"\x00")):
                raise PatchUnavailable
            if review_content is not None and raw.stdout:
                # More context lines than can fit in the byte budget ensures
                # the review gets complete images or fails the bounded read.
                images = self._git(
                    *options, f"--unified={limit}", baseline, "--", index=index, output_limit=limit,
                )
                images.check_returncode()
                _review_patch_images(images.stdout, review_content)
            patch = self._git(*options, "--patch", baseline, "--", index=index, output_limit=limit)
            patch.check_returncode()
            return patch.stdout

    def _git(self, *args: str, **options) -> subprocess.CompletedProcess:
        return git(
            self.git_dir.parent, "--literal-pathspecs",
            f"--git-dir={self.git_dir}", f"--work-tree={self.checkout}", *args, check=False, **options,
        )

    def within_budget(self, budget: int) -> bool:
        remaining_entries = 100_000
        directories = [self.checkout, self.scratch, self.output]
        while directories:
            with os.scandir(directories.pop()) as entries:
                for entry in entries:
                    remaining_entries -= 1
                    info = entry.stat(follow_symlinks=False)
                    budget -= info.st_size
                    if budget < 0 or remaining_entries < 0:
                        return False
                    if stat.S_ISDIR(info.st_mode):
                        directories.append(Path(entry.path))
        return True


def private_root(path: Path) -> Path:
    """Validate the final component of an operator-selected, service-owned root."""
    path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_mode & 0o077):
        raise WorkspaceError("The runtime directory must be a private, owned directory.")
    return path.resolve(strict=True)


class Workspaces:
    def __init__(self, root: Path):
        self.root = private_root(root)

    def remove_published(self, attempt_id: str) -> None:
        if not re.fullmatch(r"att_[0-9a-f]{32}", attempt_id):
            raise ValueError("Invalid attempt identity.")
        fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            def ignore_missing(_, __, error):
                if not isinstance(error, FileNotFoundError):
                    raise error

            shutil.rmtree(attempt_id, dir_fd=fd, onexc=ignore_missing)
            os.fsync(fd)
        finally:
            os.close(fd)

    def prepare(self, task: Task, project: Project, claim: Claim) -> Workspace:
        if not re.fullmatch(r"att_[0-9a-f]{32}", claim.workspace_intent):
            raise WorkspaceError("Invalid workspace intent.")
        destination = self.root / claim.workspace_intent
        staging = self.root / f"{claim.workspace_intent}.preparing"
        expected = {
            "task": task.id, "attempt": claim.attempt_id, "baseline": task.base_commit,
            "repository": asdict(project.repository_identity),
        }
        try:
            repository = Path(project.config.repository)
            self._verify_baseline(task, project, repository)
            if claim.launch_stage == "launch_possible":
                return self._inspect(destination, expected, separate_index=True)
            if os.path.lexists(staging):
                # An incomplete checkout has no trustworthy preparation record.
                self._quarantine(staging)
            if os.path.lexists(destination):
                try:
                    return self._inspect(destination, expected)
                except (OSError, ValueError, WorkspaceError, subprocess.SubprocessError):
                    self._quarantine(destination)
                    # Prior rounds may have changed this attempt. A fresh checkout
                    # cannot stand in for a missing or untrusted checkpoint.
                    if claim.round_number > 1:
                        raise
            elif claim.round_number > 1:
                raise WorkspaceError("A checkpoint workspace is missing.")

            staging.mkdir(mode=0o700)
            workspace = self._paths(staging)
            for path in (workspace.checkout, workspace.scratch, workspace.output):
                path.mkdir(mode=0o700)
            objects = Path(project.repository_identity.common_dir) / "objects"
            if objects.resolve(strict=True) != objects or "\n" in str(objects):
                raise WorkspaceError("Unexpected Git object directory.")
            git(staging, "init", "--bare", "--template=", "--object-format=" + (
                "sha256" if len(task.base_commit) == 64 else "sha1"
            ), str(workspace.git_dir))
            (workspace.git_dir / "objects" / "info" / "alternates").write_text(
                f"{objects}\n", encoding="utf-8",
            )
            for args in (
                ("update-ref", "--no-deref", "HEAD", task.base_commit),
                ("read-tree", task.base_commit),
                ("checkout-index", "--all", "--index"),
            ):
                git(staging, f"--git-dir={workspace.git_dir}", f"--work-tree={workspace.checkout}",
                    *args)
            (staging / "identity.json").write_text(json.dumps(expected), encoding="utf-8")
            self._inspect(staging, expected)
            staging.rename(destination)
            return self._paths(destination)
        except (OSError, ValueError, BaselineUnavailable, subprocess.SubprocessError) as error:
            raise WorkspaceError("The prepared workspace could not be verified.") from error

    @staticmethod
    def _verify_baseline(task: Task, project: Project, repository: Path) -> None:
        try:
            identity, commit = resolve_baseline(repository, baseline_ref(task.id))
        except BaselineUnavailable:
            # Tasks admitted before baseline retention can still execute if the
            # recorded commit exists in the original repository.
            identity, _ = resolve_baseline(repository, project.config.baseline_ref)
            if identity != project.repository_identity:
                raise
            pin_baseline(repository, task.id, task.base_commit, identity)
            identity, commit = resolve_baseline(repository, baseline_ref(task.id))
        if identity != project.repository_identity or commit != task.base_commit:
            raise WorkspaceError("The recorded baseline or repository identity changed.")

    @staticmethod
    def _paths(root: Path) -> Workspace:
        return Workspace(root / "checkout", root / "scratch", root / "output", root / "git")

    def _inspect(self, root: Path, expected: dict, *, separate_index: bool = False) -> Workspace:
        workspace = self._paths(root)
        for path in (root, workspace.checkout, workspace.scratch, workspace.output, workspace.git_dir):
            if not stat.S_ISDIR(path.lstat().st_mode) or path.resolve(strict=True) != path:
                raise WorkspaceError("A workspace path escaped its recorded location.")
        identity = root / "identity.json"
        if not stat.S_ISREG(identity.lstat().st_mode):
            raise WorkspaceError("A workspace identity record is invalid.")
        if json.loads(identity.read_text(encoding="utf-8")) != expected:
            raise WorkspaceError("Workspace identity does not match the recorded attempt.")
        # The host-only index must still describe the fixed baseline, even
        # when an earlier round intentionally edited checkout files.
        head = workspace._git("rev-parse", "--verify", "HEAD")
        if separate_index:
            # A fenced collector may still be reading when its replacement
            # inspects this workspace. Keep any Git index update private to the read.
            with TemporaryDirectory(dir=root) as temporary:
                copy = Path(temporary) / "index"
                shutil.copyfile(workspace.git_dir / "index", copy)
                index = workspace._git("write-tree", index=copy)
        else:
            index = workspace._git("write-tree")
        tree = workspace._git("rev-parse", "--verify", f"{expected['baseline']}^{{tree}}")
        if (any(result.returncode for result in (head, index, tree))
                or head.stdout.strip().decode("ascii") != expected["baseline"]
                or index.stdout != tree.stdout):
            raise WorkspaceError("Git metadata does not match the fixed baseline.")
        return workspace

    def _quarantine(self, path: Path) -> None:
        path.rename(self.root / f"{path.name}.quarantine-{uuid4().hex}")

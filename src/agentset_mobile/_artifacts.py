"""Collect bounded, reviewable snapshots after a worker scope exits."""

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
import re
import stat
from unicodedata import normalize

from ._results import MAX_ARTIFACTS, ResultError, review_artifact


MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
ADAPTER_CHECK_NAMES = {"claude_code": "Claude Code review", "codex": "Codex review"}
CHECK_NAME = "Project validation"
CHECK_EVIDENCE = "The configured validation command completed successfully."
_TYPES = {
    ".txt": "text/plain",
    ".md": "text/markdown",
    ".csv": "text/csv",
    ".json": "application/json",
    ".html": "text/html",
    ".htm": "text/html",
}
_BINARY_CONTROLS = re.compile(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True)
class Artifact:
    name: str
    media_type: str
    data: bytes


def _read_output(root: Path, parts: list[str], limit: int) -> bytes:
    # O_PATH inspects the final inode without opening a device or a FIFO.
    # Reopening that descriptor binds the read to the very inode we checked.
    with ExitStack() as stack:
        parent = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW)
        stack.callback(os.close, parent)
        for part in parts[:-1]:
            parent = os.open(part, os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, parent)
        fd = os.open(parts[-1], os.O_PATH | os.O_NOFOLLOW, dir_fd=parent)
        stack.callback(os.close, fd)
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ResultError("OUTPUT_UNAVAILABLE")
        if before.st_size > limit:
            raise ResultError("STORAGE_LIMIT")
        with open(f"/proc/self/fd/{fd}", "rb") as stream:
            data = stream.read(limit + 1)
            after = os.fstat(stream.fileno())
        if len(data) > limit:
            raise ResultError("STORAGE_LIMIT")
        if (len(data), after.st_ctime_ns, after.st_nlink) != (before.st_size, before.st_ctime_ns, 1):
            raise ResultError("OUTPUT_UNAVAILABLE")
        return data


def collect(
    workspace, baseline: str, result: dict, budget: int, *,
    review_path: Callable[[str], None] | None = None,
    review_content: Callable[[str], None] = review_artifact,
) -> list[Artifact]:
    """Read each candidate once and derive evidence from trusted host observations."""
    remaining = min(budget, MAX_TOTAL_BYTES)
    names = set()
    artifacts = []

    def add(name: str, media_type: str, data: bytes) -> None:
        nonlocal remaining
        key = normalize("NFC", name).casefold()
        if key in names or len(name.encode("utf-8")) > 256:
            raise ResultError("OUTPUT_UNAVAILABLE")
        if len(artifacts) >= MAX_ARTIFACTS or len(data) > min(remaining, MAX_FILE_BYTES):
            raise ResultError("STORAGE_LIMIT")
        try:
            text = data.decode("utf-8")
        except UnicodeError:
            raise ResultError("OUTPUT_UNAVAILABLE") from None
        if _BINARY_CONTROLS.search(data):
            raise ResultError("OUTPUT_UNAVAILABLE")
        review_content(name)
        review_content(text)
        names.add(key)
        artifacts.append(Artifact(name, media_type, data))
        remaining -= len(data)

    review_content(result["summary"])
    patch = workspace.baseline_patch(
        baseline, min(remaining, MAX_FILE_BYTES), review_path=review_path,
        review_content=review_content if review_path is not None else None,
    )
    if patch:
        add("changes.patch", "text/plain", patch)
    if "report" in result:
        add("report.txt", "text/plain", result["report"].encode("utf-8"))
    if "review" in result:
        add("review.txt", "text/plain", result["review"].encode("utf-8"))
    if result.get("verification") == {"name": CHECK_NAME, "outcome": "passed"}:
        add("check.txt", "text/plain", f"{CHECK_NAME}: passed\n{CHECK_EVIDENCE}\n".encode())
    for path in result.get("outputs", ()):
        if review_path is not None:
            review_path(path)
        parts = path.split("/")
        name = parts[-1]
        media_type = _TYPES.get(Path(name).suffix.lower())
        if media_type is None:
            raise ResultError("OUTPUT_UNAVAILABLE")
        data = _read_output(workspace.output, parts, min(remaining, MAX_FILE_BYTES))
        add(name, media_type, data)
    if not any(artifact.data.strip() for artifact in artifacts):
        raise ResultError("EVIDENCE_MISSING")
    return artifacts

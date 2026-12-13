"""Bounded structured data from the adapter's untrusted result stream."""

import json
import re
from typing import BinaryIO
from unicodedata import category


class ResultError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


# Keep recognizable credentials out of task events and published artifacts.
_CREDENTIAL = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|\b(?:sk-(?:ant-)?|gh[pousr]_|github_pat_|AKIA)"
    r"[A-Za-z0-9_-]{12,}|\b(?:password|api[ _-]?key|token)\s*[:=]\s*\S{8,}",
    re.IGNORECASE,
)
_FAILURES = frozenset({"ADAPTER_ERROR", "RESULT_INVALID", "AGENT_AUTH_REQUIRED"})
_PERSONAL_DATA = re.compile(r"\b[\w.+-]{1,64}@[\w.-]{1,253}\.[a-zA-Z]{2,63}\b|\b\d{3}-\d{2}-\d{4}\b")
MAX_ARTIFACTS = 16


def review_artifact(text: str) -> None:
    if _CREDENTIAL.search(text) or _PERSONAL_DATA.search(text):
        raise ResultError("RESULT_WITHHELD")


def _outputs(value: object) -> list[str]:
    if not isinstance(value, list) or len(value) > MAX_ARTIFACTS:
        raise ResultError("RESULT_INVALID")
    for item in value:
        path = _text(item, 1024)
        parts = path.split("/")
        if (len(parts) > 16 or any(part in ("", ".", "..") for part in parts)
                or "\\" in path or any(category(char).startswith("C") for char in path)):
            raise ResultError("RESULT_INVALID")
    return value


def _unique(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise ResultError("RESULT_INVALID")
        result[key] = value
    return result


def _text(value: object, limit: int) -> str:
    if not isinstance(value, str) or not value.strip() or len(value.encode("utf-8")) > limit:
        raise ResultError("RESULT_INVALID")
    if _CREDENTIAL.search(value):
        raise ResultError("RESULT_WITHHELD")
    return value


def safe_summary(value: object) -> str | None:
    try:
        return _text(value, 4096)
    except (ResultError, UnicodeError):
        return None


def failure(reason: str) -> dict:
    return {"outcome": "failed", "reason": reason}


def load_object(raw: bytes) -> dict:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_constant=_invalid_constant)
    except (UnicodeError, ValueError, RecursionError) as error:
        raise ResultError("RESULT_INVALID") from error
    if not isinstance(value, dict):
        raise ResultError("RESULT_INVALID")
    return value


def _invalid_constant(_value: str) -> None:
    raise ResultError("RESULT_INVALID")


def parse_result(raw: bytes, limit: int) -> dict:
    if not raw or len(raw) > limit:
        raise ResultError("RESULT_INVALID")
    return validate_result(load_object(raw))


def validate_result(result: dict) -> dict:
    try:
        summary = _text(result.get("summary"), 4096)
        outcome = result.get("outcome")
        fields = {"outcome", "summary"}
        if outcome == "complete" and result.keys() <= fields | {"report", "outputs"}:
            complete = {"outcome": outcome, "summary": summary}
            if "report" in result:
                complete["report"] = _text(result["report"], 8192)
            if "outputs" in result:
                complete["outputs"] = _outputs(result["outputs"])
            return complete
        if outcome == "needs_input" and result.keys() <= fields | {"question", "choices"}:
            choices = result.get("choices", [])
            if not isinstance(choices, list) or len(choices) > 8:
                raise ResultError("RESULT_INVALID")
            return {
                "outcome": outcome, "question": _text(result.get("question"), 4096),
                "choices": [_text(choice, 256) for choice in choices],
            }
        if (outcome == "failed" and result.keys() <= fields | {"reason"}
                and isinstance(result.get("reason"), str) and result["reason"] in _FAILURES):
            return failure(result["reason"])
    except UnicodeError as error:
        raise ResultError("RESULT_INVALID") from error
    raise ResultError("RESULT_INVALID")


STREAM_LIMIT = 1024 * 1024
LINE_LIMIT = 64 * 1024
_PROJECTED_FAILURES = (
    "ADAPTER_ERROR", "RESULT_INVALID", "RESULT_WITHHELD", "AGENT_AUTH_REQUIRED", "ISOLATION_UNAVAILABLE",
)


def stream_frames(stream: BinaryIO):
    total = 0
    while line := stream.readline(LINE_LIMIT + 1):
        total += len(line)
        if len(line) > LINE_LIMIT or total > STREAM_LIMIT or not line.endswith(b"\n"):
            raise ResultError("RESULT_INVALID")
        frame = load_object(line)
        kind = frame.get("type")
        if not isinstance(kind, str) or not kind:
            raise ResultError("RESULT_INVALID")
        yield frame


def parse_projection(raw: bytes, limit: int) -> dict:
    """Validate the trusted launch shim's output before staging it."""
    if not raw or len(raw) > limit:
        raise ResultError("RESULT_INVALID")
    result = load_object(raw)
    match result.get("outcome"):
        case "complete":
            return validate_result(result)
        case "needs_input":
            return validate_result({"summary": "Clarification requested", **result})
        case "failed":
            if result.keys() == {"outcome", "reason"} and result["reason"] in _PROJECTED_FAILURES:
                return result
    raise ResultError("RESULT_INVALID")

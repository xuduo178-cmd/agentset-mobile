#!/usr/bin/env python3
"""Independent synthetic producer of Claude Code's documented wire frames."""

import json
from pathlib import Path
import sys
import time


def emit(record):
    print(json.dumps(record, ensure_ascii=False), flush=True)


def result(data=None, **changes):
    terminal = {
        "type": "result", "subtype": "success", "is_error": False, "permission_denials": [],
    }
    if data is not None:
        terminal["structured_output"] = data
    emit(terminal | changes)


if sys.argv[1:] == ["--version"]:
    print("2.1.332 (Claude Code)")
    sys.exit(0)
if sys.argv[1:] == ["auth", "status"]:
    path = Path("no-sign-in")
    emit({"loggedIn": not path.exists(), "authMethod": "none" if path.exists() else "claude.ai",
          "email": "fixture@example.invalid"})
    sys.exit(1 if path.exists() else 0)

assert "--restricted" in sys.argv and "--safe-mode" in sys.argv
assert "--no-session-persistence" in sys.argv and "--strict-mcp-config" in sys.argv
assert "--resume" not in sys.argv and "--continue" not in sys.argv
opts = dict(zip(sys.argv, sys.argv[1:]))
assert opts["--tools"] == "Read,Edit,Write"
assert opts["--permission-mode"] == "dontAsk"
assert opts["--output-format"] == "stream-json"
assert "outcome" in json.loads(opts["--json-schema"])["required"]

context = json.loads(sys.stdin.readline())
case = context["task"]
emit({"type": "system", "subtype": "init", "session_id": "synthetic-vendor-session"})
complete = {"outcome": "complete", "summary": "Reviewed 文件.", "report": "Independent fixture report."}
listing_failure = {
    "outcome": "failed", "reason": "ADAPTER_ERROR",
    "summary": "无法列出文件名：没有列目录的工具。",
    "report": "读取项目目录失败（EISDIR）。",
}
if case.startswith("wait"):
    Path("started").touch()
    time.sleep(60)
elif case.startswith("clarify"):
    working = Path("example.txt")
    if context["round"] == 1:
        working.write_text("first round\n", encoding="utf-8")
        result({"outcome": "needs_input", "summary": "Waiting", "question": "Which greeting?",
                "choices": ["你好", "Hello"]})
    else:
        assert working.read_text(encoding="utf-8") == "first round\n"
        assert context["messages"][-1]["text"] == "你好"
        working.write_text("你好\n", encoding="utf-8")
        complete.pop("report")
        result(complete)
elif case == "请列出当前项目目录中的文件名，只读，不要修改文件。":
    # The native CLI emitted this combination when it could not discover example.txt.
    block = sys.stdin.read().strip().splitlines()
    if (len(block) == 4 and block[1] == "<project-root-entries>"
            and block[3] == "</project-root-entries>" and "example.txt" in json.loads(block[2])):
        result(complete | {"summary": "当前目录有 example.txt。", "report": "- `example.txt`"})
    else:
        result(listing_failure)
elif case == "列一下当前目录的文件。":
    assert "non-empty report" in opts["--system-prompt"]
    assert Path("example.txt").is_file()
    result(complete | {"summary": "当前目录有 example.txt。", "report": "当前目录有 example.txt。"})
elif case.startswith("smoke") or case == "把文件 example.txt 的内容改成 agentset-smoke。":
    Path("example.txt").write_text("agentset-smoke\n", encoding="utf-8")
    complete.pop("report")
    result(complete)
elif case.startswith("malformed"):
    print('{"type":"result",', flush=True)
elif case.startswith("missing"):
    emit({"type": "assistant", "message": {"content": "A plausible but untrusted result."}})
elif case.startswith("invalid"):
    result(complete | {"outputs": ["../outside.txt"]})
elif case.startswith("failed with report"):
    result(listing_failure)
elif case.startswith("duplicate"):
    result(complete)
    result(complete)
elif case.startswith("conflict"):
    result(complete)
    sys.exit(1)
elif case.startswith("truncated"):
    result(complete)
    sys.stdout.write('{"type":"tail"}')
elif case.startswith("oversized"):
    emit({"type": "unknown", "content": "x" * (64 * 1024)})
    result(complete)
elif case.startswith("auth"):
    emit({"type": "assistant", "error": "authentication_failed"})
    result(subtype="error_during_execution", is_error=True, api_error_status=401,
           errors=["SYNTHETIC_SENSITIVE_DIAGNOSTIC"])
    sys.exit(1)
elif case.startswith("sandbox"):
    result(subtype="error_during_execution", is_error=True,
           startup_failure_reason="sandbox_required_unavailable")
    sys.exit(1)
else:
    result(complete)
    emit({"type": "unknown_lifecycle_event", "message": "ignored"})

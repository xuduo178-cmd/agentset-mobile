#!/usr/bin/env python3

import json
from pathlib import Path
import sys
import time


def event(kind, **fields):
    print(json.dumps({"type": kind, **fields}), flush=True)


args = sys.argv[1:]
if args == ["--version"]:
    print("codex-cli 0.166.0")
    sys.exit()
if args[-2:] == ["login", "status"]:
    if "signed-out" in sys.argv[0]:
        print("Not logged in", file=sys.stderr)
        sys.exit(1)
    print("Logged in using ChatGPT", file=sys.stderr)
    sys.exit()

assert args[0:3] == ["--no-daemon", "--ask-for-approval", "never"]
for flag in ["--ephemeral", "--ignore-user-config", "--ignore-rules", "--json", "--output-schema"]:
    assert flag in args
assert "features.shell_tool=false" in args and "features.multi_agent=false" in args
assert args[-1] == "-"
policy, data = sys.stdin.read().split("\n{", 1)
task_json, block = data.split("\n\n", 1)
prompt = json.loads("{" + task_json)
_, opening, files_json, closing = block.rstrip("\n").split("\n")
assert opening == "<project-files>" and closing == "</project-files>"
files = json.loads(files_json)
context = prompt["taskContext"]
case = context["task"]
review = prompt["role"] == "review"
if case in ("filtered", "filtered-review"):
    assert set(files) == {"example.txt"}, "Protected files entered the prompt"
assert args[args.index("--sandbox") + 1] == ("read-only" if review else "workspace-write")
event("thread.started", thread_id="private-session-fixture")
event("turn.started")
if case == "slow":
    time.sleep(30)
if case == "malformed":
    print("{x}", flush=True)
    sys.exit()
if case == "oversized":
    print("x" * (64 * 1024 + 1), flush=True)
    sys.exit()
if case == "authentication":
    message = "401 Unauthorized: account@example.invalid"
    event("error", message=message)
    event("turn.failed", error={"message": message})
    sys.exit(1)
if case == "failed":
    event("turn.failed", error={"message": "private provider diagnostic"})
    sys.exit(1)
response = {
    "outcome": "complete", "summary": "Updated example.", "report": None,
    "question": None, "choices": [], "reason": None, "edits": [],
}
if review:
    assert files["example.txt"] == "agentset-smoke\n"
    assert context["implementationSummary"] == "Updated example."
    response["report"] = "The checkout contains the requested line."
elif case == "列一下当前目录的文件。":
    assert "non-empty report" in policy
    assert "example.txt" in files
    response.update(summary="当前目录有 example.txt。", report="当前目录有 example.txt。")
else:
    response["edits"] = [{"path": "example.txt", "text": "agentset-smoke\n"}]
if case == "clarify" and not context["messages"]:
    response.update(outcome="needs_input", question="Which line should change?", edits=[])
if case == "escape":
    response["edits"].append({"path": "../outside.txt", "text": "escaped"})
if case == "protected-edit":
    response["edits"].append({"path": "auth.json", "text": "blocked"})
if case == "secret":
    response["summary"] = "token=fake-credential-value"
if case == "mixed":
    response["question"] = "Unexpected question"
if case == "paths":
    response["summary"] = str(Path(args[args.index("--output-schema") + 1]).parent)
if case != "no-message":
    event("item.completed", item={"type": "agent_message", "text": json.dumps(response)})
if case != "missing":
    event("turn.completed", usage={})
if case == "duplicate":
    event("turn.completed", usage={})
if case == "exit-mismatch":
    sys.exit(1)

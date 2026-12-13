# Codex on the host

The adapter targets native Linux Codex CLI **0.166.0**. It uses ephemeral
`codex exec` with JSON Lines and a JSON Schema. Each round starts a new CLI
process using the durable task context and accepted messages. A round that
needs a decision ends before the matching answer can resume the same
workspace. Agentset Mobile stores task state, published files and decisions in
SQLite.

## Run the worker

Register a Codex-only project with `operator add-project --agent codex`.
Register a sequence by supplying two `--agent` flags in order, for example
`--agent claude_code --agent codex`. The second adapter reviews the
implementation in the same checkout after its process scope closes. The
coordinator publishes the implementation summary and the review report with
the same artifact manifest. Any configured project validation runs in a
separate offline scope.

Start one worker against the private API's SQLite database and the shared
private runtime. This example explicitly selects Standard and enables both
adapters.

```sh
python -m agentset_mobile codex-worker --network-mode standard \
  --database "$AGENTSET_DATABASE" --runtime "$AGENTSET_RUNTIME" \
  --executable "$CODEX_NATIVE" --claude-executable "$CLAUDE_NATIVE"
```

Provide absolute paths to the installed native binaries. For Codex installed via
npm, select the native binary shipped with the package for your platform. The
worker uses the execution account's existing file-backed ChatGPT sign-in. The
default Codex home is the execution account's `~/.codex`. Use `--codex-home`
for a different owner-configured Codex home. The worker grants the CLI
read-only access to its existing sign-in file. Readiness and task runs use
the same fresh configuration directory with a read-only reference to that
file. The CLI receives private temporary state and a per-run installation
ID file for startup. It reports sign-in status during a bounded probe.
If the sign-in requires renewal, the operator can renew it locally before
starting work again.

Standard allows the CLI to reach unrestricted network destinations. The API
displays `Network unrestricted in Standard mode.` on health and task views
and retains it on a task after a Standard launch. Filesystem, process and tool
restrictions apply in both modes.

Strict is the default. Supply `--egress ADDRESS:PORT` and
`--address-control ADDRESS`. The gateway must allow TLS CONNECT to
`chatgpt.com` and `auth.openai.com` on port 443 and deny other destinations.
The live control is a separate non-loopback IPv4 address on the gateway port.
The same live address, port and gateway checks used by Claude Code run before
Codex starts. For two adapters in Strict mode, provide the Claude Code route
with `--claude-egress` and its control address with `--claude-address-control`.
See the [Claude Code guide](claude-code.md) for its approved destinations and
kernel requirements.

## Checkout access

The authenticated CLI runs in private scratch space with its own ephemeral
state. Project and user configuration, hooks, connectors, shell execution and
independent agents are excluded. The native launch gate permits one executable
start, and the CLI's filesystem rules exclude the checkout, other tasks and
service data. The scoped launcher supplies selected UTF-8 checkout files,
applies validated relative-path edits in implementation rounds and derives
the deliverable through the host's baseline-diff and publication checks. A
review round can return observations and request clarification. Its checkout
is read-only.

Codex gets up to 48 KiB of checkout context from ordinary UTF-8 files of up to
12 KiB each. The snapshot allows common source and text extensions and
conventional names such as `Makefile`, `Dockerfile`, `LICENSE` and `README`.
It omits hidden paths, credential and vendor configuration names, and text
with recognizable credential, vendor configuration or personal data
patterns. Edits may replace or delete supplied files or create new files of
admitted types under existing directories. For projects with Codex in the
task policy, the same protected-path and content checks apply to patches and
attachments before publication. Patch review scans both sides of each changed
file with full context, bounded by the artifact size limit.

## Operator-controlled smoke

Run after explicit approval in the execution account. This command first runs
one Codex implementation in a synthetic repository, then tests a second
synthetic repository using Claude Code followed by a Codex review.

```sh
python -m agentset_mobile codex-smoke --network-mode standard \
  --executable "$CODEX_NATIVE" --claude-executable "$CLAUDE_NATIVE"
```

Pass only the Codex executable for the standalone check. Each repository
starts with one line, `alpha`, in `example.txt`. The task replaces it with
`agentset-smoke`. The command verifies the exact published patch and its digest,
the unchanged source checkout and the configured offline check. In the
sequence it also verifies that both worker scopes closed and a review report
was published.

[Codex CLI reference](https://developers.openai.com/codex/cli/reference) ·
[Non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) ·
[Authentication](https://learn.chatgpt.com/docs/auth?surface=cli)

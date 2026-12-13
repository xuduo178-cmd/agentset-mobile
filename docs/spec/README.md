# Agentset Mobile v1 specification

A single owner pairs a phone with an Ubuntu host, picks a registered project, and describes a task by typing or dictating. The host keeps working after the phone leaves. The phone shows what arrived, what is running, what needs an answer, and which results are ready to download.

- [Product behavior, execution and security](behavior.md)
- [Phone–host API](api.md)
- [Build sequence and release acceptance](build-and-acceptance.md)
- [Public reference survey](references.md)

Use Python 3.12, SQLite, the Git CLI, a small ASGI application with a maintained server, and an HTML/CSS/JavaScript mobile web app. The owner administers one private host and its tailnet. They sign in to the supported coding CLI on that host. Claude Code is the first adapter and Codex is the second. A deterministic coordinator owns the queue, limits and state. It can run sequential steps with the configured agents, with one active worker per task and one active task per host by default. The owner can set a bounded concurrency limit across tasks. Client tasks, artifacts and checks end on the host and are available to the phone. Hosted accounts, public ingress, remote fleet management, parallel agent teams, native apps, background push and automatic Git publication belong to future versions.

Write the core from this specification, public vendor contracts and standard libraries or documented interfaces. Start with fresh history. Import only individually reviewed and authorized mobile files. Maintain independent test fixtures, dependency licenses and applicable attributions. The public repository and distribution must be buildable and testable from their own contents.

## Later hosted service

Keep ownership checks, repository access, credentials, the execution workspace, and artifact storage behind explicit interfaces. Every action already takes place in a project and task scope. Keep adapter capabilities and credentials in host configuration and keep vendor session details inside each adapter. The phone should depend only on stable product statuses and task identifiers. A future hosted service can keep that experience as it replaces the single-owner host boundary.

Hosted operation would need authenticated tenant identity across every data plane, including compute, task schedules, Git workspaces, caches, logs, artifacts, backups and outbound access. Customer-controlled secrets, per-tenant quotas, metering, retention and deletion, isolation tests, and audit and incident handling are prerequisites. Use separately isolated job environments even when a tenant has several active jobs.

Offer a guided repository connection with a narrowly scoped, revocable Git application or equivalent integration and short-lived credentials. The service sets up the checkout, working branch, checks, and rollback information. The user sees the proposed changes in plain language. External writes require durable, revocable per-project standing approval. The repository grant and standing policy are enforced by the service outside the agent process at the point of action. Repository administrators can disconnect the integration.

Each customer supplies a supported API credential through an approved workflow, or receives model access billed through a provider-approved commercial API or cloud arrangement with separate tenant attribution. Use tenant-scoped budget, audit and revocation. Never run another person's task using the service owner's personal Claude subscription, collect personal Claude browser session tokens, or broker consumer login. Personal subscription sign-in in v1 belongs to the single host owner. Verify provider terms and intended credential use before any hosted launch. [Anthropic Claude Code legal and compliance](https://code.claude.com/docs/en/legal-and-compliance) · [OpenAI business terms](https://openai.com/policies/business-terms/)

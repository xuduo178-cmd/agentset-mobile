# Private API and device administration

The service binds to IPv4 loopback. Enable the private API with a SQLite file in an owner-only directory and the exact HTTPS origin expected in phone requests.

```sh
mkdir -m 700 state
python -m agentset_mobile --database state/service.sqlite3 --origin https://phone.example.test
```

The API validates the request's `Host` and `Origin` headers directly. Browser pairing requires a secure origin for the session cookie. The example uses a reserved domain name. The [v1 API contract](spec/api.md) lists the request and response fields.

## Pair a device

Register a repository and use the returned project ID when issuing an invite.

```sh
python -m agentset_mobile operator --database state/service.sqlite3 \
    add-project --name "Example project" --repository ./example-repository --baseline-ref refs/heads/main
python -m agentset_mobile operator --database state/service.sqlite3 \
    invite --grant PROJECT_ID
```

Send the printed invite via a trusted channel. After the phone submits its claim, compare the label and pairing ID shown by `pending` with the phone. Approve the matching claim, or use `reject PAIRING_ID` to deny it.

```sh
python -m agentset_mobile operator --database state/service.sqlite3 pending
python -m agentset_mobile operator --database state/service.sqlite3 approve PAIRING_ID
```

An invite expires after ten minutes by default. Each `--grant PROJECT_ID` includes `create`, `read_own` and `control_own`. Use the syntax `--grant PROJECT_ID=read_own` to set a narrower ceiling for a project. Specify multiple projects by repeating `--grant`. Approval uses the invite ceiling unless grants are supplied at approval. The `grants DEVICE_ID` command replaces the effective grants within that ceiling.

A device needs `read_shared` and a `share TASK_ID DEVICE_ID read` record to view a task owned by another device. Both `control_shared` and a `control` share are required to control it. Use `share TASK_ID DEVICE_ID remove` to withdraw the share.

Use `invite --reclaim DEVICE_ID --grant PROJECT_ID` and then approve the new claim to restore access under the existing device ID. Completion replaces the old session and sets the grants approved for the new invite. Use `revoke DEVICE_ID` to retire the device permanently. Its admitted tasks stay in the durable queue.

## Published attachments

Task detail lists published attachments with the byte length and SHA-256 of the saved snapshot. The download route checks current task access again between chunks.

Remove an attachment from the host by supplying its task and artifact IDs.

```sh
python -m agentset_mobile operator --database state/service.sqlite3 \
    remove-artifact TASK_ID ARTIFACT_ID
```

Removal preserves the manifest entry, marks it unavailable and appends an event to the task timeline.

## Readiness

An independent host process can write an allowlisted snapshot with `Projections.record_readiness()` and control durable admission with `Projections.set_intake()`. Status reads use SQLite and expire the coordinator and agent readiness categories after one minute. `checkedAt` is null until a snapshot is recorded. Reads display only projects in the current device's grants. The task list uses a signed cursor tied to the caller's device, host and project filter. Start a new list to see tasks newly created or shared with the device.

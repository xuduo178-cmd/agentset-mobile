# Release checks

The checks use Python 3.12, a synthetic Git repository, adapter doubles or fake executables, and a headless Chromium browser with a 390 × 844 touch viewport. The browser talks to the packaged ASGI application over loopback HTTPS with an ephemeral fixture certificate. The speech fixture produces text through the browser recognition callbacks. The release still requires the owner's HTTPS entry point, connected phone, real agent accounts and release authorization.

## A1. Existing source and history

| Step | Observation |
| --- | --- |
| A1.1 | Confirmed one root in the candidate and default-branch ancestry and checked the reachable objects with Git. The candidate adds ordinary commits. A comparison against the restricted source and history waits for the owner and an independent reviewer. |
| A1.2 | Matched the three imported text files against the [allowlist](phone-migration.md), checked their contents and package metadata, and verified candidate author and committer addresses. The inherited history contains non-noreply Git metadata. Publication waits for the owner to resolve that metadata and an independent reviewer to verify ownership, attribution and redistribution terms. |
| A1.3 | Built and inspected the source archive, source distribution and wheel from committed files. The forge reported no tags, releases or retained workflow artifacts during the check. Release-facing forge history and logs require owner review before publication. The visibility and address cutover and anonymous release access wait for the owner. |

## A2. Pairing and device blast radius

| Step | Observation |
| --- | --- |
| A2.1 | `PrivateAPITest` raced two claims, observed one pending device, recovered the same claim and session after lost responses, and rejected invalid, expired and mismatched claims. `PhoneTest.pair` observed pending approval and opened the phone composer after local approval. |
| A2.2 | `test_cross_device_visibility_control_and_replay_follow_current_grants` and `test_attachment_scope_removal_and_active_revocation` denied task, event, mutation and download access to another device, granted explicit read-only access and checked grants again on replay. The phone tests withdrew a single share and verified that its content disappeared from the list, detail and reply context. Refresh and draft recovery both kept the device user's typed reply and blocked sending it to the withdrawn task. |
| A2.3 | The private API tests denied a revoked cookie, incomplete enrollment and the rest of an active download after revocation. They checked unaffected devices, cookie flags and clearing, Origin, CSRF, no-store, rate limits and exact device reclaim. `test_reclaim_and_replacement_keep_device_scopes_separate` locked the phone queue on expiry, recovered it with the original device and kept it separate from a replacement. |

## A3. Concurrent offline clients

| Step | Observation |
| --- | --- |
| A3.1 | `test_two_offline_tabs_reopen_and_replay_after_commit_without_cross_acknowledgment` saved two different multibyte requests, then reopened both offline with original UUIDs and text. `test_sender_takeover_fences_late_writer_and_keeps_other_entries` advanced to lease expiry in a second tab, fenced the returning writer and delivered both entries. The normal-path takeover test held both responses and verified that the old response left the queue unchanged. |
| A3.2 | The response-loss test saw one stored receipt replayed with the original ID. Exactly two operations reached two distinct tasks, with receipt-scoped acknowledgments. `test_storage_quota_failure_keeps_draft_and_typed_fallback` induced a quota error, verified the operation had no queue record and reopened the saved draft. A fresh tab recovered an explicitly saved draft for the original device. A replacement device could not see it. |
| A3.3 | The expiry and replacement test checked lock and reauthorization. `test_stale_answer_and_invalid_operation_do_not_block_independent_delivery` retained both failed operations while the independent task arrived. `test_reviews_local_and_changed_origin_legacy_and_requires_confirmation` observed valid, damaged, delivered and ambiguous rows, moved text and receipt evidence via a separate origin and sent only rows individually confirmed as unsent. |

## A4. Continuous execution, recovery and verifiable results

| Step | Observation |
| --- | --- |
| A4.1 | The two-tab browser check dictated into an editable draft, disconnected, edited and submitted it, submitted a separate typed task and verified one durable receipt each. It observed available intake while the agent needed login. `test_polling_runs_task_with_phone_absent` suppressed the wake-up and the coordinator claimed from its durable queue with no phone connection. The real phone and microphone wait for the owner. |
| A4.2 | `StoreTest` and `CoordinatorTest` exercised durable intake, restart during workspace preparation, verified prelaunch, launch marker, possible launch, staged result and pending decision, plus fencing and a fresh explicit retry at the pinned commit after scope exit. |
| A4.3 | The restart and clarification fixtures stopped the previous worker, replayed an answer and rejected stale question IDs. Coordinator guidance, finalization and cancellation tests covered checkpoint use, budget rejection, completed-versus-canceled ordering and a descendant. The coordinator and fake CLI suites exercised check failure, missing structured result, denied launch and protected output. |
| A4.4 | The API and phone cursor tests paged tasks and events, addressed an older task, followed up, and verified ordering, Unicode and distinct sequences. The composer identified different tasks after closing details and redisplayed the saved target after rechecking authorization. The phone downloaded bytes matching the result manifest digest. The API artifact fixtures also verified a fixed-baseline patch, report-only evidence, immutability after workspace mutation and atomic refusal of unsafe files. |

## A5. Private entry point and bounded operation

| Step | Observation |
| --- | --- |
| A5.1 | The emulated phone showed labeled inputs, keyboard pairing controls, live status, a width of 390 px with no horizontal overflow, editable draft, offline reopen and a receipt after reconnect. The browser suite exercised the typed fallback and speech callbacks. The owner's phone on two networks, trusted certificate, microphone provider, private visibility and real revocation wait for the owner. |
| A5.2 | `StartupSmokeTest` observed IPv4 loopback startup and rejected a forged Host on the shell. Private API fixtures checked forwarded headers, bad Host and Origin, stale credentials, oversized and incomplete bodies, rate limits, readiness projections and bounded downloads, including revocation during transfer. Proxy timeout and connection limits and access from unapproved or outside devices wait for the owner. |
| A5.3 | Coordinator, inference and fake Claude Code and Codex tests checked filesystem isolation, scope shutdown, policy refusal and publication. The Standard network disclosure appeared in the health and task projections. Eight native cases skipped locally because the required user service manager, cgroup or Landlock controls were unavailable. Other inference and native filesystem fixtures ran. The supported real CLIs, sign-in scopes, private HTTPS access and a reboot followed by verification wait for the owner. |

## Reproduce the fixture run

~~~sh
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install . playwright==1.60.0
python -m playwright install --only-shell chromium
python -m unittest discover -s tests -v
~~~

The CI job runs the same fixture suite and downloads Chromium as a test dependency. On a minimal runner, the job extracts the required distribution libraries and configures fonts in its temporary directory. The test hosts use synthetic project data with temporary state. Keep the [deployment steps](local-deployment.md) and [migration review](phone-migration.md) available for the owner acceptance round.

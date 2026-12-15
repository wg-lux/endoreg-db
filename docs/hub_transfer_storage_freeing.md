# Hub Transfer Storage Freeing: Design and Implementation Plan

Design reference for freeing local storage after a validated hub transfer and
for the shared cleanup policy that also governs quarantine purge. Scope,
acceptance criteria and readiness evidence live in the feature tracker (see
[Feature tracking](#feature-tracking)); this document carries no completion
status.

Read together with:

- [maintainer_media_recovery.md](maintainer_media_recovery.md), which owns
  quarantine and the recovery run; this plan only replaces its purge policy;
- [hub_transfer_state_machine.md](hub_transfer_state_machine.md) and
  [hub_ingest_operations.md](hub_ingest_operations.md) for transfer states and
  the cleanup runbook;
- [video_storage_normalization.md](video_storage_normalization.md) for the
  video storage invariants.

## 1. Current state

Facts from the code as of 2 December 2026:

| Area | Behavior today |
| --- | --- |
| Manual cleanup | `request_local_video_cleanup` (lx-annotate `lx_annotate/hub/hub_export_cleanup.py`) freshly verifies the hub's received master, then calls `cleanup_transferred_video_files` (`endoreg_db/services/hub/transfer_cleanup.py`). It removes all locally owned video files (raw, processed, streamable, extracted frames, upload copies) and keeps clinical rows, hashes, annotations and the receipt. Durable intent makes it resumable. |
| Automatic cleanup | `reap_verified_local_processed_videos` removes **only the processed file**. It is a second, different deletion route. |
| Policy source | Until 2 December 2026, the environment variable `LX_ANNOTATE_HUB_EXPORT_LOCAL_CLEANUP_POLICY` (default `eligible_after_verified_apply`) was stamped on each `OutboundHubTransferJob.local_cleanup_policy`. Its usage has been removed from lx-annotate (see §3.1). New jobs are stamped `retain_processed_media` unless a marking request passes `retain_local_processed_media=false`. The reaper's Celery Beat entry is now registered on every sender and only acts on jobs stamped eligible. |
| Quarantine | Per the recovery plan: manual purge only, from the Storage Monitor. |
| Reimport after cleanup | **Fails.** Importing the original file again finds the existing record by raw hash, and `require_reusable_video_raw_source` (`endoreg_db/services/hub/media_integrity.py`) rejects it because its raw file is missing. |
| Original filename | `VideoFile.original_file_name` keeps the imported basename. Validation erases the sensitive-metadata direct identifiers (`create_anonymized_record`), but not this field. The export-name logic (`endoreg_db/services/media/export_file_names.py`) already knows filenames can contain patient names. |
| Hub transport | The sender streams encrypted media under a technical envelope name. The hub assigns its own technical storage name, and the original source filename is absent from the transfer payload and envelope. |

## 2. Goals

1. Validated hub transfers can free all local video files.
2. An **application setting** decides the policy, editable from the frontend
   without a restart.
3. For hub transfers **and** quarantine, `automatic` is allowed only when the
   verified original filenames of the affected videos are displayed, so staff
   can find and reimport the source files later.
4. Reimporting the original file of a freed video re-attaches it to the
   existing record and is recognized as a reimport.
5. One deletion route, with decisions made in Rust, as in the recovery plan.

## 3. Policy model

Rust enum `StorageCleanupPolicy`, exposed as a typed Django choice:

| Value | Hub transfers | Quarantine |
| --- | --- | --- |
| `retain` | Never free local files. | Not offered (quarantine exists to be emptied). |
| `manual` | Free only through the button (per video or selected videos). | Purge only through the Storage Monitor button. |
| `automatic` | A maintenance task frees every eligible video. | A maintenance task purges eligible entries. |

Two new `ApplicationSettings` fields:
`hub_transfer_local_cleanup_policy` (default `manual`) and
`quarantine_purge_policy` (default `manual`).

- The defaults are never more destructive than today's manual button.
- The value is read at decision time, so a change applies from the next run.
  Switching away from `automatic` stops automatic freeing at the next
  per-video decision, including within a running batch.
- Each change writes one audit-ledger entry (`storage_cleanup_policy_changed`,
  target, old value, new value, preview digest, actor). No filenames.
- `OutboundHubTransferJob.local_cleanup_policy` stays as the historical stamp
  of the policy at transfer time. It no longer gates cleanup.

### 3.1 Removal of the environment variable

`LX_ANNOTATE_HUB_EXPORT_LOCAL_CLEANUP_POLICY` is no longer read. Its usage was
removed from lx-annotate on 2 December 2026, ahead of the application
setting: from the settings module, from `secretspec.toml`, from the Nix runtime
environment list (`nix/runtime-environment.nix`), from the job-creation
default, and from the hub export workflow guide. LuxNix never set it.

- A host that still sets the variable **starts normally**; the value is
  ignored. There is no startup check.
- Interim behavior until the application setting exists: new jobs are stamped
  `retain_processed_media`. A job is stamped `eligible_after_verified_apply`
  only by an explicit `retain_local_processed_media=false` marking request.
  This is never more destructive than the former default.
- Consequence for senders that relied on the former default: the scheduled
  processed-only reaper no longer frees new transfers automatically. Jobs
  already stamped eligible are still reaped. The explicit **Lokale Dateien
  löschen** action works unchanged, so storage can still be freed manually.
- When the application setting lands (§10, step 3), it replaces the
  job-creation default.

## 4. The filename-display rule

`automatic` is allowed only when the verified, non-identifying original
filenames of the affected videos are displayed. Three enforced parts:

**A. Enabling needs a preview.** Saving `automatic` requires a
`preview_digest`. The preview endpoint returns every video the policy would
free now: video identifier, verified original filename, center, size, transfer date.
Rust computes the digest over the sorted entries. The frontend shows the list
before the confirm button is enabled. If the list changed since the preview,
the save is rejected with HTTP 409 and the frontend shows the new list.

**B. Each automatic deletion needs a verified filename.** The automatic task
requires a non-empty normalized original filename that matches the approved
export-name decision for the same recording. A persisted decision with source
`original_file_name` supplies evidence that the normalized name passed the
patient-name check during validation. An identifying name or an unverified
decision makes the video ineligible for automatic freeing. Manual freeing
remains available under its usual checks. An empty original filename is skipped
with blocker `original_file_name_missing`.

**C. Freed videos stay listed.** Every freed video, automatic or manual,
appears in "Lokal freigegebene Videos" in the Storage Monitor with its permitted
display name, video identifier, center, freed at, trigger (`manual` or
`automatic`) and hub transfer reference. For an identifying or unverified
original filename, display the safe export name and the recording start when
available. An entry leaves the list only when its raw source is re-attached by
a reimport (§7). There is no dismiss action.

Quarantine applies the same three parts. Its automatic preview lists quarantine
entries with their linked video's verified original filename. Entries without
that evidence, including files from a deleted record, are ineligible for
automatic purge.

Cleanup views show verified original filenames only on the local site. They
require center scope and the `maintenance:read` role and use
`Cache-Control: no-store`. Keep source filenames out of hub payloads, logs,
audit-ledger payloads and cleanup list exports. Browser MP4 downloads use the
approved export name and disclose a privacy-driven name change before starting
the download. Hub transport uses technical artifact names.

## 5. One deletion route

New endoreg-db service
`endoreg_db/services/hub/local_storage_freeing.py::free_transferred_video_storage(outbound_job_id, trigger, actor)`:

1. Rust `decide_local_storage_freeing(facts, policy, trigger)` returns
   `Allowed` or `Blocked(reason)`. Facts: video validated; outbound job
   completed; remote status applied; envelope receipt valid and matching;
   site node (never the hub); verified original filename (required for
   `automatic`); no active lease, processing run, transcode, HLS build or
   other outbound transfer; and the current policy.
2. Fresh hub verification of the received master, for both triggers. This is
   today's `_verify_remote_cleanup_media`. lx-annotate injects it, because the
   hub client lives there.
3. `cleanup_transferred_video_files` (unchanged: durable intent, lock order
   video before job, encrypted-storage cleanup).
4. Persist `local_files_cleanup_trigger` and the actor (null for automatic)
   on the job, and write the audit-ledger entry.

Both callers use this service:

- **Manual**: the existing hub export cleanup endpoint in
  `lx_annotate/views/hub_export.py`, and a new bulk variant.
- **Automatic**: Celery task `lx_annotate.free_verified_hub_transfer_storage`
  on the maintenance queue. It is always scheduled in Celery Beat and returns
  immediately unless the setting is `automatic`. It processes a bounded batch
  (default 50 videos); a blocked video is reported and does not stop others.

`reap_verified_local_processed_videos`, its Beat entry and the
`reap_verified_hub_exports` management command are removed. Videos the old
reaper left half-cleaned (processed file gone, raw still present) are
eligible for the new route; Rust treats `local_cleanup_status=cleaned`
without `local_files_cleanup_completed_at` as `partially_freed`.

The quarantine automatic purge uses the same pattern:
`endoreg_db.purge_quarantine_entries` on the maintenance queue. It calls the
purge service from the recovery plan with Rust's per-entry identity
re-check.

## 6. Rust components

New file `rust/endoreg_rust_backend/src/hub/local_storage_policy.rs` with
`#![forbid(unsafe_code)]`:

| Item | Responsibility |
| --- | --- |
| `StorageCleanupPolicy`, `CleanupTarget`, `CleanupTrigger` | Typed vocabularies; Python receives tokens only from Rust. |
| `decide_local_storage_freeing` | Exhaustive decision with typed blocker reasons (`policy_retains`, `policy_requires_manual`, `not_validated`, `transfer_not_applied`, `receipt_mismatch`, `hub_node`, `original_file_name_missing`, `active_work`, `other_transfer_pending`). |
| `decide_quarantine_purge` | Same for quarantine entries. |
| `cleanup_policy_preview_digest` | SHA-256 over canonical entries plus target and policy. |
| `classify_existing_raw_source` | Reimport classification (§7): `present`, `freed_after_verified_transfer`, `missing_unexplained`. |

Update `stubs.rs` and regenerate the stub file. Add Rust unit tests for every
blocker and both triggers.

## 7. Reimport after freeing

`_existing_readable_video` in `endoreg_db/services/video_files/_imports.py`
asks Rust `classify_existing_raw_source`:

- `present`: today's behavior.
- `freed_after_verified_transfer`: the record's files were freed by a
  completed cleanup (`local_files_cleanup_completed_at` set, receipt valid).
  The new file's raw hash equals the record's `raw_video_hash`. The import
  re-attaches the raw source to the **existing** record through the
  canonical raw storage path. It keeps the video identifier, identity links,
  pseudonyms, annotations and the hub receipt, and creates no new record or
  patient. The re-attachment writes an audit-ledger entry, removes the video
  from "Lokal freigegebene Videos", and sets the `hub_reimport` recovery
  notice from the recovery plan (§4.2 there) so the overview shows it.
  Processed output is regenerated only on request (existing reimport job).
- `missing_unexplained`: today's fail-closed rejection, unchanged.

Because matching is by raw content hash, a renamed copy of the same source
file is still recognized. A different file with the same name is not.

## 8. Frontend (lx-annotate)

User-facing text is German.

- **ApplicationSettingsPage.vue**: new section "Speicherfreigabe" with two
  radio groups. "Nach Hub-Übertragung": Behalten / Manuell / Automatisch.
  "Quarantäne": Manuell / Automatisch. Choosing "Automatisch" opens a
  dialog with the preview list (verified original filename, video identifier, size,
  date), a consequence text ("Lokale Videodateien werden nach bestätigter
  Hub-Übertragung automatisch gelöscht. Zum erneuten Bearbeiten muss die
  Originaldatei neu eingespielt werden."), and "Automatisch aktivieren". On
  HTTP 409 the dialog reloads the list.
- **StorageMonitor.vue**: new section "Lokal freigegebene Videos" with search
  by filename or identifier, trigger and date columns. It sits beside the
  quarantine section from the recovery plan, which now also shows each
  entry's permitted display name.
- **HubExportOverviewComponent.vue**: the existing cleanup button stays. Its
  confirmation shows the permitted display name. A bulk "Ausgewählte
  freigeben" action is added, and the status chip shows the trigger.
- When privacy requires a different filename for a browser MP4 download,
  show the safe export name before starting the download.
- Cleanup lists do not offer filename export.
- Tests: Vitest for the settings dialog (preview, 409 reload), both Storage
  Monitor lists, and the bulk action.

## 9. API

| Method and route | Purpose |
| --- | --- |
| `GET settings/application/` (existing) | Adds both policy fields, read-only there. |
| `POST media/storage/cleanup-policy/preview/` | Body: `target`, `policy`. Returns entries and `preview_digest`. |
| `PUT media/storage/cleanup-policy/` | Body: `target`, `policy`, `preview_digest` (required for `automatic`). 409 on a stale digest. |
| `GET media/storage/freed-videos/` | "Lokal freigegebene Videos" list, paginated, center-scoped. |
| `POST hub-export/jobs/<uuid>/cleanup/` (existing, lx-annotate) | Manual freeing, rewired to §5. |
| `POST hub-export/jobs/cleanup/` | Bulk manual freeing, body `outbound_job_ids`. |

snake_case, typed lx-data-models contracts. Policy changes require
`maintenance:write`; the lists require `maintenance:read`.

## 10. Implementation order

1. Tracker criteria and locks.
2. Rust module (§6) with tests.
3. Settings fields, migration, audit entry, preview and policy endpoints.
   The settings field replaces the interim job-creation default from §3.1.
4. Unified service (§5) and rewired manual endpoint; remove the old reaper
   and command.
5. Automatic tasks for hub freeing and quarantine purge. The processed-only
   reaper's Beat entry, now registered on every sender (§3.1), is replaced
   here.
6. Reimport re-attachment (§7).
7. Frontend (§8).
8. Runbook updates in [hub_ingest_operations.md](hub_ingest_operations.md),
   section Cleanup and Quarantine.

## 11. Verification

- Rust: `cargo test`, `cargo clippy -- -D warnings`.
- Python: Pyright, then focused pytest for `tests/services/hub/`, the import
  tests, and lx-annotate `tests/hub/`.
- Scenarios:
  - policy `retain` frees nothing; `manual` frees only on request;
  - `automatic` frees eligible videos and skips identifying, unverified, or
    missing original filenames;
  - local views show the safe export name and recording start when available
    for identifying or unverified originals;
  - a privacy-driven MP4 download name is shown before the download starts;
  - saving `automatic` with a stale preview returns 409;
  - switching to `manual` mid-batch stops further freeing;
  - the hub node refuses; an active lease defers;
  - a failed fresh hub verification blocks;
  - a crash after unlink resumes idempotently;
  - a half-cleaned video from the old reaper is finished by the new route;
  - reimporting the original file re-attaches it to the same record, keeps
    annotations and pseudonyms, and leaves the freed list;
  - reimport of an unexplained missing raw still fails closed;
  - quarantine automatic purge skips entries without a verified linked filename and
    refuses changed files;
  - filenames never appear in logs, audit payloads or hub payloads.
- lx-annotate: Vitest as in §8.
- `scripts/lint_structure.py`, `feature-tracking/tracker.py validate`.

## 12. Maintainer decisions

1. **Identifying or unverified original filenames — resolved.** Show the
   safe export name and the recording start when available. These records
   qualify for manual cleanup only. When privacy changes a browser MP4
   download name, tell the user the safe export name before downloading. Hub
   transfer uses technical artifact names and omits the original source
   filename. Retention of `original_file_name` is a separate design question.

The following delay decisions remain open:

2. **Delay for automatic quarantine purge.** Purging at once removes the
   point of quarantine. Proposed: purge entries older than a configurable
   number of days (default 14), shown in the preview.
3. **Delay for automatic hub freeing.** Free immediately after verified
   apply, or wait a configurable number of days so a correction requested by
   the hub can still use local files?

## Feature tracking

Proposed criteria, added through `tracker.py`:

- `hub_transfer`: sharpen `recovery_cleanup_and_capacity` to the policy
  setting, and add `application_setting_cleanup_policy`,
  `automatic_freeing_requires_filename_display`,
  `single_local_freeing_route`, `reimport_reattaches_freed_raw_source`.
- `storage_security`: `quarantine_purge_policy`, replacing
  `manual_quarantine_purge` from the recovery plan.

# Maintainer Media Recovery: Design and Implementation Plan

Design reference for the maintainer-driven media recovery workflow. Scope,
acceptance criteria and readiness evidence live in the feature tracker, not
here (see [Feature tracking](#feature-tracking)). This document carries no
completion status.

Read together with:

- [video_storage_normalization.md](video_storage_normalization.md) for the
  video storage invariants this workflow must preserve;
- [storage_lifecycle.md](storage_lifecycle.md) and
  [state_mutation_ownership.md](state_mutation_ownership.md) for file
  lifecycle roles and the single-writer rule;
- [audit_ledger_operations.md](audit_ledger_operations.md) for audit entries.

## 1. Problem

Media reconciliation today is the `reconcile_media_integrity` management
command over `endoreg_db/services/media/integrity.py`. Three facts make it
insufficient:

1. **It requires shell access.** Some installations provide a management
   wrapper, but clinical administrators need a center-scoped workflow in the
   application. Recovery uses the authenticated application programming
   interface (API) and the Celery maintenance worker.
2. **It does not know several failure classes** observed in production:
   - deletion blocked with `source_path_unsafe` by upload-inventory rows that
     are already marked removed (see [Finding classes](#4-finding-classes));
   - orphaned files registered as working files under canonical media roots;
   - videos whose direct identifiers were erased and whose approval was later
     reset, so the standard validation form can never succeed again;
   - videos whose processed output is missing.
3. **Decisions are spread across Python call sites** with broad exception
   handlers, open-coded dictionary state and string dispatch. Several defects
   were fail-open logic errors (for example, a removed-and-absent inventory row
   blocking forever, an erased record reset into an unreachable state, and a
   privacy guard error reported as a generic HTTP 500).

## 2. Principles

- **Rust decides; Python fetches and commits.** Every classification,
  eligibility rule, plan, state transition and byte-level file inspection runs
  in the native extension `endoreg_rust_backend`. Python only (a) reads facts
  from the database into one typed structure, (b) passes them to Rust, and
  (c) executes the exact actions Rust returned through existing guarded
  services, inside the transaction and lock boundaries described below.
- **Database writes stay in Django.** The Rust crate has no database driver,
  and adding one would create a second writer for clinical state, which
  violates the single-writer rule in `quality/state_mutation_owners.yml`. The
  Python executor is therefore kept deliberately thin and exhaustively typed:
  it cannot choose an action, only apply a Rust-issued one.
- **Plan, review, apply.** Nothing mutates during planning. A maintainer
  reviews findings and chooses among options Rust offered. Apply re-collects
  facts under lock, re-plans in Rust, and refuses if the plan digest changed.
- **Fail closed and idempotent.** Unknown or drifted facts block. Re-running
  apply on an already-applied plan is a no-op with the same receipts.
- **No new deletion route.** Recovery never deletes canonical media files
  directly. Destructive outcomes go through quarantine (purged per the
  quarantine purge policy in
  [hub_transfer_storage_freeing.md](hub_transfer_storage_freeing.md)), the
  existing fail-closed generation cleanup, or
  the guarded `VideoFile.delete()` path for whole records.
- **Trusted clinical administrators, informed decisions.** There is no
  four-eyes rule. Every option carries Rust-computed consequence codes; the
  frontend renders them in German before the single confirmation.
- **No exceptions for erased identities.** A record whose direct identifiers
  were erased and that can no longer be validated is either deleted with all
  its data or reprocessed from its raw source. There is no maintainer
  exception path.
- **Pseudonymize while matching.** Reprocessing must let patient matching and
  reimport recognition work as for any import; a reprocessed record that was
  already validated and sent to the hub is flagged in the overview.
- **No patient data** in plans, receipts, audit payloads or logs: record
  identifiers, roles, sizes, hash digests and finding codes only.
- An authorized local deletion confirmation prefers the original basename
  through a separate response without caching. Exported video downloads use
  the original basename only when the verified export-name policy approves it.

## 3. Architecture

```
Frontend (lx-annotate)                 endoreg-db API (media/recovery/…)
 Administration ▸ Medienwiederherstellung ──POST run──▶ MediaRecoveryRun (planning_queued)
                                                         │ Celery maintenance queue
                                                         ▼
                                   Python fact collector ──RecoveryFacts──▶ Rust planner
                                                         ◀──RecoveryPlan + digest──
                                   persist findings/options (typed JSON)
 maintainer reviews, picks options ──POST decisions──▶ validated against stored options
 maintainer confirms               ──POST apply(digest)──▶ Celery maintenance queue
                                   per record: lock ▸ re-collect ▸ Rust re-plan ▸ digest match?
                                   ▸ Python executor applies Rust actions ▸ receipts + audit ledger
```

### 3.1 Execution without management commands

- New persisted models `MediaRecoveryRun` and `MediaRecoveryItem`
  (persistence only, no workflow code; see the model-layer rule in
  [model_layer_map_for_agents.md](model_layer_map_for_agents.md)).
- New Celery task `endoreg_db.run_media_recovery`, dispatched with
  `HeavyJobKind.MAINTENANCE` so it lands on the existing maintenance queue
  (`endoreg_db/services/jobs/heavy_jobs.py`). Planning and apply are two
  task invocations with distinct run states.
- Stale-run recovery follows `endoreg_db/services/jobs/stale_recovery.py`:
  a run whose worker heartbeat expired returns to its last durable state; apply
  is resumable per item because each item commits independently.
- **Do not copy** the video-dimension backfill pattern in
  `endoreg_db/views/misc/application_settings.py`. It keeps run state in a
  process-local dictionary and a daemon thread, which is lost on restart and
  invisible to other web workers.
- The management command `reconcile_media_integrity` becomes a thin wrapper
  over the same service (`plan` and `apply --run <id>`), kept for development
  and test environments only.

### 3.2 Concurrency

- Planning takes no locks and may run concurrently with imports.
- Apply locks one `VideoFile` row at a time (`select_for_update`), then checks
  media-operation leases through `defer_if_video_media_busy`; an active
  playback, segment-update, transcode or processing lease defers the item
  (item state `deferred`, retried by a later apply).
- One apply per run at a time, enforced by the run state machine and a
  conditional update on the run row (compare-and-set on `state_version`).
- Upload-job inventory rows are read under the same lock order the hub
  cleanup uses (`UploadJob` before `UploadJobFile`) to avoid deadlocks with
  the source reaper.

## 4. Finding classes

Rust enum `RecoveryFinding` (exhaustive; one variant per class). Each finding
carries the options Rust allows; the frontend never computes eligibility.

| Code | Detection (Rust, from facts) | Allowed options | Notes |
| --- | --- | --- | --- |
| `inventory_entry_removed_absent` | Inventory row has `removed_at`, path absent, not a symbolic link | `none_required` (informational) | Root cause of the observed `source_path_unsafe` blocker. Fixed in the deletion guard (§6.1); recovery only reports it. |
| `inventory_orphan_transient` | Row exists on disk under a canonical media root, role working, name classified as transient staging (`classify_transient_staging_name`), not referenced by any media field, HTTP Live Streaming (HLS) artifact or cleanup receipt, identity differs from current processed generation | `quarantine` | Interrupted atomic save leftovers. Quarantined files stay until purged under the quarantine purge policy (§8.3). |
| `inventory_unreferenced_generation` | As above but full media name shape and authenticated decryption succeeds | `route_to_generation_cleanup`, `keep_and_retain` | Never deleted here. Hands over to the fail-closed generation cleanup in `endoreg_db/services/video_storage/generation_cleanup.py`. `keep_and_retain` re-registers the row as retained so deletion can proceed without touching the file. |
| `inventory_unsafe_unknown` | Row under an unexpected root, symbolic link, non-regular file, or decryption fails | none; `blocked` | Requires a human investigation; surfaced with evidence only. |
| `erased_identity_revalidation_available` | Direct identifiers erased and erasure complete, identity verified (`SensitiveMetaState.is_verified`), committed identity links present, processed artifact published, `anonymization_validated` false, no legacy exemption | `offer_identity_preserving_revalidation` | Makes the record appear in the validation worklist with the revalidation flow (§6.3). Recovery itself never approves. |
| `erased_identity_unverified` | Erased, not verified, no legacy exemption | `delete_record`, `queue_reprocessing_from_raw` (only if raw source present and authenticated) | Identity evidence cannot be reconstructed from an erased record. No maintainer exception. |
| `legacy_exemption_without_validation` | Legacy identity exemption recorded, `anonymization_validated` false | `delete_record`, `queue_reprocessing_from_raw` (only if raw present) | The exemption must not authorize a new validation (`legacy_exemption.py`). |
| `erased_identity_no_raw` | Erased, cannot be revalidated, raw source absent | `delete_record` | Reprocessing is impossible; deletion is the only option. |
| `processed_output_missing` | Processed field empty or file absent, raw source present and authenticated | `queue_reprocessing_from_raw`, `mark_lost` | Uses the existing bounded reimport job (`HeavyJobKind.VIDEO_REIMPORT`). |
| `processed_output_missing_no_raw` | Processed and raw both unavailable | `mark_lost` | |
| `integrity_*` (existing) | Current checks in `integrity.py`: processed hash mismatch, storage-mode drift, streamable probe, FFmpeg metadata | Existing repair or `mark_lost` | Migrated into the Rust planner incrementally (phase 3); their fact collection stays as is. |
| `deletion_blocked` | Deletion intent exists and the upload source cleanup returns a blocker | Mirrors the blocker's finding | Explains to the maintainer why a requested deletion did not run. |

### 4.1 Deleting an erased record

`delete_record` runs the guarded `VideoFile.delete()` path, which already
removes the record-owned rows (state, frames, segments, HLS artifacts,
sensitive metadata including its erasure tombstone) and record-owned files
(raw, processed, streamable, upload sources) through encrypted-storage
cleanup. In addition, the executor removes the pseudonymous patient and
examination rows **only when no other record references them**; shared
pseudonyms stay so other records keep their matching. Audit-ledger entries
are immutable and stay; they contain no patient data.

Rust attaches these consequence codes, which the confirmation dialog shows:
`record_and_files_deleted`, `not_reversible`, and, when applicable,
`hub_copy_not_retracted` (an earlier hub transfer completed; the hub copy is
not deleted by this action) and `shared_pseudonym_retained`. Deletion stays
blocked while a transfer, processing run or media-operation lease is active.

### 4.2 Reprocessing an erased record

`queue_reprocessing_from_raw` dispatches the existing bounded reimport. The
erased sensitive-metadata record is detached and kept until the new import
succeeds, then deleted with the rest of the superseded record data. The new
import extracts identity from the raw source again, so keyed patient matching
and reimport recognition run exactly as for any import and link the result
to the existing pseudonymous patient.

If the record was previously validated **and** a hub transfer completed
(`OutboundHubTransferJob` with `local_status=completed` and a remote transfer
identifier), Rust sets the consequence code `hub_reimport_notice`. The
executor persists a typed `recovery_notice` on the video, and the
anonymization overview shows it (§8.4). Records never sent to the hub are
reprocessed without a notice.

## 5. Rust components

New module `rust/endoreg_rust_backend/src/recovery/` with
`#![forbid(unsafe_code)]` at module level. No new crate dependencies:
`serde`, `serde_json`, `sha2` and `rayon` already exist.

| File | Responsibility |
| --- | --- |
| `facts.rs` | `#[pyclass(frozen)] RecoveryFacts` per video and `InventoryReferenceFacts`. Constructed only from the validated Pydantic payload via strict extraction; unknown fields or out-of-range values raise. Paths are carried as bytes, never resolved in Python. |
| `inventory.rs` | `classify_inventory_reference(...) -> InventoryClass`. Single source of truth used by **both** the recovery planner and the deletion guard in `endoreg_db/services/hub/cleanup.py`. Reuses `runtime/transient_staging_name.rs` and `storage/path_policy.rs`. |
| `file_probe.rs` | `probe_recovery_files(paths, master_keys, chunk_size)` returns per-path identity (inode, size, authenticated plaintext SHA-256 or a typed error). Built on `stable_file_identity_impl(..., require_encrypted=true)` through the existing rayon `BatchProcessor`; `O_NOFOLLOW`, regular files only, bounded buffers, Global Interpreter Lock released. |
| `planner.rs` | `plan_media_recovery(facts) -> RecoveryPlan`: pure, exhaustive `match` over finding classes; returns findings, allowed options, blockers and a plan digest (SHA-256 over canonical `serde_json` of facts plus plan, with a schema version). |
| `run_state.rs` | Run and item state machines (§5.1) with `reduce_recovery_run(state, event)` and `reduce_recovery_item(state, event)`; rejected transitions raise a typed error. |
| `clinical_lifecycle/workflow.rs` (existing) | New event `identity_preserving_revalidation`: allowed only when `direct_identifiers_erased && identity_verified && published && !anonymization_validated && !legacy_identity_exemption`. New rejection for the backfill reset event when identifiers are erased (§6.4). Existing invariants unchanged. |
| `stubs.rs` and generated stub file | Signatures for every new function and class. Regenerate the stub; do not hand-edit. |

### 5.1 State machines

Run: `planning_queued → planning → awaiting_decision → apply_queued →
applying → completed | completed_with_blocks | failed`; `cancelled` from any
non-terminal state before `applying`. Item: `planned → decided → applying →
applied | deferred | blocked | drifted | failed`; `deferred → applying` on the
next apply. Persisted state strings are produced only by the Rust
vocabulary (`runtime/state_vocabulary.rs` pattern); Python never writes a
literal state.

### 5.2 Memory-safety and robustness checks

- `cargo test`, `cargo clippy -- -D warnings` for the crate.
- Property-style unit tests for `classify_inventory_reference` over generated
  byte names (non-UTF-8, `..`, embedded NUL, overlong names).
- File-probe tests with tampered, truncated, wrong-key, plaintext, symbolic
  link, first-in-first-out (FIFO) and growing files.
- No `unsafe` in the new module; existing `unsafe` call sites are not touched.

## 6. Python boundary

### 6.1 Deletion guard fix (prerequisite, smallest change)

`additional_source_paths` in `endoreg_db/services/hub/cleanup.py` delegates
classification to the Rust `classify_inventory_reference`.
`UploadFileReference` gains `removed_at`. A row that is persisted as removed
and absent no longer blocks; a row whose file still exists under a canonical
root keeps blocking. Canonical media roots are **not** added to the allowed
roots. Replace the current test that asserts an absent removed row blocks
deletion with the two cases above.

### 6.2 Fact collector and executor

- `endoreg_db/services/media/recovery/facts.py`: builds the Pydantic
  `MediaRecoveryFactsPayload` (contract lives in lx-data-models,
  `lx_dtypes/models/contracts/`) from ORM rows; no decisions.
- `endoreg_db/services/media/recovery/executor.py`: one `match` over the Rust
  `RecoveryAction` enum, `assert_never` on the default branch. Each arm calls
  an existing guarded service:
  - `quarantine` → typed quarantine move in
    `endoreg_db.utils.filesystem.file_operations` with structured JSON logs;
  - `route_to_generation_cleanup` → `generation_cleanup` entry point;
  - `keep_and_retain` → `register_upload_job_file(..., role=RETAINED)`;
  - `queue_reprocessing_from_raw` → existing video reimport dispatch, plus the
    `recovery_notice` when Rust returned `hub_reimport_notice` (§4.2);
  - `delete_record` → guarded `VideoFile.delete()`, then removal of
    unreferenced pseudonymous patient and examination rows (§4.1);
  - `mark_lost` → `mark_video_integrity_lost` (non-erased records only);
  - `offer_identity_preserving_revalidation` → no mutation; sets the item to
    `applied` so the worklist exposes it (the reviewer acts in §6.3).
- Every applied action writes one audit-ledger entry
  (`action="media_recovery_<action>"`, run id, item id, plan digest, actor).
- Narrow `try` blocks around each service call; specific exception classes
  map to item state `failed` with an error code. No broad `except Exception`
  outside the Celery task boundary.

### 6.3 Identity-preserving revalidation

- New endpoint `POST media/videos/<id>/revalidation/` (reviewer role, center
  scoped). Body: `validation_comment`, `tags`, `no_more_names_confirmed`,
  `examination_date` only; direct identifiers are rejected by the serializer.
- Service `revalidate_erased_video` asks Rust for the
  `identity_preserving_revalidation` transition, then reuses
  `commit_validated_media_identity` and the state update without calling
  `update_video_text_metadata`. The erasure record and tombstone stay intact.
- `AnonymizationValidateView` maps the erasure guard's `ValueError` to HTTP
  409 with `error_code="erased_identity_requires_revalidation"` and narrows
  the broad exception handler in `_run_video_metadata_validation`.

### 6.4 Backfill reset guard (lx-annotate)

`lx_annotate/services/video_state_reconciliation.py::reset_video_for_backfill`
refuses with `missing=["erased_identity"]` when the Rust workflow rejects the
reset for erased records. The panel `VideoBackfillRepairPanel.vue` shows that
blocker and links to the recovery page.

## 7. API

All routes under `media/`, snake_case, center-scoped, typed request and
response models from lx-data-models.

| Method and route | Purpose |
| --- | --- |
| `POST media/recovery/runs/` | Start planning. Body: `video_ids` or `all_centers_in_scope`, `checks`. Returns 202 with the run. |
| `GET media/recovery/runs/` | List runs (state, counts, actor, timestamps). |
| `GET media/recovery/runs/<uuid>/` | Run detail: items, findings, evidence, allowed options, plan digest. |
| `POST media/recovery/runs/<uuid>/decisions/` | Per-item choice from the stored allowed options with the reviewed state version. Rejects extra fields and options not offered. |
| `POST media/recovery/runs/<uuid>/apply/` | Body: `plan_digest` and `state_version`. Returns 202; 409 if the run state, review version or digest does not match. |
| `POST media/recovery/runs/<uuid>/cancel/` | Cancel before apply. |
| `POST media/videos/<id>/revalidation/` | Identity-preserving revalidation (§6.3). |
| `GET media/videos/<id>/recovery-display-label/` | Authorized local basename for a deletion confirmation. The response is private and is kept out of plans and audit records. |
| `POST media/videos/<id>/recovery-notice/dismiss/` | Dismiss the reimport notice for the signed-in maintainer and audit the dismissal. |
| `GET media/storage/quarantine/` | List quarantined recovery files: quarantine entry identifier, originating video, finding class, size, quarantined at, actor. |
| `POST media/storage/quarantine/purge/` | Body: `entry_ids`. Manual purge through `file_operations`, with Rust re-verifying each file's identity against the quarantine receipt first; mismatches are refused per entry. |

Roles: new `maintenance:read` and `maintenance:write`, resolved through the
existing policy tables and `authz_select_needed_role`. Revalidation uses the
existing anonymization reviewer role. No route accepts a file path.

## 8. Frontend (lx-annotate)

User-facing text is German.

- **Administration ▸ Medienwiederherstellung** tab in `AdministrationPage.vue`.
  New `api/mediaRecoveryApi.ts`, `stores/mediaRecoveryStore.ts`, and
  components `MediaRecoveryRunList.vue`, `MediaRecoveryRunDetail.vue`,
  `MediaRecoveryFindingCard.vue`. Types come from the generated API types.
- **Flow**: start a check (scope: video identifiers or all) → poll the run →
  findings grouped by class with a German explanation and evidence (record
  identifiers, file role, size, short hash prefix, never names or paths of
  patients) → per-item radio choice limited to the options the backend
  returned → one confirmation dialog that lists, in German, the consequence
  codes of every chosen option (for example "Datensatz und alle Dateien
  werden endgültig gelöscht", "Die Kopie im Hub wird dadurch nicht
  gelöscht") → apply → receipts per item, with `deferred` items retryable.
  No second approver and no typed confirmation.
- **AnonymizationValidationComponent.vue**: reads a new `identity_state`
  field (`editable` or `erased_committed`). For `erased_committed` the
  identity fields are read-only with a banner, the first-name, last-name and
  date-of-birth checks do not apply, and approval posts to the revalidation
  endpoint. `applyApprovalErrorDetails` maps
  `erased_identity_requires_revalidation` to a German message.
- **VideoBackfillRepairPanel.vue**: shows the `erased_identity` blocker.

### 8.3 Quarantine purge in the Storage Monitor

`views/StorageMonitor.vue` gains a "Quarantäne" section next to the storage
inventory: a table of quarantined recovery files from
`GET media/storage/quarantine/`, multi-select, and "Endgültig löschen". It
reuses the existing confirmation dialog of that view, extended with the
count and total size of the selection. Each entry shows the original
filename of the video it belongs to. The application setting
`quarantine_purge_policy` decides between manual purge (default) and
automatic purge; automatic is allowed only when those original filenames are
displayed. The policy, preview and automatic task are specified in
[hub_transfer_storage_freeing.md](hub_transfer_storage_freeing.md).

### 8.4 Reprocessing notice in the overview

`AnonymizationOverviewRow.vue` shows a notice badge when the overview
payload carries `recovery_notice.kind == "hub_reimport"`: "Erneut
verarbeitet – war bereits validiert und an den Hub übertragen". The text
explains that the hub recognizes the reimport through patient matching.
`overviewPresentation.ts` holds the German text; the notice is dismissible
per user and stays in the audit ledger.
- Tests: Vitest for the store, each component and the validation branch;
  backend contract tests for the new routes.

## 9. Implementation order

Each step is independently shippable and verified before the next.

1. **Tracker**: add the criteria in [Feature tracking](#feature-tracking);
   acquire locks.
2. **Deletion guard** (§6.1) with Rust `classify_inventory_reference`; fixes
   the blocked deletion class immediately.
3. **Validation error mapping** (§6.3, view part only): 409 instead of 500.
4. **Rust workflow events** for revalidation and the reset refusal; the
   backfill reset guard in lx-annotate (§6.4).
5. **Revalidation endpoint and frontend branch** (§6.3, §8).
6. **Rust recovery module** (§5) with planner, probe and state machines.
7. **Run models, Celery task, executor, API** (§3, §6.2, §7).
8. **Administration recovery tab**, overview notice and Storage Monitor
   quarantine purge (§8).
9. **Migrate existing integrity checks** into the planner one class at a
   time; the management command becomes a wrapper.
10. **Runbook** section in
    [video_storage_normalization.md](video_storage_normalization.md) and
    glossary terms.

## 10. Maintainer decisions (2 December 2026)

1. Erased records get **no maintainer exception**. If they cannot be
   revalidated, they are deleted with all their data on click (§4.1) or
   reprocessed.
2. Reprocessing an erased record is allowed. The overview shows a notice
   only when the record was previously validated and sent to the hub (§4.2,
   §8.4).
3. **No four-eyes rule.** Clinical administrators decide alone and are
   informed about consequences in the frontend.
4. **Quarantine purge follows an application setting.** Manual from the
   Storage Monitor by default (§8.3). Automatic purge is allowed only when
   the original filenames of the affected videos are displayed (decision of
   2 December 2026, specified in
   [hub_transfer_storage_freeing.md](hub_transfer_storage_freeing.md)).

## 11. Verification

- Rust: `cargo test`, `cargo clippy -- -D warnings` in
  `rust/endoreg_rust_backend`.
- Python: `.devenv/state/venv/bin/pyright`, then focused pytest for
  `tests/services/test_video_owned_deletion.py`, new
  `tests/services/media/recovery/`, `tests/views/anonymization/`.
- Scenario tests, one per finding class, including: plan/apply digest drift,
  apply twice (idempotent), active lease defers, removed-absent row no longer
  blocks, existing orphan still blocks, erased record cannot pass the standard
  form and passes revalidation, legacy-exempt record cannot be revalidated,
  `delete_record` removes all record-owned rows and files but keeps shared
  pseudonyms, reprocessing a hub-transferred record sets the notice and links
  to the existing pseudonymous patient, a never-transferred record gets no
  notice, quarantine purge refuses a file whose identity changed.
- lx-annotate: Vitest for new components and the validation branch.
- `scripts/lint_structure.py`, `feature-tracking/tracker.py validate`.

## Feature tracking

Proposed criteria (to be added through `tracker.py`, not here):

- `upload_job_source_reaper_safety`: `removed_inventory_rows_do_not_block`,
  `canonical_root_orphan_classification`.
- `anonymization`: `identity_preserving_revalidation`,
  `erased_identity_reset_refused`, `validation_errors_typed`,
  `erased_record_full_deletion`, `hub_reimport_recovery_notice`.
- `storage_security`: `quarantine_purge_policy` (defined in
  [hub_transfer_storage_freeing.md](hub_transfer_storage_freeing.md)).
- `long_running_service_state_machines`: `media_recovery_run_state_machine`.
- `video_storage_normalization`: `maintainer_media_recovery_api`.

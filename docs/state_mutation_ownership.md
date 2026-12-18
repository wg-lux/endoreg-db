# State Mutation Ownership

Long-running workers, retries and operator actions can change the same database
row concurrently. A lifecycle field (a status or state) stays consistent only
if its writes are owned: each write happens under the row lock and passes a
transition check, ideally in one module. This document explains how the
project records and enforces that ownership. Scope and readiness evidence live
only in
[`feature-tracking/StateMachineConformance.yml`](../feature-tracking/StateMachineConformance.yml).

## The map and the check

[`quality/state_mutation_owners.yml`](../quality/state_mutation_owners.yml)
lists every module in `endoreg_db` that writes a field named `status`, `state`,
`*_status`, `*_state`, `failure_class` or a guarded video or report flag, together with the state machine it
belongs to and a reviewed writer kind.

[`scripts/check_state_mutation_owners.py`](../scripts/check_state_mutation_owners.py)
scans the package and fails when:

- a write is not listed (new writers need review),
- a listed write no longer exists (the map must stay exact),
- a field with a native single writer is written by any other module except
  that machine's model transition methods, or
- a native single writer's field is written outside the functions its entry
  names.

The checker also watches the explicit `AUTHORITY_FIELDS` inventory of leases,
attempts, fencing epochs, heartbeats, retries, terminal times and publication
references. Each authority entry names its decision or records the remaining
gap. A `save_only` entry permits persistence of listed fields through
`save(update_fields=...)`. Direct assignment, bulk writes and queryset
updates through such an entry still fail. Review unreviewed entries before
release.

The scan includes assignments, literal `setattr`, simple local aliases,
queryset updates including F expressions, bulk updates, training completion
helpers and literal SQL UPDATE assignments. It scans receivers like other
functions. Initial row creation is outside this check. Dynamic SQL, arbitrary
call graphs, dictionary mutations and branch-dependent aliases can evade it.
This regression guard cannot establish authorization. Keep row locking,
database time, ownership checks and conditional publication in the service.

## Writer kinds

| Kind | Meaning |
| --- | --- |
| `native_single_writer` | The only writer of the field. It locks the row and asks a native (Rust) transition table. |
| `native_validated` | Writes under the row lock after native transition validation. |
| `model_transition_method` | Model method called only by its owning locked lifecycle service. |
| `locked` | Writes under a row lock or a conditional update, with checks in Python only. |
| `state_relation` | Assigns a foreign key to a state row; no status value changes. |
| `result_record` | Status stored on a result, report, metric or exception object. |
| `unreviewed` | Direct write without a verified lock and native check. Listed so it cannot spread, not endorsed. |

The upload retry endpoint locks the job before checking center access and
retry eligibility. Operator acceleration changes the due time of an admitted
retry under that lock. The native retry decision still owns the attempt budget.

Video review persists validation through the metadata service. Report review
uses `mark_anonymized()`, which saves through the guarded media service.
Neither view should save a second copy of the media flag.

Current native single writers:

- Outbound hub transfers:
  [`outbound_transfer_state.py`](../endoreg_db/services/hub/outbound_transfer_state.py)
  ([state machine](hub_transfer_state_machine.md)).
- HTTP Live Streaming (HLS) artifacts:
  [`hls_artifact_state.py`](../endoreg_db/services/streaming/hls_artifact_state.py)
  ([transition table](video_hls_permissions_and_streaming.md#artifact-materialization)).
- Shared status writers and validation for the remaining tables:
  [`status_writers.py`](../endoreg_db/services/runtime/status_writers.py), backed
  by the Rust tables in
  [`status_transition.rs`](../rust/endoreg_rust_backend/src/runtime/status_transition.rs)
  (capability `status_transition_v2`).

## Database transactions and native decisions

The [native dispatcher](../rust/endoreg_rust_backend/src/runtime/status_transition.rs)
routes import, reporting, export, hub and training transitions to
[domain modules](../rust/endoreg_rust_backend/src/runtime/status_transition/).
Django holds the row lock through the save or includes the expected state and
ownership fence in a conditional update. A worker performs expensive work
outside that transaction and checks its claim again when publishing the result.

Two workflows store evidence across several columns.

- [Matching sessions](../rust/endoreg_rust_backend/src/patient_identity/session.rs)
  use the stored claim, source success, completion and consumption flags.
  Local workers must retain their original claim and request. Acceptance commits
  the signatures, consumption and any patient relationship together.
- [Media evidence](../rust/endoreg_rust_backend/src/media/evidence.rs) gates
  validation, frame extraction and video export approval. Frame initialization
  commits frame rows and video state together. A missing requested frame rolls
  back the batch. Clearing extraction evidence remains possible after failure.

## Native status tables

`decide_status_transition(machine, current, target)` returns apply or ignore,
and raises `ValueError` for unknown tokens or illegal transitions. An empty
`current` is an unsaved row. Each writer in `status_writers.py` requires an
atomic block, reads the persisted status under `SELECT ... FOR UPDATE`, asks
the table, and assigns the target when applied or the persisted value when
ignored, so a later save never writes back a stale status. Compare-and-set
writers (`update_frame_export_job_status`, `update_transfer_status`,
`mark_transfers_lost`) validate `expected -> target` natively and update only
rows still in `expected`; they refuse other lifecycle fields in their extra
arguments.

| Machine | Field | Final statuses | Notable rules |
| --- | --- | --- | --- |
| `upload_job` | `status` | `lost`, `cancelled` | Only a processing upload may complete. Cancellation intent prevents resumption. |
| `upload_job_lease_recovery` | `status` | — | Separate admission for reclaiming or interrupting expired execution. |
| `report_import_attempt` | `status` | none | A claim creates a new fenced attempt. Only an active attempt may succeed. |
| `report_import_lease_recovery` | `status` | — | Expired ownership permits reclaiming an active attempt. |
| `model_training_run` | `status` | `failed` | Dataset integrity loss invalidates a completed run. |
| `report_llm_inference_job` | `status` | `success`, `cancelled` | Redelivery restarts `failure`/`lost` as `running`; late failures after success are ignored. |
| `video_processing_history` | `status` | `success`, `failure`, `cancelled` | Late outcomes after a final status are ignored. |
| `quarantine_item` | `status` | none | Only `approved_for_deletion` items are deleted; a reappearing file returns to `pending_review`. |
| `frame_annotation_export_job` | `status` | `completed`, `failed`, `lost` | Completion requires a running claim. |
| `ai_dataset_export_artifact` | `status` | `failed` | A completed artifact whose file vanished becomes `failed`. |
| `dicom_export_job` | `status` | `imported`, `failed` | |
| `patient_examination_report` | `status` | none | `final -> draft` reopening is allowed by product decision. |
| `hub_inbound_transfer` | `transfer_status` | `inconsistent` | Only `applied` becomes `lost`; `claimed`/`retry_wait` are legacy statuses no writer sets. |
| `hub_inbound_case_resolution` | `case_resolution_status` | none | Never returns to `pending`. |
| `upload_job_source_cleanup` | `cleanup_status` | `completed` | `deleting` cannot be skipped; late skips after completion are ignored. |
| `hub_outbound_local_cleanup` | `local_cleanup_status` | `cleaned` | Cleaning starts only from `eligible`. |

Rust tests check every table for final statuses that never move, defined
re-application of every applied target, and reachability of every non-legacy
status from a new row.

## Import and clinical workflow

Video and report imports share the [import entry points](../endoreg_db/import_files/import_service.md).
For uploads, Rust owns the remaining preparation, publication and completion
stages and their checkpoint identity in
[`import_processing.rs`](../rust/endoreg_rust_backend/src/imports/processing_stack.rs).
Reimport completion adopts the published media identity and completes an existing stack in the same transaction as the upload status. The upload job and report attempt tables in [imports.rs](../rust/endoreg_rust_backend/src/runtime/status_transition/imports.rs) govern
execution ownership. Lease recovery permits a new processing claim from
pending, processing or retrying. A cancellation request can still be recorded
as interrupted when its owner expires.

The clinical workflow follows the media beyond import. Its [Rust reducer](../rust/endoreg_rust_backend/src/clinical_lifecycle/workflow.rs)
projects persisted media, identity and approval facts onto the privacy,
annotation and release tracks. It checks identity evidence before validation
and requires raw-source purge and validated annotations before export approval.
The Django [persistence service](../endoreg_db/services/clinical_lifecycle/persistence.py)
resolves the stored state against those facts, compares the read version on write,
and journals the accepted transition. The feature definition is
[MediaWorkflowStateMachine.yml](../feature-tracking/MediaWorkflowStateMachine.yml).

The [native media decisions](../rust/endoreg_rust_backend/src/media/decisions.rs)
evaluate validation eligibility, identifier erasure, video cleanup evidence and
hub transfer integrity. The [human validation workflow](human_validation_workflow.md)
describes where Django obtains evidence, locks records and applies those decisions,
including explicit dataset membership.

## Changing a writer

1. Prefer the existing writer of the machine. For a machine with a native
   single writer, call it; never assign the field directly.
2. If a new write is unavoidable, hold the row lock, validate the transition
   natively where a reducer exists, and add the entry with the honest kind.
3. When an `unreviewed` writer is migrated, change its kind in the same change.

## Guarded media flags

The scanner recognizes the validated mapping in `_apply_media_state` as the
writer of every field in `MEDIA_FLAGS`. All other literal flag writes require
review. Startup compares the video and report vocabularies with the Boolean
fields protected by their model guards. The service checks the whole change
before applying any field, including for in-memory preparation. A failed
generation can discard evidence. Reimport can explicitly clear the error and
start again. Validation and export still require their own evidence.

The ownership check is a regression guard. Runtime authorization comes from
the locked row, native decisions and one-use write permits.

## Limits

- The scan is syntactic. It cannot see writes through dynamic SQL, `**kwargs`
  expansion or dynamically built field names.
- A kind records a review decision. The check compares detected writes with the list.
  Reviewers re-check the kind when the listed code changes.
- Only `endoreg_db` is scanned. Consumers such as lx-annotate write through the
  same service functions but are not checked here.

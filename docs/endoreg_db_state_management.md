# endoreg_db — State Management

Architecture overview of the local source tree as of 2026-10-01. The relative
links point to the corresponding files; this overview describes neither
a pinned remote snapshot nor necessarily the installed package.
The binding scope and approvals are documented exclusively in
[ImportPipelineRobustness.yml](../feature-tracking/ImportPipelineRobustness.yml),
[LongRunningServiceStateMachines.yml](../feature-tracking/LongRunningServiceStateMachines.yml)
and [VideoStorageNormalization.yml](../feature-tracking/VideoStorageNormalization.yml).

```mermaid
mindmap
  root((State Management))
    Lifecycle and Jobs
      Native Transition Rules
      Acceptance, Retry, and Cancellation
    Execution Authority
      Shared Fence and Heartbeat
      Domain-Specific Owner and Fencing Token
      Source and Content Locks
    Results and Use
      Media Facts and Review
      Artifact Generation and Access
    Retention and Evidence
      Source Cleanup and Storage Placement
      Receipts, History, and Observability
```

The branches describe responsibilities, not an execution order.
`UploadJob.status = anonymized`, clinically confirmed anonymization, a
ready streaming artifact, and export approval are distinct statements.
A heartbeat demonstrates renewed execution authority, not processing progress.

## Shared Contract, Different Protection Scopes

[The lease reducer](../rust/endoreg_state/src/lease.rs) receives the difference
between expiry and database time in integer microseconds. Zero is expired.
A matching queue reservation can hand off once. Renewal and publication
require the live owner, token and attempt where present. Snapshot comparison
is restricted to operations such as cancellation and cleanup. The transaction
commit establishes ownership. The database update still checks its fence.

| Verdict | Locked row or comparison | Permitted action |
|---|---|---|
| Free | Empty owner with missing or expired deadline | Claim with the next fencing token. |
| Takeover | Existing owner with missing or expired deadline | Replace the owner and advance the token if domain recovery allows it. |
| Handoff | Live owner equals the supplied reservation | Replace the reservation with the worker and advance the token. |
| Busy | Live owner without a matching reservation | Leave unchanged. Retry with a fresh read after release or expiry. |
| Owned | Identical owner, token and attempt. Live checks also require a nonempty owner and positive remaining time. | A live check permits guarded renewal or publication. A snapshot match permits comparison for cancellation or cleanup only. |
| Stale | Identity differs or a required live check failed | Reject the write and stop using this claim. Reacquire before resuming work. |

Phase queries (`Missing`, `Expired`, `Live`) grant no write authority.
Reject invalid claims, including a live deadline without an owner and a
missing, negative or exhausted claim token. Never wrap the signed 64-bit token.

[lease.py](../endoreg_db/services/imports/lease.py) provides the database
clock and ownership adapters. The clock is Django `Now()`, which PostgreSQL
evaluates as `STATEMENT_TIMESTAMP()`. It is read in its own statement after
the row lock, so time spent waiting for the lock counts against the lease.
A renewal failure blocks publication through
the domain exception. Recognized database failures preserve the original
exception for recovery. The renewal worker uses its own autocommit connection
and closes only its own connections. Import adapters also require a committed
claim before starting. Warm shutdown leaves renewal running until task exit.
Training, transfer, frame export and exclusive video operations share this
worker. An artifact writer remains a barrier after expiry until released,
even though an expired token may never renew or authorize publication.
[ImportExecutionFence](../endoreg_db/services/imports/execution.py) bundles
the attempt identifier, synchronous validation, and a transactional mutation guard for
both formats. Direct video calls acquire an upload lease in the service wrapper;
transfer calls bring their transfer lease with them. The video-processing core
no longer provides an unprotected entry point. Long-running processing remains outside
the short-lived mutation locks; reimport preparation takes place only after lease acquisition.

| Mechanism | Protected Object | Domain Responsibility |
| --- | --- | --- |
| [UploadJobImportLease](../endoreg_db/services/hub/upload_job_import_lease.py) | An `UploadJob` | Reserved queue handoff, worker ownership, a new fencing token on takeover, cancellation, and exclusion of ongoing source cleanup. Direct and queued video imports pass the same execution fence. |
| [ReportImportFence](../endoreg_db/services/reports/import_fencing.py) | A report content hash | Import and reimport across all callers, including those without an `UploadJob`. `ReportImportService` acquires the lease itself; metadata and job callbacks run under the same content fence. |
| [TransferOperationFence](../endoreg_db/services/hub/transfers.py) | A `TransferJob` | Receive attempt, transfer owner, and fencing token. The adapter passes the same execution fence to video processing. |
| [File/Content Locks](../endoreg_db/import_files/context/file_lock.py) | Source path or content on the host, respectively | Advisory locks reduce duplicate work; they do not replace durable cluster ownership or success verification. |
| [MediaOperationLease](../endoreg_db/services/media/operation_gate.py) | Video and media operation | Coordinate playback and segment changes against transcoding, artifact publication, and cleanup. Separate conflict and expiry rules, particularly for `artifact_write`. |

The shared primitives do not determine status transitions or write
domain models. Acquisition, renewal, and completion remain short
transactions in the respective adapters. A synchronous guard does not replace
the background heartbeat; a heartbeat does not replace the atomic
ownership check when writing.

## Reports and Videos Side by Side

The two cores, [VideoImportService](../endoreg_db/import_files/video_import_service.py)
and [ReportImportService](../endoreg_db/import_files/report_import_service.py), follow
the same reading order: public entry point → `_timed_import_and_anonymize` →
`_import_and_anonymize` → the phases below. The public adapters under
`services/` retain their existing signatures.

| Shared Method | Report | Video |
| --- | --- | --- |
| `_create_import_context` | Validate the source and center; then convert TXT if necessary | Validate the source, center, and processor; bind the existing fence |
| `_process_import_pipeline` | Snapshot, source/content lock, and job source validation | Source/content lock and content hash |
| `_reuse_completed_import` | Reuse a verified report; finalize the job under the content fence | Ensure streaming is available; then perform permitted source cleanup |
| `_run_owned_import` | Acquire the content lease; prepare the record and retry | Use the existing lease; make the source available; prepare the record and retry |
| `_anonymize_and_finalize` | Anonymize text/PDF and publish the report together with the job | Validate the raw source; anonymize, normalize, and publish the video |

The following flows show report jobs and the normal raw-video upload.

```mermaid
flowchart TD
    input[Validate the source and accept the job] --> report[Report: PDF or TXT]
    input --> video[Video: UploadJob]
    report --> snapshot[Source lock, stable snapshot, content lock]
    snapshot --> content[Report content fence and heartbeat]
    content --> rwork[Fenced job start and metadata reset if needed]
    rwork --> rextract[Extraction and anonymization]
    rextract --> rcommit[Report publication and job success under the content fence]
    snapshot --> reuse[Verified duplicate]
    reuse --> rreuse[Job success on reuse under the content fence]
    video --> handoff[Direct acquisition or queue handoff of the upload lease]
    handoff --> vwork[Heartbeat and ImportExecutionFence]
    vwork --> vpublish[Processing, validated generation, required streaming]
    vpublish --> vcommit[Fenced UploadJob completion]
    rcommit --> retain[Source cleanup according to retention rules]
    rreuse --> retain
    vcommit --> release[Release the lease]
    release --> retain
    retain --> prediction[For videos: schedule optional prediction]
    rcommit -.-> review[Media facts and human review]
    vpublish -.-> review
```

Report-job integration uses a typed
[lifecycle callback contract](../endoreg_db/services/reports/import_lifecycle.py):
start/reset, success, and the attempt's own failure finalization run under the content fence.
Busy or stale attempts do not change the winning attempt's states.
Preliminary failures without valid content affect only the accepted job;
they do not delete report metadata. Direct report calls retain their
internal ownership even without job callbacks. Inline watchers and hub transfers
retain their own job adapters; the callback integration described here
applies to `services/jobs/report_llm_jobs.py`.

The file entry point in [ReportImportService](../endoreg_db/import_files/report_import_service.py)
currently accepts PDF and TXT; TXT is converted to
PDF losslessly and reproducibly. CSV, FHIR database exports, and structured LXDM reports are
additional domain-level report sources, but not additional file formats supported by this
entry point. They require their respective validated adapters. First,
the document content hash determines duplicates; then the sensitive
metadata identity determines patient linkage.

The video branch shows the normal raw-video upload. Pre-anonymized inputs
and transfers retain their own validation and provenance rules.
The [video service](../endoreg_db/import_files/video_import_service.py) also has
an explicitly unfenced compatibility entry point; this provides
no cluster-safety guarantee for its callers. Optional
segmentation is not a prerequisite for a successful import or for
otherwise permissible human review.

## State Axes and Detailed References

| Axis | Content and Boundaries | Reference |
| --- | --- | --- |
| Transition rules | Pure native reducer for `queued`, `claimed`, `running`, `retry_wait`, `succeeded`, `failed`, `cancelled`, and `lost`; shared claim/retry/recovery paths. Process states such as `starting`/`stopping` remain separate. Transition legality does not grant a lease. | [Lifecycle Service](../endoreg_db/services/runtime/lifecycle_state_machine.py), [Rust Reducer](../rust/endoreg_rust_backend/src/runtime/lifecycle_state.rs) |
| Durable jobs | `UploadJob` stores acceptance, source-/center-scoped content identity, idempotency, retry, and cancellation. A terminal state does not imply success. Report jobs reference their own processing job. | [Upload Adapter](../endoreg_db/services/hub/upload_job_state_machine.py), [Report Jobs](../endoreg_db/services/jobs/report_llm_jobs.py), [Monitoring](../endoreg_db/services/hub/import_monitoring.py) |
| Media and review | `VideoState` and `RawPdfState` store independent extraction, processing, anonymization, and review facts. `SensitiveMetaState` keeps name/date-of-birth verification separate. `AnonymizationState` is a derived display state, not execution authority. Frame/segment annotation and explicit export approval remain separate decisions. | [State Models](../endoreg_db/models/state/__init__.py), [Model Boundaries](model_layer_map_for_agents.md) |
| Publication and access | Exactly one authoritative anonymized generation; raw source, master, streaming, frames, and staging have different roles. `VideoHlsArtifact` distinguishes `queued`, `materializing`, `validated`, `ready`, `superseded`, and `failed`; the result is bound to its generation, hash, profile, and key. HTTP Live Streaming (HLS) remains protected by media leases. | [Video Runbook](video_storage_normalization.md), [Concurrency Contract](video_import_concurrency_contract.md), [Report Contract](report_import_concurrency_implementation.md) |
| Source cleanup | Retention policies: `preserve_source`, `delete_after_success`, `migration_managed`; separate cleanup states: `pending`, `eligible`, `deleting`, `completed`, `skipped`. A deletion receipt binds the source, identity, and import token. Import success alone does not permit arbitrary file deletion. | [Cleanup Service](../endoreg_db/services/hub/cleanup.py), [UploadJob](../endoreg_db/models/hub/upload_job.py) |
| Outbound hub transfer | Every `local_status`/`failure_class` change of an `OutboundHubTransferJob` is one Rust event applied under the row lock by a single Python writer; late or duplicate events are no-ops and completion is absorbing. | [Outbound Hub Transfer State Machine](hub_transfer_state_machine.md), [Rust Table](../rust/endoreg_rust_backend/src/hub/transfer_state.rs) |
| Hub storage | Capacity reservation, verified transfer evidence, canonical placement, and rotation have their own ledgers. Copying, verification, commit, and cleanup remain separate; replay must preserve placement and byte accounting. | [Rotation](../endoreg_db/services/hub/storage_rotation.py), [Transfer](../endoreg_db/services/hub/storage_transfer.py), [Hub Architecture](wiki/hub_ingest_current_state.md) |
| Observability | ProcessingHistory, AuditLedger, structured events, and monotonic runtime measurement provide evidence. Celery success does not automatically mean import success; task runtime does not measure broker waiting time. | [Timing](../endoreg_db/utils/workload_timing.py), [Celery Observability](../endoreg_db/celery_observability.py) |

The linked domain-specific contracts retain the details of encrypted storage,
source integrity, timelines, atomic publication, clinical review, and
fail-closed cleanup. These are not weakened by the shared lease
mechanism. Test and production evidence, including real
PostgreSQL concurrency, worker termination, broker loss, and package integration,
is documented in the feature YAML files linked above.

## Boundary to Host Infrastructure and Cluster Coordination

EndoReg DB owns durable application and compute-job state in PostgreSQL;
[production settings](../endoreg_db/config/settings/prod.py) refuse any other
engine. Host infrastructure (boot, LUKS unlocking, mounts, Nix activation,
maintenance mode) and cluster coordination (worker heartbeats, GPU capacity,
routing) belong to LuxNix components outside this repository. The rule for both
sides: a recovery mechanism must not depend on the component it recovers.

| State | Authority | Notes |
| --- | --- | --- |
| Training, import, report and transfer jobs, attempts, retries, artifacts, clinical data | EndoReg DB services over PostgreSQL | Claims use row locks, database time, fencing tokens and on-commit dispatch, for example [model_training_jobs.py](../endoreg_db/services/jobs/model_training_jobs.py). |
| Infrastructure recovery progress | LuxNix, outside EndoReg DB | EndoReg DB neither stores nor reads it. It must not live in this PostgreSQL instance while that instance depends on the storage being recovered. |
| Worker availability and capacity | LuxNix coordinator runtime | A cache for scheduling, never a source of job truth. |

Rules for external coordinators and infrastructure agents:

- **No direct table writes.** Django owns migrations and transition checks
  (see [state mutation ownership](state_mutation_ownership.md)). External
  components submit authenticated intents through a typed API; the owning
  service decides the transition. Today the training-run API
  (`settings/application/model_training/runs/`) only lists, creates and reads
  runs. Claim, heartbeat and completion run inside Celery workers that hold
  Django database access. An external claim or heartbeat endpoint is new
  contract work under
  [LongRunningServiceStateMachines.yml](../feature-tracking/LongRunningServiceStateMachines.yml).
- **A missing node heartbeat does not release a job.** Only lease expiry, measured
  in database time, followed by service reconciliation marks an attempt `lost`
  and decides retry (`_mark_lost_model_training_runs`). A coordinator may stop
  routing to a node; it must not mark its jobs failed or retried.
- **Native code here is not an infrastructure daemon.** `endoreg_rust_backend`
  is an in-process PyO3 extension with pure reducers and never writes to the
  database (see [Rust backend](rust_backend.md)). Keep LuxNix infrastructure Rust
  in its own repository and process.
- **`endoreg_atomic_stage` is not a journal.** The
  [hub intake gateway](hub_intake_gateway.md) uses it as a temporary handoff
  stage: it syncs content and the parent directory and publishes without
  replacement, but `StageDirectory::open` deletes every published `hub-*` file at
  startup and dropping a `StagedFile` deletes it too. Infrastructure journals
  belong to LuxNix (`lx_administration/storage`, contract in LuxNix
  `docs/infrastructure-state-boundary.md`) and may reuse the technique, not the
  crate.
- **Keep sensitive data out of infrastructure state.** An infrastructure journal
  that must be readable before the encrypted mount is unlocked holds no patient
  data, media, sensitive metadata, master keys or job payloads. Store operation
  identifiers, phases and receipts only. GPU capacity for idle retraining is
  observed at admission time (`collect_gpu_state`) and is not replaced by a
  coordinator snapshot.

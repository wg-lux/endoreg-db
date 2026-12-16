# Video Storage Normalization

This document is the operational and architecture runbook for the
[`video_storage_normalization`](../feature-tracking/VideoStorageNormalization.yml)
feature. The feature definition in YAML Ain't Markup Language (YAML) format is
the only authoritative source for implementation and approval status.

## Bounded media delivery under ASGI

The shared protected-media response keeps synchronous storage readers incremental
under the Asynchronous Server Gateway Interface (ASGI). It advances one block
per consumer request on Django's thread-sensitive executor instead of letting
Django collect the complete stream into a list. Web Server Gateway Interface
(WSGI) iteration, byte ranges, encrypted-reader authentication, and download
leases retain their existing behavior. Remote report materializations use the
same response and close their context after consumption.

Disconnect cancellation waits for the single in-flight read before closing its
iterator; repeated cancellation cannot close a generator while it is executing.
A blocked kernel read still needs to return before cleanup can finish. Reader
errors propagate. No plaintext cache, key change or relaxed integrity check is
introduced. Regression evidence belongs to `browser_video_annotation_downloads`
in the feature definition linked above. Deploy a backend wheel containing this
response before claiming that LX-Annotate's installed runtime has this fix.

## Recover missing frame timestamps

`backfill_video_timelines --apply` decodes missing presentation timestamps from
the current processed video, or retained raw media when no processed video is
published. It does not probe an original merely to recover processed coordinates.
Identity is inherited from import, without rehashing media or comparing legacy
frame counts during this timestamp-only recovery. The decoded sequence determines
the current frame count; unannotated, unextracted rows are reconciled atomically,
preserving existing primary keys in the retained range. Saved annotations or
extracted images require explicit timestamp remapping if frame numbers would change.
Authenticated decryption, existing coordinates and publication locking remain
enforced. Processed timestamps are recorded as processed evidence;
they do not establish original frame ancestry or original timestamp history.

Recovery also fills missing seconds or integer presentation timestamps and restores
missing source evidence when every existing coordinate agrees with decoded media.
Conflicts roll back the entire recovery. Missing annotated-frame ordinals may be
added only when an existing complete canonical generation receipt proves their
positions; existing frame identities and annotation boundaries remain unchanged.
Training reads use the same recovery service before checking exact coordinates.

Synchronous recovery uses a distinct read lease during capture and holds the
publication row lock until commit. It releases only its own lease; failures roll
back its creation. Existing playback leases are neither renewed nor removed.
Exclusive writers and pending storage-cleanup authorization still block recovery.

For a legacy video whose saved frame and annotation ordinals are independently
confirmed to belong to its current processed generation, an operator may preview
bounded recovery with `backfill_video_timelines --video-id ID
--confirm-processed-ordinals --operator NAME`. Repeat `--video-id` for each reviewed
video; add `--apply` only after reviewing the preview. This opt-in path verifies
the processed content hash, decodes its presentation timestamps, requires the
stored frame count to match, and checks every existing frame coordinate and saved
segment boundary. It adds absent frame ordinals and fills null coordinates without
deleting or renumbering frames or changing annotations. Preview rolls back its
temporary database lease and publishes no timeline. Apply records captured current
generation evidence and an operator audit event; it does not invent prior history,
original recording ancestry, or provenance approval. The ordinary migration and
automatic backfill behavior remains unchanged and rejects ambiguous annotation
reconciliation. Missing media, mismatched counts, conflicting coordinates and
out-of-range annotations require separate investigation, not frame-rate estimates.

Single and bulk segment validation clamp a submitted end beyond the canonical
terminal boundary to the last persisted frame presentation timestamp. Valid ends,
including the terminal exclusive boundary, remain unchanged. Starts are never
clamped; empty or reversed ranges fail. This does not bulk-edit stored segments,
repair missing media, or infer coordinates from nominal frame rate.

### Explicit two-second annotation recovery

Automatic processed-media backfill still fills missing timestamps without moving
existing annotations. Batch classification also schedules processed videos that
only have old constant-frame-rate estimates, until decoded timestamps are stored.
For legacy conflicting coordinates, an operator may instead
confirm that saved frame ordinals belong to the current processed generation:

```sh
python manage.py backfill_video_timelines --video-id ID \
  --confirm-processed-ordinals --operator NAME --remap-annotations
```

This previews inside a rolled-back transaction. Inspect the structured
`processed_annotation_recovery_plan` event and repeat with `--apply` to commit.
The operation verifies the processed content hash and decoded presentation
timestamps, requires complete unchanged frame ordinals and a matching frame count,
and accepts at most **two seconds per corrected frame or annotation boundary**.
This is an explicit legacy recovery allowance, not a relaxed encoder or receiver
validation threshold. It does not manufacture raw ancestry or electrical alignment.

Frame-based segment and image labels retain their existing frame identities.
Seconds-based annotations follow the unambiguous nearest legacy boundary to the
same confirmed processed ordinal. Ambiguous ties, collapsed intervals, missing
legacy time evidence, authoritative-history conflicts, larger corrections and
active processing fail atomically. Labels and annotation rows are retained.
Changed coordinates invalidate segment review, outside-segment cleanup and export
readiness through the normal state helper; human anonymization approval remains.
Typed before/after segment mappings are retained in canonical history. Review the
annotations and complete cleanup/export validation again before transfer.

Video discovery returns `segments: null`, `timeline_error` and `status: failed`
when a video's clinical timeline cannot be resolved, keeping other videos
available. A healthy row has `timeline_error: null`. Missing canonical media
must be restored at its published generation before timestamps can be recovered;
retained raw media cannot replace a missing published processed generation.
Discovery does not mark persistent integrity state or change annotations. Run
the documented integrity reconciliation to assess missing media separately.

## Recover usable media with unresolved frame mapping

Sender provenance always starts at the recording's `raw_video_hash`. A history
containing only a later processed transformation cannot redefine that identity;
the resolver composes the complete recorded ancestry or refuses the export.
Electrical synchronization anchors use that same original recording identity.
Exclusive writers and invalid ancestry are checked before hashing media. After
clinical approval and current content-hash verification, the sender reuses the
typed timestamp proof bound to those exact bytes instead of decoding them again.
The receiver still decodes the received processed generation and compares its
complete presentation timestamps before acceptance. This change does not invent
missing ancestry or release abandoned writer barriers. Scope and evidence belong
to `recording_bound_export_preflight` in `feature-tracking/HubTransfer.yml`.

Use **Frame-Herkunft reparieren** in Hub Export or **Video für Transfer reparieren**
on the video examination page. Every authenticated user assigned to the video's
center can preview this single-record operation; administrator privileges are not
required. Stop playback if an active media lease blocks the operation.

1. Enter recording start and end only when acquisition records establish them.
   The browser sends timezone-qualified timestamps. Leave unknown times empty;
   file creation dates and average frame rate are not acquisition evidence.
2. Choose **Reparatur prüfen**. The backend authenticates encrypted media, verifies
   its current content hash and captures its actual presentation timestamps (PTS).
   It preserves original PTS and their rational time base from existing canonical
   history or from a retained original whose hash matches the recording identity.
3. Choose **Ungeklärte Frame-Zuordnung speichern** to explicitly replace the active
   missing/unresolved mapping status for this media generation. This writes an
   audited `video_provenance_recovery` receipt into endoreg-db's `VideoFile.meta`.
   It does not fabricate frame indices, delete immutable transformation receipts,
   alter the video, mark reviews complete or queue a transfer.
4. Complete the normal anonymization, segment-cleanup, integrity and export gates,
   then retry the existing transfer. Missing historical frame mapping alone no
   longer blocks transfer after acknowledgment. Outside-frame rebuild failures
   still need a successful rebuild; saving this receipt does not blacken frames.

The receipt stores `mapping_status=unresolved`, `electrical_matching_eligible=false`,
the recording identity, current processed content hash, complete processed PTS,
optional original PTS, and optional recording start/end timestamps. The first and
last PTS are frame presentation boundaries, not substitutes for wall-clock recording
start/end or proof of which original frame produced an output frame. Missing
original evidence remains null. A verified current mapping cannot be overwritten.
Content mismatch, lost integrity and concurrent processing block recovery.

Recovery returns HTTP 409 with a stable `code` and an explanatory `error`:
`active_media_operation` means an operation lease prevents mutation,
`active_processing` means a pending or running processing job must finish, and
`recovery_precondition_failed` requires resolving the reported integrity or
provenance condition. The video page pauses its own playback before an explicit
recovery request; other viewers and background work can still block it. Recovery
never clears leases or automatically retries.

Recording times use the shared `RecordingTimeRange` contract from `lx-dtypes`
0.5.3 or newer and are checked before media reads, including combinations with
previously recorded times. Identical acknowledgments revalidate the media but
leave the existing audit receipt and modification timestamp unchanged; changed
evidence creates a new audit entry. Publish the shared dependency before the
backend release and regenerate dependency locks through normal resolution.

A rebuild that refuses publication must preserve preexisting frame files, rows
and extraction state: blackening owns its staged video, not those frame caches.
An uncommitted cleanup receipt can be retired without deleting media only when
the current master matches its source identity and authenticated hash, and the
recorded replacement is absent and unreferenced. Unknown or surviving replacement
artifacts remain blockers; a dry run retains the receipt. Do not clear a live
receipt merely because a job failed or a retry interval elapsed.

The sender carries this explicit receipt instead of a verified frame-lineage bundle.
The hub validates its media identities and checks the received file's actual
processed timeline before accepting it. Electrical-data matching rejects an
unresolved receipt even when start/end times are known: independent clocks also
need acquisition anchors and an established frame mapping. Later verified evidence
can supersede the recovery receipt through the verified-provenance path.

Deploy matching lx-dtypes, endoreg-db and LX-Annotate packages on sender and hub
before enabling this workflow. Older strict receivers reject the new receipt;
there is no silent compatibility fallback. No database migration is needed: the
existing JSON metadata boundary validates the new shared typed receipt.

## Canonical runtime paths and filenames

Outside-frame blackening retries an output-bitrate validation failure at most
twice before failing and cleaning its staged output. Each retry reads the same
scoped, decrypted original and reapplies the reviewed blackening intervals;
rejected lossy output is never used as the next input. The measured overshoot
reduces the encoder's target and maximum bitrate with safety headroom, while the
storage profile's acceptance limits stay unchanged. Every candidate still passes
the full storage, timeline, hash and publication checks. Other validation failures
do not trigger this retry. Exhaustion preserves the existing encrypted master and
removes scoped plaintext. Structured `outside_blackening_bitrate_retry` events
record the video identifier, attempt number, measured bitrate and next cap.

Blackening uses timestamp passthrough without a fixed frame-rate cap. Native
variable presentation timestamps remain authoritative; bitrate adaptation does
not request cadence conversion. Complete canonical
source/output timestamp sequences continue to be retained in provenance. HLS
playlist boundaries are anchored to the source container origin and checked in
relative time, allowing container offsets without masking frame timeline drift.
The separate explicit resampling proof derives its constant cadence from
`profile.annotation_max_fps`; it does not impose uniform cadence on native media.

Telemetry alignment requires a shared clock origin and an explicit maximum join
distance before nearest-timestamp matching can be enabled. A frame-count tolerance
alone cannot identify where a frame was dropped or safely relocate an annotation.

### Out-of-band frame provenance and independent recording clocks

The authoritative scope and evidence remain in
[`VideoStorageNormalization.yml`](../feature-tracking/VideoStorageNormalization.yml)
and [`HubTransfer.yml`](../feature-tracking/HubTransfer.yml). Out-of-band means the
frame mapping is stored separately from encoded pixels, in the database.

`VideoFrameProvenance` retains immutable, typed transformation receipts. Each
receipt contains the complete source/output presentation timestamp sequences,
rational time bases, plaintext content hashes, and a source-frame-index array
whose position is the output presentation-frame index. The shared contract lives
in `lx_dtypes.models.contracts.video_provenance`. Apply migration
`0092_video_frame_provenance` before running updated encoding workers. Site and Hub
must deploy the matching shared contract and application changes together.

Dependency versions come from `pyproject.toml` and `uv.lock`; the current source
requires `lx-dtypes>=0.5.3` and pins `lx-anonymizer[gpu]==1.1.1`. Synchronize the
project environment before verification and check the installed execution-hook
interface. A sibling checkout used by static analysis does not establish that
the installed worker package provides those hooks. Use the coordinated release
procedure below for deployment.

Before each FFmpeg transcode attempt, ffprobe captures source coordinates. FFmpeg
`stats_enc_pre` records the actual decoder frame index carried to the encoder,
including frame drops and repetitions introduced by resampling. After encoding,
every row is checked against decoded output coordinates and source coordinates.
Packet order is not presentation order: encoder input statistics avoid confusion
from bidirectionally predicted frames. Explicit decoder/container clock-origin
offsets are retained as rational values and must be constant across the complete
sequence. They never select a source frame. Unsupported or incomplete encoder
provenance fails the operation; there is no nearest-timestamp ancestry fallback.

The shared transcode runner covers normalization, masking, blackening, storage
transcoding, and compatibility MP4 output. HLS records a derivative receipt bound
to its canonical source and playlist content identity, after existing segment and
timeline validation. HLS remains a derivative, not a canonical generation. The
OpenCV detector compatibility path records the frame indices actually read and
written and rejects incomplete decoding. Temporary encoder statistics use an
owned private directory inside the protected runtime storage boundary and are
removed after success or failure. Receipts are evidence of encoding ancestry,
not evidence of clinical approval or current publication.

The host's `create_frame_cleaner` factory returns the ordinary `lx-anonymizer`
`FrameCleaner`, configured with attempt-local `VideoExecutionHooks`. Initial import,
processor-region correction, detector masking, and frame removal execute the
library's existing implementations. The hooks route encoding through the host
runner and observe actual decoder indices immediately after each frame is written.
The host validates complete input/output sequences before persisting a receipt;
decoder or finalization failure never commits a receipt. The compute library does
not gain database or publication ownership. With provenance hooks, empty
frame-removal requests fail explicitly and full-image masks encode an identity
filter instead of taking an unobserved stream-copy path. Deploy the matching
`lx-anonymizer` hook interface with this host factory; an older package cannot
provide this integration.

Hub exports carry either the strict `video_frame_provenance` bundle or the
explicit `video_provenance_recovery` receipt in transfer provenance. They require approved processed media and verified content identity;
arbitrary video metadata, filenames, keys, and raw media are not included.
Transformations compose from the recording hash to the transferred processed
hash. A missing or ambiguous historical chain requires explicit unresolved-provenance
recovery before export; old source indices are never reconstructed from similar
timestamps. Without that operator acknowledgment export remains blocked. The receiver preserves the bundle
in validated database metadata, binds both endpoint hashes, and checks its final
timeline against the received processed media before accepting processing success.
Existing transfers without a bundle remain readable but cannot provide electrical
alignment. Native transport authentication and encryption requirements still apply.

Ledger `PVideoSegment` exports and dataset segment exports use the same exact
coordinate contract as hub transfers. Each exported segment carries the processed
content hash, rational time base, and integer presentation timestamps for its
first and last included frames; the stored end frame remains exclusive. Verified
ancestry also supplies the original recording's frame indices and timestamps.
An acknowledged unresolved receipt exports an explicit unresolved status with no
original-frame coordinates. Missing, stale, ambiguous, or out-of-range provenance
fails the export rather than omitting segments. Dataset exports retain only their
selected segments and continue to exclude sensitive metadata. Ancestry is resolved
and composed once per video's segment batch; metadata export does not read or
export raw media. Deploy the matching `lx-dtypes` ledger contract before using
these exporters, as part of the coordinated wire-contract rollout.

An independent electrical device needs synchronization evidence **during
recording**. Video presentation timestamps alone do not identify its clock offset.
The recording integration must retain:

| Evidence | Purpose |
| --- | --- |
| Opaque recording-session and clock-epoch identifiers | Prevent joining different sessions or a clock that reset |
| Native integer timestamps and rational time bases | Preserve units and precision without average-frame-rate conversion |
| At least two paired observations of shared events | Establish clock offset and relative rate; repeated events bound changing drift |
| A conservative measured uncertainty bound | Cover event measurement and drift between synchronization anchors |

A shared hardware event or measured clock correlation supplies paired anchors.
After finalizing the recording content hash, its acquisition integration calls
`record_video_synchronization`; this service validates and stores the supplied
anchors, but does not acquire them from hardware. Device-specific recording hooks
are required before a real electrical recording can be aligned. No anchor,
shared clock, or uncertainty bound is invented from a video file.

On the Hub, `map_video_to_electrical_samples` accepts an `ElectricalTimestampSeries`
with explicit device units and identity, plus a rational maximum error in seconds.
It follows actual frame ancestry, interpolates only between recorded anchors,
and returns electrical sample indices in output-video frame order. It rejects
clock/session/unit mismatches, clock resets, extrapolation, ties, uncertainty that
could change the chosen sample, and matches exceeding the error budget. It does
not change clinical annotation coordinates or interpolate measurement values.

Size reduction, default transcoding, ROI masking and compatibility derivatives use
the same native-timestamp arguments: `-copyts`, `-fps_mode passthrough` and
`-enc_time_base demux`. These retain the container origin and encoder timestamp
precision. HLS also uses the demuxer time base; its container origin is checked
through the relative-timeline gate described above. Automatic timestamp repair is
disabled when `-copyts` is requested, so invalid timestamps fail instead of being
regenerated. Existing storage limits still apply.

Before canonical publication, complete decoded source/output PTS sequences prove
exact frame counts. Raw normalization retains the strict half-output-tick rounding
limit. Processed publication allows origin changes and bounded timestamp corrections:
relative drift cannot exceed one local source frame interval or the profile duration
tolerance, plus half an output tick. Container FPS metadata alone does not reject
a processed candidate with valid decoded proof; codec, bitrate and storage limits
still apply. Native encoding never requests a new frame cadence.

Processed publication atomically maps segment boundaries to the nearest processed
PTS (ties choose the earlier boundary), updates active frame timestamps, and binds
`source_timeline` to the processed content hash. Frame identities and image
annotations remain intact. Both frame-based and seconds-based segment mappings
are recorded with their previous and new coordinates in canonical history.
Terminal boundaries use container origin plus duration. Raw PTS history remains
available independently for external telemetry alignment; missing legacy history
is not reconstructed from nominal FPS. No additional human review is required.
Dropped/added frames, collapsed segments, excessive drift, concurrent coordinate
changes, or mappings extending outside-frame blackening coverage fail processing
and retain the existing master and coordinates.
Explicit pre-annotation FPS resampling alone opts out of this
equivalence check and retains its existing coordinate-reset preconditions.

Directory transcoding now preserves timestamps by default (`target_fps: null` in
its JSON summary), rather than deriving a rate cap from `VIDEO_DEFAULT_FPS`.
Intake accepts every valid positive source frame rate; the annotation target is
not a source-admission or native-output compliance ceiling. The mover must not
quarantine media based on FPS. Codec, integrity and timestamp-equivalence checks
remain mandatory.
Its Python API still accepts an explicit `target_fps` for intentional rate changes;
that mode must not be used to replace annotated media. Ordinary storage-pressure
transcoding probes the actual source timeline and complete decoded PTS instead of
reconstructing temporal equivalence from stored average FPS metadata.

`LX_RUNTIME_ROOT` is the single runtime root. Application code resolves the
topology at use time through `endoreg_db.utils.paths.get_runtime_paths()`.
Packaged seed resources under `endoreg_db.data` are independent of this root.
Media FileField names are relative to `<runtime_root>/storage`; the Django
storage adapter and local streaming resolvers use that same boundary.

The central filename policy is `canonical_media_name()` in
`endoreg_db/utils/storage/files.py`. Videos and Portable Document Format (PDF)
reports use `<media_hash>.<extension>`, with a lowercase extension. A published
video generation can use `<media_hash>.<generation>.<extension>`. Processed report
imports also publish immutable `<source_hash>.<generation>.pdf` files: the stored
reference, plaintext digest, state, and success history commit together after
parser and stored-content validation. Previous PDF files and candidates whose
commit outcome is uncertain remain available for reference-aware reconciliation;
import does not delete them. Staging cleanup runs only after the outer database
commit and its failure does not revoke committed success. Video generation
publication, leases, and previous-master retention remain unchanged. Raw videos,
processed videos, raw reports, and processed reports retain distinct directories:
`sensitive_videos`, `processed_videos_final`, `sensitive_reports`, and
`processed_reports_final`. Streamable copies remain derivatives, not masters.

Run `migrate_media_storage --json` to inspect legacy paths and filenames. The
command discovers persisted basenames, hash names, known processed-name variants,
and suffixed names in canonical and older runtime-root directories. It refuses
ambiguous content. It verifies destination bytes before publishing the database
reference; an occupied destination is reused only when its decrypted content
matches. Existing immutable generation paths remain valid references. Sources
are preserved unless the existing explicit deletion policy permits their removal.
Ordinary report reads do not search import folders or guess replacement files.

## Import reservation and delivery recovery

### Media worker startup

Workers consuming the configured pipeline, FFmpeg media, or report large language
model (LLM) inference queues require `--pool=prefork --max-tasks-per-child=1`.
Concurrency remains configurable. Celery retains each job's soft and hard time
limits and replaces the task process after each job. Do not substitute solo or
threads: those pools do not preserve these execution and recycling guarantees.
The Devenv tasks select these options; external worker definitions must also do so.

The installed `lx-anonymizer` must expose model process isolation contract version
2. Startup rejects older dependencies before consuming deliveries. Optical
character recognition (OCR) model execution uses a subprocess supervisor rather
than Python multiprocessing inside the daemon task process. The supervisor observes
parent liveness independently of model output and kills and reaps its descendants,
including children that start separate sessions. The caller enforces model-block
deadlines through bounded supervisor disposal.
Celery's whole-task deadlines still cover processing and finalization; model-block
deadlines do not replace them. Late acknowledgements, worker-loss redelivery and
import lease fencing remain unchanged.

The service manager must retain control-group containment (`KillMode=control-group`
or an equivalent reviewed policy) as the outer boundary when the supervisor itself
is killed. Do not configure descendant escape from that service boundary. Verify
this in the evaluated target service, together with encrypted staging, before
activating a candidate. A package capability check is not proof of host storage
protection or a completed clinical import.

For pipeline and FFmpeg consumers, the same startup hook requires both bare
`ffmpeg` and `ffprobe` to resolve on the inherited `PATH` and execute `-version`
within ten seconds each. Nix-store discovery or application-specific overrides
alone do not satisfy this contract: anonymizer consumers also use bare tool names.
Before deployment or media backfill, run
`python manage.py check --deploy --tag media` in the actual service environment.
An interactive shell's successful check does not establish worker availability.
Provision both tools in the worker service and restart through the deployment
workflow. These checks do not retry failed imports or mutate media.

### Coordinated worker releases

The intended release order is `lx-anonymizer 1.0.8`, `endoreg-db 1.5.5`, then
`lx-annotate 1.5.4`. Publish and validate the dependency releases before selecting
application version `1.5.4` through the ordinary LuxNix package configuration.
Application and backend metadata pin their compatible dependencies; do not inject
local wheels into the NixOS generation or force-install dependency overrides.

Nix supplies native tools and libraries: `ffmpeg-headless` provides both `ffmpeg`
and `ffprobe`, while the configured Tesseract package supplies OCR binaries and
language data. The application services and wheel wrapper use the same native
closure and inherited executable `PATH`. Python package dependency resolution
remains separate from this system-tool provisioning.

Local wheel hashes and isolated test evidence are retained in
[`media_worker_release.yml`](../feature-tracking/reports/media_worker_release.yml).
That record includes an earlier repaired-Decord experiment and injected candidate
build; those are verification artifacts, not the selected deployment recipe.
Decord's original wheel advertises a Python-independent ABI in its filename but
has inconsistent internal wheel tags. Both `pip check` and `uv pip check` reject
the original wheel on Python 3.12, although decoding succeeds. A corrected
dependency release remains required; do not substitute a patched dependency in
production. The pinned Nixpkgs has no existing Decord package.
Validate the normal release dependency graph before promotion, and verify protected
plaintext staging separately before activating clinical processing.

Source and content-hash import locks use the existing process-owned operating
system advisory-lock wrapper. Lock files are persistent and must not be unlinked
or reclaimed by age: waiters and owners must use the same file identity. Process
termination releases ownership. Deployment must stop all legacy import workers
before starting workers with this lock implementation; legacy existence-based
locks and advisory locks must not run concurrently. Database leases and fencing
remain authoritative for durable workflow mutations.

TXT report conversion snapshots the input before reading, retains the original
TXT even on failure, paginates the complete escaped text, and checks extracted
text and word boundaries against the source after normalizing whitespace. Content
that cannot be preserved fails explicitly. This conversion no longer uses the
legacy single-page renderer. Scope and verification evidence are recorded in
[`ImportPipelineRobustness.yml`](../feature-tracking/ImportPipelineRobustness.yml),
criterion `lossless_report_and_owned_import_locks`.

Queued imports reserve a database lease with owner `queued-task:<Celery task ID>`.
The first delivery atomically claims that reservation as `execution-<UUID>`, using
a fresh universally unique identifier (UUID), and
increments its fencing epoch. A second delivery, including the same Celery task
identifier, cannot acquire that live execution lease. Only the heartbeat renews
an execution lease. Completion is checked under the same row lock as acquisition.
Celery retries a busy delivery at the configured lease heartbeat interval, bounded
between 10 and 60 seconds, without incrementing the upload's processing retry
counter. After worker loss, the delivery can reclaim an expired lease; the old
fencing epoch can no longer publish. A completed upload returns success idempotently.
Legacy unnamespaced task owners are potentially active execution owners and are
never treated as queued reservations. Recovery must wait for expiry or follow the
explicit operator recovery contract.

When an upload requests automatic prediction, its model version is pinned in
upload provenance before dispatch. The existing processing history binds that
upload to its raw and processed content hashes and effective prediction options.
Redelivery reuses the same pending task identifier, accepts the same running
operation, or reuses its successful result; changed generations or options fail
explicitly. Manual prediction requests remain separate operations. These records
provide identity evidence, not another import state machine.

Required automatic prediction uses `VIDEO_TEMPORAL_INFERENCE_JOB_MODE=celery`
(the default) or `inline`. Inline execution must actually succeed; a Celery
handoff must be accepted before upload completion and source cleanup. Broker
errors retain the pending intent and source for retry. `thread` is rejected before
reservation because process-local execution cannot provide a durable handoff;
manual thread execution remains available. The explicit watcher inline fallback
runs the existing fenced video import worker directly, but does not override this
prediction policy. Historical completed uploads without this prediction intent
are not automatically replayed by this contract.

Raw-source import success still requires raw and processed HTTP Live Streaming
(HLS) artifacts to be ready. Verified reuse of a received processed Hub generation
follows the separate receipt-bound rule below. An import can claim queued HLS work inline under the
existing artifact row lock, replacing its attempt key so a delayed delivery is
fenced. It never displaces an active encoder. While joining active work it polls
only database ownership and status, retains the import heartbeat, checks its
execution guard, and fails if the configured encoding wait timeout expires.
Waiting does not repeatedly hash or decrypt the source, and a join does not
repeatedly force regeneration. Existing Celery task runtime limits still apply
to the whole import; this coordination does not extend those limits.

## Database recovery and version mismatches

The upload cancellation API requires the cancellation contracts shipped in
`lx-dtypes` 0.3.3. Keep the installed dependency aligned with `pyproject.toml`
and `uv.lock` before running the application or collecting tests. An older
installed package can fail while importing the overview routes even when
Pyright succeeds using the sibling `lx-data-models` source checkout. Verify
runtime imports with the project virtual environment, without a source-path
override; static source checks alone do not verify the installed contract.

Video import and HLS Celery deliveries retry database connection failures,
missing-table/column errors, and a PostgreSQL NOT NULL violation for a column
absent from the installed model. Retry delays grow from 60 seconds to a maximum
of 15 minutes, with no retry-count limit. Driver error text is not placed in
Celery retry payloads because it can contain protected row values. An ordinary
NOT NULL violation for a known model field or an unknown programming error is
not classified as a recoverable version mismatch.

Imports retain their source, lease, and processing retry budget during these
failures. Redelivery must wait for the old lease to expire and acquire a fresh
fencing epoch. HLS retains encrypted staged and published output when database
commit status is uncertain. Redelivery reuses READY output, resumes VALIDATED
publication, or waits for the existing MATERIALIZING attempt to become stale.
It does not mark an uncertain commit failed or delete its potentially committed
output. Existing source identity, encryption, validation, and ownership checks
remain mandatory.

Backfill reservation exceptions produce a redacted per-artifact failure and
allow the remaining batch to run; any failure still makes the command exit
nonzero. A subsequent invocation re-evaluates readiness and reservations. The
command itself does not install a scheduler: automatic redispatch requires the
deployment's recurring backfill invocation, and Celery retries require an
operational broker and worker. A database schema newer than the installed
runtime requires deployment of a compatible release; retries do not repair the
schema, downgrade it, or manufacture encoding-profile defaults. These changes
must be present in the deployed worker to protect its deliveries.

## Plaintext materialization boundary

Materialization creates a complete, temporary decrypted working file on entry to
`ensure_local_file()` or `materialized_plaintext_field_file()`. The former reuses
an existing protected plaintext source when appropriate; it does not delete that
source on exit. Copies are created only when needed by a path-based consumer.
Callers include report processing and integrity validation, video correction,
reimport, post-validation blackening, transcoding, dimension backfill, explicit
frame exports, and model-weight loading. Normal byte-range playback and the
single-frame decoder do not need a complete plaintext copy. Video serialization
returns persisted duration, including an unknown value, without decrypting media.

Temporary copies stay under the protected transcoding root and are created
exclusively with private permissions. Each writer owns an independent temporary
name; creation failure does not authorize deletion of an existing file. Context
exit removes owned copies on success or exception, and deletion failures propagate.
Required path-based processing still needs plaintext access during execution.
SAP ZIP imports also extract into an owned private directory under this boundary,
reject unsafe archive paths and symbolic links, and remove the workspace on exit.

`safe_unlink_file()` removes only the named directory entry, without opening or
overwriting linked targets. It does not promise physical erasure: solid-state
drives, copy-on-write filesystems, snapshots, and backups can retain prior bytes.
The backing storage and its copies must remain encrypted. Likewise, abrupt process
termination can prevent context-manager cleanup; unknown leftovers require the
ownership-based reconciliation described below, not indiscriminate deletion by
filename or age.

Sources: [Python temporary-file lifecycle](https://docs.python.org/3/library/tempfile.html),
[OWASP temporary-file creation](https://community.owasp.org/vulnerabilities/Insecure_Temporary_File),
[GNU erasure limitations](https://www.gnu.org/s/coreutils/manual/html_node/shred-invocation.html).
Security requirements and verification evidence belong to
[`StorageSecurity.yml`](../feature-tracking/StorageSecurity.yml).

## Terms and Abbreviations

Online encryption-key and identity-salt rotation is governed by
`feature-tracking/Anonymization.yml`, criterion `online_secret_rotation`.
The operational procedure is in [Online secret rotation](secret_rotation.md). Rotation preserves
the plaintext video bytes and timeline; it is not a storage-normalization or
frame-rate conversion. Compatible readers must be deployed before key activation.
Active media leases defer ciphertext replacement. HTTP Live Streaming generations
use the existing validated generation-publication workflow with fresh content keys.

- **Keyring:** an explicit private manifest containing one active secret-file
  reference and bounded retiring references used during a reviewed rotation.
- **Data encryption key:** a fresh per-file key wrapped by the local master key;
  recovery from master-key compromise replaces the data key and ciphertext too.

- **Joint Photographic Experts Group (JPEG):** the encoded image format used
  for in-memory annotation responses and explicit frame exports.
- **Portable Network Graphics (PNG):** the lossless image format used in memory
  when decoded pixels must be preserved for frame validation or text recognition.
- **Red, green and blue (RGB):** the decoded pixel channel order exposed by the
  shared lossless frame reader; it is distinct from OpenCV's default channel order.
- **Container start time:** the earliest presentation time across all streams
  of a media container, as reported by ffprobe `format=start_time`. FFmpeg
  offsets every input seek by this value; it is not the video stream origin.
- **Decode index:** the zero-based position of a frame in decoder output order
  (FFmpeg `select` variable `n`). It equals the persisted frame number only for
  the generation that was decoded; it is not derived from a frame rate.
- **MP4 track timescale:** the number of ticks per second stored for an MP4
  track. It must equal the source time-base denominator for recorded
  presentation timestamps to survive transcoding unchanged.
- **MPEG-4 Part 14 (MP4):** the Moving Picture Experts Group container format
  used for canonical and compatibility video files.
- **HTTP Live Streaming (HLS):** the playlist-and-segment streaming format used
  for raw and processed playback.
- **Hypertext Transfer Protocol (HTTP):** the request protocol used for local
  byte-range access and authenticated media delivery.
- **frames per second (FPS):** the frame-rate measure used by the source,
  normalized master, and annotation workflow.
- **presentation timestamp (PTS):** the persisted display time that defines
  clinical frame and segment identity.
- **variable frame rate (VFR):** video whose frame intervals are not constant.
- **constant frame rate (CFR):** video whose frames follow a constant interval.
- **JavaScript Object Notation (JSON):** the structured output and log format.
- **identifier (ID):** a stable reference to a video or migration batch.
- **Recovery plan digest:** a fingerprint of a recovery item’s reviewed evidence
  and options. A worker checks it again under lock before applying a decision.
- **Quarantine receipt:** the recorded identity of an artifact held in protected
  storage for an explicit purge decision.
- **bits per second (BPS):** the bitrate unit used in the corresponding
  configuration-variable suffix.
- **millisecond (ms):** one thousandth of a second.
- **mebibyte (MiB)** and **gibibyte (GiB):** binary storage units of 1,048,576
  bytes and 1,073,741,824 bytes respectively.
- **H.264:** the Advanced Video Coding compression standard used by the
  production profile.
- **YUV 4:2:0 planar (YUV420P):** a pixel format with one luma plane and two
  chroma planes sampled at 4:2:0.
- **Advanced Encryption Standard in Galois/Counter Mode (AES-GCM):** the
  authenticated-encryption algorithm used by the chunked protected-media
  storage format.
- **Python Global Interpreter Lock (GIL):** the interpreter lock released by
  native Rust file input/output and AES-GCM work so independent encrypted
  range readers can progress concurrently.
- **NVIDIA Encoder (NVENC):** the dedicated NVIDIA hardware video encoder used
  only by the explicitly selected HLS hardware profile.
- **graphics processing unit (GPU):** the isolated hardware device exposed to
  the dedicated HLS worker.
- **constant quality (CQ):** the NVENC quality target used with bounded
  variable-bitrate rate control; it is not the libx264 Constant Rate Factor.

Names such as `pts_v1`, configuration-variable suffixes, command options, and
profile identifiers are literal implementation names. Their meaning is
described where they are introduced.

## Artifact Contract

Only canonical raw and canonical processed videos are **generations**. HTTP Live
Streaming (HLS) exists solely for optimized streaming of a canonical source
generation. Existing HLS fields or older text using “generation” identify the
source binding or an atomic derivative build, never an independent canonical
video generation. Rebuilding HLS does not create a canonical generation.

Canonical transformations retain both complete decoded presentation timestamp
sequences in `VideoFile.meta.canonical_timeline_history`, with exact integer
ticks, rational time bases, and plaintext content hashes. Each entry identifies
the published role (`raw` or `processed`). Sequence positions are zero-based
frame indices within that specific source or output; resampling can change their
counts and does not imply a one-to-one correspondence. History survives later
canonical replacements and source-file cleanup. Existing clinical frame and
segment coordinates remain governed by `pts_v1`. Legacy entries without this
evidence remain explicitly incomplete; original timestamps cannot be reconstructed
from nominal frame rates. HLS rebuilds do not append canonical timestamp history.

| Role                         | Creation                                                   | Retention                                                                        | Deletion condition                                                                                                                                              |
| ---------------------------- | ---------------------------------------------------------- | -------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Canonical unprocessed MP4    | Import or reimport                                         | Until human anonymization validation and complete approval of every gate         | Only when the normalized master, matching processed HLS, `pts_v1`, segment references, and clinical profile approval are complete, and a blackened video exists |
| Canonical anonymized MP4     | Import, reimport, or reanonymization                       | Permanent; exactly one published generation                                      | The previous generation may be deleted only after atomic publication and integrity verification of the new generation and when no media lease is active         |
| Raw HLS                      | Successful import or reimport                              | Reproducible cache until raw-media release                                       | Together with the raw master, subject to the same cleanup gates and only when no media lease is active                                                          |
| Processed HLS                | Successful import, reimport, or reanonymization            | Reproducible cache; only the current, actively referenced generation is retained | A superseded generation may be deleted after atomic publication of the new generation, reference reconciliation, and expiry of every lease                      |
| Legacy streamable MP4        | Historical compatibility output; no new copies are created | Retained until verified retirement                                               | Through a recorded cleanup receipt after canonical processed HLS is ready and references and leases permit deletion                                             |
| Extracted frame              | Explicit export requiring image files                      | Export-scoped; annotation, inference, and local training decode in memory        | Only through the responsible frame or case lifecycle, never as a side effect of this migration command                                                          |
| Temporary transcode artifact | Normalization inside the protected transcoding directory   | Only for the duration of one attempt                                             | Through the `finally` path after success or failure; it is never marked as a valid master                                                                       |
| Quarantine artifact          | Explicit fail-closed exception process                     | Until documented review                                                          | Only after separate quarantine approval; never through an automatic production fallback                                                                         |

HLS eviction is generation- and reference-based, not time-based. An old
generation may be removed only after the new generation has been published
completely and atomically, the database and filesystem agree, and no playback
or segment-update lease is active. Unknown references block eviction.

HLS is the playback copy. Storage-pressure transcoding only replaces the
processed master with a smaller verified generation and rebuilds processed HLS.
It does not create another full-video playback copy. A normal raw import keeps
one raw master, one processed master, and raw and processed HLS generations after
cleanup. Repeated transcoding must not add permanent generations to that set.

## Production Profile

The `clinical_h264_bounded_v1` profile preserves source resolution and the
source timeline. It uses H.264 High Profile, YUV420P, full-range color,
Faststart, and frames-per-second passthrough. Its default limits are:

- maximum video bitrate: 12,000,000 bits per second;
- maximum total size budget: 1,600,000 bytes per video second plus 4 MiB fixed
  container overhead;
- maximum source and output resolution: 4096 × 2160 pixels;
- no source or native-output FPS ceiling; the separate explicit annotation
  workflow can resample videos above 50 FPS to exactly 50 FPS;
- no resolution reduction until a clinically approved frame-quality benchmark
  exists;
- identical frame count; raw normalization checks rational FPS, while processed
  publication uses complete decoded timestamp proof as described below;
- maximum duration drift: 100 ms or one source frame when that frame is longer.

The limits are configurable through
`ENDOREG_VIDEO_STORAGE_MAX_BIT_RATE_BPS`,
`ENDOREG_VIDEO_STORAGE_MAX_BYTES_PER_SECOND`,
`ENDOREG_VIDEO_STORAGE_FIXED_OVERHEAD_BYTES`,
`ENDOREG_VIDEO_STORAGE_MAX_WIDTH`, `ENDOREG_VIDEO_STORAGE_MAX_HEIGHT`, and
`ENDOREG_VIDEO_STORAGE_ANNOTATION_MAX_FPS`. Invalid or non-positive values fail
loudly instead of falling back. Media outside the profile is rejected. Release
then requires either a new versioned profile or an explicit quarantine review.
Stream copy, upsampling, and unbounded source-quality encoding are prohibited.

`ENDOREG_VIDEO_STORAGE_MAX_SOURCE_FPS` and the serialized `max_source_fps`
profile field are deprecated compatibility settings. They remain readable but
do not restrict source or native-output frame rates.

HLS encoding has a separate versioned encoder-profile selector,
`ENDOREG_HLS_ENCODING_PROFILE`. The default
`clinical_h264_libx264_crf_v1` profile preserves the existing libx264 Constant
Rate Factor 18 output. `clinical_h264_nvenc_cq_v1` uses `h264_nvenc`, preset
`p6`, variable-bitrate rate control, constant-quality value 18, zero nominal
bitrate, and the same maximum bitrate and buffer limits. It is valid only in a
dedicated worker that exposes exactly one GPU through `CUDA_VISIBLE_DEVICES`
and systemd device controls. The application addresses that isolated device as
logical GPU zero and performs a one-frame encoder preflight before staging any
HLS publication. Missing or inaccessible NVENC support fails closed; it never
falls back to CPU.

The selected encoder-profile name is persisted on the HLS artifact. The
declarative profile is the default for new attempts, not a playback readiness
condition. Existing queued work and redelivery retain the persisted supported
profile during a rolling deployment, including synchronous claims of queued
work. Valid READY artifacts remain playable and are reused across default
changes. An explicit forced reservation selects the new default for a new HLS
attempt without changing the canonical master. Unknown profiles fail closed;
source hash, generation, attempt key, and publication checks remain mandatory.

## Transcoding Steps and Idempotency

All storage transcoding entry points use `clinical_h264_bounded_v1` as their
shared compliance contract:

1. Import probes the incoming video before canonical raw storage. A compliant
   source is copied atomically into attempt-scoped protected staging without
   re-encoding. A non-compliant source is transcoded there, probed again, and
   published only after codec, pixel format, dimensions, frame rate, duration,
   frame count, bitrate, byte budget, and timeline checks pass.
2. Reimport and reanonymization probe the fresh anonymized candidate against
   the validated raw-source timeline. A compliant candidate is retained
   unchanged. A non-compliant candidate is transcoded into an attempt-scoped
   sibling and atomically replaces the candidate only after the same complete
   gate passes.
3. HLS materialization decrypts the selected raw or processed source only into
   its attempt-scoped directory inside the protected transcoding boundary. The
   source dimensions, frame rate, and timeline metadata must satisfy the shared
   source-admission checks. A single HLS encoding pass produces H.264 High
   Profile, YUV420P, full-range color, bounded bitrate, and source-timeline
   frame-rate passthrough directly from that unchanged staged source. There is
   no intermediate normalized MP4 encode. Source codec, pixel format, bitrate,
   and byte size may require conversion; the final HLS output must satisfy all
   storage-profile limits. Unsupported dimensions, frame rate, or timeline
   metadata fail closed rather than invoking resize or resampling. Before atomic
   publication, a temporary local playlist resolves the encrypted segments
   with the attempt key and probes the complete result again for codec, pixel
   format, dimensions, frame rate, duration, frame count, bitrate, byte budget,
   and timeline equivalence. The complete relative presentation-timestamp
   sequence must match the original staged source within the shared time-base
   resolution. Every positive, contiguous `EXTINF` boundary must resolve to an
   output presentation timestamp within one frame duration, and the playlist
   segment count and total duration must match the staged files and probed
   timeline. The validation playlist is removed immediately.
   A complete current HLS generation is returned idempotently without starting
   FFmpeg.

This removes an encoding pass and its temporary MP4 only when HLS previously
needed intermediate normalization. Already compliant sources previously skipped
that encode. Canonical raw and anonymized master normalization remains mandatory
at import boundaries, and HLS remains a separate encrypted derivative. This
change does not establish a single shared encode for canonical masters and HLS,
change encoder settings, or authorize clinical-quality approval or deployment.

Local imports, including completed duplicates, require raw and processed HLS.
Received processed-only videos follow the receipt-bound rule above. Correction
and reimport check processed HLS after updating the source. Only
`materialized` and `already_ready` satisfy the readiness check.

The authenticated playlist boundary retains its idempotent demand fallback for
legacy, evicted, or reconciled records whose HLS is unexpectedly absent. While
that bounded worker task is queued or materializing, the endpoint returns a
private, non-cacheable `202 Accepted` response with `Retry-After`; broker
failure returns `503 Service Unavailable`. It never performs synchronous
transcoding in the web process.

Legacy HLS rows without a persisted source-content SHA-256 identity are not
served as READY. Playlist lookup treats them as stale and uses the same bounded
demand fallback to reserve an identity-bound replacement. Direct key and segment
lookups reject the legacy generation. The schema migration deliberately does not
decrypt and hash the full production corpus. Enabled LuxNix hosts can dispatch
automatic raw and processed replacement work, while the demand fallback covers
requests arriving before replacement. Inspect the per-kind audit and outcome
counts from `materialize_video_hls --json`. A queued task still needs worker
verification and publication before playback.

HLS provenance adoption is unsupported. Incompatible artifacts must be
regenerated through `materialize_video_hls`; the previous published derivative
is retained until its validated replacement is published and leases permit
cleanup. Stale queued attempts are failed, never restored as READY artifacts.

Celery Beat schedules `endoreg_db.recover_stale_hls_dispatches` every five
minutes on the maintenance queue. Each run considers the oldest 25 queued
reservations past the shared stale deadline (the configured FFmpeg transcode
timeout plus 60 seconds). A queue backlog can also exceed this deadline.
Recovery skips locked rows and rechecks ownership, status and age under lock.
It fails the old reservation, commits a fresh attempt with the same source
identity, encoding profile and priority, then publishes to the media queue.
Late deliveries of the old attempt cannot claim the replacement. The worker
verifies the source again. This sweep leaves materializing and validated
attempts to their existing worker recovery paths.

Health retains the historical `failed` count. Of these failures,
`repair_attempted` counts those followed by another attempt for the same
video and artifact kind. The server check uses `unresolved_failed`. Only a
later READY row with a recorded source hash clears a failure. An older
playable copy cannot hide a failed rebuild.

Check both Beat and maintenance worker availability if queued work stays
overdue. A broker rejection records `dispatch_failed`. After restoring the
broker, rerun `materialize_video_hls --video-id <id> --artifact-kind <kind>
--apply` for that source. A dispatcher crash before publication instead leaves
a queued row discoverable on a future sweep.

`VideoFile.hls_artifacts` is the typed relation for all source-bound derivatives
and attempts. `get_ready_hls_artifact(video=video, artifact_kind=...)` resolves
the current playable derivative; `key_id=...` resolves its exact playback key
through the same service. Delete a kind through
`delete_video_hls_artifacts(video, artifact_kind=...)`, which locks the video,
checks media activity and removes owned files before deleting related rows.
Direct relation deletion only deletes database rows and is not a media cleanup
operation. No second pointer or independent HLS generation is persisted.

Playlist admission, materialization, and reconciliation check the playlist and
every referenced segment. Subsequent key and segment requests check the current
source identity, encoder profile, generation, playlist, and segment directory
without enumerating unrelated segments while holding the video row lock. Each
segment request also resolves and checks its requested file inside the protected
directory. Missing requested files fail closed immediately; missing sibling files
are detected on their own request or the next complete readiness check. These
checks do not use a readiness cache.

Playlist, key, and segment lookups defer the video's potentially large timeline
metadata instead of loading it repeatedly for playback. Cross-center access
checks still load integrity metadata when required. Lease admission locks the
same video row using only its primary key; all conflict checks and lease renewals
remain mandatory. This keeps ordinary streaming requests independent of the size
of stored timestamp arrays without caching authorization or readiness decisions.

Repeated source-content checks reuse a fully computed plaintext Secure Hash
Algorithm, 256-bit (SHA-256) digest within the current process only. The bounded
cache holds at most 128 encrypted-file generations. Each entry belongs to the
same key-owning encrypted storage instance and local file path, device, inode,
size, mode, and nanosecond modification/change timestamps. Metadata is checked
before and after both hashing and reuse. Same-name replacement, in-place writes
(including restored modification times), missing files, and changes during
verification invalidate reuse or fail loudly. Concurrent checks of the same
source share verification; the cache and its locks are reset after process fork.

This optimization relies on the approved local filesystem reporting reliable
inode and change-time metadata. Other storage backends retain full hashing.
Restarted processes and distinct storage/key instances must verify again; no
cached digest is persisted or transmitted. Legacy database hashes alone never
authorize reuse. Playback, reservation, worker startup, and publication use the
same source verification. Artifact generation, encoder profile, media leases,
and output checks remain independent mandatory gates. The encrypted reader's
layout cache also includes device, inode, and change time so a replaced source
cannot inherit stale decryption metadata.

Authorized playlist, key, and segment requests perform this source verification
once before taking the video row lock, and only for a READY derivative with a
persisted source identity on a storage backend that supports digest reuse.
The locked lookup still rechecks the complete source identity and reuses that
digest under the same file-generation checks. Concurrent playback requests for
one video therefore do not wait on the row lock while a single request
decrypts and hashes the full source. If the source changes between the two
checks, the locked check verifies again. Pre-lock failures are logged and left
to the locked lookup to report; they never authorize playback.

The separate `annotation_fps_resample_v1` workflow is the only storage workflow
that intentionally changes a video above 50 frames per second to exactly 50
frames per second. Import, reimport, storage normalization, and HLS
materialization do not use that limit as an implicit fallback.

Watcher handoff and transcoding durations are fail-closed configuration
boundaries. `WATCHER_POLL_INTERVAL_SECONDS` must be a positive finite number,
`WATCHER_STABLE_AFTER_SECONDS` must be a non-negative finite number, and
`FFMPEG_TRANSCODE_TIMEOUT_SECONDS` must be a positive integer. Invalid values
stop startup or the first responsible workflow instead of being silently
clamped. The handoff service observes the complete configured stability window;
it does not shorten a ten-second operator setting to an internal test-oriented
cap. A zero stability window remains available for explicit test and already
atomic handoff callers, while production watcher profiles use a positive
window. The effective readiness deadline is never shorter than the stability
window plus one polling interval.

Watcher readiness events and propagated handoff errors never include the raw
source path or filename. They use the shared structured-logging reference with
a SHA-256 path digest and a non-identifying suffix, alongside size, modification
time, and workflow-stage fields required for diagnosis. Operators correlate
repeated events by digest; enabling verbose logging must not reveal intake
directory topology or patient-derived filenames.

## Timeline and Frame-Quality Gate

Clinical frame/time conversion requires a persisted
`VideoFile.meta.source_timeline`. A stored, probed or default frame rate alone
does not establish constant frame rate, timeline origin or generation identity.
When all frame timestamps are absent, coordinate mapping automatically captures
the active canonical video's decoded timestamps and persists them with
its content hash and rational time base. The publication row lock serializes
concurrent requests. Existing frame identities and segment boundaries are retained;
partial coordinates, changed content and mismatched frame counts fail closed.
This one-time recovery uses protected temporary materialization for the complete
probe; subsequent reads use persisted coordinates. It does not reconstruct
transformation ancestry or grant provenance/export approval.
Retained raw media is captured first, and its original timeline is stored separately
from the processed timeline used for annotation. If raw media is unavailable,
processed coordinates remain usable without fabricating an original timeline.
Shared probing prefers original timestamp fields and uses the decoder's validated
best-effort timestamps when those fields are absent, including callers using the
legacy `require_original_pts` keyword. Missing original fields alone never reject
a video. The `video_original_timestamps_recovered` event records this fallback;
invalid or wholly undecodable coordinates still fail validation.
Missing source-timeline evidence with existing coordinates still blocks mapping; rational
constant-frame-rate conversion remains available only through an explicit
persisted timeline contract.

During import, the source timeline is persisted in
`VideoFile.meta.source_timeline` with presentation-timestamp timeline version
`pts_v1`. For variable-frame-rate media, `Frame.timestamp` contains
presentation timestamps read by ffprobe; calculating timestamps as
`frame / fps` is prohibited for variable frame rate. For constant-frame-rate
media, the rational frames-per-second mapping is persisted. Before an existing
master is replaced, segment start and end positions are resolved from these
persisted coordinates and stored with the source and output probes in
`VideoFile.meta.storage_normalization`.

Variable frame rate is allowed only when source and output time bases are
available. Canonical output validation captures complete decoded coordinates
before evaluating temporal equivalence, once for both raw and processed media.
Raw normalization accepts differing nominal or average container rates only when
the complete decoded presentation timestamps agree; frame counts, terminal
duration, dimensions and storage limits remain mandatory. Metadata-only callers
retain strict rate checks. Processed publication may accept differing container rate metadata only
with complete decoded timestamp proof under the bounded correction gate in
[Canonical runtime paths and filenames](#canonical-runtime-paths-and-filenames).
Frame-count changes, excessive timeline drift, or resolution changes prevent
ordinary canonical replacement. Resolution remains unchanged so that high-quality frames can be
extracted at persisted segment timestamps. Any later resolution reduction first
requires a versioned benchmark with representative clinical videos and reviewer
approval.

The annotation contract for videos above 50 frames per second is separate.
Before the first segment row exists, the `annotation_fps_resample_v1` profile
creates a constant-frame-rate master at 50 frames per second, updates the frame
rate, duration, frame count, and frame timestamps, and stores
source/output provenance in `VideoFile.meta.fps_normalization`. Existing
segments or extracted frames block this coordinate-changing operation.

Playlist, key, and segment requests renew a stream lease. Transcoding, HLS
regeneration, and cleanup are deferred in a resumable state while a stream or
segment-update lease is active.

### On-Demand Single-Frame Decode

Frame files are export artifacts. Both frame image routes use the same decoder;
the legacy `/stream/` route accepts only processed media. Ordinary annotation
selects processed media by default, including the historical `auto` option.
Explicit raw decoding remains restricted to authorized anonymization review.
Requests renew the existing playback lease before resolving the current source.
Post-validation verifies the rebuilt video without creating a JPEG cache. Local
training uses the existing processed-frame stream provider. The retired `cache`
inference option and frame-cache extraction/repair entry points fail explicitly;
operators must select streaming or invoke an explicit export. Existing frame
identities, timestamps, and legacy files are preserved.

Canonical single-frame readers share exact integer presentation-timestamp
selection for JPEG and lossless PNG output. Selected processed frame rows are
validated against their generation's ordinal, integer timestamp and rational
time base before decoding; rounded persisted seconds use the shared microsecond
serialization tolerance. Post-validation and text recognition consume lossless
RGB pixels. Clinical inference uses the central annotation-artifact selector
and rechecks its generation under the publication lock before writing segments.

Single-frame annotation requests must not materialize the complete encrypted
video as a temporary plaintext file. The backend resolves the requested frame
through the authoritative persisted presentation timestamp and gives FFmpeg a
short-lived, seekable Hypertext Transfer Protocol (HTTP) byte-range input bound
exclusively to the local loopback interface. A cryptographically random path
limits that input to the requesting FFmpeg process lifetime.

FFmpeg remains responsible for Moving Picture Experts Group container seeking:
it reads the container metadata and requests the byte ranges needed to seek to
the preceding keyframe and decode through the target presentation timestamp.
The backend decrypts only the encrypted chunks intersecting those requested
ranges. It does not construct an invalid standalone slice beginning at a media
packet offset, and it does not persist a second frame-to-timestamp mapping.

Storage without local plaintext access or authenticated random-access
decryption fails loudly. The master key remains inside the storage backend and
is never included in the loopback address, process arguments, or response
payload. Reimport, normalization, and reanonymization therefore continue to use
the published artifact generation and the existing `pts_v1` coordinate
contract without introducing another independently versioned seek index.

Application-served encrypted byte ranges use one open file handle from layout
inspection through the last response chunk. An atomic pathname replacement
therefore cannot mix bytes from different generations in a single response.
Independent requests use separate handles. Python reads and yields bounded
chunks, and Rust authenticates ciphertext records outside the Python Global
Interpreter Lock (GIL). For version two files, the terminal record must
authenticate before any range bytes are yielded. A missing native reader or a
key, authentication, geometry, or length failure stops delivery.

The reader yields blocks directly from each authenticated record. A full input
read is used as returned by the storage handle, and short reads are assembled
only when needed. The loopback server closes its range iterator when the decoder
disconnects. Loopback and Django report responses share native byte-response
planning and retain their existing handling of an empty Range header.

### Annotated Frame Export

The lx-annotate export panel calls `POST media/videos/export-annotated/` with
the `pts_dataset_v1` profile. Scope, contract, and readiness evidence are
tracked in `feature-tracking/VideoStorageNormalization.yml`, criterion
`frame_materialization_boundary`. Rows carry the persisted presentation
timestamp, stream time base, and processed-artifact hash. Images are decoded
from the processed generation and named by frame primary key.

Browser-supplied `output_dir` and `output_path` must be relative and are
resolved beneath `get_runtime_paths().frame_annotation_export`
(`storage/frame_annotation_exports`). Absolute paths, `..` components, and
symbolic links leaving that root are rejected with HTTP 400.

Persisted presentation timestamps are absolute stream ticks, whereas FFmpeg
interprets an input `-ss` relative to the container start time. Sparse
extraction therefore probes the container start time, seeks to the keyframe
before `timestamp × time_base − container_start` without an accurate-seek trim,
and lets the exact `select=eq(pts,N)` filter choose the frame. An unavailable
container start time fails the export instead of guessing.

Each `pts_dataset_v1` export writes `export_manifest.json` beside the annotation
file. Per video it records the exported file name, processed hash, stream time
base, recording start and end, and `recording_timestamp_identity`:
`identical_ticks` (exported ticks are the recorded ticks and can be matched to
external clocks such as electrical measurements unchanged), `identical_instants`
(equal rational times in the stated time base), `changed` (an earlier transcode
re-timed frames; the ticks match the exported video but not the original
recording clock) or `unverified` (no decoder ancestry). Re-timed media is
reported, not rejected.
Per segment it records the inclusive first and last frame with their persisted
presentation timestamps, which are the same values as in the annotation rows;
the export fails if a row lies outside its segment boundaries.

Exported video files keep their import name unless it contains the patient's
first or last name (compared ignoring case, accents, umlaut transliteration and
separators). Such names are replaced at anonymization validation by the
recording start (`YYYY-MM-DD_HH-MM-SS.mp4`); without a recording time the raw
video hash is used. The decision is stored in `VideoFile.meta["export_file_name"]`.

### Recording Time

Masking removes all container metadata. Import therefore reads the raw
container creation time once and stores it as `VideoFile.meta["recording_time"]`
(start, end derived from the raw duration, and the recording hash). Missing
times and unset device clocks before 1990 leave no record; malformed values are
logged and never block import.

### Presentation Timestamp Identity During Transcoding

Every canonical transcode with timestamp passthrough (`-copyts` and
`-fps_mode passthrough`) to MP4 pins the MP4 track timescale to the source time
base. Without this, the MP4 muxer rescales time bases coarser than 1/10000
(for example 1/1000 or QuickTime 1/600) and renumbers every tick. After
encoding, each output frame is compared with the tick of the source frame it
was decoded from under an identical time base.

The comparison is a hard verification only when the source is a published
processed generation whose timestamps are already stored as the video's frame
coordinates (`processed_video_hash` and `meta.source_timeline.content_hash`
both equal the source content hash). Such an attempt fails with
`PresentationTimestampChangedError` and nothing is published. Import and
anonymization transcode media whose processed timestamps are not stored yet:
a change, or a time base that cannot be expressed as an MP4 timescale, never
fails the import. It is logged as `transcode_presentation_timestamps_changed`
or `transcode_track_timescale_unrepresentable`, recorded in the provenance
receipt, and the frame rows are remapped to the new generation as before. The
explicit `annotation_fps_resample_v1` workflow (`-fpsmax`) is outside this
guarantee.

The pinned `lx-anonymizer` 1.1.1 frame-drop filters preserve decoded video and
audio timestamps without a host filter rewrite. Retained frames keep their
recorded timestamps and removed spans remain as time gaps of unchanged total
duration. The host execution hook still enforces the timestamp arguments and
records decoder ancestry; real encoding-path tests verify the library boundary.

## Inventory and Migration

### Playback Backfill Order

`materialize_video_hls` selects videos with a processed-file reference first.
Within that group, confirmed anonymization or created/validated segment
annotations give priority; remaining processed videos follow, then raw-only
videos. Each group uses ascending video identifiers, and this ordering applies
before `--limit`. These state flags influence scheduling only; existing source,
generation, lease, and encoding validation remains authoritative.

With the default `--artifact-kind both`, all selected processed artifacts are
handled before any selected raw artifact. Dry runs, synchronous `--inline`
execution, and queue dispatch share that order. Explicit `--video-id` selection
and `--artifact-kind` filters still apply; raw-only selection keeps ascending
video identifiers. Both artifact kinds remain required where applicable.
This orders newly submitted work only: running tasks are not interrupted and
already queued tasks are not reordered. Worker capacity is unchanged.

### Storage Inventory

The default mode is always read-only:

```bash
devenv shell -- python manage.py normalize_video_storage --json
devenv shell -- python manage.py normalize_video_storage --video-id 123 --json
```

Inventory is bounded before any filesystem traversal. The default batch is 100
videos and `--limit` cannot exceed 1,000. JSON output includes
`inventory_cursor.after_video_id`, `next_after_video_id`, and `batch_limit`.
Within a selected video, traversal is also capped at 20,000 filesystem entries
per HLS artifact. Exceeding that cap stops only that artifact scan and marks it
as `incomplete_hls_inventory_artifacts` and unreconciled. This limit never
truncates, rewrites, moves, or partially stores video or HLS media; it only
limits read-only metadata traversal. The reported byte count is explicitly
incomplete, reclaimable bytes are forced to zero, and every apply or cleanup
action is rejected before mutation. Read-only inventory continues so operators
can identify other pressure sources without risking data loss or an unbounded
walk.
Resume the next stable primary-key batch with the returned non-null cursor:

```bash
devenv shell -- python manage.py normalize_video_storage \
  --after-video-id 1234 \
  --limit 100 \
  --json
```

An empty batch returns a null next cursor and ends the scan. The database batch
is selected in ascending video-ID order before inspecting files; reclaimable
byte ordering is applied only within that bounded batch. Do not raise the hard
limit or combine output from different database snapshots as one reconciliation
receipt.

The JavaScript Object Notation output reports canonical raw and processed
media, raw and processed HLS, and both streamable full-video variants
separately. `reclaimable_raw_bytes`
counts only validated videos with verified normalization evidence. The output
also reports normalized, pending, failed, and unreconciled videos, free storage,
projected temporary demand, and bytes by artifact role. Every run and video has
a structured `batch_id`.

Capacity thresholds are configurable through
`ENDOREG_VIDEO_STORAGE_WARNING_FREE_BYTES` (default 2 GiB) and
`ENDOREG_VIDEO_STORAGE_STOP_FREE_BYTES` (default 1 GiB). The stop threshold must
be lower than the warning threshold. Before the batch begins, the largest
sequential temporary output is projected with a 10 percent safety margin. No
destructive step starts below the stop threshold or when a database reference
is missing from the filesystem. Inventory is reconciled again after every
video; a mismatch stops the batch before the next video is changed.

Migration is technically disabled by default. After clinical approval of the
quality limits and verification of the timeline tests, the operator must enable
the gate deliberately and begin with a small batch:

```bash
export ENDOREG_VIDEO_STORAGE_DESTRUCTIVE_MIGRATION_ENABLED=true
devenv shell -- python manage.py normalize_video_storage --limit 5 --apply --json
```

Validated raw artifacts are deleted only with the additional
`--cleanup-validated-raw` option. Within each primary-key cursor batch, the
command orders candidates by reclaimable bytes, verifies temporary storage
headroom, and preserves the previous source after transcode, timeline, quality,
or HLS failure.

Raw cleanup additionally requires reviewed
`VideoFile.meta.clinical_frame_quality` evidence with `approved: true`, a
matching `profile_name`, reviewer, timestamp, and benchmark reference. The
`pts_v1` timeline, every segment boundary, and processed HLS belonging to the
current `processed_file` generation must also be ready. Normal human
anonymization validation remains successful when one of these cleanup gates is
missing; it logs the blockers and preserves every raw artifact.

## Abort and Recovery

### Maintainer media recovery

The scheduled encrypted HLS backfill also checks for missing processed masters.
At a local site it can queue one fenced reimport per missing generation when
the raw source is still available. The worker verifies the raw hash and
rechecks the missing generation before changing the record. A replacement
requires clinical validation before release. Missing playlists or segments
are rebuilt through the existing encrypted HLS materializer.

When raw media is required and absent, local maintainers see a reimport
notice in the anonymization overview. It shows the original basename when
recorded. Acknowledgment hides the notice for that maintainer and leaves the
media recovery state intact.

In **Administration → Medienwiederherstellung**, select the affected video
identifiers, start a check, and review the reported evidence and consequences.
Apply only the options offered for the current plan. A busy video is deferred.
If the evidence changes, run a new check and review its options again. Open
**Storage Monitor → Quarantäne** to review any held artifacts. Purge is a
separate manual decision and requires the stored artifact to match its receipt.
See [Maintainer Media Recovery](maintainer_media_recovery.md) for action and
authorization contracts.

Model availability is distinct from media integrity. The compute contract in
[`video_import_concurrency_contract.md`](video_import_concurrency_contract.md)
permits a bounded OCR cascade and, on complete OCR failure, a configured-mask,
silent unpublished candidate for reprocessing. The `model_execution` summary
records actual model use, failures, configured masking and the need to
reprocess; metadata coverage must not claim complete recognition. Such a
candidate does not establish clinical quality, authorize replacing the previous
master, or relax any storage, timeline, lease, publication or cleanup gate.
Deploy the host summary handling together with the matching compute package.

The import success boundary is identical across this runbook, the hub ingest
runbook, and the feature tracker: a video is successful only after the
canonical master, required HLS generations (both raw and processed for regular
raw imports; processed for verified received-generation reuse), durable media
state, and successful processing history all refer to the same validated
generation under the current fencing token. A failure in any one of those
steps is not a degraded success. It preserves the previous valid generation
and leaves the new attempt retryable, failed, lost, or quarantined according to
the ownership and integrity evidence.

After an error:

1. stop further batches and isolate the affected video record;
2. run `normalize_video_storage --video-id <id> --json` again in read-only mode;
3. inspect the source master, normalization evidence, processed HLS, and segment
   references;
4. repeat the same video-identifier batch idempotently only after the error is
   fixed;
5. never delete raw files manually while `normalization_verified` or
   `anonymization_validated` is false.

Disk-full, missing metadata, variable frame rate without a time base, and
inconsistent filesystem/database state are fail-closed conditions. They never
justify stream copy or a manual deletion fallback.

### Pause and Resume

The command processes videos sequentially. Pause it by stopping the current
foreground process, then inventory the same selection without `--apply`.
Resume explicit video IDs or use the last completely reported
`next_after_video_id`; never advance past a partially completed apply batch
without reconciling its result rows. Validation and hash checks keep already
compliant videos idempotent. Before resuming, active media leases must have
expired, capacity must be above the stop threshold, and every reference must be
reconciled.

### Quarantine and Release

A managed import source remains in protected ingest storage when capacity,
transcoding, worker, dispatch, or other ordinary processing fails. The upload
job uses bounded, observable retries and retains the source for an explicit
operator decision after retry exhaustion. These operational failures do not
create quarantine copies.

Quarantine is reserved for rare trust-boundary or integrity cases where a
source cannot safely continue as a managed import, especially a rejected
pre-anonymized drop. A profile, timeline, hash, quality, or reference failure
must still fail closed and must not be bypassed through a weaker codec path.
The operator records the video ID, `batch_id`, error, and affected generation
and retains the previous valid source. A quarantine release may return media
to migration only under a versioned, reviewed profile or after the source has
been corrected. Quarantine files are reviewed through the existing quarantine
workflow and are not deleted by `normalize_video_storage`.

### Explicit local reclamation after hub transfer

The Hub Export action **Lokale Dateien löschen** is separate from the retention
choice made when submitting a transfer. For a completed video, including one
originally retained locally, an authorized operator may remove all recorded local
video files after confirming the scope. The source authenticates a fresh
`status/?verify_media=true` request: the hub must still hold the received master
with the receipt's exact plaintext digest and size. Older hubs without this proof,
unavailable hubs and changed generations block reclamation.

The action removes owned raw and processed files, playback derivatives, frame
files and recorded import copies. It keeps clinical rows, annotation coordinates,
content identities and the transfer receipt. Active media leases, processing,
other pending transfers and shared ownership block deletion. It never deletes
the hub copy or exports raw media. The processed-only scheduled reaper retains
its existing scope.

Durable `local_files_cleanup_started_at` and `local_files_cleanup_completed_at`
fields distinguish a recoverable interrupted deletion from a completed operation.
Retry the same action after resolving a reported blocker; do not delete files or
transfer records manually. Deploy backend migration `0118` and the matching hub
verification endpoint before the sender/button release. Readiness is tracked in
[`HubTransfer.yml`](../feature-tracking/HubTransfer.yml).

### Received-generation duplicate reuse

Source identity and legacy duplicate reconciliation are governed by
[`source_identity_deduplication_and_legacy_reconciliation`](../feature-tracking/ImportPipelineRobustness.yml).
The incoming plaintext Secure Hash Algorithm, 256-bit (SHA-256) digest identifies
the source; a processed generation has a separate digest. A matching filename,
duration, or frame count does not authorize consolidation.

A duplicate import must never delete an existing video row merely because its
raw source is absent or unreadable. Direct creation checks existing identity
before normalization. Reuse and failed-history paths reject an unusable raw
source before resetting the existing record. Preserve its annotations, accepted
master, processing history, and incoming source for manual reconciliation.
An absent raw file can reflect an intentional lifecycle decision; it is not
evidence that a record is an orphan.

A previously received Hub transfer can establish completed-import reuse for
the same original source digest even when no raw-file reference exists. This
requires an applied processed-media transfer bound to the current video and
center, a validated envelope receipt matching the transfer and node identities,
and a current accepted anonymized generation whose plaintext size and digest
match that receipt. The incoming center must match the retained video. Missing
receipts, changed generations, unreadable output, and dangling raw references
do not qualify. Forced raw reprocessing still requires a usable raw source.

For this verified received-generation path, duplicate import requires ready
processed HTTP Live Streaming and does not attempt to reconstruct raw media.
It retains the incoming raw source even in the managed import directory; the
processed-only receipt does not authorize deleting the only local raw copy.
Regular raw imports continue to require both raw and processed renditions.
This exception does not alias arbitrary processed-input hashes to raw identities,
merge legacy records, or transfer acceptance to a different generation.

### Publication Rollback

Before raw cleanup, rollback means retaining the previous valid master
generation and removing the incomplete new generation through typed cleanup
paths. After raw cleanup, rollback is allowed only from an approved encrypted
backup. Manual renaming, copying to public mounts, or direct database repair is
prohibited. The master hash, `pts_v1`, segment boundaries, processed-HLS
generation, and inventory reconciliation must then be verified again.

### Disk Full and Process Termination

`storage_management` reports capacity on the canonical runtime storage
filesystem. Its legacy cleanup flags and direct cleanup helpers fail closed.
Neither `--force` nor `--dry-run` enables those cleanup paths; high disk usage
never authorizes master, frame, upload, log or temporary-file deletion through
this command.
Use `normalize_video_storage` for read-only inventory. Retire recorded replaced
generations through `reap_processed_video_generations`, first without `--apply`
to inspect the receipt-based cleanup gates, then with `--apply` only when those
gates permit deletion.

No further apply run starts after a disk-full condition. Temporary `.part.mp4`
artifacts are removed inside the protected transcoding directory through the
central filesystem operations; the previous master reference remains valid.
After process termination, first inspect free capacity, remaining staging
artifacts, and database/filesystem references. Only then run a read-only
inventory followed by a small resume batch.

### Retiring replaced processed generations

Storage-pressure transcoding records replacement receipts before publication and
reconciles outstanding receipts before encoding another generation. Legacy
streamable full-video copies are included using exact ownership
and digest evidence. Existing copies remain on disk until verified retirement;
retirement also runs when encoding produces no smaller replacement, provided the
current canonical master and its HLS can be verified. The undeployed optimized
playback-copy model fields, migration and supporting code have been removed;
the transcode operation always replaces the canonical processed master.

If deletion is deferred or fails, the job cannot claim reclaimed bytes. Retry
cleanup after resolving the reported condition. Transcode staging is scoped to
the video's stable UUID; leftover staging blocks another attempt so repeated
failures cannot allocate additional attempt directories. Process-loss staging
requires explicit reconciliation under the process-termination procedure above.
HLS similarly retries known failed or superseded output cleanup before starting
another encoder. Unrecorded historical files are never deleted by guessing their
ownership.

Import finalization and reanonymization use the same cleanup admission check
before allocating another canonical generation. Reanonymization publishes a
unique encrypted candidate and verifies its stored timeline, normalization
profile and HLS before committing retirement of the previous master. Failed
cleanup preserves the committed replacement and its receipt for retry.
Cleanup establishes writer ownership before its storage transaction. Heartbeats
renew the owned lease row independently of the video row held during integrity
checks, so large-file hashing does not block renewal. Expired ownership cannot
be revived.

Import finalization records the previous generated processed master by storage
name and plaintext SHA-256 digest before replacing its HTTP Live Streaming (HLS)
generation. Its old processed HLS remains available until the successful import
transaction commits. A post-commit callback then verifies the current master,
normalization evidence and matching ready HLS under the video row lock shared
with media-operation leases. Active leases and other database references defer
deletion. Only owned generated master paths and their superseded processed HLS
directories are eligible; raw media and unknown legacy paths are preserved.

The typed `VideoFile.meta.processed_generation_cleanup` receipt remains until
filesystem deletion succeeds. Failures do not undo successful publication.
Retry a deferred receipt with `manage.py reap_processed_video_generations
--video-id <id>` for a dry-run, then add `--apply` to delete eligible artifacts.
An interrupted deletion is idempotent even if some old files are already absent.
This command does not discover historical files without receipts. Scope and
verification evidence belong to
[`VideoStorageNormalization.yml`](../feature-tracking/VideoStorageNormalization.yml),
criterion `derived_artifact_lifecycle`.

The recurring `endoreg_db.cleanup_media_sources` task runs every 15 minutes on
the maintenance queue. It visits up to 25 videos per run, atomically persisting a
typed primary-key cursor under the runtime manifest directory so worker recycling
and blocked videos do not starve later candidates. A process-owned advisory lock
serializes runs; cursor loss only restarts discovery and never authorizes deletion.
Invalid cursor data fails loudly. Per video and source kind,
up to 100 failed or superseded HTTP Live Streaming attempts are considered before
master receipts. Their exact video/key-owned output and temporary directories
can be removed without historical source hashes only when the current canonical
source is content-verified and its matching published streaming derivative is
available. Active leases, shared paths and symbolic links block removal. Database
rows remain until all owned files have been removed; failed attempts without a
valid current replacement remain available for diagnosis and retry suppression.
Canonical master retirement still requires its original receipt and validation
gates. Unreferenced files, missing-owner streaming directories and uncertain
historical masters are inventory findings, not automatic deletion candidates.

LuxNix enables this task's apply gate on every enabled host through
`runtime.automaticMediaCleanup = true`, rendered as
`UPLOAD_JOB_SOURCE_REAPER_APPLY_ENABLED=true`. Set the typed option to false for
automatic dry-run inspection. This requires deployment of the shared module and
the matching backend release; editing configuration does not activate hosts.
The worker emits per-video `periodic_hls_cleanup` and
`periodic_generation_cleanup` results and separate derivative/master counters.
Track implementation and deployment evidence under `periodic_generation_cleanup`
in the feature YAML linked above.

### Abandoned temporary artifacts

A temporary transcode artifact lives for one attempt and is removed by that
attempt's `finally` path. A killed worker leaves it behind in the protected
transcoding root (`storage/temp`). The periodic `endoreg_db.cleanup_media_sources`
task classifies every entry there by its owner
(`endoreg_db/services/runtime/transient_artifact_cleanup.py`):

| Owner kind | Layout | Owner is still active when |
| --- | --- | --- |
| UploadJob inventory | Any path registered in the UploadJob file inventory | The job is processing, retrying, retryable or holds an unexpired lease; shared or non-disposable roles are an owner conflict |
| HTTP Live Streaming (HLS) build | `hls_key_material`, `hls_output`, `hls_plaintext_source` / `<video id>/<key id>` | Its artifact row is queued, materializing or validated, or the video holds an active media-operation lease |
| Video raw hash | Names starting with the raw video hash, including `anonymizing_<hash>` | The import content-hash lock is held, an UploadJob with that content hash is active, or the video has an active lease or pending/running processing history |
| Processed transcode | `processed_storage_pressure/<video uuid>` | The video has an active lease or pending/running processing history |

An entry is deleted only if its owner is identified and not active, and nothing
inside it changed for the grace period. Raw-hash entries are revalidated and
deleted while the cleanup holds the content-hash lock, so an import cannot start
during deletion. The anonymization lifecycle phase is not used: a crashed import
stays in an in-progress phase, so the phase does not prove a running worker.
These entries are never deleted, only reported:

- HLS build directories without an artifact row
- process-scoped scratch (`endoreg-fieldfile-`, `upload-source-`, `report-`,
  random-name materializations and similar)
- unknown layouts
- anything containing a symbolic link

Masters, published streaming derivatives and frames live outside this root.
The pass follows the task's single apply gate, enabled by default;
`UPLOAD_JOB_SOURCE_REAPER_APPLY_ENABLED=false` makes it a dry run. The
transcoding root is no longer scanned by startup reconciliation, so this pass
is its only cleaner.
Track evidence under `abandoned_transient_artifact_reclamation`.

## Release Gates

Destructive legacy migration remains disabled until all of the following
evidence exists:

1. `temporal_frame_contract` is verified by stable tests.
2. A clinical benchmark based on persisted segment presentation timestamps has
   selected the smallest acceptable profile, and a clinical reviewer has
   approved it.
3. Operations and storage owners have reviewed the artifact matrix, capacity
   thresholds, backup, and recovery procedure.
4. Security has reviewed protected staging paths, atomic publication,
   structured filesystem logs, and failure-injection results.
5. A dry run and a small apply batch have been demonstrated and fully reconciled
   in a production-like encrypted copy.

Reviewer names and approval timestamps are recorded only as evidence in the
feature YAML. This runbook explains the process but does not maintain a separate
completion status.

Export entry points also invoke `prepare_video_timestamps_for_export` after access
checks and before export transactions: approval, MP4/CSV downloads and the site's
hub mark/retry/worker paths. Already reconciled timelines need no decoding. Legacy
processed timelines with stored frame counts use the two-second correction policy;
missing counts use strict backfill. Repairs commit before any renewed-review
rejection, preserving labels and clearing segment/export validation on movement.
CLI preview remains available for inspection before requesting an export.

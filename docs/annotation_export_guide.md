# Annotation Export Guide

This guide documents the current supported path for turning endoreg-db frame and
segment annotations into training data for image classification models, including
GastroNet-style multi-label frame models.

The recommended export unit is:

- one CSV or JSON annotation table
- optional copied frame images under the export directory
- optional copied anonymized processed videos for local audit only

## Use an export on another machine

For studies that need lx-annotate database records, use **Hub Export** from
the source instance to an authorized receiving hub. A colleague can work
in that hub from the laptop, or the laptop can receive directly if its
lx-annotate instance is provisioned as a `central_hub`. The
`local_study_server` and `standalone` roles do not expose Hub Transfer intake.
Follow the [receiver and node setup](hub_ingest_operations.md#central-hub-configuration)
to configure the encrypted storage, center, mutual Transport Layer Security
(mTLS), and recipient key. Use matching lx-annotate, endoreg-db, and lx-dtypes
releases at both ends.

1. On the source, validate anonymization and segment annotations and mark the
   selected videos ready for export. In **Hub Export**, mark and queue them for
   the receiving hub. Select local media retention if the sender needs to
   keep its copy. See the [sender workflow](https://github.com/wg-lux/lx-annotate/blob/main/docs/guides/hub-export-workflow.md).
2. Wait for the sender to confirm the receiver's `applied` receipt. In the
   receiving instance, check that the center-scoped account can open the
   video and see its transferred segments and frame classification labels.
   The receiver stores the approved processed video and the supported
   annotation records. Frame images can be decoded from that video as needed.
   See the [transfer contract](hub_transfer_typed_contract.md#video-payload)
   and [feature criteria](../feature-tracking/HubTransfer.yml).
3. Create or select the study cohort on the receiving instance. To bring
   existing stored observations and study definitions, open **Export →
   Studienledger**. Use **Studienledger an Hub übertragen** on the source
   and **Empfangenen Hub-Transfer übernehmen** on the destination. For file
   exchange, use **Ledger als Excel herunterladen** on the source and
   **LX-Datei importieren** on the destination. Both require the corresponding
   patient and examination links. If the original terminology package is
   missing during Excel import, lx-annotate tries the destination's newer
   active release of the same package. That release must already be projected
   as clinical reference data. The migration rules must approve the changes,
   and the observations must pass the same assessment. Keep the original
   workbook as the record of the original terminology and assessment. If the
   upgrade is rejected, install the original package and retry. Hub ledger
   acceptance and older packaged backends require the exact terminology
   snapshots.
   For clinical observations already in a separate spreadsheet, use the
   [mapped study table import](study_table_import.md).

For offline analysis directly from files, use **Export → Videos und
Annotationen → Vollständiger Export aller Videos**. Choose the center,
enable **Zusätzlich annotierte Frames PTS-genau extrahieren** if you need
images, and start the run. The completed run contains `annotations.csv`,
`export_manifest.json`, approved processed videos represented in the
annotation selection, and any requested frame images. Use the manifest to
map source video IDs to filenames. Videos without exportable annotation
rows are outside this selection.

Select **Als ZIP herunterladen** when offered. When lx-annotate offers
**In Ordner speichern …**, the same completed run is also available to the
signed-in user from
`GET <api-prefix>/media/videos/export-annotated/jobs/<job_id>/archive.zip`.
The archive preserves the run's folder layout and stores its contents without
recompression. Keep the files inside the approved encrypted storage boundary.

### Restore a Full Export on the laptop

In a migrated `standalone` or `local_study_server` installation, put the ZIP
or extracted run directory under the encrypted runtime root. Choose the local
center that should own the imported videos. Run the first command to verify
the archive and check for conflicts. Add `--apply` after confirming that the
export is authorized and its videos were anonymized.

```bash
python manage.py import_annotation_export migration_staging/study.zip --center-key study
python manage.py import_annotation_export migration_staging/study.zip --center-key study --apply
```

The converter reads the full presentation-timestamp export with a manifest,
annotation CSV, and processed MP4 for each video. It stores encrypted
processed masters, frame records, classification values and segments, and
builds HTTP Live Streaming derivatives. Optional image members are checked
against their CSV paths. The application decodes images on demand from the
video. Source database IDs identify records within the export, and reviewer
tracks are preserved with export-specific aliases. Local account and model
links, patient or examination links, original recording ancestry,
and segment review decisions require separate source evidence.

Each video and its annotations commit together. Re-run the same export to
resume after a failure or finish its streaming derivative. The converter
rejects conflicting or differently scoped copies of an existing video.
The mapped study table import remains the route for clinical observations.

## Direct browser downloads

On the lx-annotate **Export → Videos und Annotationen** page, select a video and
use **Direkt herunterladen**. The existing server-side training export remains
available below it. This workflow is tracked by
[`browser_video_annotation_downloads`](../feature-tracking/VideoStorageNormalization.yml).

- **Anonymisiertes Video herunterladen** downloads the accepted canonical
  processed MP4, with authenticated decryption, integrity verification and
  byte-range support. The content hash is the entity tag; an `If-Range` request
  for an older generation restarts the full download. It never selects raw media. Active media-operation leases
  defer conflicting generation changes and are renewed during long downloads.
- **Annotationen als CSV herunterladen** downloads existing frame classification
  annotations, including persisted frame numbers, integer presentation timestamps
  (PTS), rational time base, label/provenance fields and processed content identity.
  The existing export-flags switch controls segment selection. It does not create
  annotations or include image files; use the existing annotation-generation and
  frame-image export actions when needed.
- **Zeitstempel als CSV herunterladen** offers **Anonymisiertes Video** or
  **Original vor dem Import**. Both are separate complete canonical sequences,
  bound to the stored processed or original-source content hash. `frame_index`
  starts at zero within that sequence; it is not a database frame identifier.
  Original and processed sequences may differ after resampling and are never
  joined by index. Missing or conflicting historical evidence blocks the export;
  timestamps are never reconstructed from nominal frames per second.

The read-only routes are `GET /api/media/videos/<id>/download/`,
`GET /api/media/videos/<id>/annotations.csv?use_export_flags=false`, and
`GET /api/media/videos/<id>/timestamps.csv?timeline=original` (or `processed`).
Deployment uses the existing configured API prefix. Requests require a logged-in
user, the video read role and center access. Existing local-study-server readiness
gates remain in force. Files are returned as attachments without creating a new
plaintext export directory. Invalid options return 400, missing videos 404,
unavailable/unvalidated/inconsistent media or timelines 409, and invalid video
byte ranges 416. Text cells beginning with spreadsheet formula characters are
escaped with an apostrophe.

## Safety Boundary

Export only anonymized processed media. Raw media export is prohibited.

`export_videos=true` is restricted to validated processed/anonymized artifacts;
the exporter must never fall back to raw media. Unvalidated, unavailable, failed,
or lost media fail closed. For most model-training runs, prefer
`export_frames=true` and `export_videos=false`.

Every copied video is hashed. A copy that differs from `artifact_sha256` is
replaced from the next source (protected media path, then storage). If no
source matches, the export still completes without that video. The manifest
then records `video_file_exported: false` and the log has an
`export_video_unverified` event for `reconcile_media_integrity`. In the
manifest, `video_file_exported: true` always means the file in `videos/`
hashed to `artifact_sha256`.

### Verify a video paired with an export

Only the exact processed artifact named in the manifest matches the
annotation timestamps. A re-encoded copy can keep the frame count while
re-timing every frame, for example a 59.94 fps constant-rate copy with time
base 1/60000 of a variable-rate 1/90000 recording. Check and repair with:

```bash
python manage.py verify_export_video <export_dir>/export_manifest.json
python manage.py verify_export_video <export_dir>/export_manifest.json \
  --candidate 60=/path/to/backup.mp4      # file outside the export folder
python manage.py verify_export_video <export_dir>/export_manifest.json --check-only
```

A candidate passes only if its SHA-256 matches. Otherwise the command counts
frames whose exact rational presentation time differs from the persisted
frame coordinates and reports the largest difference. By default it repairs:
a mismatching file in `videos/` moves to `videos/unverified/` for
investigation, the verified processed master is copied in, and the
manifest's `video_file_exported` flag is updated. Files outside the export
folder are never moved. If the video's current processed generation is no
longer the manifest's artifact, the command reports it without repairing.
It exits non-zero while any mismatch remains.

Browser downloads and file exports share the integrity policy in
`endoreg_db.services.media.export_policy`: the processed file must match
`VideoFile.processed_video_hash`, and an existing export approval must refer to
that same content. Local study-server approval requirements remain additional
gates. Annotation manifests use the canonical processed content hash, not an
independent copy of the approval hash. Both CSV outputs use the same text-cell
encoding to escape spreadsheet formula prefixes.

Each file-export invocation fixes its annotation selection once for the table,
row count and media assets. It locks the selected video records in identifier
order until the export finishes and rejects a generation change observed while
acquiring those locks. This also fences generation replacement after a stream
lease would expire. New playback lease acquisition and writes to those selected
videos can wait for a long export; unrelated videos remain independent.

API exports require authentication and access to the requested video's center.
Annotation datasets can combine material from multiple sites within their
authorized export scope. In local
study-server mode, callers must still select exactly one center unless a staff
user explicitly requests all centers; that is an explicit export selection
rule, not an annotation ownership boundary.

## Data Model

- **Frame**: one database row per video frame, with `id`, `frame_number`,
  `presentation_timestamp`, `timestamp`, and `relative_path`. The integer
  presentation timestamp (PTS) is interpreted only with the rational video
  stream timebase persisted in `VideoFile.meta.source_timeline`.
- **LabelVideoSegment**: a labeled video time/frame range created by a user or
  prediction workflow.
- **ImageClassificationAnnotation (ICA)**: the frame-level label row consumed by
  the export pipeline and image training code.
- **FrameBoxAnnotation**: a rectangular frame region with validated image bounds;
  it is managed by the annotation UI but is not part of the classification CSV.
- **Information source**: annotation origin. Manual user labels normally use
  `manual_annotation`; prediction-derived labels can use
  `prediction_annotation`.
- **Annotator**: reviewer-track identifier. Ordinary interactive writes are bound
  to the authenticated username; privileged overrides remain explicit tracks.
- **Export flags**:
  - `video_file.export_segments_by_video`: include all exportable segments for a
    video.
  - `label_video_segment.export_segment`: include selected segments only.

## Supported Workflow

1. Ingest and process videos so `Frame` rows exist.
2. Create or import `LabelVideoSegment` rows through the media segment API.
3. Ensure segment labels have matching `ImageClassificationAnnotation` rows.
4. Export the annotation table and optional frame images.
5. Train from the exported table and frame paths, or train inside endoreg-db from
   an `AIDataSet`.

Segment create/update/delete already keeps ICA rows in sync for the current API
flow. For older data or imported segments, run the idempotent ensure step before
export.

## EndoregDB Callers

For an endoreg-db caller, prefer the in-process exporter instead of shelling out:

```python
from pathlib import Path

from endoreg_db.export.frames.export_frames_with_labels import (
    AnnotationExporterClient,
    export_config,
)

config = export_config(
    output_dir=Path("/data/endoreg-training/gastronet_run_001"),
    output_path="annotations.csv",
    output_format="csv",
    export_profile="pts_dataset_v1",
    load_base_data=True,
    use_export_flags=True,
    information_source_name="manual_annotation",
    export_frames=True,
    export_videos=False,
    transcode_frames=False,
    use_frame_pk_paths=False,
    only_validated=True,
)

result = AnnotationExporterClient().run_export(config)

annotation_table = result.output_path
frame_dir = result.frame_output_dir

```

## Ensure Segment Annotations

CLI examples:

```bash
devenv shell -- python manage.py ensure_segment_annotations --video-id 42
```

```bash
devenv shell -- python manage.py ensure_segment_annotations --all-videos
```

Dry run:

```bash
devenv shell -- python manage.py ensure_segment_annotations \
  --video-id 42 \
  --dry-run
```

API examples:

```http
POST /api/media/videos/42/ensure-segment-annotations/
```

```json
{
  "segment_ids": [101, 102, 103],
  "information_source_name": "manual_annotation"
}
```

For prediction segments, use:

- `POST /api/media/videos/<video_id>/ensure-prediction-segment-annotations/`
- `POST /api/media/videos/ensure-prediction-segment-annotations/`

## Recommended YAML Export

Prefer YAML configs for reproducible training exports.

```yaml
output_dir: /data/endoreg-training/gastronet_run_001
output_path: annotations.csv
output_format: csv
export_profile: pts_dataset_v1
load_base_data: true

use_export_flags: true
information_source_name: manual_annotation

export_frames: true
export_videos: false
transcode_frames: false
use_frame_pk_paths: false
```

Run it with:

```bash
devenv shell -- python manage.py export_frame_annot \
  --config /data/endoreg-training/gastronet_run_001/export.yaml
```

The reusable example script runs the same YAML through the in-process exporter.
Copy `scripts/examples/frame_annotation_export.yml`, adjust the selection, check
it with `--validate-only`, then reuse it for several runs via `--output-dir`:

```bash
devenv shell -- python scripts/export_frame_annotations.py \
  --config scripts/examples/frame_annotation_export.yml --validate-only

devenv shell -- python scripts/export_frame_annotations.py \
  --config scripts/examples/frame_annotation_export.yml \
  --output-dir /data/endoreg-training/gastronet_run_002
```

`load_base_data: true` calls `load_base_db_data()` before export. This can write
registry entries and database rows for the pinned application catalogue and its
dependencies. Review the [data loading guide](wiki/dataloader_yaml_authoring.md)
before enabling it. Provision study-specific labels separately.

## Output Layout

With `output_dir: /data/endoreg-training/gastronet_run_001` and
`output_path: annotations.csv`, the exporter writes:

```text
/data/endoreg-training/gastronet_run_001/
  annotations.csv
  frames/
    video_<video_id>/
      frame_0000000.jpg
      frame_0000001.jpg
```

The annotation table columns are:

- `annotation_id`, `video_id`, `raw_video_hash`
- `frame_id`, `frame_number`, `frame_relative_path`, `frame_timestamp`
- `presentation_timestamp`, `presentation_time_seconds`
- `stream_time_base_num`, `stream_time_base_den`, `timeline_version`
- `export_frame_index`, `artifact_kind`, `artifact_sha256`
- `label_id`, `label_name`, `value`, `float_value`
- `annotator`, `information_source_id`, `information_source_name`
- `model_meta_id`, `date_created`, `date_modified`

Training code should resolve image files as:

```python
image_path = export_dir / "frames" / f"video_{video_id}" / frame_relative_path
```

For `pts_dataset_v1`, unique frames are sorted per video by integer presentation
timestamp and receive a one-based `export_frame_index`. Multiple annotations on
the same frame share that index. The exporter fails closed when the exact PTS or
stream timebase or the processed-artifact SHA-256 digest is missing; it never
derives frame identity from nominal frames per second. `presentation_time_seconds`
is the portable time coordinate, while the integer PTS remains specific to the
exported processed artifact and its timebase.

## Frame Extraction Modes

Use existing extracted frames when possible:

```yaml
export_frames: true
transcode_frames: false
use_frame_pk_paths: false
```

This keeps `frame_relative_path` aligned with the stable frame contract:
`frame_{frame_number:07d}.jpg`. See `docs/video_frame_extraction_contract.md`.
This legacy-cache mode applies only to `legacy_table_v1`. The
`pts_dataset_v1` profile always regenerates requested images from the validated
processed artifact so the manifest and image provenance cannot diverge.

Use transcoding when frame image files must be created from the active video for
the exported annotations:

```yaml
export_frames: true
transcode_frames: true
transcode_quality: 2
transcode_ext: jpg
transcode_overwrite: false
```

When `transcode_frames=true`, `use_frame_pk_paths` defaults to true. The exported
table then references frame primary-key filenames such as `frame_12345.jpg`,
which are copied under `frames/video_<video_id>/`.
Frame transcoding preserves the persisted source coordinates. The legacy
`transcode_fps` option is ignored and must not be used to resample annotations.
When exact integer timestamps are available, sparse exports select those PTS
values directly in the processed video stream instead of decoding the complete
ordinal range between the first and last requested frame.

## Filtering What Gets Exported

Export selected segments:

```yaml
output_dir: /data/endoreg-training/selected_segments
output_path: annotations.json
output_format: json
segment_ids: [101, 102, 103]
export_frames: true
export_videos: false
```

Export all flagged segments:

```yaml
output_dir: /data/endoreg-training/flagged_segments
output_path: annotations.csv
output_format: csv
use_export_flags: true
export_frames: true
export_videos: false
```

Additional filters:

- `video_id`
- `label_id`
- `information_source_name`
- `only_true`; omit it for multi-label training when explicit negative
  annotations should be preserved
- `limit`

## API Export

Endpoint:

```http
POST /api/media/videos/export-annotated/
```

Recommended payload for model training:

```json
{
  "output_dir": "/data/endoreg-training/gastronet_run_001",
  "output_path": "annotations.csv",
  "output_format": "csv",
  "export_profile": "pts_dataset_v1",
  "video_id": 42,
  "segment_ids": [101, 102, 103],
  "use_export_flags": true,
  "export_frames": true,
  "export_videos": false,
  "transcode_frames": false,
  "use_frame_pk_paths": false
}
```

Response:

```json
{
  "success": true,
  "output_path": "/data/endoreg-training/gastronet_run_001/annotations.csv",
  "row_count": 12000,
  "exported_video_count": 0,
  "exported_frame_count": 12000,
  "video_output_dir": null,
  "frame_output_dir": "/data/endoreg-training/gastronet_run_001/frames"
}
```

The API requires `video_id`. `label_id`, `information_source_name`, `only_true`,
and `limit` are optional filters because selected segments already carry their
label and provenance identity. The safe defaults are `export_frames=true`,
`export_videos=false`, and `use_export_flags=true`.

## Dataset Export Jobs (Frontend)

The lx-annotate export page (`/export?mode=dataset`, tab "Trainingsdatensatz")
starts the same YAML-configured export as `scripts/export_frame_annotations.py`
across many videos. Scope and readiness are tracked in
`feature-tracking/AnnotationDatasetExportJobs.yml`.

The request body is the YAML export contract
(`VideoFrameAnnotationExportConfigPayload`); the form can import a YAML file
and download its current state as YAML. Unknown fields fail with `400`.

| Route | Purpose |
|---|---|
| `POST /endoreg-api/media/videos/export-annotated/jobs/validate/` | Check config, center scope and run directory without side effects |
| `POST /endoreg-api/media/videos/export-annotated/jobs/start/` | Queue a Celery job; answers `202` with the job |
| `GET /endoreg-api/media/videos/export-annotated/jobs/` | Latest 20 jobs within the caller's center scope |
| `GET /endoreg-api/media/videos/export-annotated/jobs/<job_id>/` | One job's status, counts and output locations |

Rules enforced by the backend:

- Exactly one scope: `center_key` or `all_centers`. Center staff may only use
  centers on their portal profile; `all_centers` requires a staff or superuser
  account. Job lists only show jobs in the caller's scope.
- `output_dir` is a run name: one path segment of letters, digits, `.`, `_`,
  `-`, starting with a letter or digit. It is created directly beneath the
  protected `frame_annotation_exports` storage directory; `output_path` is one
  file name inside it. Run names that resolve elsewhere through symlinks fail.
- `load_base_data` cannot be started from the browser; use the script.
- A second active job for the same run name answers `409`.
- Results report locations relative to `frame_annotation_exports`.
- `export_manifest.json` is reserved; annotation tables cannot use that name
  or a symlink alias of the manifest. Strict exports fail if a requested frame
  or video is missing, unsafe to access, or cannot be copied. A failed run's
  partial files are not a complete dataset.

Job states are `queued`, `running`, `completed`, `failed` and `lost`. The worker
holds a process-owned lock on the run directory from claim to completion and
revalidates scope and paths before exporting. A duplicate delivery while that
lock is held changes nothing; a running job whose lock is free, whose heartbeat
is older than 10 minutes, or that stayed queued for 24 hours becomes `lost`. A
new job whose run directory is still locked by a lost but running worker
fails instead of writing in parallel. Start a new run name after `failed` or
`lost`; partial output of the old run is not reused.

## Segment API Inputs

Create or update a segment. ICA is generated automatically:

```http
POST /api/media/videos/<video_id>/segments/
PATCH /api/media/videos/<video_id>/segments/<segment_id>/
```

Example:

```json
{
  "label_id": 12,
  "start_time": 1.2,
  "end_time": 3.8,
  "export_segment": true
}
```

Toggle the per-video export flag:

```http
PATCH /api/media/videos/<video_id>/
```

```json
{
  "export_segments_by_video": true
}
```

## Frame Annotation API

Manual frame-level annotation uses:

- `GET /api/media/annotations/frames/random-task/`
- `POST /api/media/annotations/frames/bulk-upsert/`
- `POST /api/media/annotations/frames/skip/`

Random-task responses include `frame_stream_path`, so clients can show a frame
without reading storage directly. Missing single-frame files are recreated by
on-demand range extraction through the stream endpoint.

Bulk upsert accepts either `label_id` or `choice_name`:

```json
{
  "video_id": 42,
  "annotations": [
    {
      "frame_id": 9001,
      "choice_name": "visible_vessel: present",
      "information_source_name": "manual_annotation",
      "annotator": "alice"
    }
  ]
}
```

## Training Usage

External PyTorch or TensorFlow training should consume the exported CSV/JSON and
resolve image paths from `output_dir/frames/video_<video_id>/`.

For in-process endoreg-db training, attach persisted annotations to an
`AIDataSet` and use the existing image multi-label loader:

- `AIDataSet.dataset_type = "image"`
- `AIDataSet.ai_model_type = "image_multilabel_classification"`
- `AIDataSet.image_annotations` contains the `ImageClassificationAnnotation`
  rows selected for training.

`endoreg_db.utils.ai.multilabel_dataset_builder.build_dataset_for_training`
builds aligned `image_paths`, `label_vectors`, `label_masks`, `labels`,
`frame_ids`, and `old_examination_ids`. The GastroNet trainer consumes that
structure through `EndoMultiLabelDataset`.

The duplicate `data_loader_for_model_training` module has been removed. Migrate
imports to `endoreg_db.utils.ai.multilabel_dataset_builder`; all exported names
are available there unchanged. The existing `data_loader_for_model_input`
compatibility import remains available.

## Notes and Caveats

- Frame rows created before the exact integer PTS migration can have a null
  `presentation_timestamp`. `pts_dataset_v1` rejects those rows. Do not derive
  the missing value from nominal frames per second or rewrite coordinates after
  annotations exist; use the approved reimport/normalization workflow before
  coordinates are persisted, or retain `legacy_table_v1` until a separately
  approved legacy migration is available.
- ICA does not currently have a direct foreign key to `LabelVideoSegment`.
  Segment filtering matches by frame range, label, information source, and model
  metadata.
- Overlapping segments with identical label/source/model metadata can collide in
  ICA matching.
- Short segments are supported; ICA is created for any valid frame range.
- Do not read `STORAGE_DIR` directly from external consumers. Use the API or
  controlled exports so access checks, stable frame paths, and protected-media
  path validation remain in force.

# Reviewed training annotation selection

Scope and readiness: [ProfessionalProductFoundations.yml](../feature-tracking/ProfessionalProductFoundations.yml),
criterion `reviewed_active_learning`. Selection belongs to
`endoreg_db.services.datasets.training_selection`, policy `manual_or_confirmed_v1`.

## Eligibility

- Membership in the selected `AIDataSet` is mandatory.
- Direct frame annotations need an explicit manual information source accepted
  by `manual_frame_annotation_preference_filter`. They have no separate
  confirmation field; an annotator name or general video approval does not
  confirm an individual prediction.
- Frame rows generated automatically from segments are not independent human
  annotations. Their eligible source segments must belong to the dataset.
- Segments qualify when `state.is_validated` is true, or when they have a manual
  source without prediction metadata or a prediction source type.
- Unconfirmed predictions and unclassified sources are excluded. Confirmed
  prediction segments retain their original source and segment identity.
- Segment labels map in memory onto existing frames in the half-open interval
  `[start_frame_number, end_frame_number)`. Selection writes neither annotation
  rows nor frame coordinates.
- Conflicting eligible values for one frame and label abort manifest creation.
- Unknown labels have mask `0` unless the caller explicitly enables
  `treat_unlabeled_as_negative`.

## GastroNet training

New image training runs keep unannotated labels masked. Use
`--treat-unlabeled-as-negative` or the explicit boolean
`treat_unlabeled_as_negative=true` only when the annotation protocol supports
that interpretation. Migration `0137_training_unknown_labels` preserves prior
run settings. Review queued runs before resuming them.

The trainer groups videos by local patient record. It checks the video and
examination links, rejects missing, conflicting or cross-center identities,
and checks membership again before writing artifacts. Each patient stays in
one partition. Duplicate records for the same person across centers still
require an independent overlap review.

Inspect `split_policy`, `split_seed` and each sample's `metadata.partition`
in the saved training manifest. The group uses the patient's lowest selected
video identifier. Each sample keeps its actual video identifier. Changes to
the selected cohort can change assignments even with the same seed.

### Keep the test set fixed as data grows

Select a saved split plan of the same dataset to compare runs before and after
adding data. Pass `split_plan_id` and optionally `validation_fold` (default `0`)
to `POST /api/settings/application/model_training/runs/`, or use
`--split-plan-id` and `--validation-fold` with `train_image_multilabel_model`.
Without a plan, each run splits the current cohort by ratio and seed as before.

| Data | Use with a saved plan |
| --- | --- |
| Saved videos of test patients | Test |
| Later videos of test patients | Left out of the run |
| Any video of the selected fold's patients | Validation |
| Other saved patients, and patients added later | Training |

A run stops if a saved video now belongs to a different patient. Review the
link and create a new plan. The manifest records `split_policy`
`saved_patient_plan_v1`, the plan, the fold and `missing_test_videos`, the
number of saved test videos without samples in the run.

The plan fixes test videos, not their annotations. Compare `test_set_sha256`
in both manifests. Equal values mean the same test frames, labels and masks.
Editing test annotations, or changing the source scope or label set, changes it.
Idle retraining does not select a plan.

Training, validation and test partitions each need known labels. Class
weights use known training positives only. Classes with no training positives
receive zero weight in the loss. Evaluation still reports their known labels.
An epoch without any known targets for supported classes fails. A score must
exceed the threshold to count as positive. See
[the training integrity criteria](../feature-tracking/CodeQuality.yml).

## Manifest request

Send `POST /api/settings/application/ai_datasets/{dataset_id}/training_manifest/`
through the deployment proxy. The backend route omits the proxy's `/api` prefix.

| Field | Meaning or default |
| --- | --- |
| `label_set_id` | Selected `LabelSet` identifier |
| `annotation_source_scope` | `all` by default; `frame_only` or `segment_only` restrict the eligible source kinds |
| `treat_unlabeled_as_negative` | `false` |
| `include_file_paths` | `false` |
| `information_source_names` | Additional filter on both source kinds; cannot bypass eligibility |

`annotation_ids_by_label` and `segment_ids_by_label` retain separate identities
in manifest provenance. Annotation provenance establishes label origin;
[video frame provenance](video_storage_normalization.md#out-of-band-frame-provenance-and-independent-recording-clocks)
establishes media ancestry. Neither substitutes for the other.

## Media and compatibility

Manifest export and training reads still require the clinical media gates.
Extraction status does not establish annotation confirmation. `lx-ai-core`
receives typed processed-frame references, labels and masks; it does not read
the database. See [processed training streams](training-streams.md).

The frame-bucket endpoint remains diagnostic and may show unconfirmed predictions;
its counts do not authorize training. Existing datasets without explicit sources
may yield fewer or no samples; missing approvals are never added automatically.
The separate SQL loader in the lx-ai checkout does not use this backend contract.

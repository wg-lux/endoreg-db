# 2.0.3 — Token verification without python-jose

- Verify tokens with PyJWT 2.15.1 or later with cryptography support. The
  python-jose and ecdsa packages are no longer installed, which removes their
  open advisories (algorithm confusion in python-jose, timing attack in ecdsa).
- Include the dependency updates merged since 2.0.2, among them gunicorn 27
  and cfb 0.17 in the Rust extension.

# 2.0.2 — Anonymization and media recovery

- Defer busy videos during startup reconciliation without dropping write barriers.
- Reject segment operations with a conflict when the video timeline cannot be mapped. Preserve the existing track on failed replacement.
- Return an examiner review conflict on PDF and video approval when identity evidence disagrees.

# 2.0.1 — Python import compatibility

- The unmounted `VideoExaminationViewSet`, `VideoExaminationCreateSerializer`
  and `VideoExaminationUpdateSerializer` remain importable for migration.
  The view returns HTTP 410 and the serializers reject writes. The old handlers
  looked up records by ID without the current center checks. Migrate to
  `endoreg_db.views.PatientExaminationViewSet` and
  `endoreg_db.serializers.PatientExaminationSerializer`. Creation takes a
  local `patient` ID and an optional `examination` name. Review the patient
  association explicitly before migrating a video-based caller.
- The unmounted `add_label`, `update_label` and `delete_label` functions in
  `endoreg_db.views.video.ai` remain importable and return HTTP 410. Use `label_list` and
  `label_set_list` for lookups. There is no replacement write endpoint.
- `endoreg_db.utils.ffmpeg_wrapper` continues to export
  `_timestamp_repair_input_args` and `_timestamp_repair_output_args`.

# Unreleased — API error redaction

- Patient, patient examination and Keycloak callback endpoints no longer return
  internal exception text or the identity provider's response body to clients.
  They return a generic message with the same HTTP status and log the details
  server-side (#250). Validation, permission and not-found errors still reach
  the client unchanged.
- `PatientExamination.get_or_create_patient_examination_by_id` is replaced by
  the classmethod `PatientExamination.get_by_id(pk)`, which returns one
  instance or `None`. The old instance method could not run, because Django
  managers are not reachable from instances (#240).

# Unreleased — Mapped table blocks

- Mapped study imports support TSV, XLSM, XLSB, ODS, HTML and DOCX alongside
  CSV, XLSX and XLS. The native reader rejects formulas anywhere in the selected
  worksheet, including outside the mapped table. Mapping 1.1 supports table
  blocks, key-value context and contiguous grouped records. Deploy with a
  matching lx-dtypes build containing the `table_blocks` contract.

# 1.8.8 — Unreleased

- Requires `lx-dtypes>=0.7.1` for package kinds and deployment setup schema 2.0.
  Publish the matching core package before resolving or deploying this release.
- Migrate schema 1.0 setup files with `setup_deployment migrate <file> --output
  <new-file>`, then generate and review a new plan and lock before applying it.
- Adds electrosurgical measurement import and video alignment (migration 0119),
  and German reference-catalog display names (migration 0120).
- Review migrations through `0120_reference_catalog_name_de` before deployment.
  Release-preparation evidence is recorded in
  `feature-tracking/reports/release_preparation.yml`.

# Unreleased — 2026-11-02: LXENC v2 and migration safety

These are working-tree changes, not a published version or deployment approval.
Choose your starting point in the [documentation guide](docs/README.md#upgrading-or-recovering-encrypted-media);
operators can use the [migration result guide](docs/secret_rotation.md#read-the-media-migration-result)
to decide what to do after a command finishes.
LXENC v1/v2 names the encrypted **file format**, not the application version or
LUKS disk format. Both file formats retain the `LXENC01` magic prefix.

- New files use v2: authenticated end records, key selection by `key_id`, and a
  wrapped data key bound to `file_id`. Existing v1 files remain readable.
- Python and native byte-range readers reject damaged end records even for early
  ranges. Storage responses keep one file generation across atomic replacement.
- Explicit media rotation upgrades v1 files even when their active key is
  unchanged. Repeating it authenticates and skips already-current v2 files.
- The legacy six-field native header API is preserved. Python and native readers
  share chunk rules; incompatible native artifacts fail before new writes.
  Backward compatibility covers v1 data reads, not reading v2 with old software.

**On v1 machines:** keep existing keys and a tested encrypted backup. Deploy
matching v2-capable Python/native readers to every consumer before allowing new
writes. Configure the private media keyring, preview, then explicitly apply the
[v1 upgrade procedure](docs/secret_rotation.md#v1-machines-and-interrupted-media-migrations).

**Mid-migration:** retain active and retiring keys, published files, and staging
evidence. Finish or stop the existing rotation job cleanly; resume with the same
intended keyring after upgrading readers. Resolve reported failures, deferred
leases, missing/unmanaged files and staging leftovers before rerunning. Do not
restart from empty storage, generate replacement keys, or downgrade to v1-only
readers. Use the same [resume procedure](docs/secret_rotation.md#v1-machines-and-interrupted-media-migrations).

**Before retiring keys:** verify old/new reads and backups, replicas and HLS.
V1 needs an independent reference against historical whole-chunk loss; `file_id`
does not yet bind files to database records. See the
[review and verification](feature-tracking/reports/lxenc_v2_review.md).

# Boundaries were enforced to reduce errors from mixed responsibilities

Persistence, service, and data-model layers were separated where practical. This reduces circular dependencies between models and services. Validation boundaries were strengthened during this work.

Hub transfer is production-critical. Remaining readiness work includes deployed envelope-encryption and key-rotation verification, plus production-like recovery, cleanup, and capacity exercises. The authoritative status is maintained in `feature-tracking/HubTransfer.yml`.

Report resolution now supports various input knowledge bases.

# API view and local-production improvements

Continuous integration currently runs Ruff, mypy, repository smoke checks, and the fast pytest lane. Local pre-commit checks also run Pyright and repository contract checks.


# Model relationship reorganization

## Examination
- Many to Many relationship between Examination and ExaminationIndication is now defined in the Examination Model
- Many to Many relationship between Examination and ExaminationTime has been added to the Examination Model
- Many to Many relationship between Examination and Finding has been added to the Examination Model


## Finding
- Many to Many relationship between Finding and FindingClassification is now defined in the Finding Model
- Many to Many relationship between Finding and Examination is now defined in the Examination Model

## FindingClassification
- Removed the Many to Many relationship between FindingClassification and Examination
    - replaced by property which uses findings to retrieve related examinations

## Dataloader
- changed load order of base db data to accommodate new relationships
    - ExaminationIndication data is now loaded before Examination data
    - Finding data is now loaded before Examination data and before ExaminationIndication (depends on FindingInterventions) data

Current implementation and production-readiness work is tracked only in `feature-tracking/*.yml`; this changelog does not maintain a parallel to-do list.

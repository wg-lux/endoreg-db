# Project overview

EndoReg-DB helps clinical teams organize endoscopy data and prepare it for
research. It provides reusable Django models, terminology, media processing,
and authenticated APIs. Host applications use these components to build clinical
and research workflows.

For a guided introduction, follow the [contributor roadmap](README.md#contributor-roadmap).
For development areas and their acceptance criteria, see
[project development](README.md#project-development).

## What the system does

- **Clinical records:** connect patients, examinations, findings,
  classifications, interventions, and products.
- **Reports:** import documents, process their text, and support reporting workflows.
- **Video:** import and anonymize recordings, extract frames, and stream media.
- **Terminology:** load reusable definitions and seed data from YAML.
- **Integration:** expose authenticated APIs with access scoped to clinical centers.

## Follow the data

1. A local watcher or authenticated API receives a report or video.
2. The import workflow checks the input and resolves its clinical center.
3. Shared services process the content and link it to clinical records.
4. Authorized users review results, annotate media, or prepare exports.
5. Retention policies govern storage and cleanup.

The [storage lifecycle guide](storage_lifecycle.md) explains the media lifecycle.
The [report import guide](report_import_concurrency_implementation.md) describes
report processing and concurrency.

## How the repositories fit together

EndoReg-DB supplies backend models, services, and APIs. LX-Annotate provides the
application interface. Shared contracts come from `lx_dtypes` in lx-data-models;
lx-anonymizer supplies anonymization components.

Within this repository, `endoreg_db/` contains the application, `tests/` its tests,
and `setup/` its setup guides. Use [structure.yml](../structure.yml) to navigate
module ownership and [the model map](model_layer_map_for_agents.md) to understand
model and service boundaries.

## Native Rust backend

Part of the backend is written in Rust and compiled into a Python extension.
Rust decides which state changes are allowed for imports, transfers, streaming
and other workflows. It also checks encrypted file formats, video timelines and
access policy. Python services still save data, take locks, and run clinical
workflows. At startup, Python checks that its copies of the Rust state names
match exactly; on any mismatch, the application refuses to start.

The `rust/` folder also builds a separate hub intake gateway program. See the
[native Rust backend guide](rust_backend.md) for the crates and how to change them.

## Deployment roles

`ENDOREG_DEPLOYMENT_ROLE` selects one of four roles. If the variable is unset
or blank, Django uses `standalone`. An unrecognized role stops startup with
an error listing the allowed values.

- **`standalone`:** a single local installation. It imports from the local watcher
  and local uploads and neither sends nor receives hub transfers.
- **`site_node`:** a hospital site. It imports locally like `standalone` and can
  send processed data to a central hub through LX-Annotate.
- **`local_study_server`:** a study server. Its watcher accepts only approved
  pre-anonymized imports, and uploads must be authenticated and name a
  `center_key`. It exports through a controlled path and does not receive hub
  transfers.
- **`central_hub`:** the central collection point. Uploads must be authenticated
  and name a `center_key`. It is the only role that can receive transfers from
  other nodes, and only when incoming hub transfers are enabled in settings.

The [role and ingress matrix](hub_ingest_operations.md#role-and-ingress-matrix)
gives the full rules.

Applications use center-scoped APIs for reports, videos, frames, and patient
timelines. See the [configuration guide](../setup/CONFIGURATION_GUIDE.md),
[hub operations guide](hub_ingest_operations.md), and
[hub deployment contract](deployment_note_hub_contract.md) for deployment details.

## Privacy and storage

Production roles check database, authentication, transport, and storage settings
at startup. Deployments provide the encrypted storage boundary required by their
storage profile. Structured logging and audit coverage depend on the workflow.

Before changing these areas, read the
[privacy guide](../setup/HOW_WE_KEEP_DATA_PRIVATE.md),
[key rotation guide](key_rotation.md), and
[video storage contract](video_storage_normalization.md).

## Key terms

- **Center and `center_key`:** a clinical center and its unique, stable key.
  Data and API access are scoped to centers. See
  [center access](center_access_operations.md).
- **`lx_dtypes` and LXDM:** `lx_dtypes` is the Python package from lx-data-models
  with the shared typed contracts and clinical knowledge base. The tracker calls this integration
  [LXDM](../feature-tracking/LXDM.yml) (`LX-Datenmodell-Integration`).
  See [LXDM host integration](dtypes_lookup_module_entrypoint.md).
- **`SensitiveMeta` and pseudonym hashes:** `SensitiveMeta` stores identifying
  details found in a report or video. Its `patient_hash` and `examination_hash`
  are salted fingerprints of name, date of birth and `center_key` (plus the
  examination date) that link records without storing identity in them. See
  [patient matching](source_patient_matching.md).
- **LXENC:** the application's encrypted file format for protected media. See
  [format versions](secret_rotation.md#format-versions).
- **`UploadJob`:** the database record that tracks one uploaded report or video
  through its processing status. See [hub operations](hub_ingest_operations.md).
- **Lease and fencing token:** a lease is a time-limited claim on a job by one
  worker; the fencing token is an increasing attempt number. Only the current
  token may publish results. See
  [locks, leases, and fencing](report_import_concurrency_implementation.md#locks-leases-and-fencing).
- **Canonical generation:** one validated, published version of a video: its
  canonical master and the streaming files built from it. A replacement becomes
  a new generation published at once. See the
  [video storage contract](video_storage_normalization.md).

# Dataloader YAML Authoring Guide

Start with the change you want to make. A dropdown can combine a translated
label, a stored identifier and a database row. Each has a different owner.

## Which change am I making?

| Operator task | Source and loading path | Verification |
| --- | --- | --- |
| Prepare a site | [Configure a deployment](#configure-a-deployment-with-one-setup-file) with a site key and exact package versions. | Review the plan and lock before applying. |
| Resolve a conflict | [Review the affected records](reference_catalog_migration.md#review-a-conflict) on the receiving machine. | Check the local decision, the correction queue and the next import or publication result. |
| Change a German report label | Override the label from `vocabularies/form_choices/patient_documents.yml` in a site pin or `study_metadata.vocabulary`. | Review the PDF dropdown and confirm the submitted `document_type` still uses the canonical value. |
| Add a patient gender or a table mapping target | Provision the gender row through the reference import workflow. The vocabulary selects its identifier and label. | Check `genders/` in the same cohort. Only names with exactly one matching database row are offered here and in table mapping. |
| Change a spelling recognized during review | Edit `gender` aliases in the appropriate vocabulary layer. The review serializer resolves them before persistence. | Distinguish `other` (Divers) from `unknown` (Unbekannt). Review can use baseline entries before a patient exists. Cohort additions require a local row. |
| Change a finding or classification choice | Select the exact clinical terminology release and check its dependencies and applicability rules. | Check the selected examination, finding and classification together. A vocabulary label cannot introduce a clinical concept. |
| Change an annotation label or its display | Provision labels and versioned label sets. Use `study_metadata.label_presentation` for study display names, colours and scopes. | Verify the stored label name and label-set version independently of the caption. |
| Change spreadsheet suggestions | The host reads header rules from `endoreg_db/data/study_import/prefill.yml`. Gender spellings and date formats use the effective vocabulary. `vocabularies/table_import_vocabulary.yml` supplies mapping suggestions. | Inspect the actual columns and review each proposed target against the selected terminology and available rows. |

## Operators and study owners

### What populates a dropdown?

Paths below start at `lx_dtypes/data/` in the installed package. The
[packaged data guide](https://github.com/wg-lux/lx-data-models/blob/main/lx_dtypes/data/README.md)
lists the source files. Start with the role of the file. A `.yml` extension
alone does not tell you which loader reads it.

| Folder | What the host uses |
| --- | --- |
| `vocabularies/form_choices/` | `load_study_vocabulary` combines `patient_documents.yml`, `cohort_rules.yml`, `statistical_analysis.yml` and `table_import_options.yml`. These provide choices before study assignment. |
| `vocabularies/` | `load_table_import_vocabulary` reads `table_import_vocabulary.yml` for header and value suggestions. The study's import options control how to read the table. |
| `studies/` | `parse_study_setup_yaml` reads a portable study definition such as `research.yml`. This is separate from site provisioning. |
| `reference_data/` | `endoreg_reference/config.yaml` selects `catalogues.yml` for application rows. Workforce and Green Endoscopy have their own manifests. |
| `terminology/` and `report_templates/` | Clinical concepts and reports have separate manifests. The loader follows declared dependencies, including units and information sources. |
| `versions/` | Retained releases preserve the definitions behind historical receipts. Leave the published bytes intact. |
| `migrations/` | `load_reference_migrations` reads reviewed rules in `reference_migrations.yml` for the target release. Editing a rule does not update the database. |

`definitions.yml` inventories the tree. `catalog.json` identifies releases,
resource paths and digests. Neither file provisions rows. The host resolves a
registered module and version, so pass that identity to import commands.

### Check a deployment or cohort override

1. Inspect the [shared vocabulary and YAML examples](https://github.com/wg-lux/lx-data-models/blob/main/docs/guides/study-metadata.md#study-vocabulary).
   A site can use its local report wording across studies. A protocol can
   restrict the offered report types for one cohort. Keeping identifiers
   stable lets sites compare records across translations. Differences in
   allowed values or alias meanings need review before pooling results.
2. For a site-wide change, use the LuxNix `lux-assets pin-vocabulary` workflow
   in the [LuxNix channel guide](https://github.com/wg-lux/luxnix/blob/main/docs/guides/lx-package-channel.md). The host verifies the digest of
   the snapshot selected by `LX_DTYPES_STUDY_VOCABULARY_PATH` under
   `LX_DTYPES_TERMINOLOGY_IMPORT_ROOT`. A missing or invalid configured file
   fails the load. With no pin, the host uses the packaged baseline.
3. For one saved cohort, edit `study_metadata.vocabulary` in its definition.
   The host merges edits by group and identifier, applying the cohort last.
   This preserves other studies' defaults. An explicit alias list replaces
   the inherited list.
4. As the authorized owner, compare `GET media/studies/vocabulary/` with
   `GET media/studies/vocabulary/?cohort_id=<id>` under the API prefix.
   Check `value`, `de`, `en`, `aliases` and `selectable`. The general response
   includes historical labels. The PDF endpoint
   `GET anonymization/document-types/dropdown/?language=de&cohort_id=<id>`
   returns only selectable types. Use the same cohort for validation.

For example, a historical `referral` may appear in a cohort filter while
PDF review offers only draft and final reports or histology reports. A
missing choice can reflect the protocol, a display-only type, an unavailable
row or the user's scope. Check those conditions before reimporting a catalogue.

### Publish choices to other machines

PyPI installations read the generic baseline from the installed wheel.
Keep site pins and study edits outside the package. The
[LX-Annotate publication workflow](https://github.com/wg-lux/lx-annotate/blob/main/docs/guides/terminology-delivery.md#publish-a-cohorts-dropdown-choices)
distributes only the saved cohort's vocabulary overrides and protocol metadata.
Provision compatible baselines, site pins and local database references first.

Use the following routes under the API prefix with a session belonging to
the cohort's active superuser owner.

| Request | Scope |
| --- | --- |
| `GET media/studies/vocabulary/publication/` | List active site and hub targets matching deployment-pinned HTTPS origins. |
| `POST media/studies/vocabulary/publication/` with `cohort_id` | Try all configured peers. Omit `target_ids` for this behavior. |
| The same POST with a nonempty `target_ids` list | Try only those listed peer IDs. Invalid selections fail before sending. |

Read each peer's result independently.

| Result | Next step |
| --- | --- |
| `applied` | Confirm the exact revision and digest on the receiver. |
| `pending` | Exchange the matching study and cohort with their original UUIDs. |
| `review` | Ask the local owner or administrator to [review the conflict](reference_catalog_migration.md#review-a-conflict). Replay the same revision after approval. |
| `rejected` | The receiver kept the local value. Discuss a revised proposal before publishing again. |
| `unreachable` or `failed` | Check connectivity, credentials and compatible baseline data, then retry explicitly. |

The peer-only
`media/studies/vocabulary/receive/` endpoint requires proxy-attested mutual
TLS and an authorized node credential. It checks the study and cohort UUIDs,
publisher, revision and effective vocabulary digest. The receipt keeps
imported definitions intact and applies only to a matching cohort. An empty
override set resets that cohort to the compatible deployment baseline.

## Configure a deployment with one setup file

`setup_deployment` is the operator entry point for a site and its exact package
selections. Its shared versioned contract is `DeploymentSetup` in
`lx_dtypes.models.contracts.deployment_setup`; the canonical field rules are in
the [package structure guide](https://github.com/wg-lux/lx-data-models/blob/main/docs/guides/dtypes-package-structure.md#deployment-setup-v2).
Implementation and operational readiness remain recorded in
[DtypesStudyDefinitions.yml](../../feature-tracking/DtypesStudyDefinitions.yml).

This command requires the matching installed `lx-dtypes` package declared in
`pyproject.toml` and pinned by `uv.lock`. A sibling source checkout used by
Pyright is not a runtime dependency. Verify deployment tests with the installed
package, without a `PYTHONPATH` override.

Start with a shipped template and edit the site's real immutable key and display
name. Templates are configuration starting points, not patient records or
permission grants:

```sh
python manage.py setup_deployment template minimal --output setup.yml
python manage.py setup_deployment schema --output deployment_setup.schema.json
```

The available templates are `minimal`, `coloreg`, `training`, and
`green_endoscopy`. `minimal` provisions only the site; its validate, plan and apply
steps need no registry when both package lists are empty. `training` selects an
independent training center plus `endoreg_reference` and `endoreg_workforce`;
it does not import the synthetic authoring package `training_preset`. Inspect
package selections before use. Workforce reference definitions do not create
employees or assignments, and training does not populate patient examples.
Template and schema export refuse an existing output file; choose a new path
when exporting again.

For YAML editor completion, associate the generated `deployment_setup.schema.json` with
`setup.yml`, or add this comment to the setup file:

```yaml
# yaml-language-server: $schema=./deployment_setup.schema.json
```

The schema is generated from the same Pydantic contract used at runtime. Editor
validation does not replace registry resolution or database reconciliation.

### Package roles (schema_version 2.0)

For older files, follow [the v1 conversion](#convert-a-v1-setup-file) first.

Setup files use `schema_version: '2.0'`. Each package role requires one
package kind, read from the registry listing (declared, catalog or migrated
kind):

| Role | Package kind | `activate` |
| --- | --- | --- |
| `reference_packages` | `application_data` | not allowed |
| `terminology_packages` | `terminology` | not allowed |
| `report_template_packages` | `report_templates` | allowed, at most one |
| `study_packages` | `study` | not allowed |

`validate`, `plan` and `apply` reject a selection whose kind does not match
its role, and also reject unclassified packages. Reference packages are
projected as reference catalogues. Terminology and report-template packages
are validated as clinical graphs. Study packages are resolved and pinned
in the lock only.

### Validate, review, apply

Deploy compatible lx-dtypes and endoreg-db versions and apply migrations first.
Provisioning the shipped registry is a separate explicit step:

```sh
python manage.py migrate
python manage.py setup_deployment provision
python manage.py setup_deployment validate --file setup.yml
python manage.py setup_deployment plan --file setup.yml --lock-file setup.lock.yml
```

`provision` uses the existing governed terminology storage. It can initialize
the default active bundle when the registry is initially empty. It does not
project clinical tables. Register custom packages through the existing governed
terminology import workflow before selecting them in a setup file.
Sources must already be available locally through the governed registry; remote
source URLs are rejected. Site-only setups can omit `provision` entirely.

`validate` checks the setup and resolves its exact registered packages.
`plan` reconciles the selected catalogues and site against the current database,
reports additions, reuse and conflicts, and resolves content digests. It does
not change database rows or registry selection. Supplying `--lock-file` writes
the explicit review artifact; omitting that option previews without creating it.
Review both the plan and the generated lock before applying.
The lock contains the setup and selected packages, each with `sources` entries
for the root and dependencies (`module`, `version`, `content_sha256`). Its package
digest covers the complete resolved source closure. A successful plan can replace
an existing lock file; a conflicting plan exits unsuccessfully without writing
one. The lock path must differ from the setup path.

After reviewing the plan and lock, apply the exact selection.

```sh
python manage.py setup_deployment apply --file setup.yml --lock-file setup.lock.yml
```

A successful run selects the local center and provisions the requested catalogues.
`apply` requires that lock, checks that it belongs to the current setup, resolves
the same content again and repeats conflict checks. Changing YAML or package
content requires a new plan and review. Retain the setup and lock alongside
deployment records; neither is a substitute for a database/registry backup.
There is no force-overwrite option or fallback to old host fixtures.
For an existing installation, set `adopt_existing: true` explicitly only after
reviewing the plan. Adoption retains equivalent rows and their primary keys;
different fields or relationships remain conflicts. The default is `false`.

The site's `center_key` is immutable. Applying the setup creates or reuses the
matching center and explicitly selects it through `ApplicationSettings.center`
for local intake. A conflicting existing key/name is an error. This selection
does not change a remote sender's center or replace explicit study ownership.
An empty package selection still permits independent local center provisioning.

Reference packages project their complete catalogue dependency closure.
Study packages resolve and pin their definitions. On a report-template package,
`activate: true` selects the
registry's active knowledge base. It does not create study membership, endpoints,
datasets, employees, presets or every clinical graph row. `activate: false`
leaves the existing selection unchanged; it is not a deactivation request.
Clinical graph, preset and employee imports below retain their explicit roles.

### Transaction and recovery boundary

Center selection and catalogue changes commit in one database transaction.
Registry activation follows that commit and is a separate filesystem operation.
An activation failure can therefore leave the database provisioned while the
command returns failure. A rejected concurrent registry revision leaves the
existing active selection unchanged. Inspect the current registry and command
error, review a fresh plan where required, and retry the idempotent setup with
matching content. Do not delete imported rows or rewrite receipts to retry.

For deployment rollback, restore the database, registry and immutable package
artifacts together. Removing a package from a setup does not delete its rows,
captured records or historical definitions. Setup commands do not reverse
database migrations or establish clinical approval.

## Versioned clinical provisioning

### Import application reference rows

Clinical reference definitions are owned by `lx-dtypes`. The host projects
validated catalogues into its existing relational tables; it does not execute
model names or Python imports supplied by YAML. Readiness and remaining gates
are recorded only in [DtypesStudyDefinitions.yml](../../feature-tracking/DtypesStudyDefinitions.yml).

The current application catalogue is `endoreg_reference@2.0.0`. It includes
genders, labels, label sets and report reader flags. The shared vocabulary
reads gender aliases from the verified `endoreg_reference@1.1.0` resource.
This lookup needs no second database import. PDF report identifiers come
from the shared `DocumentType` contract.

Run database migrations first, provision the governed terminology registry,
then reconcile an exact identity:

```sh
python manage.py migrate
python manage.py setup_deployment provision
python manage.py import_reference_catalog --module endoreg_reference --module-version 2.0.0 --dry-run --format yml --adopt-existing
```

Check the proposed creations, adoptions and conflicts. A dry run never opens
a review. If the plan is acceptable, apply the same selection.

```sh
python manage.py import_reference_catalog --module endoreg_reference --module-version 2.0.0 --adopt-existing
```

Success binds the rows to a receipt. A blocking reconciliation plan on a
write request queues [local review](reference_catalog_migration.md#review-a-conflict)
without applying the conflicting catalogue.

The import command requires an already registered package. Registry provisioning
uses the existing `hydrate_shipped_terminology()` / `TerminologyService` workflow;
it does not activate a study. `load_base_db_data` is the compatibility bootstrap:
it explicitly provisions shipped registry entries before importing the pinned
`endoreg_reference@2.0.0` catalogue. This application package references units
and information sources owned by terminology dependencies; it carries no parallel
clinical definitions. Its complete dependency snapshot and catalogue are projected
in one transaction. Historical 1.x package bytes remain available for receipt
verification. Existing conflicting clinical rows require explicit review.
The `load_base_db_data --dry-run` command never provisions registry files.
Both module
and version can be selected explicitly. No command imports patient data, creates
user-owned cohorts or changes study activation.

The loader reuses an existing receipt when the catalogue digest matches and
every bound row still exists. Dependency-backed catalogues such as 2.0.0 also
require a matching terminology receipt and all of its bound rows. The catalogue
digest includes the validated dependency package snapshot ID, so changing the
YAML parser must preserve the snapshot identity of an unchanged release.
A receipt match checks row existence. Use `--verify` to compare stored fields
and relations, or `--dry-run` for a write-free reconciliation plan.
The full plan distinguishes creation, equivalent legacy adoption, reuse and conflict.
Adoption retains primary keys and records `legacy_equivalent`; it does not claim
the historical records originated from the newly imported package. Duplicate
identities, changed fields or relations, missing imported rows and changed
content under an existing module/version/projection block the operation. Back up
the database and registry together before adopting an installed database. Resolve
conflicts through reviewed mappings or a separately versioned definition; there
is no force-overwrite or YAML fallback option.

All catalogue rows, foreign keys, many-to-many links and the validated immutable
receipt commit in one transaction. Full reconciliation checks persisted definitions
instead of repairing drift; receipt reuse leaves local changes untouched.
Reference imports use the same process and
PostgreSQL advisory locks as preset provisioning. An import failure rolls back
its changes; restoring a deployment must restore captured records and their
original receipts together.

### Choose a subset or a clinical graph

The existing `load_unit_data`, `load_disease_data`, `load_medication_data`,
`load_examination_data` and other bootstrap subcommands use current package
sources. Application loaders default to `endoreg_reference@2.0.0`; unit and
information-source loaders import its complete dependency closure. Examination,
indication and finding loaders require explicit `--module` and `--module-version`
arguments and import that selected graph and its application dependencies atomically.
Select or upload terminology in the reporting or study setup workflow first;
application bootstrap does not select clinical definitions for users. Nonclinical subsets
retain only the terminology dependencies their selected records require. They preserve public command
names and adopt only equivalent rows. Use `--module` and `--module-version`.
For a configurable subset, use the typed catalogue selector:

```sh
python manage.py import_reference_catalog --module endoreg_reference --module-version 2.0.0 --record-type medication --dry-run --format yml --adopt-existing
```

The plan should identify medication records and their required dependencies.
For the canonical clinical graph, use `import_clinical_reference_data` with the
same explicit module/version and dry-run options. Its plan includes field-level
existing/proposed values. Clinical graph imports preserve descriptors, templates
and definition metadata in an immutable graph snapshot. A successful catalogue
import is not evidence that a conflicting canonical graph can be adopted.

### Optional reference packages and authoring

`endoreg_workforce@1.0.0` contains 39 profession, qualification and shift
reference definitions. It contains no employees or assignments.
`endoreg_green_endoscopy@1.0.0` contains 153 sustainability definitions and
uses `endoreg_reference` for its shared units and centers. The corresponding
compatibility commands import only their declared kinds and required relations:

```sh
python manage.py load_profession_data
python manage.py load_qualification_data
python manage.py load_shift_data
python manage.py load_green_endoscopy_wuerzburg_data
```

Check that the requested reference kinds and their dependencies are present.
Deploy the matching lx-dtypes code and packaged data together with endoreg-db,
then apply the host migrations and provision the registry. An older installed
lx-dtypes release without the reference-catalogue contracts is incompatible.
Existing source fixtures are no longer an import fallback.

## Versioned presets from shared terminology storage

The authoritative readiness record for this path is
[`DataLoading.yml`](../../feature-tracking/DataLoading.yml), criterion
`optional_center_employees`. The clinical graph migration remains tracked in
[`DtypesStudyDefinitions.yml`](../../feature-tracking/DtypesStudyDefinitions.yml).

For centers, genders, labels, examination references, and optional employees,
author standard lx-dtypes packages instead of duplicating host fixtures. The
canonical [package structure guide](https://github.com/wg-lux/lx-data-models/blob/main/docs/guides/dtypes-package-structure.md)
provides a complete directory tree, executable `.yml` examples, validation
commands, field/reference rules, and an agent checklist. Use
the existing terminology provisioning/import workflow to register an exact
module/version in `TERMINOLOGY_ROOT` (the shared
`get_runtime_paths().terminology` directory used by lx-annotate). Then run:

```sh
python manage.py import_study_preset --module YOUR_REGISTERED_MODULE --module-version YOUR_REGISTERED_VERSION
```

The command reads the existing terminology service and does not scan arbitrary
directories, provision a default package, or change the active study. A package
may contain `study_preset`, ordinary `examination`/`examination_type` records,
and optional `center_employee_list` records. See the lx-dtypes
`docs/guides/package_boundary.md` for the typed fields and ownership contract.
Missing clinical findings/indications and ambiguous legacy names abort the
whole import. Provision the clinical graph first; this importer does not
replace the separate dtypes study-definition implementation.

Preset imports create missing definitions and reuse equivalent existing rows.
They reject changes to existing examination, gender, label-type, label, or
versioned label-set fields and relationships, rolling back the entire import.
Use a distinct definition identity for a different meaning; importing another
package must not reinterpret rows already referenced by clinical records.

To add only employees to already provisioned centers:

```sh
python manage.py import_center_employees --module YOUR_REGISTERED_MODULE --module-version YOUR_REGISTERED_VERSION
```

Employee records reuse lx-dtypes `Examiner`/`ExaminerDataDict`, with `center`
referencing the immutable host `center_key`. They are always optional and are
added to existing recognition lists without removing local entries. Without
local names, the report pipeline delegates default configuration to
lx-anonymizer. Existing examiner identity hashes are unaffected.

## Package authors

Author `.yml` records using the strict `reference_catalog` contract in the
[shared package guide](https://github.com/wg-lux/lx-data-models/blob/main/docs/guides/dtypes-package-structure.md).
Each field, nullable value and relation is declared in `lx_dtypes`.
Unknown fields, duplicate identities and dangling relations fail validation.
Green Endoscopy records without names use declared composite natural keys;
quantities belong to the definition and do not form part of the key.

### Portable packages

Endoreg maintainers own host publication and persistence; lx-dtypes owns package
schemas, dependency resolution and validation. Operators can publish immutable
folders or ZIP archives using the configured runtime terminology/export roots:

```sh
python manage.py terminology_packages build /srv/authoring/custom/config.yaml custom
python manage.py terminology_packages export /srv/authoring/custom/config.yaml custom.zip
python manage.py terminology_packages import /srv/import/custom.zip imported_custom
python manage.py import_clinical_reference_data --module custom --module-version 1.0.0 --config-path /srv/authoring/custom/config.yaml --dry-run
```

Remove `--dry-run` after reviewing the plan. Building or importing an artifact
does not activate a registry selection. Publication validates the complete
dependency closure, refuses replacement, and uses the protected host filesystem
operations. New clinical imports retain a typed complete package snapshot,
including validators, report records, study presets, reference catalogs and
employee lists. `load_imported_package(module, version)` restores that snapshot
without consulting the active registry. Legacy graph-only receipts remain
readable, but cannot silently become complete package receipts or supply study
evaluations; they require an explicit separately reviewed migration.

## Host developers

For code that consumes form choices, use
`endoreg_db.services.studies.vocabulary.request_study_vocabulary(request)`
for user-scoped API reads, `host_study_vocabulary()` before assignment and
`cohort_metadata(cohort)` for a previously authorized cohort. The latter
includes any published overrides. Use `metadata_with_source(cohort)` if an
editor needs to show who controls the choices. Keep raw saved metadata for
snapshot and exchange integrity. Loading the reference catalogue cannot
publish dropdown edits.

### Reference provisioning layers

[`dataloader.py`](../../endoreg_db/config/settings/dataloader.py) pins
`APPLICATION_PACKAGE` for application data and `CLINICAL_PACKAGE` for clinical
test helpers. Clinical commands require explicit package selection.
`KnowledgeBaseIdentity` validates the module and version together. Repeated
imports check package content, receipts and bound rows. Missing receipts or
rows trigger a fresh check. Use `--verify` to check local field changes.
Publish changed package content under a new version.

[DataLoading.yml](../../feature-tracking/DataLoading.yml) tracks loader contracts
and verification. [DtypesStudyDefinitions.yml](../../feature-tracking/DtypesStudyDefinitions.yml)
tracks versioned reference-data and study provisioning.

- `setup_deployment` composes site provisioning, versioned catalogue imports,
  and optional knowledge-base activation. Its reviewed lock pins the resolved
  content. Database provisioning and registry activation have separate recovery
  boundaries.
- `lx_dtypes.models.interface.DataLoader` resolves standard knowledge-base YAML
  and validates shared contracts. Registry provisioning owns filesystem sources.
- `endoreg_db.services.reference_data.catalog` projects validated
  `ReferenceCatalogSnapshot` data atomically into explicitly allowed ORM models.
  `endoreg_db.services.reference_data.clinical_projection` projects the clinical
  graph with its immutable definition snapshot.
- `endoreg_db.management.reference_catalog_command` preserves public command
  names with explicit package versions and dependency closure.
  `endoreg_db.helpers.data_load_orchestrator` exposes `load_base_db_data` and the
  other command wrappers through the compatibility implementation in
  `endoreg_db.helpers.data_loader`.

### Collect and verify an examination

After creating an owned study and importing its package, collect an authorized
examination explicitly:

```sh
python manage.py collect_study_examination --owner 1 --study 2 --patient-examination 3 --module custom --module-version 1.0.0 < record.json
```

The command checks the owner's center scope, computes validation using the
persisted package, and saves the typed ledger and evaluation together with
study provenance. Optional `--report-template` selects its exact definition.
Cohort collection uses the service with an authorized, host-resolved membership
queryset; the command collects study-level records only. Collection creates an
immutable entry; amendments create another
entry. Live cohort previews do not persist evaluations.
Retained entries protect their referenced study, cohort, examination and package
receipt from deletion. Report runtime snapshots
also validate against the canonical runtime result schema; an empty object
means no historical evaluation exists, while malformed nonempty results fail
validation.

Deploy this workflow with a coordinated lx-dtypes release containing the
`packages` artifact APIs, `PackageSnapshot`, and `StudyCollectionRecord`.
Publish and pin that compatible release before deploying these host consumers;
a sibling source checkout is only a development verification arrangement.
Pydantic 2.12 or newer is required for strict unknown-field rejection.

## Compatibility and migration notes

### Convert a v1 setup file

A `schema_version: '1.0'` file is refused by `validate`, `plan` and `apply`.
Convert it explicitly into a new file, review the result, then plan again:

```sh
python manage.py setup_deployment migrate setup-v1.yml --output setup.yml
```

`migrate` never rewrites the input file and refuses an existing output file.
Each v1 `study_packages` entry moves to the role of its kind.
`activate: true` is kept only on a report-template package.

### Catalogue history

The historical `endoreg_reference@1.0.0` preserves the previous clinical catalogue,
including diseases, medications, laboratory definitions, examination times,
classifications, units and relations. Its host provisioning records also cover
the previous bootstrap's centers, hardware configuration and labels. It contains
no patients, employee names, model weights or active-model selection. Local
center defaults are configured independently of a study or catalogue.

`coloreg@0.2.0` includes this historical catalogue as a standard package dependency.
`coloreg@0.1.0` remains available with its original content digest. The catalogue
preserves legacy relational meanings; the canonical ColoReg graph remains a
separate typed representation. Conflicting graph definitions cannot overwrite
legacy rows merely because their names match.

`load_base_db_data --reconcile-legacy` and `migrate_reference_catalog`
use the same strict 2.0.0 reconciliation as ordinary bootstrap. Neither command
replays the historical colorectal relationship repair. See [historical evidence](reference_catalog_migration.md#historical-evidence) for the seven indication relationships and their intervention dependencies.

The old qualification/shift commands had incorrect source-directory wiring.
The versioned package carries the intended existing source definitions. An
installation populated by those broken paths may need reviewed reconciliation;
the new importer never silently rewrites an inconsistent row.

Legacy missing Green Endoscopy weights represented as NaN reconcile to null,
matching the weight model. Other non-finite numbers are rejected.

### Older loaders and commands

Callers migrating from the removed `endoreg_db.utils.dataloader` and
`endoreg_db.utils.yaml_model_loader` APIs should use the public management
commands or the typed reference-data services. Arbitrary fixture directories,
Python model names, and warning-and-skip imports are no longer supported.

The `--source yaml` and `--source hybrid` options and unpinned indication
overlay were removed. Select the module and version explicitly.

`load_center_data` now loads center identities only: it neither reads the
packaged first/last-name files nor resets existing center employee relations.
The public load commands remain as versioned catalogue compatibility entry points. Back up the database before changing selected definitions;
restore it to reverse a projection, since reimport does not remove added names.

# Current reference catalogue reconciliation

Owner: endoreg-db maintainers. Scope and readiness are recorded in
[DtypesStudyDefinitions.yml](../../feature-tracking/DtypesStudyDefinitions.yml).

## Command sources

Start with the [data loading guide](dataloader_yaml_authoring.md) to identify
the package, deployment setting or cohort override that owns a value.

`load_base_db_data`, `load_base_db_data --reconcile-legacy`, and
`migrate_reference_catalog` now reconcile `endoreg_reference@2.0.0` through the
same typed importer. The older command names remain usable, but no longer invoke
the historical colorectal relationship repair. The compatibility flag does not
permit overwriting clinical definitions.

The application catalogue references terminology-owned units and information
sources. Their pinned graph and the application rows commit in one transaction.
Examinations, indications and findings are provisioned separately from the
selected terminology. Compatibility clinical loaders require an explicit registered module and version.
Users select or upload terminology in the reporting or study setup workflow before
loading examinations and findings. There is no default clinical package.

## Preview and apply

Provision the shipped terminology registry before a dry run. A dry run never
hydrates registry files or writes database rows.

Choose either command to preview the current application catalogue.

```sh
python manage.py load_base_db_data --dry-run --format yml
python manage.py migrate_reference_catalog --dry-run --format yml
```

Check the proposed creations, equivalent rows and conflicts. Back up the
database and registry together before applying a reviewed plan.

```sh
python manage.py load_base_db_data
```

On success, the host records the import receipt or reuses a matching one.

Both entry points adopt equivalent existing rows, preserve primary keys, validate
all dependency definitions, and reject conflicting meanings without partial
writes. Repeating a successful import is idempotent. The importer can reuse
matching catalogue and terminology receipts when all bound rows still exist.
Use `load_base_db_data --verify` to compare stored fields and relations.
Use `--dry-run` for a write-free plan. These commands leave study activation
and patient data unchanged.

For clinical definitions, review the selected package explicitly:

```sh
python manage.py import_clinical_reference_data --module coloreg --module-version 0.3.0 --dry-run --adopt-existing
```

Preserve conflict output and resolve differing clinical meanings through a
reviewed terminology release or a separately reviewed migration. There is no
force-overwrite option. Local test results do not authorize production changes.

## Review a conflict

Open **Offene Terminologiekonflikte und Nachbearbeitung** in LX-Annotate
at `/studies/migration` on the receiving machine. Identify the source before
choosing a resolution.

| Source | When a review appears | Who can decide |
| --- | --- | --- |
| Published cohort choices | A matching receipt would change the interpretation of local values. A pending receipt still needs the matching study and cohort UUIDs. | The local cohort owner within their authorized scope or an active local superuser. |
| Application catalogue | A non-dry-run `import_reference_catalog` encounters a blocking reconciliation plan. It queues the package identity without applying the conflicting catalogue. | An active local superuser. |
| Clinical terminology | Switching versions of the same module affects existing examinations, findings, classifications or choices. Selection stops before activation. | An active local superuser. |

A dry run alone creates no review. A failed parse, missing package or
unsupported relationship needs a corrected source or a separately reviewed
migration. The review page cannot repair every import error.

1. Select **Änderungen prüfen**. Check the release or revision, current and
   incoming values, other affected studies, clinical records and datasets.
   If a record or revision changes while you review it, reload the preview.
2. Reject a change to keep the local interpretation, map the value to an
   offered target, or flag affected entries for manual correction. Global
   package changes must be rejected together. For catalogue conflicts,
   automatic mapping is limited to eligible gender description or abbreviation
   differences. Shared clinical changes require administrator access.
3. For changes that affect data, choose a dataset strategy below. Select
   **Entscheidungen prüfen**, check the summary and confirm with
   **Verbindlich anwenden**. Complete flagged corrections in the same page.

| Strategy | Effect |
| --- | --- |
| One copy per study | Copy affected datasets and memberships for each study. Keep the protected patient and media originals shared. Check unlinked records separately. |
| Migrate in place | Update eligible underlying values across the affected studies and retain the dataset identity. |
| Replace | Transfer memberships to a replacement dataset and remove the old dataset after explicit confirmation. Protected originals remain shared. |

The host preserves the decision and historical evidence. Check the correction
queue after applying. For a publication, resend the same revision to verify
the peer response. For a terminology change, retry selection of the exact
release. For a catalogue, rerun the same projection with `--dry-run` and
inspect the result. Newly affected records can require another review.

## Historical evidence

The immutable `colorectal_indication_interventions_v1` specification and its
`endoreg_reference@1.0.0` digest remain historical evidence for existing receipts
and service-level regression tests. They are not the source of current CLI
provisioning. Do not rewrite their digest or interpret old approval evidence as
approval for a different catalogue.

# Importing Study Tables with YAML Mappings

Responsible: endoreg_db, lx_dtypes, and lx-annotate. The import workflow, receipts, and cohort integration are tracked in [DtypesStudyDefinitions.yml](../feature-tracking/DtypesStudyDefinitions.yml). Document decoding and block selection are tracked in [TableBlockParser.yml](../feature-tracking/TableBlockParser.yml).

## Reference-data prerequisites and cohort compatibility

The selected mapping's exact package must be installed as **clinical reference
data**, including its complete package snapshot. Registration or a successful
mapping upload alone is insufficient. Missing prerequisites return HTTP 409 with
`clinical_reference_package_required`, the package module/version, and an operator
action. The UI displays that cause. Rejections are logged with safe identifiers
and error types, never spreadsheet cells or patient identities.

Fresh bootstrap uses `endoreg_reference@2.0.0`. This application-data package
contains no clinical copies: its external references resolve through pinned
`lx_units` and `endoreg_information_sources` dependency snapshots, projected atomically
with the application catalogue. Historical 1.x releases remain immutable.

An operator reviews `import_clinical_reference_data --module MODULE
--module-version VERSION --adopt-existing --dry-run` for the selected reporting
package. Equivalent legacy rows may be adopted explicitly; genuine differences
remain blocked for review in lx-dtypes. The shared missing-text rule treats empty
and `unknown` descriptions alike without rewriting stored descriptions or receipts.
An examination's finding membership is additive across packages; reading remains
scoped to the active package. Different clinical meanings are never merged.
Existing databases containing legacy definitions still require conflict review.

The import template and inspection vocabulary take their package from the cohort's
`terminology_requirements`. Multiple requirements require an explicit selection;
a mapping outside those requirements is rejected before import. Users must choose
source-value-to-finding mappings explicitly. The generic `colonoscopy.yml` example
has no study-specific finding defaults; a generic polyp is not evidence of resection.
Existing saved mappings keep their immutable identities.

Use the same owned cohort throughout the mapping workflow. Pass `cohort_id`
as a query parameter to `GET media/studies/table-mappings/` and inside the
multipart `options` JSON for `POST media/studies/table-mappings/inspect/`.
Inspection uses the cohort's vocabulary overrides and restricts gender
choices to selectable database rows. Without a cohort, inspection uses the
deployment vocabulary. For a cohort with multiple packages, include the
selected `knowledge_base` in `options`. A package mismatch returns HTTP 409
with `cohort_package_mismatch`.

Validation and import return `eligible_examinations` and `warnings`. Eligibility
uses the same study criteria as statistics, so a successful import with no
matching examinations is reported explicitly. Warnings show the required packages
and findings; they do not rewrite imported observations. Draft analyses also
produce a warning and remain skipped until their protocol requirements are
resolved by the study owner. The template alone does not supply lesion linkage,
measurements or approved protocol identifiers required for analysis.

## Persisted Studies

`endoreg_db.models.other.study.Study` stores studies independently of lx-annotate: UUID, name, hypothesis, description, owner, and timestamp. The shared contract `lx_dtypes.models.contracts.study.StudyDefinition` validates the fields at the API and model boundaries.

`GET/POST media/studies/` and `GET/PUT/DELETE media/studies/{id}/` manage one's own studies. POST/PUT accept `name`, `hypothesis`, and `description`; owner and UUID are assigned server-side. Reading requires `patient:read`, writing requires `patient:write`. Foreign studies are not accessible.

The `StudyCohort` model is also located in **endoreg-db**, under `endoreg_db/models/other/study_cohort.py`. Its foreign key `study` allows multiple cohorts per study. For cohort POST/PUT, `study_id` selects an owned study; the response contains the same ID. Without an ID, a new cohort automatically receives its own study. PUT without `study_id` keeps the previous study. Historical standalone cohorts or those created directly via the ORM may initially lack a study reference; a study will be created upon the next API save.

Deleting a study removes its cohort definitions and their links. Datasets, patients, clinical datasets, and media are retained. Deleting a single cohort does not remove its study. Study-wide datasets result from the cohort links; there is no duplicate membership table in the study model.

EndoReg migrations `0095_study` and `0096_studycohort` create the tables without depending on lx-annotate. lx-annotate migration `0014_studycohort_study` first creates parent studies; `0015_move_studycohort_to_endoreg` moves cohorts and both membership tables into endoreg-db. IDs, UUIDs, owners, timestamps, and JSON definitions are preserved. Primary key sequences are updated. An already populated target table blocks the migration instead of overwriting existing data. The rollback path restores the previous cohort tables and moves their contents back.

Existing Python imports from `lx_annotate.models.study_cohort` and `lx_annotate.models` remain intact as re-exports. The registered model name is now `endoreg_db.StudyCohort`; Django model permissions therefore use the app label `endoreg_db`. API workflows remain in lx-annotate. Both applications and the shared contract must be deployed together.

## Workflow for Researchers

1. Save and select a cohort with a name and hypothesis in lx-annotate.
2. Either build the mapping from the table itself (see [Mapping assistant](#mapping-assistant)) or select **New mapping from template** or copy the [example mapping](../endoreg_db/data/study_import/colonoscopy.yml). Adapt column names to your own table, assign a custom UUID as the `mapping_id`, and select an existing knowledge base version. The template in the UI automatically receives a new UUID.
3. In the **Import study table** section, load or edit the YAML file and select **Save mapping**. Already saved mappings are available in the dropdown list.
4. Select the authorized center and the source document.
5. **Validate table** executes the clinical import, dataset attachment, and study ledger capture, including database constraints and evaluation against the exact persisted full package snapshot; the complete transaction is rolled back.
6. **Import into cohort** validates again and atomically saves clinical rows, the linked dataset, and immutable study collection entries for ledger Excel export or hub transfer. A missing package snapshot, invalid observation, or capture failure rolls back the clinical import, dataset attachment, and collection entries. Previously saved mapping files remain available. The preview is subsequently reloaded.

### Mapping assistant

The **Create mapping from the table** section of the import panel builds a mapping without editing YAML:

1. Select the source document, set the delimiter and encoding for delimited text, and choose a sheet or document table if prompted. Select **Read columns**, then confirm the table block and any key-value context blocks. When automatic inspection cannot distinguish a header from data, confirm the header depth explicitly. For the legacy single-header workflow, set the header row.
2. Assign a column to the row ID, first name, last name, birth date, gender and examination date, and choose a date format where cells are not ISO dates or native Excel dates. The examination is either the same for all rows or read from a column. Each finding group is a column or a constant finding, with optional classification columns.
3. **Read values** lists the distinct cells of the gender, examination, finding and classification columns. The assistant displays localized terms from the selected package and saves their canonical identifiers. It suggests exact identifier, label and curated alias matches among eligible concepts. Ambiguous or unknown values remain unassigned for review.
4. **Save mapping** stores an ordinary mapping (submitted as JSON, which is valid setup YAML) and selects it. Validation and import then proceed as in steps 4–6.

**Read columns** uses [`prefill.yml`](../endoreg_db/data/study_import/prefill.yml)
for headers and patient-line detection. The [effective study vocabulary](wiki/dataloader_yaml_authoring.md)
supplies date formats and gender spellings. The editor fills only unset fields.
Review each suggestion before saving.

- Headers are matched against per-field synonyms (`Vorname`, `Patient.Nachname`, `Geburtsdatum`, `Fallnummer`, `Untersuchungsdatum`, `Befund`, …), case-insensitively and by the last part of dotted names. Earlier synonyms win, so `Nachname` is preferred over a generic `Name`.
- Date columns get the first selectable `date_format` that parses every sampled cell. ISO and native Excel dates need none.
- If no first or last name column is found, up to five cells of each free-text column are passed to the `spacy_patient` extractor. A column in which at least two cells yield both names (placeholders such as `unknown` do not count) becomes the patient line, and first name, last name and birth date are mapped to it with `extractor: spacy_patient`. The extractor recognizes lines such as `Patient: Mustermann, Erika, geb. 01.02.1980`. If the local spaCy model is missing, only header suggestions are returned.
- Gender is never prefilled from spaCy: lx-anonymizer guesses it from the first name. Users may opt in per mapping and are warned.
- **Read values** suggests a gender identifier from its configured value and aliases when it is selectable and the host has a matching database row.

Sampled cells are processed in memory and never returned; the response holds column names and rule spellings only.

Selecting a different file, cohort, terminology package or source setting clears the previous column and value assignments. If an examination or finding selection makes a term ineligible, resolve that assignment before saving.

Value maps are omitted when every cell is already spelled as its identifier. A column with more than 200 distinct values, or values longer than 255 characters, is flagged as truncated: unseen values fail validation with `unmapped_value` until they are added to the YAML. Identity columns are never read for values unless a caller names them explicitly.

One dataset is created per file import. The same user, mapping ID, center, and file content will reuse the same dataset upon repetition. The name comes from the mapping; the API allows `dataset_name`. Clinical datasets have `dataset_type: clinical` and `ai_model_type: null`. They can therefore be managed independently, even without videos or annotations.

## Managing Datasets and Studies

The study page and dataset settings offer **Manage datasets**:

* Creation, viewing, and renaming, including description.
* **Merge** creates a set-theoretically distinct union of selected datasets. Source mappings and clinical objects remain intact. If modalities differ, a clinical research dataset is created.
* **Split** creates two independent datasets from selected and remaining patients. All examinations, videos, and annotations for a patient are kept together. The API allows up to 20 disjoint, complete patient groups. A video without a distinct patient blocks the split.
* Study assignments can be added and removed. Studies themselves can be read, edited, and deleted; deleting them does not remove any datasets.

Datasets are modified by the owner or a superuser. Full center authorization is additionally checked. Historical datasets without an owner can be managed by superusers. The system default dataset is protected against modification and deletion. An active training or export run blocks deletion.

**Delete dataset** first displays the affected mappings and requires an explicit selection:

1. Remove only the dataset, memberships, and study links.
2. Additionally remove verifiably exclusively imported examinations along with their unaltered findings.

The preview lists the removable examinations as well as reasons for retained datasets. Shared, media-linked, subsequently edited, and historical examinations without proof of ownership are kept. Patient identities, media files, and annotations are never deleted by this action. Direct video-to-dataset assignments switch to the existing system default. Import receipts remain with an empty examination link; a new mapping ID is required to re-import explicitly deleted rows.

The server requires the signed preview token, no older than 15 minutes, along with the `mode`. It re-checks current membership, links, clinical contents, and permissions within the transaction. An outdated preview must be reloaded. Existing training split snapshots are retained even after their source dataset is deleted.

| Route under `media/studies/` | Methods and Payload |
| --- | --- |
| `datasets/` | GET list; POST `name`, optional `description`, `dataset_type`, `ai_model_type`, `is_active` |
| `datasets/{id}/` | GET details; `?members=true` appends patient groups; PUT `name`, `description`, `is_active`; DELETE `mode`, `preview` |
| `datasets/combine/` | POST `name`, `sources: [id, …]` |
| `datasets/{id}/split/` | POST `partitions: [{name, patients: [id, …]}, …]` |
| `datasets/{id}/deletion-preview/` | GET signed token, `removable`, `retained`, and affected memberships |
| `cohorts/{id}/` | GET, PUT, DELETE of owned study |

Deletion modes are named `memberships_only` and `exclusive_imported_records`. The pre-existing route `settings/application/ai_datasets/{id}/study_cohorts/` reads study links and sets them using POST `cohort_id`, `linked`.

A table row describes one examination. `row_id` must permanently identify this source row, even after re-sorting or re-exporting. Multiple findings from the same examination are mapped as named column groups. Multiple rows may supplement the same examination but then require different, stable source identities.

## Research spreadsheets and LX exchange workbooks

Use a YAML mapping for existing researcher CSV/XLS/XLSX files: it maps their
wording into an exact versioned KB and creates validated clinical observations.
The study ledger download is a separate lossless exchange workbook whose canonical
payload retains study snapshots and assessments. Import that workbook through the
ledger exchange action, not through an inferred column mapping. Human-readable
worksheets support review; editing their display cells is not a clinical correction
workflow. Hub transfer and ledger workbook exchange use the same shared exchange
contract.

## Mapping formats

The shared contract is `lx_dtypes.models.contracts.table_import.TableMapping`.
The parser loads its exact registered package through `lx_dtypes.packages.load_registered_package`
and validates ledger observations against that package before persistence.
`TableMapping.model_json_schema()` provides the machine-readable schema.
Unknown target fields, duplicate YAML keys, YAML aliases, and executable tags are rejected. A mapping cannot load Python modules or define permissions.

| Key | Meaning |
| --- | --- |
| `mapping_id`, `name`, `schema_version` | Stable mapping identity, display name, and format version |
| `knowledge_base` | Exact `knowledge_base_module` and `knowledge_base_version` |
| `source` | `delimiter`, `encoding`, `sheet`, and 1-based `header_row` in version 1.0. Version 1.1 uses `block`, optional `context`, and `record_shape`. |
| `row_id` | Permanent source identity per examination row |
| `first_name`, `last_name`, `dob`, `gender` | Complete patient identity and explicit gender terminology |
| `examination_date`, `examination` | Examination date and canonical examination concept name |
| `finding` | Optional short form for a finding group |
| `findings` | Named finding groups with `finding` and `classifications` |

A string is an exact column name; a list concatenates multiple columns in the specified order. Physical proximity is not guessed. The full form is:

```yaml
first_name:
  columns: [Patient.Vorname]
  required: true

```

`columns` and `value` are mutually exclusive. `value` sets an explicit constant value, for example, `examination: {value: colonoscopy}`. `separator` determines the concatenation of multiple columns; the default is a line break. `values` is a complete mapping of source values to canonical values. An unknown, non-empty value is rejected; there is no fuzzy automatic concept selection.

`date_format` uses the Python `strptime` notation, for example, `'%d.%m.%Y'`. Native Excel date cells are read as ISO calendar dates. Without a date format, ISO dates (`YYYY-MM-DD`) are required. `required: false` allows empty optional finding fields; it is not permitted for patient and examination identities. Missing source columns remain an error even for optional values.

Named groups receive stable finding identities independently of one another:

```yaml
findings:
  polyp_1:
    finding:
      columns: [Polyp_1_Befund]
      values: {Polyp: colon_polyp}
    classifications:
      lesion_planarity_default:
        columns: [Polyp_1_Planaritaet]
        values: {flach: lesion_planarity_flat}

```

Format 1.0 also accepts an expanded classification with a `choice` column and typed
`descriptors`. Existing column shorthand is unchanged. For example, a researcher
can retain their own lesion identifier column while targeting a ColoReg package:

```yaml
findings:
  index_lesion:
    finding: {value: coloreg_polyp_resection}
    classifications:
      coloreg_lesion_id:
        choice: {value: coloreg_lesion_id_documented}
        descriptors:
          coloreg_lesion_id_value:
            column: Meine_Laesionskennung
            value_type: text
      lesion_size_mm:
        choice: {value: lesion_size_oval_mm}
        descriptors:
          lesion_size_mm_value:
            column: {columns: [Durchmesser_mm], values: {'klein': '5', 'mittel': '15'}}
            value_type: number
```

Use an exact ColoReg knowledge-base version that defines these concepts (for
example `coloreg` / `0.3.0`). Source wording is local to the mapping; it never
changes canonical concept names. Numeric aliases such as the example above must
reflect the researcher's documented source convention, not inferred clinical
measurements. A `number` uses a decimal point and must be finite; `integer`
requires integral decimal spelling. `boolean` accepts exactly `true` or `false`
after explicit `values` aliases, for example `values: {ja: 'true', nein: 'false'}`
(quote YAML boolean outputs); `selection` accepts a JSON array of strings.
The KB remains authoritative for descriptor type, numeric bounds, text length,
selection options/cardinality, and choice membership. Empty optional cells omit
an observation; they do not manufacture a zero or false. A descriptor without a
finding or selected choice fails validation. Named groups and permanent row IDs
preserve lesion identity when columns or rows are reordered.

Interventions and laboratory aggregates are rejected as target fields in this version.
Before importing tables, publish new clinical concepts in a versioned terminology
package and [project the selected clinical graph](wiki/dataloader_yaml_authoring.md#reference-provisioning-layers).
Table imports require existing terminology. The application bootstrap alone
does not select a clinical package.

### Block selectors and long-format records (1.1)

Version 1.0 retains the original header-row interpretation, normalized cell
values, and receipt identities. To create a 1.1 mapping, confirm a table block
in the assistant and review its header geometry. The selector stores the
upper-left A1 address of the header, the header depth and the orientation.
Detection IDs belong to one inspection response. A growing table keeps its
selector as long as the anchor and mapped headers still resolve. Use `last_row`
when the source has an explicit physical row boundary.

Use the displayed column keys exactly. A single header keeps its text and
multiple header parts are joined with ` / `. An empty header uses `col:<letter>`.
Duplicate headers use occurrence suffixes such as ` #1` and ` #2`. Review the sheet coordinates when
choosing a duplicate header. The mapping saves the chosen column key. Version 1.0
continues to resolve duplicate names to their last occurrence. A selected key-value block supplies
`kv:<key>` to every source row. Inspection shows key names and table headers,
plus geometry, inferred value types, and counts. Only explicitly requested table
columns return distinct values. Key-value context values, titles, and notes
stay out of the inspection response.

The `row` record shape emits one examination per row. `grouped` uses one or
more column keys to combine contiguous rows, for example when each row lists
one lesion. A key repeated after another group fails with `group_not_contiguous`.
Every row in a group must resolve to the same examination identity and agree on
shared examination fields. Otherwise the import returns `group_field_conflict`. `row_id`
continues to supply the stable receipt identity. Errors report absolute sheet
row numbers or source column letters for transposed tables, with a field and
code. A missing anchor or mapped column produces `source_column_missing`.

<!-- table-block-mapping-example -->
```yaml
schema_version: '1.1'
mapping_id: c05ba6f9-ae17-4cb0-802e-5179b3702ad8
name: Grouped examination import
knowledge_base:
  knowledge_base_module: dgvs_reporting
  knowledge_base_version: 0.1.0
source:
  block: {anchor: A5, header_rows: 1, orientation: rows}
  context: [{anchor: A1}]
  record_shape: {kind: grouped, key: [record_id]}
row_id: record_id
first_name: 'kv:Vorname'
last_name: 'kv:Nachname'
dob: 'kv:Geburtsdatum'
gender: {value: female}
examination_date: Untersuchungsdatum
examination: {value: colonoscopy}
findings:
  lesion:
    finding:
      columns: [Befund]
      values: {Polyp: colon_polyp}
```

Named finding groups can also map `interventions`. Use the top-level
`indications` for examination indications, their classifications and
classification choice descriptors, and `examiners` for examiner columns.
Use canonical terms from the mapping’s pinned knowledge base and approved
pseudonymous staff identifiers for examiner columns. At present,
classification choice descriptors and examiner assignments are retained in the
immutable `dtypes_record` snapshot. Relational indications store their selected
classification choices.

## spaCy and Custom Extractors

Individual mappings can invoke a registered extractor. The built-in `spacy_patient` uses `lx_anonymizer.ner.spacy_extractor.PatientDataExtractor`:

```yaml
first_name:
  columns: [Patientenzeile]
  extractor: spacy_patient
  output: first_name
last_name:
  columns: [Patientenzeile]
  extractor: spacy_patient
  output: last_name
dob:
  columns: [Patientenzeile]
  extractor: spacy_patient
  output: dob

```

A fresh extractor instance is used for each new text input. Results from the same input are reused only within the same table row. An unrecognized name or `unknown` does not fulfill the identity check. Pydantic and the Knowledge Base validate the extracted results prior to clinical import. spaCy itself does not confirm clinical correctness. The existing lx-anonymizer model must be available locally.

Trusted Python callers can pass `extractors={"custom_name": callable}`. A callable receives a string and returns `Mapping[str, object]`; it must process inputs independently. Its results are subject to the same mandatory field and terminology checks. The HTTP API exclusively provides the hardcoded, registered extractors.

```python
from pathlib import Path
from endoreg_db.services.studies.table_parser import parse_table_records
from endoreg_db.services.studies.table_import import import_table

# No database writes: validated TableRecord objects with LX snapshot.
records = parse_table_records(Path("import_spec.yml"), Path("study.csv"))

# owner and center are already authorized, saved Django objects.
result = import_table(
    Path("import_spec.yml"), Path("study.csv"),
    owner=owner, center=center, dry_run=True,
)

```

## API and Storage

The following routes are located under the existing `endoreg-api/` mount; additional proxy prefixes are handled by the central frontend accessor.

| Method and Route | Contract |
| --- | --- |
| `GET media/studies/table-mappings/` | Own mappings (`id`, `name`), permitted centers, and `template` with a new mapping ID |
| `POST media/studies/table-mappings/` | JSON `{"yaml": "…"}`; validates and saves an immutable mapping |
| `POST media/studies/table-mappings/inspect/` | Multipart: `file` and optional JSON `options` `{"source": {…}, "value_columns": […], "prefill": false}`; returns `prefill` (field suggestions, gender spellings, `patient_line_column`, `patient_line_detection`) when requested, and `sheets`, `sheet_required`, `columns`, `row_count`, `values` as a list of `{column, values, truncated}`, and `layout` (typed block geometry, columns, and explicit value selections), and the template KB `vocabulary` (examinations with findings, findings with classifications, classifications with choices, genders). Nothing is stored |
| `GET media/studies/table-mappings/{uuid}/` | JSON with the YAML text in the `yaml` key |
| `POST media/studies/cohorts/{id}/table-import/` | Multipart upload with `file`, `mapping_id`, `center_id`, selected package `module` and `version`, and `mode=validate` or `mode=import`. Clients may omit both package fields when the cohort declares exactly one package. |
| `POST media/studies/cohorts/preview/` | Existing cohort definition; optional `cohort_id` for the imported examination scope |

For block-based inspection, pass `layout_only: true`. Use
`block_value_columns: [{block_id, key}]` to request distinct table values and
`source.block` to confirm an ambiguous header. `prefill_by_block` contains
suggestions keyed by block ID. Existing clients can continue to request the
legacy `columns`, `values`, and `prefill` response fields.

Authentication is required even in debug mode. Reading requires `patient:read`, writing requires `patient:write`; superusers are permitted. Mapping owner and cohort owner are derived from the logged-in user. Center rights are re-verified on every import and preview.

Mappings are located under `get_runtime_paths().table_mappings / <owner_id> / <mapping_uuid>.yml`, i.e., `<LX_RUNTIME_ROOT>/storage/study_table_mappings/…`. API callers cannot select server paths. Files are created atomically with mode `0600` and directories with `0700`. The same identity and identical content can be repeated; differing content under the same mapping ID returns a `409`.

Uploads are temporarily processed within the protected runtime storage and subsequently removed. Source file and mapping are identified via `get_file_hash`. Limits: 20 MiB upload, 10,000 data rows, 500 columns, 100,000 characters per cell, and 1 MiB YAML. Supported sources are CSV, TSV, XLSX, XLSM, XLSB, XLS, ODS, HTML, and DOCX. Spreadsheet and document containers have a 100 MiB expansion limit. When more than one sheet or document table is available, set `source.sheet` to the selected name. The reader rejects formulas and error cells anywhere in the selected worksheet, including outside the mapped range. Imports require no database migration for document reading, layout inspection, or mapping 1.1 selection.

HTML and DOCX tables appear as `Table 1`, `Table 2`, and so on in document
order. HTML cell whitespace follows rendered text conventions. DOCX imports
main-document tables and rejects dynamic fields. The SAP IS-H adapter uses the
shared TSV reader with its existing encoding order and template projection. A
hand-authored TSV study mapping sets `source.delimiter: "\t"`.

Import responses contain `rows`, `created`, `replayed`, `videos`, `reports`, `captured_collections`, `dry_run`, `dataset_id`, and the saved `patient_examination_ids`. For a validation run, the ID list is empty. Row errors contain the row number, target field, and error code, not the original cell values. Database sequences can advance even during a rolled-back validation.

## Identity, Repetition, and Cohorts

The existing SensitiveMeta service maps the complete identity from first name, last name, date of birth, and center, managing salt, collision checking, pseudonymization, and examination identity. No competing hash algorithm is introduced. An incomplete name or missing date of birth blocks the import. Gender is explicitly specified; `unknown` can be an existing terminology value without replacing the complete hash identity.

Media are assigned via patient **and** examination hash within the same center. A matching patient identity alone is insufficient to assign a video to a specific examination. Existing contradictory patient or examination links block the import. Media files, anonymization releases, streaming, and frame coordinates are not altered by this. A repetition can assign appropriate media that have arrived in the meantime.

Immutable `StudyTableImport` receipts store the source and mapping hash, mapping identity, and a validated pseudonymous LX snapshot. An identical source identity with differing content is a conflict; corrections require a separate, verified correction workflow. New receipts also record the mapped gender identifier. A historical receipt without gender can confirm a replay only when the complete source file has its original hash. New source identities append findings; existing, unaffected findings remain active. Import writers are serialized at the center level, finding writers at the examination level. Unique database constraints provide additional protection for receipt identity.

The dataset links the receipts for rows in this upload, including exact replays. Migration 0124 removes historical links when multiple rows share an examination, owner, center and mapping and the dataset identity cannot prove the receipt came from its source file. Affected derived datasets retain their examinations but lose the unproven clinical deletion rights. The eligibility count applies the saved cohort filters and study metadata to the imported examinations before the preview limit. The selected cohort receives a reference to the import dataset. Its examination memberships determine the imported scope. During the preview, these are unified with examinations from linked datasets; study filters, eligibility criteria, and current center rights still apply. Imported examinations may appear without media. Without imported references, the existing preview semantics remain intact. References do not create annotations and do not expand permissions.

The baseline mapped-table workflow requires the corresponding shared lx-dtypes contract,
EndoReg migration `0096_studycohort`, and lx-annotate migration
`0015_move_studycohort_to_endoreg`, including their predecessors. The current
lx-annotate import-and-capture workflow additionally requires EndoReg migration
`0105_study_collection_entry` and an already imported, validated full
`PackageSnapshot` for the exact knowledge-base module/version used by each
examination. A registered terminology package or historical graph-only import
receipt alone does not satisfy this requirement. Both validation and committed
imports exercise this capture boundary; imports cannot succeed with missing
collection evidence.

Standalone hub study exchange additionally requires EndoReg migration
`0106_study_transfer`; see the canonical [hub transfer contract](hub_transfer_typed_contract.md#standalone-study-ledger-transfer)
for authenticated receipt and explicit acceptance semantics. Publish matching
lx-dtypes, endoreg-db, and lx-annotate versions together: local source checks do not
replace coordinated release and migration delivery. Runtime bootstrap through
`get_runtime_paths().ensure_directories()` must create the protected mapping
storage directory.

The migration transfers existing direct import assignments into datasets and retains their examinations. No clinical deletion ownership is retrospectively assumed for historical import receipts. Joint delivery of the contracts and both applications is required, since clinical datasets do not have an AI model type. The backward data migration does not remove already created datasets.

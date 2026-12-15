# Code Quality and Maintainability Boundaries

This document describes the repository's executable quality controls. Current
scope and readiness evidence remain in
[`feature-tracking/CodeQuality.yml`](../feature-tracking/CodeQuality.yml).

## Mandatory acceptance: centralized media hashes and runtime paths

These boundaries apply to every future change to import, storage, streaming,
integrity checks, cleanup, and export. Divergent local implementations prevent
acceptance.

- Stored video and report artifacts use `VideoArtifactFieldFile.get_hash()` and
  `ReportArtifactFieldFile.get_hash()`, respectively. Both delegate to
  `endoreg_db.utils.hashs.get_file_hash`; re-exports must not contain their own
  implementation. Local input files use the same helper. Checking the size,
  modification time, and hash of the same source generation may continue to use
  the central native `stable_file_identity` contract.
- The artifact hash describes plaintext. Encrypted FieldFiles are read through
  their authenticated storage stream, not their ciphertext path. Missing files,
  authentication errors, and unavailable hash backends must fail; substitute
  values are prohibited.
- Central path management (also called “EndoregPathsModule”) lives in
  `endoreg_db.utils.paths`. Its typed contract is `EndoregPathsModel`; consumers
  use `get_runtime_paths()` and the existing StorageTier and boundary helpers.
  `LX_RUNTIME_ROOT` is the only configuration source for this runtime topology.
  Private path models, media paths resolved at import time, revived path
  constants, and alternative root environment variables are prohibited.
- Tests change the root through `LX_RUNTIME_ROOT` and then clear the path cache;
  local test seams replace `get_runtime_paths()` with a typed model. Resolving a
  path creates no directories. Paths outside the applicable boundary are rejected.

Executable acceptance consists of `tests/contracts/test_media_centralization.py`,
`tests/utils/test_paths.py`, `tests/utils/test_file_operations.py`, and
`tests/services/test_video_source_hash.py`. After Pyright, these tests and the
relevant import/streaming tests must pass. Review also checks new call sites for
bypasses of these central APIs. Hashes for patients, signatures, or other non-media
content are outside the artifact contract.

## Dead-code process

`devenv tasks run quality:dead-code` runs Vulture with at least 90 percent
confidence against `endoreg_db` and `scripts`. Migrations, tests, settings
modules, management commands, and Django registration modules are excluded from
automatic deletion because they are often referenced dynamically.

Reviewed exceptions live in `quality/dead_code_baseline.yml`. Each entry records
the location, tool message, confidence, classification, rationale, owner, and
review date. The guard fails when a new finding appears, a baseline entry becomes
stale, or an exception review expires.

The same file records separately investigated `deletion_candidates`, including
path and line range, classification, consumer evidence, risk, recommended
action, owner, and review date. This is not a Vulture allowlist:
`confirmed_dead` means scheduled removal, while `compatibility_contract` and
`uncertain` require more consumer evidence before deletion.

A static finding alone never authorizes deletion. Review leaf and barrel
imports, string imports, Django registration, URLs, signals, jobs, commands,
package exports, and cross-repository consumers first. Public contracts need a
deprecation path before removal.

## Quality boundary guard

`devenv tasks run quality:boundaries` freezes the reviewed legacy inventory of
broad `Exception` and `BaseException` handlers, bare `except:` clauses, and type
suppressions. The versioned baseline is
`quality/quality_boundary_baseline.yml`. Its fingerprint is based on file,
qualified scope, and rule rather than line number, so line movement is stable;
new, removed, or relocated findings require review.

The baseline is neither an allowlist nor an assertion that existing findings
are desirable. Update it only as part of a named cohort:

1. Prove broad handlers are genuine HTTP, command, job, storage, or integration
   boundaries, or replace them with concrete exception types.
2. Prefer a narrower framework adapter or correct annotation over a type ignore.
   A necessary ignore needs a reason, owner, and retirement path.
3. Change counts and fingerprints only after review; do not extend a review date
   without reviewing the finding again.
4. Run Pyright, the boundary guard, and focused failure-path tests.

## Reproducible quality run

Normal commits run the locked environment's Ruff on changed Python files only.
Structure changes trigger the structure validator; dependency changes trigger
`uv lock --check --offline`, which never updates the lock. No default commit hook
starts Django, Pyright, Rust tests or pytest. The target for a warm normal commit
is under ten seconds; first-time environment setup is separate. Run
`devenv tasks run agent:sync` explicitly when dependencies change.

Before pushing, run `devenv tasks run ci:checks` for the same complete quality,
type, ownership, startup and migration checks used by GitHub Actions. This does
not synchronize dependencies or modify source. `devenv tasks run ci:sync` prepares
the exact committed dependency set with `--locked`; CI always runs it first.
`devenv tasks run ci:tests` runs the Python suite with two workers and writes
`test-results/pytest.xml`. Run `scripts/run_rust_tests.sh --locked` inside devenv
for native tests. Check for existing pytest processes before launching a suite.
These commands are deliberately outside the commit path. Individual comprehensive
hooks remain available through `prek run --stage manual <hook-id> --all-files`.

CI uses read-only permissions, no persisted checkout credential, immutable action
commits, the devenv revision in `devenv.lock`, cancellation of superseded runs and
a 90-minute job limit. Test result artifacts are retained for 14 days. Dependency
update pull requests require review; baseline expiry checks remain active.
Repository administrators must require the `checks` status for protected branches;
workflow YAML alone cannot enforce branch protection.

Current metrics are derived from existing guards; historical test results in
the feature tracker are not current target counts. After a reviewed architecture
change, only the corresponding YAML inventories are updated:

```bash
devenv tasks run quality:dead-code quality:boundaries
.devenv/state/venv/bin/python scripts/check_lx_dtypes_model_inventory.py
```

Report selection orchestration lives in
`endoreg_db/services/reports/frame_selection.py`. The HTTP adapter is in
`endoreg_db/views/patient_report/patient_examination_report.py`, and PDF redaction
in `endoreg_db/views/pdf/pdf_redaction.py`. Existing test files remain in
`tests/views/report/`; mock targets must use the new Python module paths.
Selection is stored exclusively in the validated `PatientExaminationReport.editor_payload`.
Additional report video/frame containers do not constitute a second contract.

Focused verification of these boundaries follows below. Install missing
development tools first with `devenv tasks run agent:sync`. These commands use
the prepared environment directly. Shell entry does not synchronize dependencies;
only an explicitly requested sync task may do so.

```bash
.devenv/state/venv/bin/pyright
.devenv/state/venv/bin/pytest \
  tests/views/report/test_patient_examination_report_ninja_api.py \
  tests/views/report/test_reporting_shell_finalization_aaa.py \
  tests/views/report/test_pdf_redaction.py \
  tests/utils/test_media_urlpatterns_contract.py \
  tests/app/test_clean_layer_cohorts.py \
  tests/scripts/test_check_lx_dtypes_model_inventory.py -q
```

Model and query contracts use the existing
`tests/app/test_clean_layer_cohorts.py` and
`tests/scripts/test_check_lx_dtypes_model_inventory.py`; the removed
`tests/app/test_model_import_boundaries.py` is not an executable test call.

`devenv tasks run quality:code-regression` runs Pyright, the dead-code guard,
the boundary guard, and the fast Pytest marker lane in the synchronized project
environment. Refresh dependencies first with `devenv tasks run agent:sync` when
needed. The task intentionally does not start a nested `test:sync`.

`devenv tasks run test:fast` remains the independent developer and pull-request
lane. It synchronizes test dependencies and uses the same markers, environment
boundaries, parallelization, and database reuse as the regression task.

## Layer and exception boundaries

- Pure transformations are typed, side-effect-free functions.
- Database, network, and filesystem operations belong in services or explicit
  integration boundaries.
- Django models own persistence, constraints, and thin state transitions, not
  workflow orchestration or new service imports.
- Helpers have a domain owner and do not become competing catch-all modules.
- New barrel imports and import cycles are prohibited.
- Domain and service code uses small typed error hierarchies. HTTP, command,
  job, and integration boundaries translate them centrally into status, exit
  code, retry classification, and structured logs.
- Security, storage, cryptographic, and clinical invariants fail closed. Error
  responses and logs exclude secrets, master keys, direct patient identifiers,
  and complete payloads.

## Configuration boundary

The parsers in `endoreg_db.config.env` use a default only when a variable is
absent. A present but invalid value raises `EnvironmentValueError`. Boolean
values accept only `1`/`0`, `true`/`false`, `yes`/`no`, and `on`/`off`, without
case sensitivity. Integers must be accepted by `int()` and safety-sensitive
callers enforce explicit lower bounds. Floating-point values must be finite.
`env_choice` normalizes closed sets of mode values. Unknown or empty modes do
not silently become `celery`, `inline`, or another default.

The development shell exports variables from `.env` before Python starts.
Python reads the process environment. Tests override the settings module and
runtime root in `tests/plugins/runtime_paths.py` before Celery starts. A blank
path is invalid. Only an absent variable may use its documented default.

The debug snapshot redacts broker addresses, database names, storage and staging
paths, and the repository path. Configuration exceptions contain only the variable name and
expected type, never the raw configured value.

## Exception rollout and rollback

Keep public imports, task names and arguments, command options and exit codes,
response fields and persisted error states compatible throughout a rolling
upgrade and its rollback window. Retain readers and aliases until every
deployment has upgraded, old queued jobs have drained and the last supported
rollback version can read the stored state. Longer contract-specific windows
still apply, including the [DICOM manifest policy](dicom_interoperability.md#rollout-compatibility-period-and-rollback).

The first migrated exception cohort covers DICOM/FHIR interoperability.

- `endoreg_db.exceptions` owns domain error codes, safe messages, audit reasons,
  and retry classifications.
- Services map expected validation and integrity failures to these types while
  retaining the internal cause through exception chaining.
- `endoreg_db.views.interoperability_errors` owns HTTP translation and does not
  expose internal messages.
- Unknown errors are logged at the integration boundary and re-raised unchanged.
  They are not reclassified as client errors.

For expected invalid export data, the public FHIR error shape is HTTP 422 with
`code`, `detail`, and `retryable`. Rollback removes the view mapper; abort on
unexpected reclassification or exposure of internal details.

The second migrated cohort covers command and job boundaries:

- `backfill_dicom_manifest_v2` translates its typed failure through
  `endoreg_db.management.command_errors` into exit code 1 and a stable,
  data-minimized code and message.
- `MediaOperationDeferred` centrally defines retry classification. Its three
  Celery tasks use at least a 60-second delay and at most 20 attempts, and log
  only job name, hashed object identity, error code, and retry parameters.
- Other or unknown job failures are not retried automatically and propagate to
  Celery unchanged.

Before enabling new workers, exercise the manifest dry run and one busy
media job. Stop rollout on changed exit codes, retries of unknown errors,
missing audit events or sensitive log fields. Restore the previous command and
worker adapters together. Preserve queued arguments and persisted failures.

For frame reads, the video service owner checks ordered results, inclusive
ranges and outside selections against a known video before enabling workers.
A failed query must stop processing. Monitor failed jobs and compare selection
counts for the same source generation. Pause workers on a mismatch or a
failure reported as an empty selection. Restore the previous application and
native module together, keeping affected jobs paused until a successful read
confirms the selection. No schema or coordinate conversion is involved.

For every further cohort, name the owner, affected public contracts, metrics and
logs, abort criteria, and reversible rollback before deployment. Baseline
reductions survive rollback unless an explicitly removed compatibility contract
must be restored; increasing the baseline requires another review.

## Review checklist

1. Were static, dynamic, and cross-repository consumers checked?
2. Is the code in its owning layer?
3. Are inputs and outputs concretely typed?
4. Are side effects confined to a visible boundary?
5. Is a concrete exception translated only at its owning boundary?
6. Are chaining, auditability, and fail-closed behavior preserved?
7. Do Pyright, import-boundary, runtime, and failure-path tests cover the change?

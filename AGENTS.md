# EndoReg DB agent guide

Prioritize the result a user can achieve. When choosing work, fix the biggest
obstacle to completing a workflow first. Demonstrate the result with a
[measurable acceptance criterion](feature-tracking/README.md#choose-an-outcome).
When a safeguard blocks valid work, fix the cause and test both the valid
case and the unsafe case. Keep independent work moving.

Use the video and report import services for ingestion. Rust state machines own
every import stage. Preserve anonymization, streaming and concurrent operation.

## Source of truth hierarchy & agent context protocol

1. Before searching or editing, read [structure.yml](structure.yml). Follow
   submodules to the nearest map, applicable agent instructions, contracts and
   entrypoints. Use `rg` to trace callers, registrations and tests.
2. Identify owners and reusable helpers. State exact files and scope before
   editing. Resolve material ambiguity. Code and tests establish behavior.
3. Review [maps](docs/agent_context.md) with every change. Repair discrepancies.
   Update the nearest map for file, ownership, contract, dependency, entrypoint
   or verification changes. Register files under `files` or `entrypoints` and
   new domains under `submodules`. Exclude secrets, patient data, runtime state
   and readiness evidence.
4. Give delegates the map, editable paths, contracts, criteria and checks.
   Review their changes, map diffs, results, blockers and locks.

## Coordinate work

Use [`./feature-tracking/tracker.py`](feature-tracking/README.md#feature-locks-and-messages)
with one unique, stable owner per CLI process. Run
`message inbox --owner <agent_id>` at startup, after locking and before release.
Before searching code, run `recall <files or terms>` for prior decisions,
evidence, locks and messages. Read matches with `show <feature_id> <criterion_id>`.
Record reusable findings in the owning criterion, since messages expire.
For sibling repositories, use the `wg-lux` MCP tools `recall_features` and
`get_committed_requirement` when connected. They see committed YAML only.

For tracked work, read the feature YAML and [policy](feature-tracking/policy.yml).

- Before editing, run `lock acquire <feature_id> --owner <agent_id>`. Prefer
  `--criterion` and repeated `--file`. Renew before expiry. On conflict, check
  `lock status <feature_id>` and coordinate before overlap. Recheck after five
  minutes of silence for handoff.
- Add missing measurable criteria before implementation. Use `update` or
  `verify --update`. Verification requires stable evidence and a named assessor.
  Run `validate` and `show <feature_id>` after changes, plus `check <feature_id>`
  for production readiness.
- Before release, acknowledge every reviewed and acted-on message with
  `message ack <message_id> --owner <agent_id>` and reply with exact results
  or blockers. Leave all others unacknowledged. Keep messages local and free of sensitive data. Always run
  `lock release <lock_id> --owner <agent_id>`, even after failure.

Track scope, status and readiness exclusively in feature YAML. Use Markdown
for design and operations. Keep `source_documents` local and cite external
guides by repository, folder and title in the feature description.

## Implement and verify

- Minimize duplication. Prefer YAML and shared `lx_dtypes` contracts. Validate
  dynamic inputs once and persisted workflow/provenance JSON at model boundaries.
  Use explicit types, avoid `Any` and isolate side effects in services. Read the
  [model map](docs/model_layer_map_for_agents.md) before editing models.
- Fail visibly. Catch specific exceptions except at outer boundaries. Use mocks,
  placeholders or fallbacks only on explicit request. Name, log and test fallbacks.
- Run `.devenv/state/venv/bin/python scripts/lint_structure.py` from root.
  For code, run `.devenv/state/venv/bin/pyright` before one foreground
  `.devenv/state/venv/bin/pytest <path-or-nodeid>` command. Fix introduced errors.
  Unit-test logic and integration-test boundaries, invalid inputs and side effects.
- Use the read-only wg-lux MCP call `get_related_tests(repo, path)` when
  available to select focused tests. Check live feature tracker locks and
  messages, then agree on one owner for overlapping suites. Avoid competing
  with LuxNix builds or virtual machine tests on the same host.
  Check swap pressure before and during tests with `vmstat 1 5` on Linux.
  If later samples show sustained `si` or `so` activity, use pytest `-n 0` or
  stagger heavy runs. Report deferred checks and resume them when pressure eases.
- For cross-domain changes, check `pgrep -af 'pytest|py.test'` first. Report
  competing suites. Otherwise run `devenv tasks run test:fast` or
  `devenv tasks run test:full`. Report exact results and blockers.

## Protect clinical data

- Keep raw media local and all media encrypted at rest. Export only processed,
  anonymized media. Require TLS and fail closed when required mutual TLS is
  unavailable. Reserve `NetworkNode.shared_secret` for request authentication.
  Keep master keys off networks and out of configuration and version control.
- Confirm deployment phase before transport or storage changes. Phase 1 uses
  mutual TLS. Phase 2 encrypts outgoing standalone payloads with per-transfer
  keys wrapped for the receiving hub. Phase 3 delegates key management and
  rotation to Vault or a key service via access management or machine identity
  when LuxNix provides it.
- Use `get_runtime_paths()`, `get_file_hash()`, exhaustive storage enums and
  `endoreg_db.utils.filesystem.file_operations` for atomic mutations with JSON logs.
  Recover idempotently from persisted state. Preserve logs, fail visibly and
  mark applicable items `LOST` if integrity is at risk.
- Keep [host and cluster state](docs/endoreg_db_state_management.md#boundary-to-host-infrastructure-and-cluster-coordination)
  external. Coordinators use authenticated typed APIs and never edit tables or release leases.

## Task-specific rules

**Video.** First read the [runbook](docs/video_storage_normalization.md) and
[feature](feature-tracking/VideoStorageNormalization.yml). For timing, frames,
seeking or segments, also read the [inventory](docs/video_pts_fps_callsite_inventory.md).
Expand abbreviations on first use and maintain the glossary.

- Publish one anonymized master atomically inside encrypted storage. Bind
  streaming derivatives and builds to their source generation. Enforce the
  typed profile. Fail visibly or quarantine violations. Never fall back to stream copy, unbounded
  encoding or upsampling.
- Retain complete before/after presentation timestamps, rational time bases and
  content identities. Persisted timestamps define clinical coordinates. Freeze
  them at the first segment or extracted frame. Only `annotation_fps_resample_v1`
  may reduce rates above 50 frames per second to 50 before persistence.
- Renew leases on playlist, key and segment access. Defer transcoding, regeneration,
  replacement and cleanup during active playback or segment-update leases. Retain the valid
  master through all runbook checks and approvals. Keep destructive migration
  disabled until all gates pass and approvals are recorded.

**Reports and APIs.** Check document content hash before Sensitive Meta Hash
(first name, last name, birth date). Use English models and German reports.
Follow `lx-data-models/docs/guides/konzept-verknuepfungen.md`. Use Django REST
Framework and snake_case. Put video and reports in the media API. The proxy
adds `/api`. Offload heavy delivery to nginx where available.

**Case generation and requirements.** Follow the `lx-data-models` checklist and
`docs/guides/dtypes-package-structure.md`. Reuse the registry and
[shared terminology](docs/wiki/dataloader_yaml_authoring.md#versioned-presets-from-shared-terminology-storage).
Employee records are optional.

**Release wheels.** Run `scripts/release_wheel.sh` locally for
`build <target> <dir>`, `check <dir>` and `smoke <wheel>`. Keep pins and flags
in that script. Never dispatch or wait for Actions. Report results per
[target](README.md#pypi-distributions) against the [release criteria](feature-tracking/MultiplatformPyPIWheels.yml).
Report unavailable hosts as blockers.

# Endoreg-db agent guidance

Preserve reliable import, streaming, and concurrent operation for consistent,
anonymized clinical data. Keep local media encrypted at rest. The video and
report import services are the ingestion entrypoints. Rust state machines own
the state of every import stage.

## Source of truth hierarchy & agent context protocol

1. Read the root [structure.yml](structure.yml) before searching or editing.
   Follow its `submodules` to the nearest manifest and read applicable ancestor
   and nested agent instructions, relevant contracts, and actual entrypoints.
2. Start scoped searches with `rg`. Follow dependencies to relevant callers,
   tests, and registrations across module boundaries. Code and tests establish
   behavior. Investigate discrepancies and repair missing map dependencies.
3. Before editing, identify existing patterns, helpers, types, tests, and owners.
   State the exact files and scope of the change. Resolve material ambiguity
   before choosing behavior.
4. Update the nearest `structure.yml` in the same change when adding, moving,
   or deleting a file or changing ownership, entrypoints, contracts,
   responsibilities, dependencies, or verification commands. Register new files
   under `files` or `entrypoints`, and route new ownership boundaries through
   child manifests. Review map accuracy on behavior-only edits.
5. When delegating, provide the nearest manifest, editable paths, required
   contracts, acceptance criteria, and verification commands. Workers return
   changed paths, map diffs, results, and blockers. The parent reviews
   integration and applicable feature locks.

Keep maps focused on roles and entrypoints, with links to detailed contracts.
Keep secrets, patient data, machine-specific runtime state, and feature evidence
out of maps. See [the map schema](docs/agent_context.md).

## Feature tracking and coordination

Feature YAML owns scope, acceptance criteria, maturity, and readiness evidence.
Do not create or maintain parallel TODO, roadmap, implementation-status, or
completion-tracking Markdown files. Use Markdown for architecture, design, and operations, linking to the relevant
feature YAML. Store `source_documents` as repository-local Markdown paths.
Identify external references in the feature description by repository, folder,
and guide title.

Use one unique, stable agent ID for all lock and message operations in the CLI
process. Run `./feature-tracking/tracker.py message inbox --owner <agent_id>`
at task start and again after acquiring a lock.

For tracked work, use `./feature-tracking/tracker.py`:

1. Read the feature YAML and [policy.yml](feature-tracking/policy.yml). Before
   the first edit, run `lock acquire <feature_id> --owner <agent_id>`. Prefer
   `--criterion <criterion_id>` and repeated `--file <repo_path>` for independent
   scopes. On conflict, inspect `lock status <feature_id>` and coordinate with
   the recorded owner before editing overlapping files.
2. Add measurable acceptance criteria before implementing any scope the feature
   lacks. Use `update` or `verify --update` for status changes. Mark criteria
   verified only with stable evidence and an identified assessor.
3. Run `validate` and `show <feature_id>` after changes. Run
   `check <feature_id>` when assessing production readiness.
4. Renew before expiration. Before releasing, check the inbox, acknowledge each
   acted-on message with `message ack <message_id> --owner <agent_id>`, and reply
   with exact verification results or blockers. Leave unreviewed and unacted-on
   feedback unacknowledged. Run `lock release <lock_id> --owner <agent_id>`
   when work ends, including after a failed attempt.

Five minutes without a response warrants checking lock status and coordinating
a handoff. Keep messages local and free of secrets, patient data, and independent
readiness records. See the [tracker CLI and hook reference](feature-tracking/README.md#feature-locks-and-messages).

## Implementation and verification

- Keep changes scoped and reuse existing logic. Keep reusable automation in
  `devenv.nix`, pre-commit, scripts, or tests. Codex uses its own hooks and
  explicit commands.
- Use `endoreg_db.utils.paths.get_runtime_paths()` for runtime paths and
  `endoreg_db.utils.hashs.get_file_hash()` for file hashes.
- Prefer owning contracts in `lx_dtypes` and reuse its knowledge base and
  Pydantic models. Introduce typing helpers only when they unify usage across
  files. Use explicit signatures and class attributes, typed dataclasses,
  enums, `TypedDict`, or Pydantic models. Use overloads or literal discrimination
  when inputs determine return types. Give unions and optionals a domain reason.
- Validate and normalize dynamic inputs once at the boundary, then pass typed
  values inward. Avoid `Any`. Validate persisted JSON workflow and provenance
  payloads with typed schemas at the model boundary. Make invariants explicit
  and raise on invalid inputs. Keep transformations pure where possible, with
  mutations and I/O at workflow boundaries.
- Keep exception handlers narrow and specific. Reserve broad handlers for
  request, command, job, or integration boundaries. Raise errors visibly.
  Use placeholders, fake values, mock data, or fallback behavior only when
  explicitly requested. Name, log, and test required fallbacks against clinical
  and security invariants.
- Before editing `endoreg_db/models`, read the
  [model layer map](docs/model_layer_map_for_agents.md) for dependency cycles,
  barrel imports, and staged refactoring. Put new workflow behavior in services.
  Keep models focused on persistence, constraints, typed transitions, and thin
  compatibility wrappers.
- Use reusable focused unit tests for pure logic and integration tests for
  service, persistence, filesystem, or API boundaries. Parametrize meaningful
  valid inputs and test invalid boundary inputs. Cover changed behavior and
  side effects when consolidating code.
- Run `.devenv/state/venv/bin/python scripts/lint_structure.py` from the root and
  review map semantics. For code changes, run `.devenv/state/venv/bin/pyright`
  before pytest. Address type errors introduced by the change.
- Run focused tests in one foreground command with
  `.devenv/state/venv/bin/pytest <path-or-nodeid>`. Use
  `devenv tasks run test:fast` or `devenv tasks run test:full` for broader checks
  when changes cross boundaries. Before starting a broad lane, run
  `pgrep -af 'pytest|py.test'` and report unrelated suites instead of starting
  a competing run. Keep test execution out of editor and background coverage
  commands.
- Prefer direnv/devenv for environment activation and `jq` for structured JSON
  inspection. Use `devenv tasks run` with `agent:sync` for setup,
  `agent:format` for formatting and linting, `agent:smoke` for backend smoke
  checks, and `agent:pre-commit` for the full default preflight. Report exact
  verification results and remaining blockers.

## Native release wheels

Build and verify wheels locally with `scripts/release_wheel.sh`, the single
recipe that [publish.yml](.github/workflows/publish.yml) also runs. Do not
wait for or dispatch GitHub Actions to check a wheel change. Run
`build <target> <dir>`, `check <dir>`, and `smoke <wheel>`, and report each
target's result. Linux x86-64, Linux ARM64, and the source distribution build
in pinned containers. The ARM64 smoke needs QEMU user emulation. macOS targets
need a macOS host of the matching architecture. Report an unavailable host as a
blocker; do not report it as passed. Keep image pins, the Maturin version, and
build flags in the script only. Targets and release procedure are in the
[README](README.md#pypi-distributions); criteria are in
[MultiplatformPyPIWheels.yml](feature-tracking/MultiplatformPyPIWheels.yml).

## Security and storage

- Assume hostile node-to-node networks. Keep in-transit data under TLS and local
  media inside the encrypted storage boundary. For required mutual TLS (mTLS),
  fail closed when it is unavailable. Use `NetworkNode.shared_secret` only for
  request authentication.
- Keep master keys off the network, out of application configuration, and out
  of version control. Outbound media must be anonymized and processed. Raw
  media must stay inside the local protected boundary.
- Confirm the active deployment phase before changing transport or storage.
  Phase 1 uses mTLS for confidentiality and node authentication. Phase 2 uses
  envelope encryption for standalone files or blobs leaving local storage.
  Encrypt the payload with a per-transfer data encryption key, wrap that key
  with the receiving hub's public key, and transmit the payload and wrapped key.
  Phase 3 delegates key management and rotation to a key management service
  through identity and access management or machine identity when LuxNix provides
  Vault or a key management service.
- Use typed `endoreg_db.utils.filesystem.file_operations` wrappers for filesystem
  mutations, with atomic writes and structured JSON logs. Use typed enums such
  as `VideoStorageMode` and exhaustive routing for storage and transfers.
- Keep host infrastructure recovery state (boot, LUKS, mounts, Nix activation)
  and cluster coordination state out of EndoReg DB. External coordinators
  submit authenticated intents through typed APIs and never write Django tables
  or release job leases. See the
  [infrastructure boundary](docs/endoreg_db_state_management.md#boundary-to-host-infrastructure-and-cluster-coordination).
- Recover idempotently from authoritative persisted state and log each step.
  When recovery would compromise cryptographic integrity, fail visibly, mark
  the item `LOST` where applicable, and preserve the logs.

## Video changes

For import, reimport, reanonymization, transcoding, storage, streaming, frame
extraction, timeline or segment coordinates, cleanup, migration, or export,
first read the [canonical English video runbook](docs/video_storage_normalization.md)
and [VideoStorageNormalization.yml](feature-tracking/VideoStorageNormalization.yml).
For frame rates, presentation timestamps, frame indices, seeking, or segment
boundaries, also read the [frame and timeline call-site inventory](docs/video_pts_fps_callsite_inventory.md).
Expand abbreviations on first use in code, documentation, logs, user-facing
text, and evidence. Add durable terms to the runbook glossary.

- Canonical raw and canonical processed videos define generations. Publish
  exactly one canonical anonymized master. Keep raw media, streamable MPEG-4
  Part 14 (MP4), extracted frames, and transcode staging in their distinct
  lifecycle roles. Bind HTTP Live Streaming (HLS) derivatives and build attempts
  to their canonical source generation.
- Enforce the versioned typed storage profile for resolution, frame rate,
  bitrate, byte budget, codec, pixel format, duration, and timeline. Fail
  visibly or explicitly quarantine nonconforming media. Prohibit stream copy,
  unbounded source-quality encoding, and upsampling as fallbacks.
- Preserve the source timeline and retain complete before/after presentation
  timestamp sequences, rational time bases, and content identities for canonical
  transforms. Persisted presentation timestamps determine clinical frame and
  segment identity, including for variable-frame-rate media. Keep coordinates
  fixed after the first segment row or extracted frame. Only the separate
  `annotation_fps_resample_v1` workflow may convert a video above 50 frames per
  second to exactly 50 before the first coordinate is persisted.
- Renew media-operation leases on playlist, key, and segment access. Defer
  transcoding, HLS regeneration, generation replacement, and cleanup during an
  active playback or segment-update lease. Stage and publish inside encrypted
  storage and publish one generation atomically.
- Retain the previous or only valid master until target validation, hash and
  timeline checks, clinical-quality approval, HLS generation matching, lease
  expiry, and database/filesystem reconciliation succeed. Keep destructive
  legacy migration disabled until temporal and clinical gates pass and
  operations, storage, security, and clinical approvals are in the tracker.

## Reports, API, and configuration

- For imported PDF, TXT, CSV, and FHIR reports and for structured `lx_dtypes`
  reports, check the document content hash first and the Sensitive Meta Hash
  derived from first name, last name, and date of birth afterward. Keep models
  in English and generated reports in German. Follow the
  `docs/guides/konzept-verknuepfungen.md` guide in `lx-data-models`.
- Use Django REST Framework and snake_case API fields. LX-Annotate handles
  client-side conversion. Locate video and report endpoints in the media API.
  Deployment adds the `/api` prefix through a proxy. Offload video streaming
  and comparable heavy delivery to nginx where available.
- Prefer YAML configuration. For case generation and requirements packages,
  follow the `docs/guides/dtypes-package-structure.md` guide and agent checklist
  in `lx-data-models`. Reuse the module/version registry and shared terminology
  storage. Employee records are optional. See `load_base_db_data` and the
  [host import guide](docs/wiki/dataloader_yaml_authoring.md#versioned-presets-from-shared-terminology-storage).

# EndoReg-DB Configuration and Environment Guide

This repository is a reusable Django app. It ships a small, robust settings package for local development and CI, while encouraging host projects to provide their own settings.

## Settings modules

- `endoreg_db/config/settings/base.py`: shared defaults driven by environment variables. It defines no `DATABASES`.
- `endoreg_db/config/settings/dev.py`: development defaults (`DEBUG`, an insecure fallback `SECRET_KEY`, Keycloak/OIDC wiring, watcher inline fallback). Use `DEV_DB_*` for [local PostgreSQL](#running-management-commands-against-a-database).
- `endoreg_db/config/settings/test.py` reserves a placeholder connection for pytest. The session fixture `django_db_modify_db_settings` in `tests/conftest.py` replaces it with a temporary PostgreSQL server. pytest-django creates and migrates the test database.
- `endoreg_db/config/settings/prod.py` reads production connection variables (`DB_*`).
- `endoreg_db/config/settings/keycloak.py` and `dataloader.py` are helper modules imported by the profiles above, not settings modules to select.

For a concise downstream upgrade checklist covering center identity, hub-role
transfer gating, and cleanup semantics, see
[`docs/deployment_note_hub_contract.md`](../docs/deployment_note_hub_contract.md).

## Centralized environment handling

- Use helpers in `endoreg_db/config/env.py` (env_str, env_bool, env_int, env_path).
- Python code does not read `.env`. The devenv shell (`dotenv.enable` in
  `devenv.nix`) exports the variables of an untracked `.env` file in the
  repository root, so they reach every process started from that shell,
  including pytest. The repository ships no `.env` template; none is needed to
  run the tests.
- Under pytest, `tests/plugins/runtime_paths.py` forces `DJANGO_SETTINGS_MODULE` to
  `endoreg_db.config.settings.test` and `LX_RUNTIME_ROOT` to a per-run test
  directory, whatever the shell exports.

## Key environment variables

General

- DJANGO_SETTINGS_MODULE: choose the settings module. `manage.py` does not supply a default; `pytest.ini` selects `endoreg_db.config.settings.test`, while Celery and packaged production entry points select `endoreg_db.config.settings.prod`.
- STATIC_URL, STATIC_ROOT, MEDIA_URL: override static/media paths if embedding.

- TIME_ZONE: defaults to Europe/Berlin.

Path roles

- `endoreg_db/data/` contains application setup configuration and table-import rules.
- `lx_dtypes/data/` supplies versioned reference catalogues, clinical terminology and the shared study vocabulary. Follow the [data loading guide](../docs/wiki/dataloader_yaml_authoring.md) to provision packages and change dropdowns.
- `LX_RUNTIME_ROOT`: single canonical protected runtime root. This is the top-level contract for deployment-owned data in this project.

Development (endoreg_db.config.settings.dev)

- DJANGO_DEBUG (default true), DJANGO_SECRET_KEY (default an insecure development key), DJANGO_ALLOWED_HOSTS (default `*`), WATCHER_CELERY_INLINE_FALLBACK_ENABLED (default true).
- `LX_RUNTIME_ROOT`: optional; defaults to `data/` in the repository.
- `DEV_DB_NAME` defaults to `endoreg_dev`, `DEV_DB_HOST` to `127.0.0.1`, and `DEV_DB_PORT` to `5432`. Supply a nonblank name and a port from 1 through 65535.
- `DEV_DB_USER` and `DEV_DB_PASSWORD` default to empty strings so PostgreSQL client defaults apply. Only `django.db.backends.postgresql` is supported for `DEV_DB_ENGINE`.

Testing (endoreg_db.config.settings.test)

- DJANGO_DEBUG (default true), DJANGO_SECRET_KEY (default an insecure test key), TEST_CACHE_TIMEOUT (default 1800 seconds).
- The database comes from the pytest-postgresql fixture described under
  [Settings modules](#settings-modules); no variable configures it. Database
  reuse follows pytest-django's `--reuse-db`, which `pytest.ini` always passes,
  and `--create-db`.
- These variables have no effect: `TEST_DB_ENGINE`, `TEST_DB_NAME`,
  `TEST_DB_FILE`, `TEST_DB_HOST`, `TEST_DB_PORT`, `TEST_DB_USER`, and
  `TEST_DB_REUSE` (the devenv test tasks still export `TEST_DB_REUSE=true`, but
  no code reads it). `TEST_DISABLE_MIGRATIONS=true` is read by `test.py` but
  changes nothing: tests always run the real migration graph.

Production (endoreg_db.config.settings.prod)

- DJANGO_SECRET_KEY: required (must be a strong random value; never commit real secrets)
- DJANGO_DEBUG: must be false in production
- DJANGO_ALLOWED_HOSTS: comma-separated
- Set `DB_ENGINE` and a nonblank `DB_NAME`. Omit `DB_USER`, `DB_HOST`, `DB_PORT` and `DB_PASSWORD` to use client defaults. A supplied port must be between 1 and 65535.
- ENDOREG_DEPLOYMENT_ROLE: `standalone`|`site_node`|`local_study_server`|`central_hub`. `central_hub` enables strict API ingest policy; transfer endpoints additionally require `ENDOREG_ENABLE_HUB_TRANSFERS=true`.
- ENDOREG_ENABLE_HUB_TRANSFERS: true|false. Defaults to false and enables incoming transfer endpoints only in `central_hub` deployments.
- ENDOREG_HUB_TRANSFER_REQUIRE_SECURE_TRANSPORT: true|false. Defaults to true. Refuses insecure transfer requests.
- ENDOREG_HUB_TRANSFER_REQUIRE_MTLS: true|false. Defaults to `true` for `central_hub` deployments and is required in production `central_hub` settings.
- ENDOREG_HUB_TRANSFER_MTLS_META_KEY, ENDOREG_HUB_TRANSFER_MTLS_META_VALUE: proxy-attested client-certificate verification contract for Django when mTLS is terminated before the app.
- SECURE_SSL_REDIRECT, SESSION_COOKIE_SECURE, CSRF_COOKIE_SECURE
- SECURE_HSTS_SECONDS, SECURE_HSTS_INCLUDE_SUBDOMAINS, SECURE_HSTS_PRELOAD

## Ingress modes

EndoReg-DB supports two ingress boundaries that converge on the same shared ingest services:

- `watcher`: trusted local filesystem ingestion. This path may resolve the default center when no center is declared.
- `api`: authenticated HTTP ingestion. This path creates `UploadJob` records just like watcher ingest, but it is intended for remote callers and stricter policy.

Both ingress modes feed the same upload job and processing model. The difference is the trust boundary, not the downstream pipeline.

## Workflow contract

The intended production workflow is:

1. A boundary adapter accepts input.
   `watcher` reads trusted local files.
   `api` accepts authenticated remote uploads.
   `transfer` accepts authenticated node-to-node synchronization only in `central_hub` deployments.
2. The boundary resolves center identity.
   `center_key` is the canonical machine-facing identifier.
   Human-readable center names remain display data only.
3. The boundary creates an `UploadJob` or `TransferJob`.
   Provenance is normalized at creation time so downstream logic sees one stable audit contract.
4. Shared ingest services process the artifact.
   Import, anonymization, case resolution, and media persistence happen in common service code rather than boundary-specific view logic.
5. Retention and cleanup policy determine post-success lifecycle.

Normalized upload provenance records:

- `entrypoint`
- `ingest_mode`
- `source_system`
- `source_center_key`
- `storage_class`
- `storage_tier`
- `retention_policy`

Normalized transfer provenance records:

- `entrypoint`
- `source_node_key`
- `target_node_key`
- `source_center_key`
- `transfer_mode`
- `processing_policy`
- `cleanup_policy`

Cleanup semantics are intentional:

- `preserve_source` upload jobs must not become cleanup-eligible on success
- `delete_after_success` upload jobs become cleanup-eligible on success
- `retain_all` transfer jobs record `not_requested`
- transfer cleanup requests other than `retain_all` record deferred cleanup intent and require explicit operational handling

## Transfer support

The package also includes a node-to-node transfer API under
`/endoreg-api/media/hub/transfers/`. The `/api/` mount is a compatibility alias.

- Default hub boundary: upload-job API ingest at `/endoreg-api/upload/`
- Optional secondary boundary: transfer-job ingest at `/endoreg-api/media/hub/transfers/`

Enable transfer support only when you are intentionally operating authenticated site-node to hub synchronization:

- set `ENDOREG_DEPLOYMENT_ROLE=central_hub`
- set `ENDOREG_ENABLE_HUB_TRANSFERS=true`
- keep `ENDOREG_HUB_TRANSFER_REQUIRE_SECURE_TRANSPORT=true`
- require proxy-verified mTLS with `ENDOREG_HUB_TRANSFER_REQUIRE_MTLS=true`
- configure `ENDOREG_HUB_TRANSFER_MTLS_META_KEY` and `ENDOREG_HUB_TRANSFER_MTLS_META_VALUE`
- provision network node credentials
- keep normal API authentication and center scoping in place

Phase 1 transport protection for transfer support is:

- HTTPS or equivalent secure transport is mandatory
- node-authenticated transfer requests must present proxy-verified mTLS attestation
- `NetworkNode.shared_secret` remains request authentication only and does not replace transport security

If `ENDOREG_DEPLOYMENT_ROLE` is not `central_hub`, or incoming transfers are
not explicitly enabled, the transfer endpoints return `404`. This is deliberate
and prevents accidental exposure of a second ingress boundary.

## Central Hub Role

Set `ENDOREG_DEPLOYMENT_ROLE=central_hub` when the package is deployed as a
shared multi-center ingest service rather than a local workstation or
single-site embedded app.

When `central_hub` is enabled:

- API uploads must be authenticated.
- API uploads must declare `center_key`.
- API uploads may not fall back to the default center.
- watcher ingestion remains supported and retains local default-center behavior.

The central-hub role is intentionally strict. It makes remote ingestion fail
fast instead of guessing center identity from mutable names or local defaults.

## Hub deployment profile

For hub deployments, treat the following as required:

- PostgreSQL with `DB_ENGINE=django.db.backends.postgresql`.
- Protected managed storage rooted under `LX_RUNTIME_ROOT` inside that root.
- Durable shared or object-backed storage semantics for managed media and upload artifacts. Node-local ephemeral disks are not sufficient for a multi-node hub.
- Host-project encryption, backup, retention, and access-control controls around the managed storage root.
- OIDC/session or token authentication configured for API access in production.
- If transfer ingest is used, set `ENDOREG_DEPLOYMENT_ROLE=central_hub` and `ENDOREG_ENABLE_HUB_TRANSFERS=true`, and establish network-node secret management and rotation procedures.

This package provides the ingest and API contract, but the host deployment remains responsible for encrypted-at-rest guarantees and operational controls around the storage system.

## AI access contract

AI and automation clients should consume approved read APIs, not direct filesystem paths.

Preferred read surfaces:

- `GET /endoreg-api/media/patients/{patient_id}/timeline/`
  Returns a center-scoped summary of the patient media timeline, including latest reports, latest videos, and frame stream URLs.
- `GET /endoreg-api/media/pdfs/{id}/`
  Returns report metadata and anonymized text availability.
- `GET /endoreg-api/media/pdfs/{id}/stream/?type=processed`
  Streams processed report media through the API boundary.
- `GET /endoreg-api/media/videos/{id}/stream/?type=processed`
  Streams processed video media through the API boundary.
- `GET /endoreg-api/media/videos/{video_id}/frames/{frame_number}/stream/`
  Streams extracted frames through the API boundary.

Center-scoped callers must only receive resources for their own center. The package now enforces center scoping on the core timeline and media read endpoints, so downstream AI services should rely on those APIs.

## Typical usage patterns

As an embedded app in a host project:

- Add 'endoreg_db' to INSTALLED_APPS in the host settings.
- Define `LX_RUNTIME_ROOT` in the host environment.
- Run migrations in the host project (this app contributes its migrations).
- Run the complete setup command: `python manage.py setup_endoreg_db`

After migrations, the `setup_endoreg_db` command performs repository setup:

1. Runs `load_base_db_data` for the pinned application catalogue and its dependencies. Site provisioning and clinical package selection are separate steps.
2. Creates Django cache table for API functionality (only when using database-backed caching)
3. Sets up AI models and labels (unless --skip-ai-setup is used)
4. Creates AI model metadata; weights are attached when a configured local file or Hugging Face fallback is available
5. Runs its built-in table and metadata checks. See `setup/AI_MODEL_SETUP.md` for the exact limitation and a manual
verification command.

The command automatically detects your cache configuration:

- For LocMemCache (default): Skips cache table creation
- For database caching: Creates the required cache tables

Use `--skip-ai-setup` if AI video processing features are not needed, or `--force-recreate` to recreate AI metadata.

This repo standalone (local):

- Tests: `devenv tasks run test:fast` (or `.devenv/state/venv/bin/pytest <path>`). Each session starts its own temporary PostgreSQL server; no database, `.env`, or `DJANGO_SETTINGS_MODULE` setup is required.
- Recreate the test database: add `--create-db` to the pytest command.
- Remove worker runtimes and temporary test files: `devenv tasks run test:clean`.
- `migrate`, `setup_endoreg_db`, `runserver`, and other commands that connect to the database: see the next section.

### Running management commands against a database

Leave `DEV_DB_ENGINE` unset for a fresh checkout. If `manage.py check` reports
`DEV_DB_ENGINE must be one of: django.db.backends.postgresql`, remove the
obsolete override from the repository's local `.env` or shell startup file.
Open a fresh development shell and rerun the check. If you previously used
SQLite, also remove any file path from `DEV_DB_NAME` so it defaults to
`endoreg_dev`. Switching settings does not migrate existing data.

Use a dedicated local PostgreSQL database with synthetic data. The development
shell supplies PostgreSQL binaries. Start your own server and create the database
once with a role that can create tables. For a server using the defaults above,

```bash
export DJANGO_SETTINGS_MODULE=endoreg_db.config.settings.dev
python manage.py check
createdb -h 127.0.0.1 -p 5432 endoreg_dev
python manage.py migrate
python manage.py setup_endoreg_db --skip-ai-setup
python manage.py runserver
```

For another connection, set the development variables before running Django.
For example, set `DEV_DB_HOST` to your PostgreSQL socket directory. Use matching
connection options with `createdb`, which does not read Django settings.
Omit `--skip-ai-setup` to initialize model metadata too.

Keep real credentials out of version control. `manage.py runserver` also tries
to start `start-token-validator.sh` from the parent directory of the checkout
and prints a warning when that script is missing.

CI tips

- pytest selects `endoreg_db.config.settings.test` through `pytest.ini` and `tests/plugins/runtime_paths.py`; CI runs `devenv tasks run ci:tests`.
- `PATH` must provide the PostgreSQL server binaries for `pytest-postgresql`.

## Direnv/Devenv

- Ensure devenv.nix and direnv don’t mutate repo files. Editor should inherit direnv env if used.

## Settings selection

- The repository contains only the `endoreg_db.config.settings.prod`, `.dev`,
  and `.test` settings modules; it does not ship legacy settings wrappers.
- `manage.py` sets no default, so every management command needs an explicit
  `DJANGO_SETTINGS_MODULE`. Commands that touch the database need a settings
  module with a reachable database, as described in
  [Running management commands against a database](#running-management-commands-against-a-database).

## AI Model Setup (for video processing features)

When using EndoReg DB's AI-powered video processing features, ensure model weights are available:

### Model Weights Location

The system looks for model weights in these locations (in order of preference):

1. `{get_runtime_paths().storage}/model_weights/` (recommended for production)
2. `tests/assets/` (for development/testing)
3. `assets/` (fallback location)
4. `model_weights/` (repository-relative fallback)

### Required Model Files

Accepted filenames are governed by `weights_search_patterns` in
`endoreg_db/data/setup_config.yaml`; no single repository-local filename is the
production contract.

### Automatic Setup

The `setup_endoreg_db` command automatically:

- Loads AI model definitions and labels
- Creates model metadata and attaches weights when a configured source is available
- Sets up the default AI model for video processing

### Manual Setup (if needed)

If automatic setup fails, run these commands individually:

```bash
python manage.py load_ai_model_data
python manage.py load_ai_model_label_data
python manage.py create_multilabel_model_meta --model_name image_multilabel_classification_colonoscopy_default --model_meta_version 1 --image_classification_labelset_name multilabel_classification_colonoscopy_default --model_path /absolute/path/to/model.safetensors
```

Run `createcachetable` separately only when the configured cache backend is
database backed.

### Troubleshooting AI Setup

- **"Model file not found"**: Ensure model weights are in one of the expected locations
- **"No model metadata found"**: Run the setup commands or use `--force-recreate`
- **Import errors**: inspect the current traceback and the service modules under `endoreg_db/services/video_files/`; there is no `video_import.py` compatibility step to apply.

## Production checklist

- Set DJANGO_SECRET_KEY to a strong random value (never commit).
- Set DJANGO_ALLOWED_HOSTS to your domains.
- Enforce HTTPS: SECURE_SSL_REDIRECT=true, cookie secure flags true.
- Consider HSTS: set SECURE_HSTS_SECONDS (e.g., 31536000) only when ready; include subdomains/preload as appropriate.
- Set `DB_ENGINE=django.db.backends.postgresql` when `ENDOREG_DEPLOYMENT_ROLE` is `central_hub` or `local_study_server`.
- Use the transfer endpoints only with `ENDOREG_DEPLOYMENT_ROLE=central_hub` and `ENDOREG_ENABLE_HUB_TRANSFERS=true`.
- For remote ingest, provision authentication before exposing `/endoreg-api/upload/` (`/api/upload/` remains a compatibility alias).

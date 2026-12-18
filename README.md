[![Built with devenv](https://devenv.sh/assets/devenv-badge.svg)](https://devenv.sh)

# EndoReg-DB

EndoReg-DB helps endoscopy teams turn reports and recordings into records
they can review, annotate and reuse for research. Applications can import
a report, link findings to an examination and stream anonymized video for
review through a shared Django backend.

Start with the [project overview](docs/project_overview.md). Then follow the
[contributor roadmap](docs/README.md#contributor-roadmap) to explore the system,
set it up locally, and choose a contribution.

## Quick start

Use Linux x86-64 with Nix and `devenv` installed. The [CI setup](.github/workflows/ci.yml)
shows how to install the pinned `devenv` revision. [devenv.nix](devenv.nix)
supplies Python 3.12, `uv`, Rust and the pinned report embedding model.

From the repository root, sync dependencies and enter the development shell.

```bash
devenv tasks run agent:sync
devenv shell
```

Wait for the new prompt, then run these checks inside the shell.

```bash
devenv tasks run test:fast
DJANGO_SETTINGS_MODULE=endoreg_db.config.settings.dev python manage.py check
```

If `psycopg` reports `libpq library not found`, retry inside `devenv shell`
to load the native library paths that the virtual environment alone lacks.

Shell entry and reload activate the existing virtual environment. Run
`agent:sync` again after dependency changes. The fast lane also runs
`test:sync`, so start either task only when no other tests or workers are
using that environment.

The fast lane skips video, AI, pipeline and other expensive tests. The tests start
their own temporary PostgreSQL server, so you do not need a database or a `.env`
file to run them. `manage.py` has no default settings module, so set
`DJANGO_SETTINGS_MODULE` for every management command. Inside the development
shell, `python` is the interpreter of that virtual environment.

For local development, create an empty PostgreSQL database named `endoreg_dev`
on `127.0.0.1:5432` or set the [development connection variables](setup/CONFIGURATION_GUIDE.md#running-management-commands-against-a-database).
Then run `DJANGO_SETTINGS_MODULE=endoreg_db.config.settings.dev python manage.py migrate`.

Git hooks use `prek`: run `prek install -f` inside the development shell to
replace both configured hooks (`pre-commit` and `commit-msg`), including legacy
Python pre-commit shims. Then run `devenv tasks run agent:pre-commit` for the full
default suite. Devenv sets its cache to `.devenv/state/prek`. After changing
the shell configuration, exit and re-enter `devenv shell` or run `direnv reload`
if you use direnv. `devenv tasks run agent:format` runs the configured formatter.

`setup_endoreg_db` loads the pinned application catalogue and runs setup checks.
For site provisioning, clinical package selection, and editable dropdowns, follow
the [data loading guide](docs/wiki/dataloader_yaml_authoring.md). It also explains
when to run `load_base_db_data` separately. The
[configuration guide](setup/CONFIGURATION_GUIDE.md) covers environment variables,
deployment roles, and protected storage.

## PyPI distributions

The release matrix targets CPython 3.12 wheels for Linux x86-64 and ARM64
(manylinux2014), macOS Intel and Apple Silicon, and one source distribution.
Check the file list for the specific version on PyPI. For 1.9.7 through 2.0.0 only the
Linux x86-64 wheel and source archive were published. Windows is unsupported. [scripts/release_wheel.sh](scripts/release_wheel.sh)
builds each target, checks metadata with Twine, and smoke-tests the installed
native extension. It runs the same way locally and in the
[publish workflow](.github/workflows/publish.yml):

```sh
scripts/release_wheel.sh build linux-x86_64 dist   # also linux-aarch64, sdist
scripts/release_wheel.sh check dist
scripts/release_wheel.sh smoke dist/*manylinux*_x86_64.whl
scripts/release_wheel.sh rehearse dist/*manylinux*_x86_64.whl
scripts/release_wheel.sh rehearse dist/*manylinux*_x86_64.whl clinical
scripts/release_wheel.sh matrix dist  # after collecting all five artifacts
```

Run these commands from the release checkout as an unprivileged user with uv and PostgreSQL server tools on
PATH. They create private socket-only clusters and disposable runtime roots.
The hub check installs the wheel without extras, migrates an empty database,
loads reference data and checks Django and Celery. A separate database starts
at the 1.9.7 schema (0127) with a synthetic reference receipt and checks tag
projection after migration. The clinical run also requires FFmpeg, FFprobe,
libmagic, Tesseract with German and English data, and network access to fetch
processing dependencies and recognition models. CPU inference must complete
without the PDF detector switching to OCR-only redaction. The check retrieves
both anonymized artifacts through protected storage. Synthetic inputs do not establish clinical accuracy.

### Upgrade notes for the next release after 2.0.0

- Install `endoreg-db` for the hub. PostgreSQL support is included. Workers
  previously using the default install must now select `endoreg-db[cpu]` or
  `endoreg-db[gpu]` for processing. These select the ONNX runtime. For CPU-only
  PyTorch use the CPU wheel index for torch and torchvision. Do not mix ONNX
  runtimes. Add `training` for Lightning, e.g. `endoreg-db[gpu,training]` to
  restore the former full stack. Keep existing storage keys and deployment roles.
- This packaging change adds no migrations. Upgrades from 1.9.7 traverse
  0128–0138. Stop ingestion and drain workers, back up PostgreSQL and encrypted
  storage together, then run migrations and verify reference data before
  restarting workers and the API with matching versions.
- If verification fails, keep writes stopped. Restore the prior environment and
  matching database and storage snapshot. Reversing 0128 alone cannot undo
  its data projection. Rehearse on an isolated copy before production.
- For each release record the version, supported platforms, dependency and
  configuration changes, migration range, service restart order, verification
  results and rollback procedure in the release notes.

Linux builds need podman or docker. Smoke-testing the ARM64 wheel on an
x86-64 host needs QEMU user emulation; on NixOS, set
`boot.binfmt.emulatedSystems = [ "aarch64-linux" ];`. macOS wheels build only
on a macOS host of the matching architecture. Full Linux ARM64 deployment still requires building pinned dependencies that currently ship
only x86-64 wheels, including the report PDF renderer. Protected file recovery
uses Linux filesystem interfaces.

Verify each target locally and report any unavailable hosts as blockers. Publish a GitHub
release tagged `v<version>` matching `pyproject.toml` to upload the complete
set through PyPI Trusted Publishing. Configure the `publish.yml` workflow with
the `pypi` environment on the PyPI project. See the [wheel release
criteria](feature-tracking/MultiplatformPyPIWheels.yml).

## Explore and contribute

Start with a task someone struggles to finish. For example, can a reviewer
play a recording after a worker restarts without asking an operator to retry
the import? [Choose an outcome](feature-tracking/README.md#choose-an-outcome)
and show how your change improves it.

| Your goal | Start here |
| --- | --- |
| Understand the project | [Capabilities and deployment roles](docs/project_overview.md) |
| Make a first contribution | [Contributor roadmap](docs/README.md#contributor-roadmap) |
| Explore development areas | [Project development](docs/README.md#project-development) |
| Integrate an application | [API, access, and security](docs/README.md#api-access-and-security) |
| Run a deployment | [Deployment and operations](docs/README.md#deployment-and-operations) |
| Try the data models | [Django shell examples](docs/developer_examples.md) |
| Check feature progress | [Feature tracker](feature-tracking/README.md) |

## Development

Run the fast test lane:

```bash
devenv tasks run test:fast
```

Read [AGENTS.md](AGENTS.md) for contribution rules and required checks. The
[documentation index](docs/README.md) links to guides, contracts, and runbooks.

Changes are integrated on `prototype` and released from `main`. See the
[branching strategy](BRANCHING.md) before opening a pull request.

## Data handling

Local watchers and authenticated APIs use shared import services. Applications
access media through center-scoped APIs. Deployments provide encrypted storage
as required by their storage profile.

Read the [privacy guide](setup/HOW_WE_KEEP_DATA_PRIVATE.md) and
[video storage contract](docs/video_storage_normalization.md) before changing
these workflows. See [backup and recovery](docs/backup_recovery.md) for recovery
procedures.

## Repository map

| Path | Contents |
| --- | --- |
| `endoreg_db/` | Application, services, models, commands, and seed data |
| `docs/` | Architecture, APIs, guides, and runbooks |
| `setup/` | Configuration, privacy, and AI setup |
| `feature-tracking/` | Feature scope, acceptance criteria, and verification evidence |
| `tests/` | Automated tests grouped by application area |
| `scripts/` | Repository tools and checks; GPU diagnostics are in `diagnostics/` |
| `workflow/` | Reusable workflow profiles |

Further reading: [AI model setup](setup/AI_MODEL_SETUP.md),
[companion tools](docs/companion_tools.md), and [license](LICENSE).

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

This checkout uses Python 3.12, `uv`, and the environment in `devenv.nix`.
From the repository root:

```bash
direnv allow
devenv tasks run agent:sync
devenv tasks run test:fast
DJANGO_SETTINGS_MODULE=endoreg_db.config.settings.dev python manage.py check
```

Shell entry and reload activate the existing virtual environment without creating
or syncing it. Run `agent:sync` explicitly for initial setup or dependency changes,
when no tests or workers are using that environment. Nix supplies the pinned report
embedding model data and its path for the integration tests.

The test lane is the first end-to-end check of a fresh checkout. The tests start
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
default suite. Devenv sets its cache to `.devenv/state/prek`; reload with `direnv reload`
after changing the shell configuration, including if an old shell exported an
empty `PREK_HOME`. `devenv tasks run agent:format` runs the configured formatter.

`setup_endoreg_db` loads the pinned application catalogue and runs setup checks.
For site provisioning, clinical package selection, and editable dropdowns, follow
the [data loading guide](docs/wiki/dataloader_yaml_authoring.md). It also explains
when to run `load_base_db_data` separately. The
[configuration guide](setup/CONFIGURATION_GUIDE.md) covers environment variables,
deployment roles, and protected storage.

## PyPI distributions

Release distributions are CPython 3.12 wheels for Linux x86-64 and ARM64
(manylinux2014), macOS Intel and Apple Silicon, and one source distribution.
Windows is unsupported. [scripts/release_wheel.sh](scripts/release_wheel.sh)
builds each target, checks metadata with Twine, and smoke-tests the installed
native extension. It runs the same way locally and in the
[publish workflow](.github/workflows/publish.yml):

```sh
scripts/release_wheel.sh build linux-x86_64 dist   # also linux-aarch64, sdist
scripts/release_wheel.sh check dist
scripts/release_wheel.sh smoke dist/<wheel>.whl
```

Linux builds need podman or docker. Smoke-testing the ARM64 wheel on an
x86-64 host needs QEMU user emulation; on NixOS, set
`boot.binfmt.emulatedSystems = [ "aarch64-linux" ];`. macOS wheels build only
on a macOS host of the matching architecture. Full Linux ARM64 deployment still requires building pinned dependencies that currently ship
only x86-64 wheels, including the report PDF renderer. Protected file recovery
uses Linux filesystem interfaces.

Dispatching the workflow is optional; use it when no macOS host is available. Publish a GitHub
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

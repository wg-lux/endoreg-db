# Native Rust backend

EndoReg-DB ships a native extension written in Rust. Python imports it as
`endoreg_db.endoreg_rust_backend`. This guide explains what the Rust code owns,
how it is split, and how to change it. The agent map
[rust/structure.yml](../rust/structure.yml) lists every source file and its role.

## Crates

`rust/` is a Cargo workspace ([rust/Cargo.toml](../rust/Cargo.toml)). Cargo is
the Rust build tool; a crate is one Rust library or program.

| Crate | Purpose |
| --- | --- |
| `endoreg_rust_backend` | The Python extension, built with PyO3 (Rust bindings for Python). Its `src/` folders mirror the consuming `endoreg_db` domains, such as `imports`, `video_files` and `streaming`. |
| `endoreg_state` | Pure state vocabularies and reducers shared by other crates, such as outbound hub transfer state. |
| `endoreg_crypto` | The LXENC encrypted-file format, key wrapping and authenticated records. See [format versions](secret_rotation.md#format-versions). |
| `endoreg_atomic_stage` | Bounded streaming checksums, private atomic publication and attempt cleanup. |
| `endoreg_platform` | Portable Operating System Interface (POSIX) wrappers bound to file descriptors, with fail-closed platform checks. |
| `endoreg_hub_gateway` | A standalone binary that receives hub media uploads over mutual Transport Layer Security (mTLS). See [hub intake gateway](hub_intake_gateway.md). |

Only `endoreg_rust_backend` depends on PyO3. The other crates have no Python
dependency.

## Who owns what

- **Rust** declares every state, event and action token once and decides
  transitions with pure reducers. It also holds typed primitives: the LXENC
  format, atomic staging, authorization policy, and timeline and segment
  arithmetic.
- **Python services** own persistence, locking, compare-and-swap writes,
  clinical orchestration and publication. Rust never writes to the database.
- **Mirrors:** Python keeps one typed mirror per native vocabulary.
  [native_state_vocabulary.py](../endoreg_db/services/runtime/native_state_vocabulary.py)
  compares them at Django startup and refuses to start on any drift.
- **Type stub:** [endoreg_rust_backend.pyi](../endoreg_db/endoreg_rust_backend.pyi)
  gives Pyright the extension's Python signatures.

For state ownership, read [state management](endoreg_db_state_management.md) and
[state mutation ownership](state_mutation_ownership.md).

## Change Rust code

1. **Rebuild into the virtual environment.** The root
   [pyproject.toml](../pyproject.toml) uses maturin as its build backend; its
   `[tool.maturin]` table builds `rust/endoreg_rust_backend` as
   `endoreg_db.endoreg_rust_backend`. The `[tool.uv]` `cache-keys` list Rust
   sources, so `devenv tasks run agent:sync` rebuilds the editable install after
   a Rust change. Run it only when no tests or workers use the environment.
2. **Run Rust tests.** `scripts/run_rust_tests.sh` runs `cargo test` for the
   whole workspace and passes extra arguments to cargo. Continuous integration
   (CI, [ci.yml](../.github/workflows/ci.yml)) runs it with `--locked`.
3. **Regenerate the stub** after changing a Python-facing signature:
   `devenv tasks run rust:stubs`. This runs the `stub_gen` binary, formats the
   result and copies it to `endoreg_db/endoreg_rust_backend.pyi`.
   The [crate-local project name](../rust/endoreg_rust_backend/pyproject.toml)
   tells `pyo3-stub-gen` to stage the stub inside the crate. This lets the
   runtime check compare it with the tracked stub before copying anything.
4. **Check the Python boundary.** `tests/rust_backend/` holds parity and API tests.
   `test_native_api_surface.py` compares the stub with a committed snapshot.
   For an intentional API change, regenerate it with
   `.devenv/state/venv/bin/python -m tests.rust_backend.native_api_surface --write`.
5. **Optional full check:** `devenv tasks run rust:report-runtime` runs the Rust
   tests, verifies the committed stub, builds a wheel and smoke-tests it in a
   temporary environment.

The nightly CI job also checks dependencies against [deny.toml](../rust/deny.toml).
When a new dependency brings another license or an unmaintained crate, review it
and record the reason there.

Release wheels are built with `scripts/release_wheel.sh`; see
[PyPI distributions](../README.md#pypi-distributions).

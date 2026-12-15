{ pkgs, lib, config, inputs, baseBuildInputs, ... }:
let
  # --- Project Configuration ---
  DJANGO_MODULE = "endoreg_db";
  host = "localhost";
  port = "8188";

  confDir = "./conf";

  # Pin to specific Python 3.12 version to match pyproject.toml
  python = pkgs.python312; #known devenv issue with python3Packages since python3Full was deprecated
  uvPackage = pkgs.uv;
  reportEmbeddingModel = pkgs.python312Packages.spacy-models.de_core_news_lg;
  reportEmbeddingModelDirectory = "${reportEmbeddingModel.pname}-${reportEmbeddingModel.version}/${reportEmbeddingModel.pname}/${reportEmbeddingModel.pname}-${reportEmbeddingModel.version}";
  reportEmbeddingModelData = pkgs.runCommand "${reportEmbeddingModel.pname}-${reportEmbeddingModel.version}-data" { } ''
    tar -xzf ${reportEmbeddingModel.src} ${reportEmbeddingModelDirectory}
    mv ${reportEmbeddingModelDirectory} "$out"
  '';
  
  numbaSupport = pkgs.callPackage ./nix/numba-support.nix { };

  buildInputs = with pkgs; [
    python312
    stdenv.cc.cc
    clang
    glib
    openssh
    cmake
    gcc
    pkg-config
    protobuf
    libglvnd
    libxcb
    libx11
    cargo
    rustc
    rustfmt
    maturin
    onetbb
    numbaSupport
  ];
  runtimeLibraries = with pkgs; [
    stdenv.cc.cc
    clang
    libglvnd
    glib
    libxcb      # Provides libxcb.so.1
    libx11      # Common dependency for XCB
    libxext     # Common dependency for OpenCV
    libxrender  # Common dependency for OpenCV
    libxkbcommon     # Often required by newer Qt/OpenCV builds    
  ];
  runtimePackages = with pkgs; [
    file # libmagic for content-based upload validation
    ffmpeg-headless.bin
    zlib
    jq
    ripgrep
    tesseract
    uvPackage
    ollama.out
    tesseract
    # ------------------------------------------
    cargo
    rustc
    rustfmt
    maturin
    valgrind
    kdePackages.kcachegrind     # Contains both kcachegrind and the pure Qt qcachegrind
    graphviz        # Enables the call-graph visualization tab inside Cachegrind
    python312
    python312Packages.pyprof2calltree
    postgresql
  ];

  
  SYNC_CMD = "uv sync --python ${python}/bin/python --extra dev";
  FAST_TEST_MARKER = "not (expensive or video or pipeline or ai or slow or ffmpeg)";
  FAST_TEST_ENV = ''
    export SKIP_EXPENSIVE_TESTS=true
    export RUN_VIDEO_TESTS=false
    export USE_STUB_MODEL_META=true
    export TEST_DB_REUSE=true
  '';
  # pytest.ini caps workers at two; pass --maxprocesses=N -n N explicitly
  # to increase worker-local PostgreSQL and model memory consumption.
  TEST_PYTEST_ARGS = "-n auto --dist=loadscope --durations=30";
  FAST_TEST_PYTEST_ARGS = "-m '${FAST_TEST_MARKER}' ${TEST_PYTEST_ARGS}";
  HEAVY_TEST_MARKER = "expensive or video or pipeline or ai or slow or ffmpeg";
  COVERAGE_ARGS = "--cov=./endoreg_db/models --cov=./endoreg_db/data --cov=./endoreg_db/factories --cov=./endoreg_db/serializers --cov=./endoreg_db/utils --cov=./endoreg_db/views --cov=endoreg_db.services.audit.integrity --cov=endoreg_db.tasks --cov-report=term:skip-covered";

  _module.args.buildInputs = baseBuildInputs;

  # this is an example of how to include packages devenv locally for development
  # lx-anonymizer-src = pkgs.fetchGit {
  #   url = "https://github.com/wg-lux/lx-anonymizer";
  #   ref = "prototype";
  #   # If you know the specific revision, it's better to use rev for reproducibility
  #   # rev = "abcdef1234567890"; 
  # };

  # imports = [ 
  #   "${lx-anonymizer-src}/devenv.nix"
  # ]; 

in 
{

  dotenv.enable = true;
  dotenv.disableHint = true;

  packages = runtimePackages ++ runtimeLibraries ++ buildInputs;

  env = {
    LD_LIBRARY_PATH =
      lib.makeLibraryPath (
        buildInputs
        ++ runtimePackages
        ++ [ pkgs.stdenv.cc.cc.lib ]
      )
      + ":/run/opengl-driver/lib:/run/opengl-driver-32/lib";

    PYO3_PYTHON = "${python}/bin/python";

    UV_PYTHON = lib.mkForce "${python}/bin/python";
    UV_PYTHON_DOWNLOADS = "never";

    # Critical: uv and devenv use the same environment.
    UV_PROJECT_ENVIRONMENT = "${config.devenv.state}/venv";

    # prek rejects an empty inherited cache path, including during hook installation.
    PREK_HOME = "${config.devenv.state}/prek";

    # Only model data: the venv supplies spaCy; integration checks manifest.yml hashes.
    ENDOREG_REPORT_EMBEDDING_MODEL_PATH = "${reportEmbeddingModelData}";
  };

  languages.python = {
    enable = true;
    version = "3.12";

    # Shell reloads must never replace packages used by running tests or workers.
    venv.enable = false;

    uv = {
      enable = true;
      package = uvPackage;
      sync.enable = false;
    };
  };


  languages.rust.enable = true;

  outputs =
    lib.optionalAttrs (inputs ? pyproject-nix ) (
      let
        workspace = inputs.uv2nix.lib.workspace.loadWorkspace {
          workspaceRoot = ./.;
        };

        overlay = workspace.mkPyprojectOverlay {
          sourcePreference = "wheel";
        };

        pythonSet =
          (pkgs.callPackage inputs.pyproject-nix.build.packages {
            python = pkgs.python312;
          }).overrideScope (lib.composeManyExtensions [
            inputs.pyproject-build-systems.overlays.default
            overlay
            (
              final: prev: {
                numba = prev.numba.overrideAttrs (old: {
                  buildInputs = (old.buildInputs or [ ]) ++ [
                    pkgs.onetbb
                    numbaSupport
                  ];
                  preFixup = (old.preFixup or "") + ''
                    addAutoPatchelfSearchPath ${lib.getLib pkgs.onetbb}/lib
                    addAutoPatchelfSearchPath ${numbaSupport}/lib
                  '';
                });
              }
            )
          ]);

        pythonApp = pythonSet.mkVirtualEnv "endoreg_db-env" workspace.deps.default;
        nativeDrv = pkgs.rustPlatform.buildRustPackage {
          pname = "rust_endoreg_rust_backend";
          version = "0.1.1";
          src = ./rust;
          cargoLock.lockFile = ./rust/Cargo.lock;
          cargoBuildFlags = [ "-p" "endoreg_rust_backend" "--lib" ];
          doCheck = false;
          nativeBuildInputs = [ python ];
          PYO3_PYTHON = "${python}/bin/python";
        };
        hubGateway = pkgs.rustPlatform.buildRustPackage {
          pname = "endoreg-hub-gateway";
          version = "0.1.0";
          src = ./rust;
          cargoLock.lockFile = ./rust/Cargo.lock;
          cargoBuildFlags = [ "-p" "endoreg-hub-gateway" ];
          cargoTestFlags = [ "-p" "endoreg-hub-gateway" "-p" "endoreg-atomic-stage" ];
        };
        nativeLibDrv = lib.getLib nativeDrv;

        nativeApp = pkgs.runCommand "endoreg-rust-backend-0.1.1" { } ''
          mkdir -p "$out/${python.sitePackages}"
          native_lib="$(find -L ${nativeLibDrv}/lib -type f -name 'libendoreg_rust_backend*.so' | head -n 1)"
          test -n "$native_lib"
          cp "$native_lib" "$out/${python.sitePackages}/endoreg_rust_backend.so"
        '';
      in
      {
        python = pythonApp;
        native = nativeApp;
        native-raw = nativeDrv;
        hub-intake-gateway = hubGateway;
        app = pkgs.symlinkJoin {
          name = "endoreg-db-with-native";
          paths = [
            pythonApp
            nativeApp
          ];
        };
      }
    );

  scripts = {
    export-nix-vars.exec = ''
      cat > .devenv-vars.json << EOF
      {
        "DJANGO_MODULE": "${DJANGO_MODULE}",
        "HOST": "${host}",
        "PORT": "${port}",
        "CONF_DIR": "${confDir}",
        "HOME_DIR": "$HOME",
        "WORKING_DIR": "$PWD"
      }
      EOF
      echo "Exported Nix variables to .devenv-vars.json"
    '';
    
    env-setup.exec = ''
    # Ensure runtimePackages are included in the library path
    export LD_LIBRARY_PATH="${
      with pkgs;
      lib.makeLibraryPath (buildInputs ++ runtimePackages)
    }:/run/opengl-driver/lib:/run/opengl-driver-32/lib"
    '';

    hello.package = pkgs.zsh;
    hello.exec = "uv run python scripts/diagnostics/hello.py";
    runtests.package = pkgs.zsh;
    runtests.exec = "uv run python runtests.py";
    runtests-media.exec = "uv run python runtests.py 'media'";
    runtests-dataloader.exec = "uv run python runtests.py 'dataloader'";
    runtests-other.exec = "uv run python runtests.py 'other'";
    runtests-helpers.exec = "uv run python runtests.py 'helpers'";
    runtests-administration.exec = "uv run python runtests.py 'administration'";
    runtests-medical.exec = "uv run python runtests.py 'medical'";
    pyshell.exec = "uv run python manage.py shell";
        mkdocs.exec = ''
      uv run make -C docs html
      uv run make -C docs linkcheck
    '';
    uvsnc.exec = ''
      sync_cmd="${SYNC_CMD}"
      $sync_cmd
    '';
  };

  tasks = {
    "env:build" = {
      description = "Generate/update .env file with secrets and config";
      exec = "export-nix-vars";
    };
    "env:clean" = {
      description = "Remove the uv virtual environment and lock file for a clean sync";
      exec = ''
        echo "Removing uv virtual environment: .devenv/state/venv"
        rm -rf .devenv/
        echo "Removing uv lock file: uv.lock"
        rm -f uv.lock
        direnv allow
        uv sync
      '';
    };
    "agent:sync" = {
      description = "Sync the Python environment for Codex/agent workflows";
      exec = ''
        set -e
        sync_cmd="${SYNC_CMD}"
        $sync_cmd
        # CUDA 12 and 13 wheels share nvidia/cudnn and nvidia/nccl. Uninstalling the
        # old wheel deletes the new one's libraries, and uv sync checks metadata only.
        nvidia="$UV_PROJECT_ENVIRONMENT/${python.sitePackages}/nvidia"
        if [ ! -e "$nvidia/cudnn/lib/libcudnn.so.9" ] || [ ! -e "$nvidia/nccl/lib/libnccl.so.2" ]; then
          $sync_cmd --reinstall-package nvidia-cudnn-cu13 --reinstall-package nvidia-nccl-cu13
        fi
      '';
    };
    "agent:format" = {
      description = "Run the configured formatter after agent edits";
      exec = ".devenv/state/venv/bin/prek run ruff-format --all-files";
    };
    "agent:smoke" = {
      description = "Run quick import and deployment-contract checks after scoped edits";
      exec = ''

        .devenv/state/venv/bin/python scripts/check_django_startup_imports.py
        .devenv/state/venv/bin/pytest tests/deployment/test_prod_settings_contract.py -q
      '';
    };
    "rust:stubs" = {
      description = "Regenerate Python stubs for the PyO3 Rust backend";
      exec = ''
        cargo run --manifest-path rust/endoreg_rust_backend/Cargo.toml --bin stub_gen
        .devenv/state/venv/bin/ruff format rust/endoreg_rust_backend/endoreg_rust_backend.pyi
        cp rust/endoreg_rust_backend/endoreg_rust_backend.pyi endoreg_db/endoreg_rust_backend.pyi
        rm rust/endoreg_rust_backend/endoreg_rust_backend.pyi
      '';
    };
    "rust:report-runtime" = {
      description = "Verify Rust report snapshot tests, stubs, capability, and wheel";
      exec = "scripts/check_report_native_runtime.sh";
    };
    "agent:pre-commit" = {
      description = "Run the fast commit checks across tracked files; use ci:checks for full preflight";
      exec = ".devenv/state/venv/bin/prek run --all-files";
    };
    "ci:sync" = {
      description = "Install exactly the committed Python dependencies without changing the lock";
      exec = "${SYNC_CMD} --locked";
    };
    "ci:checks" = {
      description = "Shared local and remote read-only quality preflight (no dependency sync)";
      exec = ''
        set -euo pipefail
        uv lock --check --offline
        .devenv/state/venv/bin/pyright
        .devenv/state/venv/bin/ruff check endoreg_db tests
        .devenv/state/venv/bin/ruff format --check endoreg_db tests
        .devenv/state/venv/bin/python scripts/lint_structure.py
        .devenv/state/venv/bin/python feature-tracking/tracker.py validate
        .devenv/state/venv/bin/python scripts/check_dead_code.py
        .devenv/state/venv/bin/python scripts/check_quality_boundaries.py
        .devenv/state/venv/bin/python scripts/check_lx_dtypes_contract_boundaries.py
        .devenv/state/venv/bin/python scripts/check_lx_dtypes_model_inventory.py
        .devenv/state/venv/bin/python scripts/check_state_mutation_owners.py
        .devenv/state/venv/bin/python scripts/check_documentation_governance.py --repository endoreg-db
        .devenv/state/venv/bin/python scripts/check_route_matrix.py
        .devenv/state/venv/bin/python scripts/check_django_startup_imports.py
        export DJANGO_SETTINGS_MODULE=endoreg_db.config.settings.test
        .devenv/state/venv/bin/python manage.py check --deploy
        .devenv/state/venv/bin/python manage.py makemigrations --check --dry-run
      '';
    };
    "ci:tests" = {
      description = "Run the CI Python suite in the prepared environment with bounded workers and JUnit results";
      exec = ".devenv/state/venv/bin/pytest -q -n 2 --dist=loadscope --durations=30 --junitxml=test-results/pytest.xml";
    };
    "quality:dead-code" = {
      description = "Reject new, stale, or expired reviewed dead-code findings";
      exec = ".devenv/state/venv/bin/python scripts/check_dead_code.py";
    };
    "quality:boundaries" = {
      description = "Reject unreviewed broad exceptions and type suppressions";
      exec = ".devenv/state/venv/bin/python scripts/check_quality_boundaries.py";
    };
    "quality:type-safety-operational" = {
      description = "Rehearse the persisted DICOM V2 JSON migration path";
      exec = ".devenv/state/venv/bin/pytest tests/services/test_dicom_manifest_backfill.py -q";
    };
    "quality:code-regression" = {
      description = "Run quality guards and the fast lane in the synced project venv";
      exec = ''
        .devenv/state/venv/bin/pyright
        .devenv/state/venv/bin/python scripts/check_dead_code.py
        .devenv/state/venv/bin/python scripts/check_quality_boundaries.py
        ${FAST_TEST_ENV}
        .devenv/state/venv/bin/pytest -q ${FAST_TEST_PYTEST_ARGS}
      '';
    };
    "celery:check" = {
      description = "Validate Celery broker, queue, and secure transport settings";
      exec = ''
        .devenv/state/venv/bin/python manage.py check --tag celery
      '';
    };
    "celery:worker:pipeline" = {
      description = "Run a Celery worker for pipeline ingest jobs";
      exec = ''
        devenv tasks run celery:check
        queue=''${CELERY_PIPELINE_QUEUE:-pipeline}
        concurrency=''${CELERY_PIPELINE_CONCURRENCY:-2}
        .devenv/state/venv/bin/celery -A endoreg_db worker --loglevel=''${CELERY_LOGLEVEL:-INFO} -Q "$queue" -n "endoreg-pipeline@%h" --pool=prefork --concurrency="$concurrency" --max-tasks-per-child=1 --prefetch-multiplier=1
      '';
    };
    "celery:worker:ffmpeg" = {
      description = "Run a Celery worker for video import/reimport and FFmpeg media jobs";
      exec = ''
        devenv tasks run celery:check
        queue=''${CELERY_FFMPEG_MEDIA_QUEUE:-ffmpeg_media}
        concurrency=''${CELERY_FFMPEG_MEDIA_CONCURRENCY:-1}
        .devenv/state/venv/bin/celery -A endoreg_db worker --loglevel=''${CELERY_LOGLEVEL:-INFO} -Q "$queue" -n "endoreg-ffmpeg@%h" --pool=prefork --concurrency="$concurrency" --max-tasks-per-child=1 --prefetch-multiplier=1
      '';
    };
    "celery:worker:inference" = {
      description = "Run a Celery worker for vision and LLM inference jobs";
      exec = ''
        devenv tasks run celery:check
        queues=''${CELERY_INFERENCE_QUEUE:-inference},''${CELERY_LLM_INFERENCE_QUEUE:-llm_inference}
        concurrency=''${CELERY_INFERENCE_CONCURRENCY:-1}
        .devenv/state/venv/bin/celery -A endoreg_db worker --loglevel=''${CELERY_LOGLEVEL:-INFO} -Q "$queues" -n "endoreg-inference@%h" --pool=prefork --concurrency="$concurrency" --max-tasks-per-child=1 --prefetch-multiplier=1
      '';
    };
    "celery:worker:training" = {
      description = "Run a Celery worker for model training jobs";
      exec = ''
        devenv tasks run celery:check
        queue=''${CELERY_TRAINING_QUEUE:-model_training}
        concurrency=''${CELERY_TRAINING_CONCURRENCY:-1}
        .devenv/state/venv/bin/celery -A endoreg_db worker --loglevel=''${CELERY_LOGLEVEL:-INFO} -Q "$queue" -n "endoreg-training@%h" --concurrency="$concurrency" --prefetch-multiplier=1
      '';
    };
    "celery:worker:maintenance" = {
      description = "Run a Celery worker for maintenance and audit jobs";
      exec = ''
        devenv tasks run celery:check
        queue=''${CELERY_MAINTENANCE_QUEUE:-maintenance}
        concurrency=''${CELERY_MAINTENANCE_CONCURRENCY:-1}
        .devenv/state/venv/bin/celery -A endoreg_db worker --loglevel=''${CELERY_LOGLEVEL:-INFO} -Q "$queue" -n "endoreg-maintenance@%h" --concurrency="$concurrency" --prefetch-multiplier=1
      '';
    };
    "celery:beat" = {
      description = "Run Celery beat for scheduled maintenance jobs";
      exec = ''
        devenv tasks run celery:check
        .devenv/state/venv/bin/celery -A endoreg_db beat --loglevel=''${CELERY_LOGLEVEL:-INFO}
      '';
    };
    "test:sync" = {
      description = "Ensure pytest";
      exec = SYNC_CMD;
    };
    "test:fast" = {
      description = "Run the fast PR pytest lane with slow-test timings";
      exec = ''
        devenv tasks run test:sync
        ${FAST_TEST_ENV}
        .devenv/state/venv/bin/pytest -q ${FAST_TEST_PYTEST_ARGS}
      '';
    };
    "test:heavy" = {
      description = "Run heavy tests with slow-test timings";
      exec = ''
        devenv tasks run test:sync
        export SKIP_EXPENSIVE_TESTS=false
        export RUN_VIDEO_TESTS=true
        export USE_STUB_MODEL_META=true
        export TEST_DB_REUSE=true
        .devenv/state/venv/bin/pytest -q -m '${HEAVY_TEST_MARKER}' ${TEST_PYTEST_ARGS}
      '';
    };
    "test:full" = {
      description = "Run the full pytest suite with coverage and slow-test timings";
      exec = ''
        devenv tasks run test:sync
        export SKIP_EXPENSIVE_TESTS=false
        export RUN_VIDEO_TESTS=true
        export USE_STUB_MODEL_META=true
        export TEST_DB_REUSE=true
        .devenv/state/venv/bin/pytest -q ${TEST_PYTEST_ARGS} ${COVERAGE_ARGS}
      '';
    };
    "test:clean" = {
      description = "Remove pytest worker runtimes, temp directories, and test postgresql files";
      exec = ''
        devenv tasks run test:sync
        .devenv/state/venv/bin/python - <<'PY'
        from pathlib import Path

        from endoreg_db.utils.file_operations import safe_rmtree, safe_unlink_file

        root = Path("data/tests")
        for path in (root / "workers", root / "tmp"):
            safe_rmtree(path, missing_ok=True)

        PY
      '';
    };
  
  };

  processes = {

  };

  enterShell = ''
    export VIRTUAL_ENV="$UV_PROJECT_ENVIRONMENT"
    export PATH="$VIRTUAL_ENV/bin:$PATH"
  '';

  enterTest = ''
    nvcc -V
  '';
}

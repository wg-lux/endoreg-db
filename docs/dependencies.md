# EndoReg DB dependency inventory

## Installation footprint

The locked Linux x86-64 CPython 3.12 hub export contains 157 distributions
excluding EndoReg. The prior full installation selected 245. The hub includes
PostgreSQL support. Select worker extras as described in the
[upgrade notes](../README.md#pypi-distributions).

| Dependency group | Selection and reason |
|---|---|
| Authentication | Keycloak bearer tokens use PyJWT with the crypto extra for RS256. The verifier checks the issuer, audience, expiry and issued-at time. |
| Speech and audio | No application imports of Vocos, librosa, SoundFile, vector-quantize-pytorch or TorchAudio. The removed graph also drops Numba and llvmlite. LX-Annotate declares its own container requirements. |
| Model execution | Processing adds Torch, TorchVision and Transformers. Select one ONNX runtime through the cpu or gpu extra. Use the CPU PyTorch index on CPU hosts. |
| Tools | Zig is a build tool in the dev extra because `make package` links portable wheels with it. The release script provisions its own pinned copy. The Nix environment supplies the FFprobe and Tesseract executables. The similarly named Python packages are unnecessary. The deprecated dotenv shim supplied only metadata. |
| Documentation | Use the docs extra for Sphinx and its Read the Docs theme. The Nix documentation command selects it. |

Compare revisions with `uv export --offline --locked --no-dev --no-hashes --no-emit-project` and match wheel tags to the target Python interpreter. Verify with `uv lock --check --offline` and `uv pip check` in a synchronized environment.

### Image processing compatibility

OpenCV 5 removed the TensorFlow importer required for the EAST text detector.
RapidOCR 3.8.3 uses the Latin recognition model expected by lx-anonymizer
1.1.6. It depends on opencv-python while lx-anonymizer requires
opencv-python-headless. Both provide `cv2`. Install workers in a clean environment
and keep both at the same version. Removing one in place can delete shared files.
The clinical rehearsal rejects a logged failure of the primary PDF detector.
Recheck both import paths before changing these constraints.

### Largest remaining downloads

These Linux x86-64 wheels are selected by the GPU worker graph. Package licenses and model licenses are independent. GPU libraries remain required by the selected inference providers.

| Package | Open source and license | Wheel size, MiB |
|---|---|---:|
| torch | Yes, BSD-3-Clause | 506.1 |
| nvidia-cublas | No, NVIDIA proprietary | 403.5 |
| nvidia-cudnn-cu13 | No, NVIDIA proprietary | 349.1 |
| onnxruntime-gpu | Yes, MIT for runtime | 264.1 |
| nvidia-cufft | No, NVIDIA proprietary | 204.2 |
| nvidia-cusolver | No, NVIDIA proprietary | 191.6 |
| nvidia-nccl-cu13 | No, NVIDIA proprietary | 187.4 |

## Models

| Artifact | Weight availability | License evidence | Distribution |
|---|---|---|---|
| German spaCy de_core_news_lg 3.8.0 | Open weights | MIT in the provisioned model's LICENSE and meta.json. Training sources have separate terms. | [Separate public wheel and digest](../endoreg_db/data/spacy/manifest.yml) |
| Clinical classifier and GastroNet checkpoints | Unverified per checkpoint | No blanket weight license established | [Deployment configuration](ai_model_configuration.md) |
| Externally configured language models | Depends on the selected model | Verify the model card and provider terms for each deployment | External service or local model store |

## Direct Python requirements

[Project metadata](../pyproject.toml) defines each scope. Wheel counts are files listed in [uv.lock](../uv.lock), across its supported targets. Zero means no wheel recorded there. Licenses come from distribution metadata and license files for the locked versions. They describe the software separately from model weights and bundled native components. The project declares GPLv3 and builds a native wheel with Maturin. See [release targets](../README.md#pypi-distributions).

| Scope | Package | Version | Open source and license | Locked wheels |
|---|---|---|---|---:|
| Build | maturin | ≥1.7, <2 | Yes, MIT or Apache-2.0 | Outside lock |
| Runtime | django-stubs-ext | 6.0.5 | Yes, MIT | 1 |
| Runtime | huggingface-hub | 0.36.2 | Yes, Apache | 1 |
| Runtime | psycopg | 3.3.6 | Yes, LGPL-3.0-only | 1 |
| Runtime | pymupdf | 1.27.2.3 | AGPL-3.0 or commercial | 2 |
| processing | opencv-python | 4.13.0.92 | Yes, Apache-2.0 and bundled notices | 2 |
| processing | rapidocr | 3.8.3 | Yes, Apache-2.0 | 1 |
| Runtime | celery-types | 0.26.0 | Yes, Apache-2.0 | 1 |
| Runtime | celery | 5.6.3 | Yes, BSD-3-Clause | 1 |
| Runtime | cryptography | 51.0.1 | Yes, Apache-2.0 OR BSD-3-Clause | 14 |
| Runtime | dateparser | 1.5.1 | Yes, BSD-3-Clause | 1 |
| Runtime | defusedxml | 0.7.1 | Yes, PSFL | 1 |
| Runtime | django-bootstrap5 | 26.2 | Yes, BSD-3-Clause | 1 |
| Runtime | django-cors-headers | 4.9.0 | Yes, MIT | 1 |
| Runtime | django-extensions | 4.1 | Yes, MIT | 1 |
| Runtime | django-filter | 25.2 | Yes, BSD | 1 |
| Runtime | django-ninja | 1.5.3 | Yes, MIT | 1 |
| Runtime | django | 6.0.11 | Yes, BSD-3-Clause | 1 |
| Runtime | djangorestframework | 3.18.3 | Yes, BSD-3-Clause | 1 |
| Runtime | drf-spectacular | 0.30.0 | Yes, BSD-3-Clause | 1 |
| Runtime | faker | 40.23.0 | Yes, MIT | 1 |
| Runtime | googlemaps | 4.10.0 | Yes, Apache 2.0 | 0 |
| Runtime | gunicorn | 26.0.0 | Yes, MIT | 1 |
| Runtime | icecream | 2.2.0 | Yes, MIT | 1 |
| Runtime | kombu | 5.6.2 | Yes, BSD-3-Clause | 1 |
| training | lightning-fabric | 2.6.5 | Yes, Apache-2.0 | 1 |
| Runtime | lx-ai-core | 0.0.6 | Yes, MIT | 1 |
| Runtime | lx-anonymizer | 1.1.6 | Yes, MIT | 1 |
| Runtime | lx-dtypes | 0.9.3 | Yes, MIT | 1 |
| Runtime | lx-report-generator | 0.1.1 | Yes, MIT | 2 |
| Runtime | mozilla-django-oidc | 5.0.2 | Yes, MPL-2.0 | 1 |
| Runtime | numpy | 2.4.6 | Yes, BSD-3-Clause AND 0BSD AND MIT AND Zlib AND CC0-1.0 | 2 |
| Runtime | opencv-python-headless | 4.13.0.92 | Yes, Apache-2.0 and bundled notices | 2 |
| Runtime | openpyxl | 3.1.5 | Yes, MIT | 1 |
| Runtime | pandas | 3.0.3 | Yes, BSD-3-Clause | 2 |
| Runtime | pillow | 13.0.0 | Yes, MIT-CMU | 3 |
| Runtime | psutil | 7.2.2 | Yes, BSD-3-Clause | 2 |
| Runtime | pydantic | 2.13.4 | Yes, MIT | 1 |
| Runtime | pyjwt | 2.15.1 | Yes, MIT | 1 |
| Runtime | pytesseract | 0.3.13 | Yes, Apache-2.0 | 1 |
| Runtime | python-ffmpeg | 2.0.12 | Yes, MIT | 1 |
| Runtime | python-magic | 0.4.27 | Yes, MIT | 1 |
| training | pytorch-lightning | 2.6.5 | Yes, Apache-2.0 | 1 |
| Runtime | pyyaml | 6.0.3 | Yes, MIT | 2 |
| Runtime | regex | 2026.5.9 | Yes, Apache-2.0 AND CNRI-Python | 2 |
| Runtime | requests | 2.34.2 | Yes, Apache-2.0 | 1 |
| Runtime | safetensors | 0.8.0 | Yes, Apache | 2 |
| Runtime | scikit-learn | 1.9.0 | Yes, BSD-3-Clause | 1 |
| Runtime | scipy | 1.17.1 | Yes, BSD-3-Clause and bundled notices | 2 |
| processing | snakemake | 9.23.1 | Yes, MIT | 1 |
| Runtime | spacy | 3.8.18 | Yes, MIT | 2 |
| processing | torch | 2.11.0 | Yes, BSD-3-Clause | 1 |
| processing | torchvision | 0.26.0 | Yes, BSD | 1 |
| Runtime | tqdm | 4.68.2 | Yes, MPL-2.0 AND MIT | 1 |
| processing | transformers | 4.45.0 | Yes, Apache-2.0 | 1 |
| Runtime | urllib3 | 2.8.1 | Yes, MIT | 1 |
| Runtime | whitenoise | 6.12.0 | Yes, MIT | 1 |
| dev | black | 26.12.0 | Yes, MIT | 2 |
| dev | build | 1.5.0 | Yes, MIT | 1 |
| dev | django-stubs | 6.0.5 | Yes, MIT | 1 |
| dev | djangorestframework-stubs | 3.17.0 | Yes, MIT | 1 |
| dev | flake8 | 7.3.0 | Yes, MIT | 1 |
| dev | mypy | 2.1.0 | Yes, MIT | 3 |
| dev | pip | 26.3.1 | Yes, MIT | 1 |
| dev | prek | 0.5.3 | Yes, MIT | 2 |
| dev | pyinstrument | 5.1.3 | Yes, BSD | 3 |
| dev | pylint | 4.2.0 | Yes, GPL-2.0-or-later | 1 |
| dev | pyright | 1.1.414 | Yes, MIT | 1 |
| dev | pytest-cov | 7.1.0 | Yes, MIT | 1 |
| dev | pytest-django | 4.12.0 | Yes, BSD | 1 |
| dev | pytest-env | 1.6.0 | Yes, MIT | 1 |
| dev | pytest-postgresql | 9.1.0 | Yes, LGPL-3.0-or-later | 1 |
| dev | pytest-xdist | 3.8.0 | Yes, MIT | 1 |
| dev | pytest | 9.0.3 | Yes, MIT | 1 |
| dev | radon | 6.0.1 | Yes, MIT | 1 |
| dev | ruff | 0.15.17 | Yes, MIT | 2 |
| dev | twine | 6.2.0 | Yes, Apache-2.0 | 1 |
| dev | types-django-filter | 25.2.0.20260508 | Yes, Apache-2.0 | 1 |
| dev | types-pyyaml | 6.0.12.20260518 | Yes, Apache-2.0 | 1 |
| dev | types-requests | 2.33.0.20260518 | Yes, Apache-2.0 | 1 |
| dev | types-tqdm | 4.68.0.20260608 | Yes, Apache-2.0 | 1 |
| dev | vulture | 2.16 | Yes, MIT | 1 |
| dev | ziglang | 0.16.0 | Yes, MIT | 1 |
| docs | furo | 2025.12.19 | Yes, MIT | 1 |
| docs | linkify-it-py | 2.1.0 | Yes, MIT | 1 |
| docs | myst-parser | 5.1.0 | Yes, MIT | 1 |
| docs | sphinx-autodoc-typehints | 3.5.2 | Yes, MIT | 1 |
| docs | sphinx-copybutton | 0.5.2 | Yes, MIT | 1 |
| docs | sphinx-rtd-theme | 3.1.0 | Yes, MIT | 1 |
| docs | sphinx | 8.2.3 | Yes, BSD-2-Clause | 1 |
| cpu-runtime | onnxruntime | 1.26.0 | Yes, MIT | 1 |
| gpu-runtime | onnxruntime-gpu | 1.26.0 | Yes, MIT for runtime, CUDA terms separate | 1 |

## Direct native dependencies

These [Rust workspace](../rust/Cargo.toml) dependencies compile into native components. They do not require individual Python wheels or model weights. License groups follow the cached Cargo manifests matching [Cargo.lock](../rust/Cargo.lock).

| Open source and license | Crates |
|---|---|
| Yes, GPL-3.0-only | Local EndoReg crates |
| Yes, MIT | calamine, cfb, http-body-util, hyper, hyper-util, jsonschema, quick-xml, tokio, zip |
| Yes, MIT or Apache-2.0 | aes, aes-gcm, base64, chrono, hmac, html5ever, libc, num-bigint, num-rational, num-traits, proptest, pyo3, pyo3-stub-gen, rayon, serde, serde_json, sha2, tempfile, tokio-rustls, x509-parser |
| Yes, MIT or Apache-2.0, plus BSD-3-Clause | encoding_rs |
| Yes, Apache-2.0 or ISC or MIT | rustls, rustls-pemfile |
| Yes, Apache-2.0 or BSL-1.0 | ryu |

"""The pinned RapidOCR must offer every model lx-anonymizer asks for."""

import pytest
from lx_anonymizer.ocr.ocr_frame import FrameOCR

pytestmark = pytest.mark.no_db


@pytest.mark.parametrize("stage", ["Det", "Cls", "Rec"])
def test_pinned_rapidocr_resolves_anonymizer_model(stage: str) -> None:
    main = pytest.importorskip("rapidocr.main")
    base = pytest.importorskip("rapidocr.inference_engine.base")
    config = main.ParseParams.update_batch(
        main.ParseParams.load(main.DEFAULT_CFG_PATH), FrameOCR().rapidocr_params
    )[stage]

    # Catalogue lookup only: nothing is downloaded and no session is created.
    model = base.InferSession.get_model_url(
        base.FileInfo(
            engine_type=config.engine_type,
            ocr_version=config.ocr_version,
            task_type=config.task_type,
            lang_type=config.lang_type,
            model_type=config.model_type,
        )
    )

    assert model["model_dir"].endswith(".onnx")

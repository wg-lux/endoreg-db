from __future__ import annotations

import pytest

from endoreg_db import endoreg_rust_backend as native


@pytest.mark.no_db
def test_region_mask_at_origin_preserves_exact_large_edges() -> None:
    width = 2**130

    expressions = native.build_region_mask_filters(0, 0, width, 17)

    assert expressions == [
        rf"drawbox=x={width}:y=0:w=max(0\,iw-{width}):h=17:color=black:t=fill",
        r"drawbox=x=0:y=17:w=iw:h=max(0\,ih-17):color=black:t=fill",
    ]

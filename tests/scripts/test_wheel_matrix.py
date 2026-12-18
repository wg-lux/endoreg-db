from pathlib import Path

import pytest

from scripts.check_wheel_matrix import check

pytestmark = pytest.mark.no_db


def test_only_complete_matching_release_can_publish(tmp_path: Path) -> None:
    prefix = "endoreg_db-2.0.1"
    (tmp_path / f"{prefix}.tar.gz").touch()
    for platform in (
        "manylinux_2_17_x86_64.manylinux2014_x86_64",
        "manylinux_2_17_aarch64.manylinux2014_aarch64",
        "macosx_10_12_x86_64",
        "macosx_11_0_arm64",
    ):
        wheel = tmp_path / f"{prefix}-cp312-cp312-{platform}.whl"
        wheel.touch()
    check(tmp_path, "2.0.1")
    with pytest.raises(ValueError):
        check(tmp_path, "2.0.0")
    wheel.unlink()
    with pytest.raises(ValueError):
        check(tmp_path, "2.0.1")
    (tmp_path / wheel.name.replace("2.0.1", "2.0.0")).touch()
    with pytest.raises(ValueError):
        check(tmp_path, "2.0.1")

"""Reject partial, mixed-version or unexpected uploads before Trusted Publishing."""

import re
import sys
import tomllib
from pathlib import Path

TARGETS = (
    r"manylinux_2_17_x86_64\.manylinux2014_x86_64",
    r"manylinux_2_17_aarch64\.manylinux2014_aarch64",
    r"macosx_\d+_\d+_x86_64",
    r"macosx_\d+_\d+_arm64",
)


def check(directory: Path, version: str) -> None:
    prefix = f"endoreg_db-{version}"
    files = {path.name for path in directory.iterdir() if path.is_file()}
    if f"{prefix}.tar.gz" not in files or len(files) != len(TARGETS) + 1:
        raise ValueError(
            f"Expected one sdist and four wheels for {prefix}, found {sorted(files)}"
        )
    for target in TARGETS:
        pattern = rf"{re.escape(prefix)}-cp312-cp312-{target}\.whl"
        if not any(re.fullmatch(pattern, name) for name in files):
            raise ValueError(f"Missing {prefix} wheel for {target}")


if __name__ == "__main__":
    project = Path(__file__).resolve().parents[1] / "pyproject.toml"
    check(Path(sys.argv[1]), tomllib.loads(project.read_text())["project"]["version"])

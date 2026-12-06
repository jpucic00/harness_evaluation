"""The wheel ships the guest data files (skills, image build files) next to the code."""

from __future__ import annotations

import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GUEST = REPO / "src" / "agenteval" / "guest"


def test_wheel_contains_guest_skills_and_images(tmp_path: Path) -> None:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not installed")
    build = subprocess.run(
        [uv, "build", "--wheel", "--offline", "--out-dir", str(tmp_path), str(REPO)],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if build.returncode != 0:
        pytest.skip(f"cannot build the wheel offline: {build.stderr.strip()[-300:]}")
    (wheel,) = tmp_path.glob("*.whl")
    names = set(zipfile.ZipFile(wheel).namelist())
    expected = {
        "agenteval/" + path.relative_to(GUEST.parent).as_posix()
        for folder in ("skills", "images")
        for path in (GUEST / folder).rglob("*")
        if path.is_file() and "__pycache__" not in path.parts and path.name != ".DS_Store"
    }
    skills = {
        f"agenteval/guest/skills/{s}/SKILL.md"
        for s in ("qwen-explores", "qwen-codes-steps", "qwen-codes-spec")
    }
    assert skills <= expected
    assert expected <= names, sorted(expected - names)

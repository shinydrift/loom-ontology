"""The version, the changelog and the tested dependency versions stay in step."""

from __future__ import annotations

import importlib.util
import re
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
PROJECT = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]

spec = importlib.util.spec_from_file_location("release_notes", ROOT / ".github" / "release_notes.py")
release_notes = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release_notes)


def test_the_current_version_could_be_released():
    assert "###" in release_notes.notes(f"v{PROJECT['version']}")


def test_a_tag_for_another_version_or_an_unwritten_changelog_is_refused(tmp_path):
    with pytest.raises(SystemExit, match="pyproject.toml says"):
        release_notes.notes("v99.0.0")
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "2.0.0"\n')
    (tmp_path / "CHANGELOG.md").write_text("## 2.0.0 (unreleased)\n\ntext\n\n## 1.0.0 (2026-01-01)\n\nold\n")
    with pytest.raises(SystemExit, match="no dated section"):
        release_notes.notes("v2.0.0", tmp_path)


def test_every_direct_dependency_has_a_tested_version():
    pinned = set(re.findall(r"^([\w.-]+)==", (ROOT / "constraints.txt").read_text(), re.M))
    wanted = [*PROJECT["dependencies"], *(d for extra in PROJECT["optional-dependencies"].values() for d in extra)]
    names = {re.match(r"[\w.-]+", d)[0].lower() for d in wanted} - {"loom-ontology"}
    assert names <= pinned, names - pinned

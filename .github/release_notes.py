"""Print the changelog section for a tag, or say why that tag cannot be released."""

import re
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def notes(tag: str, root: Path = ROOT) -> str:
    version = tomllib.loads((root / "pyproject.toml").read_text())["project"]["version"]
    if tag != f"v{version}":
        raise SystemExit(f"the tag is {tag} and pyproject.toml says {version}")
    text = (root / "CHANGELOG.md").read_text()
    section = re.search(rf"^## {re.escape(version)} \(\d{{4}}-\d\d-\d\d\)\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    if section is None or not section[1].strip():
        raise SystemExit(f"CHANGELOG.md has no dated section for {version}")
    return section[1].strip()


if __name__ == "__main__":
    print(notes(sys.argv[1]))

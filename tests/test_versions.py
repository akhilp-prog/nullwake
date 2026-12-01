"""The version shown in the README, on the site and in examples matches the package, so pages never drift again."""
import re
from pathlib import Path

from nullwake import __version__

ROOT = Path(__file__).resolve().parents[1]
PLACES = {
    "pyproject.toml": r'^version = "([\d.]+)"',
    "compose.yaml": r"NULLWAKE_VERSION:-([\d.]+)",
    "README.md": r"^Version ([\d.]+),",
    "site/llms.txt": r"^Current version: ([\d.]+)",
    "site/index.html": r'"softwareVersion": "([\d.]+)"|<dt>Version</dt><dd>([\d.]+),',
    "examples/bigquery-live-test.sh": r"nullwake:([\d.]+)",
}


def test_every_published_version_matches_the_package():
    stale = {}
    for name, pattern in PLACES.items():
        path = ROOT / name
        if not path.exists():  # site/ and examples/ are not shipped in the image
            continue
        found = {v for m in re.finditer(pattern, path.read_text(encoding="utf-8"), re.M) for v in m.groups() if v}
        assert found, f"{name}: no version found"
        if found != {__version__}:
            stale[name] = sorted(found)
    assert not stale, f"update these to {__version__}: {stale}"

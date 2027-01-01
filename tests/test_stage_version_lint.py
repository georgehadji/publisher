"""The version-bump lint reads every registered stage."""

import sys
from pathlib import Path

import stages  # noqa: F401 -- registers every stage
from publisher_stages import get_registry

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from lint_stage_versions import get_stage_versions  # noqa: E402


def test_no_stage_is_invisible_to_the_lint():
    seen = {name: v for f in (ROOT / "stages").glob("*.py") for name, v in get_stage_versions(f)}
    assert {d.name: d.version for d in get_registry().all()}.items() <= seen.items()

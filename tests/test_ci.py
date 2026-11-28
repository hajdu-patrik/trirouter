"""The CI workflow gates its end-to-end steps on E2E_PATHS: a renamed module must not silently switch them off."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CI = ROOT / ".github" / "workflows" / "ci.yml"


def e2e_paths():
    # the folded block ends at the first line indented no deeper than its key
    block = re.search(r"^([ \t]*)E2E_PATHS: >-\n((?:\1[ \t]+\S.*\n)+)", CI.read_text(encoding="utf-8"), re.M)
    assert block, "E2E_PATHS block not found in ci.yml"
    return block.group(2).split()


def test_every_e2e_path_exists():
    missing = [p for p in e2e_paths() if not (ROOT / p).exists()]
    assert not missing, f"E2E_PATHS in ci.yml names paths that do not exist: {missing}"


def test_e2e_paths_cover_the_installer_and_its_smoke_test():
    paths = e2e_paths()
    for must in ("install.py", "tests/smoke_install.py", "trirouter/integrations.py", "trirouter/platforms.py"):
        assert must in paths

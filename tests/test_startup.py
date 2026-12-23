"""A hook process starts for every prompt and the CLI for every command: neither loads a slow module it may not need."""
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SLOW = {"concurrent.futures", "dataclasses", "logging", "plistlib", "secrets", "shutil", "subprocess"}


@pytest.mark.parametrize("module", ["hooks", "cli"])
def test_start_up_loads_no_slow_module(module):
    code = f"import sys, trirouter.{module}; print(*sorted(sys.modules))"
    done = subprocess.run([sys.executable, "-S", "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert not SLOW & set(done.stdout.split())

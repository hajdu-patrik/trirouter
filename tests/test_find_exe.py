"""Programs are looked up on the PATH, never in the current folder: a cloned repository could plant one there."""
import os
import shutil
import subprocess
import sys

import pytest

from test_security import _load_ask_cli
from trirouter import platforms as P

WINDOWS_ONLY = pytest.mark.skipif(not P.IS_WINDOWS, reason="only Windows looks in the current folder")


@pytest.fixture
def planted(tmp_path, monkeypatch):
    """The current folder holds a `codex` of its own, and so does a folder on the PATH."""
    name = "codex.cmd" if P.IS_WINDOWS else "codex"
    for folder in ("repo", "bin"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / name).write_text("exit\n", encoding="utf-8")
        (tmp_path / folder / name).chmod(0o755)
    monkeypatch.chdir(tmp_path / "repo")
    monkeypatch.setenv("PATHEXT", ".EXE;.CMD")
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    return tmp_path / "bin" / name


@pytest.mark.parametrize("path_first", ["", "."])
def test_a_program_in_the_current_folder_is_never_found(planted, monkeypatch, path_first):
    if path_first:
        monkeypatch.setenv("PATH", path_first + os.pathsep + os.environ["PATH"])
    assert os.path.normcase(P.find_exe("codex")) == os.path.normcase(planted)


def test_an_old_python_that_answers_with_the_current_folder_is_not_believed(planted, monkeypatch):
    here = os.path.join(".", planted.name)
    monkeypatch.setattr(shutil, "which", lambda name: here)
    assert os.path.normcase(P.which("codex")) == os.path.normcase(planted)
    ask = _load_ask_cli()
    monkeypatch.setattr(ask.shutil, "which", lambda name: here)
    assert os.path.normcase(ask.find("codex")) == os.path.normcase(planted)
    monkeypatch.setenv("PATH", "")
    assert P.which("codex") is None and ask.find("codex") is None


@WINDOWS_ONLY
def test_cmd_and_createprocess_skip_the_current_folder(tmp_path):
    """An npm shim calls a bare `node`, and we call a bare `git`: both must pass over the current folder's."""
    system = os.path.join(os.environ["SystemRoot"], "System32")
    shutil.copy(os.path.join(system, "hostname.exe"), tmp_path / "planted-tool.exe")
    code = ("import subprocess, sys; sys.path.insert(0, sys.argv[1]); import trirouter.platforms\n"
            "print(subprocess.run('cmd /c planted-tool', capture_output=True).returncode != 0)\n"
            "try: subprocess.run(['planted-tool']); print(False)\n"
            "except FileNotFoundError: print(True)")
    out = subprocess.run([sys.executable, "-c", code, str(P.REPO)], cwd=tmp_path, capture_output=True, text=True, timeout=60)
    assert out.stdout.split() == ["True", "True"], out.stderr

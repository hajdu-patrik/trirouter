import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

DOCS = Path(__file__).resolve().parent.parent / "docs"


def test_404_page_is_not_indexed_and_works_at_any_depth():
    """Vercel serves 404.html for every missing path, so relative links would break below the root."""
    page = (DOCS / "404.html").read_text(encoding="utf-8")
    assert '<meta name="robots" content="noindex">' in page
    for ref in re.findall(r'(?:href|src)="([^"]+)"', page):
        assert ref.startswith(("/", "https://", "#")), ref


def test_page_assets_exist():
    for name in ("index.html", "404.html"):
        page = (DOCS / name).read_text(encoding="utf-8")
        for ref in re.findall(r'(?:href|src)="/?(assets/[^"?]+)', page):
            assert (DOCS / ref).is_file(), (name, ref)


def test_a_changed_asset_gets_a_new_address():
    """Browsers keep a `?v=` address for a year: v is the file's own hash, so an edit without a new v fails here."""
    for name in ("index.html", "404.html"):
        page = (DOCS / name).read_text(encoding="utf-8")
        for ref, version in re.findall(r'(?:href|src)="/?(assets/site\.[a-z]+)(?:\?v=([^"]*))?"', page):
            content = (DOCS / ref).read_bytes().replace(b"\r\n", b"\n")
            assert version == hashlib.sha256(content).hexdigest()[:8], (name, ref)


@pytest.mark.skipif(not (shutil.which("sh") and shutil.which("git")), reason="needs sh and git")
def test_vercel_builds_when_the_page_changed_since_the_last_deployment(tmp_path):
    """Several commits can arrive in one push: the page change need not be in the last one."""
    command = json.loads((DOCS / "vercel.json").read_text(encoding="utf-8"))["ignoreCommand"]

    def git(*args):
        return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.hooksPath=",
                               *args], cwd=tmp_path, check=True, capture_output=True, text=True).stdout.strip()

    def commit(path):
        (tmp_path / path).parent.mkdir(exist_ok=True)
        (tmp_path / path).write_text(str(len(shas)), encoding="utf-8")
        git("add", "-A")
        git("commit", "-qm", path)
        shas.append(git("rev-parse", "HEAD"))

    def builds(previous):
        env = {k: v for k, v in os.environ.items() if k != "VERCEL_GIT_PREVIOUS_SHA"}
        env.update({"VERCEL_GIT_PREVIOUS_SHA": previous} if previous else {})
        code = subprocess.run(["sh", "-c", command], cwd=tmp_path / "docs", env=env, capture_output=True).returncode
        assert code in (0, 1)  # Vercel: 0 skips the build, 1 builds; anything else fails the deployment
        return code == 1

    shas = []
    git("init", "-q")
    for path in ("docs/a", "docs/b", "code"):
        commit(path)
    assert builds(shas[0]) and not builds(shas[1])
    assert not builds(None)  # no earlier deployment known: the last commit decides
    assert builds("0" * 40)  # a commit the shallow clone does not have

import re
from pathlib import Path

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

"""The project page in real browsers, served with the headers of vercel.json so that its CSP applies here too. Needs
`pip install -e .[ui]` and `playwright install`; a browser that is not installed is skipped."""
import functools
import http.server
import json
import re
import threading
from pathlib import Path

import pytest

sync_api = pytest.importorskip("playwright.sync_api")

DOCS = Path(__file__).resolve().parent.parent / "docs"
HEADERS = next(rule["headers"] for rule in json.loads((DOCS / "vercel.json").read_text(encoding="utf-8"))["headers"]
               if rule["source"] == "/(.*)")


class Site(http.server.SimpleHTTPRequestHandler):
    """docs/ as Vercel serves it: its security headers on every answer, 404.html for a missing path."""

    def end_headers(self):
        for header in HEADERS:
            if header["key"] != "Strict-Transport-Security":  # plain http here
                self.send_header(header["key"], header["value"])
        super().end_headers()

    def send_error(self, code, message=None, explain=None):
        body = (DOCS / "404.html").read_bytes()
        self.send_response(code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture(scope="module")
def site():
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(Site, directory=str(DOCS)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module", params=["chromium", "firefox", "webkit"])
def browser(request):
    with sync_api.sync_playwright() as p:
        try:
            engine = getattr(p, request.param).launch()
        except sync_api.Error as exc:
            if "Executable doesn't exist" not in str(exc):
                raise
            pytest.skip(f"{request.param} is not installed")
        yield engine
        engine.close()


@pytest.fixture
def visit(browser, site):
    """visit(path, **context options) -> the loaded page. At the end nothing may have failed: no script error, no
    console error (a CSP violation is one), no missing file."""
    contexts, problems = [], []

    def open_page(path="/", **options):
        context = browser.new_context(base_url=site, **options)
        contexts.append(context)
        page = context.new_page()
        page.on("pageerror", lambda e: problems.append(str(e)))
        page.on("console", lambda m: problems.append(m.text) if m.type == "error" else None)
        page.on("response", lambda r: problems.append(f"{r.status} {r.url}") if r.status >= 400 else None)
        page.goto(path)
        return page
    open_page.problems = problems
    yield open_page
    for context in contexts:
        context.close()
    assert not problems


def test_every_link_inside_the_page_has_a_target_and_the_menu_scrolls_there(visit):
    page = visit()
    targets = page.eval_on_selector_all('a[href^="#"]', "links => links.map(a => a.getAttribute('href'))")
    assert targets and all(page.locator(target).count() == 1 for target in set(targets))
    page.get_by_role("navigation", name="Main").get_by_role("link", name="FAQ").click()
    sync_api.expect(page.locator("#faq h2")).to_be_in_viewport()


def test_install_tabs_work_with_the_mouse_and_the_arrow_keys(visit):
    page = visit()
    for name, panel in (("macOS", "#os-mac"), ("Linux", "#os-linux"), ("Windows", "#os-win")):
        page.get_by_role("tab", name=name).click()
        sync_api.expect(page.locator(panel)).to_be_visible()
        assert page.locator('[role="tabpanel"]:visible').count() == 1
    page.keyboard.press("ArrowLeft")  # from the first tab round to the last
    sync_api.expect(page.get_by_role("tab", name="Linux")).to_be_focused()
    sync_api.expect(page.get_by_role("tab", name="Linux")).to_have_attribute("aria-selected", "true")
    sync_api.expect(page.locator("#os-linux")).to_be_visible()


def test_the_copy_button_copies_the_whole_command(visit):
    page = visit()
    page.evaluate("Object.defineProperty(navigator, 'clipboard', {value: {writeText: async t => { window.copied = t; }}})")
    block = page.locator(".cmd:visible").first
    button = block.get_by_role("button", name="Copy")
    button.click()
    sync_api.expect(block.get_by_role("button", name="Copied")).to_be_visible()
    assert page.evaluate("window.copied") == block.locator("code").text_content()
    sync_api.expect(button).to_be_visible(timeout=4000)  # the label returns


def test_a_screenshot_opens_enlarged_and_closes_with_escape_and_with_the_button(visit):
    page = visit()
    viewer = page.locator("dialog.viewer")
    for shot in page.locator(".shot").all():
        shot.click()
        sync_api.expect(viewer).to_be_visible()
        assert viewer.locator("img").get_attribute("alt") == shot.locator("img").get_attribute("alt")
        page.wait_for_function("document.querySelector('dialog.viewer img').naturalWidth > 0")
        page.keyboard.press("Escape")
        sync_api.expect(viewer).to_be_hidden()
    page.locator(".shot").first.click()
    viewer.get_by_role("button", name="Close").click()
    sync_api.expect(viewer).to_be_hidden()


@pytest.mark.parametrize("path", ["/", "/404.html"])
@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_no_width_scrolls_sideways_and_every_picture_loads(visit, path, scheme):
    page = visit(path, color_scheme=scheme)
    for width in (320, 390, 768, 1024, 1440):
        page.set_viewport_size({"width": width, "height": 800})
        assert page.evaluate("document.documentElement.scrollWidth") <= width, width
        assert page.get_by_role("heading", level=1).is_visible()
    for picture in page.locator("img:visible").all():
        picture.scroll_into_view_if_needed()
        page.wait_for_function("img => img.complete && img.naturalWidth > 0", arg=picture.element_handle())


def test_the_page_is_readable_without_scripts(visit):
    page = visit(java_script_enabled=False)
    assert page.get_by_role("heading", level=1).is_visible() and page.locator("#os-win").is_visible()


def test_a_missing_address_gets_the_404_page_with_a_way_home(visit):
    page = visit("/no/such/page")
    assert "404" in page.get_by_role("main").inner_text()
    page.get_by_role("link", name=re.compile("Back to trirouter")).click()
    sync_api.expect(page.get_by_role("heading", level=1)).to_contain_text("right model")
    assert [p for p in visit.problems if not re.search(r"404|Failed to load resource", p)] == []
    visit.problems.clear()  # the 404 answer itself

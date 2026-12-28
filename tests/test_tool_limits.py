"""A tool that is switched off, not installed or out of quota is left out of the routing."""
import json
import time

import pytest

from test_security import _load_ask_cli
from trirouter import core, platforms

tool_unavailable = core.tool_unavailable  # the real one: conftest replaces it for every test
HARD_CODE = "Refactor the entire authentication module of the codebase to a hexagonal architecture"
NOW = time.mktime((2026, 12, 28, 15, 0, 0, 0, 0, -1))


@pytest.fixture
def tools(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "STATE_DIR", tmp_path)
    monkeypatch.setenv("TRIROUTER_HOME", str(tmp_path))
    monkeypatch.setattr(core, "tool_unavailable", tool_unavailable)
    monkeypatch.setattr(platforms, "find_exe", lambda name: f"/bin/{name}")
    return tmp_path


def test_the_cross_check_goes_only_to_a_tool_that_can_answer(tools, monkeypatch):
    assert core.route(HARD_CODE, "claude")[0]["verify"] == "codex"
    (tools / "config.json").write_text('{"disconnected": ["codex"]}', encoding="utf-8")
    d, text, _, _ = core.route(HARD_CODE, "claude")
    assert d["primary"] == "deep" and d["verify"] == "" and "codex" not in text.lower()
    (tools / "config.json").unlink()
    monkeypatch.setattr(platforms, "find_exe", lambda name: None)
    assert core.route(HARD_CODE, "claude")[0]["verify"] == ""


def test_a_used_up_quota_is_named_and_ends(tools):
    ask = _load_ask_cli()
    ask.note_limit("codex", time.time() + 600)
    d, text, _, _ = core.route(HARD_CODE, "claude")
    assert d["verify"] == "" and "codex left out: no quota left until" in text
    named = core.route("#codex " + HARD_CODE, "claude")[0]
    assert named["primary"] == "cli:codex"  # asked for by name
    assert core.route("go ahead", "claude", previous=named)[0]["primary"] == "cli:codex"
    ask.note_limit("codex", time.time() - 1)
    assert core.route(HARD_CODE, "claude")[0]["verify"] == "codex"
    ask.note_limit("codex", None)
    assert json.loads((tools / "state" / "cli_limits.json").read_text(encoding="utf-8")) == {}


def test_a_hand_over_to_an_unavailable_tool_stays_in_the_session(tools, monkeypatch):
    monkeypatch.setattr(platforms, "find_exe", lambda name: None)
    d = {"primary": "cli:antigravity", "verify": "", "task": "study"}
    core.drop_unavailable_tools(d, {"cloud_replace": {"cli:antigravity": "main"}})
    assert d["primary"] == "main" and "notes" not in d


@pytest.mark.parametrize("message,end", [
    ("You've hit your usage limit. Upgrade or try again at Jan 22nd, 2027 10:00 AM.", (2027, 1, 22, 10, 0)),
    ("You've hit your usage limit, try again at 4:05 PM.", (2026, 12, 28, 16, 5)),
    ("You've hit your usage limit, try again at 12:30 AM.", (2026, 12, 29, 0, 30)),
    ("usage limit reached; try again in 2 days 3 hours 5 minutes", (2026, 12, 30, 18, 5)),
    ("Error 429: Too Many Requests", (2026, 12, 28, 16, 0)),
    ("ERROR: usage limit reached, try again at 9 PM", (2026, 12, 28, 21, 0)),
    ("ERROR: quota exceeded, try again in 1 week", (2027, 1, 4, 15, 0)),
    ("ERROR: Rate limit reached. Please try again in 386ms.", None),
    ("stream disconnected before completion", None),
    ("The new middleware adds a rate limit of 5/min to the login API.", None),
])
def test_the_end_of_a_limit_is_read_from_the_message(message, end):
    assert _load_ask_cli().limit_end(message, NOW) == (time.mktime((*end, 0, 0, 0, -1)) if end else None)


def test_cli_bridge_reports_a_used_up_quota(tools, monkeypatch, capsysbinary):
    ask = _load_ask_cli()
    (tools / "tmp").mkdir()
    prompt = tools / "tmp" / "p.txt"
    monkeypatch.setattr(ask, "find", lambda exe: f"/bin/{exe}")
    monkeypatch.setattr("sys.argv", ["ask_cli.py", "codex", "--prompt-file", str(prompt)])
    for answer, code in (((1, b"", b"ERROR: You've hit your usage limit, try again in 5 hours"), 4), ((0, b"about rate limits", b""), 0),
                         ((1, b"ERROR: the rate limit is 5", b"ERROR: stream disconnected"), 1)):
        prompt.write_text("review this", encoding="utf-8")
        monkeypatch.setattr(ask, "run_cli", lambda *a, answer=answer: answer)
        assert ask.main() == code
        assert bool(tool_unavailable("codex")) == (code == 4)
    assert b"no codex quota left until" in capsysbinary.readouterr().err

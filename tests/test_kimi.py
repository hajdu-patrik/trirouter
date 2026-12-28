"""Kimi Code: its hook payloads, and the hooks and MCP entry in its config.toml / mcp.json."""
import json

import pytest

from hook_helpers import hook_json
from trirouter import hooks, integrations as I, platforms as P, remote

OWN = '''# my settings
default_model = "k3"

[thinking]
effort = "high"

# my own hook
[[hooks]]
event = "Stop"
command = "notify-send done"
'''


@pytest.fixture
def config(tmp_path, monkeypatch):
    path = tmp_path / "kimi" / "config.toml"
    path.parent.mkdir()
    monkeypatch.setitem(P.PATHS, "kimi_config", path)
    monkeypatch.setitem(P.PATHS, "kimi_mcp", path.with_name("mcp.json"))
    return path


def install(**kwargs):
    return I.install(["kimi"], apply=True, launcher=False, quiet=True, **kwargs)


def test_setup_adds_the_hooks_and_the_mcp_server_and_keeps_the_rest(config):
    config.write_text(OWN, encoding="utf-8")
    assert install().failed == 0
    text = config.read_text(encoding="utf-8")
    assert text.startswith(OWN) and [event for event, _ in I.kimi_router_hooks(config)] == list(I.KIMI_EVENTS)
    assert I.MCP_NAME in json.loads(P.PATHS["kimi_mcp"].read_text(encoding="utf-8"))["mcpServers"]
    assert config.with_name("config.toml.bak").read_text(encoding="utf-8") == OWN
    assert I.has_router_hooks(config)


def test_the_written_config_is_valid_toml(config):
    tomllib = pytest.importorskip("tomllib")
    config.write_text(OWN, encoding="utf-8")
    install()
    parsed = tomllib.loads(config.read_text(encoding="utf-8"))
    assert parsed["default_model"] == "k3" and parsed["hooks"][0] == {"event": "Stop", "command": "notify-send done"}
    # the schema of Kimi Code is strict: one unknown key and it refuses the whole file
    assert all(set(hook) == {"event", "command", "timeout"} for hook in parsed["hooks"][1:])
    assert [h["command"] for h in parsed["hooks"][1:]] == [I.hook_cmd("kimi", e) for e in I.KIMI_EVENTS]


def test_a_second_setup_changes_nothing_and_uninstall_restores_the_file(config):
    config.write_text(OWN, encoding="utf-8")
    install()
    assert install().changes == 0
    install(uninstall=True)
    assert config.read_text(encoding="utf-8") == OWN and not I.has_router_hooks(config)


def test_a_comment_after_the_routers_hooks_survives(config):
    install()
    config.write_text(config.read_text(encoding="utf-8") + "\n" + OWN[OWN.index("# my own"):], encoding="utf-8")
    install(uninstall=True)
    assert config.read_text(encoding="utf-8") == OWN[OWN.index("# my own"):]


def test_setup_without_a_config_creates_one_and_uninstall_creates_none(config):
    install(uninstall=True)
    assert not config.exists()
    install()
    assert config.read_text(encoding="utf-8").startswith("[[hooks]]")


def test_a_config_kimi_rewrote_itself_is_still_up_to_date(config):
    """Kimi Code saves a setting by writing the whole file anew: comments gone, tables in its own order."""
    install()
    blocks = [f"[[hooks]]\nevent = {json.dumps(e)}\ncommand = {json.dumps(I.hook_cmd('kimi', e))}\ntimeout = 10\n"
              for e in I.KIMI_EVENTS]
    config.write_text("default_model = \"k3\"\n\n" + "\n".join(blocks) + "\n[thinking]\neffort = \"max\"\n", encoding="utf-8")
    assert install().changes == 0


def test_a_moved_python_replaces_the_old_hooks(config, monkeypatch):
    config.write_text(OWN, encoding="utf-8")
    install()
    monkeypatch.setattr(P, "python_cmd", lambda *a, **k: "/new/python3")
    install()
    found = I.kimi_router_hooks(config)
    assert len(found) == len(I.KIMI_EVENTS) and all(command.startswith("/new/python3 ") for _, command in found)
    assert "notify-send done" in config.read_text(encoding="utf-8")


@pytest.mark.parametrize("content", [b'hooks = [{ event = "Stop", command = "x" }]\n', b"\xff\xfe broken"])
def test_a_config_that_cannot_be_edited_safely_is_left_alone(config, content, capsys):
    config.write_bytes(content)
    assert install().failed == 1
    assert config.read_bytes() == content and "[FAIL]" in capsys.readouterr().out


def test_a_foreign_hook_table_never_breaks_the_reader(config):
    config.write_text("[[hooks]]\nevent = \"Stop\"\ncommand = \"\\U0001F600 x\"\n[[hooks]]\nevent = 'Stop'\n", encoding="utf-8")
    assert I.kimi_router_hooks(config) == []
    install()
    assert "\\U0001F600" in config.read_text(encoding="utf-8")


def ask(monkeypatch, capsys, event, payload):
    out = hook_json(monkeypatch, capsys, "kimi", event, {"session_id": "k", "cwd": "/w", **payload})
    return ((out or {}).get("hookSpecificOutput") or {}).get("additionalContext", "")


def test_a_prompt_of_content_parts_is_routed(hook_state, monkeypatch, capsys):
    prompt = [{"type": "text", "text": "fix the login bug"}, {"type": "image_url", "image_url": {"url": "x"}}, "odd",
              {"type": "text", "text": "in src/auth.py"}, {"type": "text", "text": None}]
    text = ask(monkeypatch, capsys, "UserPromptSubmit", {"prompt": prompt})
    assert "vendor=kimi effort=high" in text and "claude" not in text
    assert "fix the login bug\\nin src/auth.py" in hooks.LOG_FILE.read_text(encoding="utf-8")


@pytest.mark.parametrize("prompt", [[], [{"type": "image_url"}], [None], {"text": "x"}])
def test_a_prompt_without_text_is_ignored(hook_state, monkeypatch, capsys, prompt):
    assert ask(monkeypatch, capsys, "UserPromptSubmit", {"prompt": prompt}) == ""


@pytest.mark.parametrize("end", ["Stop", "Interrupt"])
def test_a_finished_or_cancelled_turn_leaves_the_queue(hook_state, monkeypatch, capsys, end):
    long_work = [{"type": "text", "text": "Refactor the whole backend to a hexagonal architecture"}]
    ask(monkeypatch, capsys, "UserPromptSubmit", {"prompt": long_work})
    assert "CONCURRENCY:" in ask(monkeypatch, capsys, "UserPromptSubmit", {"prompt": long_work, "session_id": "other"})
    for session_id in ("k", "other"):
        ask(monkeypatch, capsys, end, {"session_id": session_id})
    assert "CONCURRENCY:" not in ask(monkeypatch, capsys, "UserPromptSubmit", {"prompt": long_work})


def test_kimi_has_no_worker_agents_and_no_remote_service(monkeypatch):
    from trirouter import discovery, hub
    monkeypatch.setattr(hub, "PROVIDERS", ("kimi",))
    assert hub.planned_agents() == [] and "kimi" not in discovery.ALL
    assert remote.setup("Box", ["kimi"], apply=False) == []

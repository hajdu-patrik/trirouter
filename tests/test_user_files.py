"""What the installer finds in the user's own files and folders and must not break: unusual but valid configs, links and
roles the user made, folders that cannot be written."""
import json

import pytest

from skillscan_helpers import make_skill
from trirouter import cli, cliparse, completion, hub, integrations as I, platforms as P, remote, secret


def codex_mcp(path, uninstall=False):
    w = I.Writer(apply=True, quiet=True)
    I.codex_mcp(path, w, uninstall=uninstall)
    return w.changes


def toml(path):
    return pytest.importorskip("tomllib").loads(path.read_text(encoding="utf-8"))


@pytest.mark.parametrize("header", ["[mcp_servers.trirouter]", "[mcp_servers.trirouter] # mine", '[mcp_servers."trirouter"]',
                                    "  [ mcp_servers . 'trirouter' ]"])
def test_every_spelling_of_our_codex_table_is_replaced_not_doubled(tmp_path, header):
    path = tmp_path / "config.toml"
    path.write_text(f"{header}\ncommand = 'old'\nargs = [\n  'a',\n]\nenabled = false\nstartup_timeout_sec = 30\n\n"
                    "[mcp_servers.trirouter.tools.route_prompt]\napproval_mode = 'approve'\n\n[other]\nx = 1\n", encoding="utf-8")
    assert codex_mcp(path) == 1 and codex_mcp(path) == 0
    ours = toml(path)["mcp_servers"]["trirouter"]
    assert ours["command"] != "old" and len(ours["args"]) == 1 and ours["args"] != ["a"]
    assert (ours["enabled"], ours["startup_timeout_sec"]) == (False, 30)  # the user's own settings
    assert ours["tools"] == {"route_prompt": {"approval_mode": "approve"}} and toml(path)["other"] == {"x": 1}
    codex_mcp(path, uninstall=True)
    assert toml(path) == {"other": {"x": 1}}  # no half server is left, which Codex would refuse


def test_everything_the_user_set_in_our_codex_table_is_read_as_toml(tmp_path, capsys):
    path = tmp_path / "config.toml"
    path.write_text("[mcp_servers.other]\ncommand = 'o'\n\n[mcp_servers.trirouter]\ncommand = 'old'\nargs = [\n  # the shim ]\n"
                    "  '--a=b',\n]\nenv.FOO = 'bar'\n# slow disk\nstartup_timeout_sec = 30\n\n# about x\n[x]\ny = 1\n", encoding="utf-8")
    assert codex_mcp(path) == 1 and codex_mcp(path) == 0
    ours = toml(path)["mcp_servers"]["trirouter"]
    assert ours["env"] == {"FOO": "bar"} and ours["startup_timeout_sec"] == 30 and len(ours["args"]) == 1
    assert "# slow disk" in path.read_text(encoding="utf-8")
    capsys.readouterr()
    codex_mcp(path, uninstall=True)
    assert toml(path) == {"mcp_servers": {"other": {"command": "o"}}, "x": {"y": 1}}
    text = path.read_text(encoding="utf-8")
    assert "# about x\n[x]" in text and "slow disk" not in text
    assert "startup_timeout_sec = 30" in capsys.readouterr().out  # what goes is said


def test_a_commented_out_table_is_text(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("#[mcp_servers.trirouter]\n#command = 'old'\nmodel = 'x'\n", encoding="utf-8")
    codex_mcp(path)
    assert "#[mcp_servers.trirouter]\n#command = 'old'\n" in path.read_text(encoding="utf-8")
    assert toml(path)["model"] == "x" and "command" in toml(path)["mcp_servers"]["trirouter"]


def test_a_server_written_inline_is_refused_not_defined_twice(tmp_path):
    pytest.importorskip("tomllib")
    path = tmp_path / "config.toml"
    path.write_text(text := "[mcp_servers]\ntrirouter = { command = 'x' }\n", encoding="utf-8")
    with pytest.raises(I.BadConfig):
        codex_mcp(path)
    assert path.read_text(encoding="utf-8") == text


def test_windows_line_ends_stay(tmp_path):
    path = tmp_path / "config.toml"
    path.write_bytes(b"model = 'x'\r\n\r\n[a]\r\nb = 1\r\n")
    codex_mcp(path)
    raw = path.read_bytes()
    assert raw.count(b"\n") == raw.count(b"\r\n") > 4
    path.write_bytes(b"model = 'x'\n")
    codex_mcp(path)
    assert b"\r" not in path.read_bytes()  # on Windows too


def test_antigravity_hooks_of_the_user_under_our_name_stay(tmp_path):
    path = tmp_path / "hooks.json"
    mine = {"type": "command", "command": "my-log"}
    path.write_text(json.dumps({"router": {"Stop": [mine], "PreToolUse": [mine]}}), encoding="utf-8")
    I.antigravity_hooks(path, I.Writer(True))
    router = json.loads(path.read_text(encoding="utf-8"))["router"]
    assert router["Stop"][0] == mine and len(router["Stop"]) == 2 and router["PreToolUse"] == [mine]
    I.antigravity_hooks(path, I.Writer(True), uninstall=True)
    assert json.loads(path.read_text(encoding="utf-8")) == {"router": {"Stop": [mine], "PreToolUse": [mine]}}


@pytest.mark.parametrize("hooks", [[], "x", {"Stop": {}}, {"Stop": "x"}])
def test_settings_of_another_shape_are_reported_and_left_alone(tmp_path, home_paths, capsys, hooks):
    path = home_paths(tmp_path)["claude_settings"]
    P.atomic_write(path, text := json.dumps({"hooks": hooks}))
    w = I.install(("claude", "codex"), apply=True, launcher=False, mcp=False)
    assert w.failed == 1 and "[FAIL]" in capsys.readouterr().out and path.read_text(encoding="utf-8") == text
    assert I.has_router_hooks(P.PATHS["codex_hooks"])  # the other tool is still connected
    assert not I.has_router_hooks(path)


def test_odd_but_harmless_settings_survive(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"hooks": {"Stop": [null, {"hooks": null}, "x"], "Other": null}, "note": "\\ud83d"}', encoding="utf-8")
    I.claude_codex_hooks(path, "codex", I.Writer(True))
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["hooks"]["Stop"][:3] == [None, {"hooks": None}, "x"] and len(data["hooks"]["Stop"]) == 4
    assert data["note"] == "\ud83d" and I.has_router_hooks(path)


def test_uninstall_leaves_a_file_without_our_server_as_it_is(tmp_path):
    path = tmp_path / "mcp.json"
    path.write_text('{"theme":"dark"}', encoding="utf-8")
    I.json_mcp(path, "x", I.Writer(True), uninstall=True)
    assert path.read_text(encoding="utf-8") == '{"theme":"dark"}' and not path.with_name("mcp.json.bak").exists()


def test_a_kimi_key_named_hooks_in_a_table_is_no_hook_list(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text("[experimental]\nhooks = true\n", encoding="utf-8")
    I.kimi_hooks(path, I.Writer(True))
    assert len(I.kimi_router_hooks(path)) == len(I.KIMI_EVENTS)
    path.write_text("hooks = []\n", encoding="utf-8")
    I.kimi_hooks(path, w := I.Writer(True), uninstall=True)  # nothing of ours: nothing to refuse
    assert not w.changes


# -- skill links


def test_a_tool_folder_that_is_the_hub_or_another_tools_folder_keeps_its_links(machine, monkeypatch):
    make_skill(machine / ".skills", "mine")
    P.link_dir(machine / "legacy", machine / "claude")
    hub.cmd_link()
    assert P.is_link(machine / "claude" / "mine")
    hub.cmd_link()
    assert P.is_link(machine / "claude" / "mine")
    monkeypatch.setattr(hub, "CLAUDE_SKILLS", machine / "claude-is-hub")
    P.link_dir(machine / "claude-is-hub", machine / ".skills")
    monkeypatch.setattr(hub, "LINK", {"catalog_only": ("gke-*",)})
    before = sorted(p.name for p in (machine / ".skills").iterdir())
    hub.cmd_link()
    assert sorted(p.name for p in (machine / ".skills").iterdir()) == before


def test_a_link_of_the_users_into_the_hub_stays(machine):
    make_skill(machine / ".skills", "mine")
    P.link_dir(machine / "claude" / "my-alias", machine / ".skills" / "mine")
    hub.cmd_link()
    assert (machine / "claude" / "my-alias" / "SKILL.md").is_file() and P.is_link(machine / "claude" / "mine")


def test_the_link_to_a_skill_that_is_no_longer_shipped_goes(machine, capsys):
    old = make_skill(machine / "repo-skills", "retired")
    hub.cmd_link()
    assert P.is_link(machine / "claude" / "retired")
    (old / "SKILL.md").unlink()
    old.rmdir()
    hub.cmd_link()
    assert not any(P.is_link(machine / d / "retired") for d in (".skills", "claude", "codex"))
    capsys.readouterr()
    hub.cmd_doctor(brief=True)
    assert "FAIL" not in capsys.readouterr().out


def test_a_skill_that_cannot_be_linked_back_is_not_moved(machine, monkeypatch, capsys):
    monkeypatch.setattr(hub, "MIGRATE_SOURCES", {"claude": [machine / "claude"]})
    make_skill(machine / "claude", "stuck")

    def refuse(link, target):
        raise OSError("no links here")
    monkeypatch.setattr(P, "link_dir", refuse)
    hub.FAILED.clear()
    hub.cmd_migrate()
    assert (machine / "claude" / "stuck" / "SKILL.md").is_file() and not (machine / ".skills" / "stuck").exists()
    assert len(hub.FAILED) == 1 and "[FAIL]" in capsys.readouterr().out


@pytest.mark.parametrize("content,failed", [
    (b'\xef\xbb\xbf{"entries": [{"path": "/not/mounted/now"}, "odd"]}\r\n', 0), (b'{"entries": null}\n', 0), (b'{"entries": {"a": 1}}', 1), (b"[1", 1)])
def test_antigravitys_skill_list_keeps_the_users_entries(tmp_path, monkeypatch, content, failed):
    path = tmp_path / "skills.json"
    path.write_bytes(content)
    monkeypatch.setattr(hub, "AGY_SKILLS_JSON", path)
    monkeypatch.setattr(hub, "APPLY", True)
    hub.FAILED.clear()
    hub._register_hub_with_antigravity()
    assert len(hub.FAILED) == failed
    if failed:
        assert path.read_bytes() == content
        return
    assert b"\r" not in path.read_bytes().replace(b"\r\n", b"") and (b"\r\n" in path.read_bytes()) == (b"\r\n" in content)
    entries = json.loads(path.read_text(encoding="utf-8"))["entries"]
    assert len(entries) == (4 if b"odd" in content else 2) and (b"odd" not in content or entries[:2] == [{"path": "/not/mounted/now"}, "odd"])


# -- agents and uninstall


@pytest.fixture
def agents(tmp_path, monkeypatch):
    for name in ("CLAUDE_AGENTS", "CODEX_AGENTS", "AGY_AGENTS"):
        monkeypatch.setattr(hub, name, tmp_path / name.lower())
        (tmp_path / name.lower()).mkdir()
    monkeypatch.setattr(hub, "CODEX_CONFIG", tmp_path / "config.toml")
    monkeypatch.setattr(hub, "APPLY", True)
    monkeypatch.setattr(hub, "PROVIDERS", P.PROVIDER_NAMES)
    return tmp_path


def test_a_role_of_the_user_inside_our_codex_block_stays(agents):
    cfg = agents / "config.toml"
    hub.cmd_agents()
    (agents / "codex_agents" / "mine.toml").write_text('model = "x"\n', encoding="utf-8")
    mine = f"[agents.mine]\nconfig_file = {json.dumps((agents / 'codex_agents' / 'mine.toml').as_posix())}\n[agents.plain]\ndescription = 'd'\n"
    gone = f"[agents.old-role]\nconfig_file = {json.dumps((agents / 'codex_agents' / 'old-role.toml').as_posix())}\n"
    cfg.write_text(cfg.read_text(encoding="utf-8").replace(hub.TOML_END, mine + gone + hub.TOML_END), encoding="utf-8")
    hub.cmd_agents()
    text = cfg.read_text(encoding="utf-8")
    assert "[agents.mine]" in text and "[agents.plain]" in text and "old-role" not in text
    hub.cmd_agents()
    assert cfg.read_text(encoding="utf-8") == text


@pytest.mark.parametrize("moved", [True, False])
def test_uninstall_and_setup_never_define_a_role_twice(agents, moved):
    """A config.toml from another home folder, and a generated role whose mark the user removed."""
    cfg = agents / "config.toml"
    hub.cmd_agents()
    text = cfg.read_text(encoding="utf-8")
    role = next((agents / "codex_agents").glob("*.toml"))
    if moved:
        cfg.write_text(text.replace(agents.as_posix(), "/home/before").replace(role.stem, "retired-role"), encoding="utf-8")
    else:
        role.write_text('model = "mine"\n', encoding="utf-8")
    hub.remove_agents()
    assert "[agents." not in cfg.read_text(encoding="utf-8")
    cfg.write_text(f"[agents.{role.stem}]\ndescription = 'mine'\n", encoding="utf-8")
    hub.cmd_agents()
    hub.cmd_agents()
    assert "mine" in toml(cfg)["agents"][role.stem]["description"] and len(toml(cfg)["agents"]) > 5


def test_a_codex_config_that_is_not_utf8_is_reported(agents, capsys):
    (agents / "config.toml").write_bytes(b'x = "\xe9"\n')
    (agents / "agy_agents" / "old").mkdir()
    (agents / "agy_agents" / "old" / "agent.md").write_text(hub.GEN_MARK, encoding="utf-8")
    hub.FAILED.clear()
    hub.remove_agents()
    hub.cmd_agents()
    assert len(hub.FAILED) == 2 and "[FAIL]" in capsys.readouterr().out
    assert (agents / "config.toml").read_bytes() == b'x = "\xe9"\n' and not (agents / "agy_agents" / "old").exists()


def test_uninstall_removes_the_generated_agents_only(agents):
    (agents / "config.toml").write_text('model = "x"\n', encoding="utf-8")
    hub.cmd_agents()
    mine = [agents / "claude_agents" / "mine.md", agents / "codex_agents" / "mine.toml"]
    for path in mine:
        path.write_text("hand-written", encoding="utf-8")
    assert len(list((agents / "claude_agents").iterdir())) > 1 and any((agents / "agy_agents").iterdir())
    hub.remove_agents()
    assert sorted(p for d in ("claude_agents", "codex_agents", "agy_agents") for p in (agents / d).iterdir()) == sorted(mine)
    assert (agents / "config.toml").read_text(encoding="utf-8").strip() == 'model = "x"'


def test_uninstall_stops_the_daemon_and_forgets_its_transport(tmp_path, monkeypatch, agents, capsys):
    from trirouter import daemon
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"hooks": {"transport": "http"}, "remote_name": "box"}), encoding="utf-8")
    monkeypatch.setattr(cli, "CONFIG", config)
    monkeypatch.setattr(cli.integrations, "install", lambda *a, **k: I.Writer(True))
    monkeypatch.setattr(cli.completion, "remove", lambda **_: 0)
    monkeypatch.setattr(remote, "remove", lambda *a: [])
    stopped = []
    monkeypatch.setattr(daemon, "stop", lambda: stopped.append(1) or True)
    cli.configure(cliparse.resolve(["uninstall", "-n"], "trirouter", False))
    assert cli.run_uninstall() == 0 and not stopped
    cli.configure(cliparse.resolve(["uninstall"], "trirouter", False))
    assert cli.run_uninstall() == 0 and stopped == [1]
    assert json.loads(config.read_text(encoding="utf-8")) == {"hooks": {}, "remote_name": "box"}


# -- the rest


def test_macos_uses_the_login_profile_that_is_there(monkeypatch, tmp_path):
    monkeypatch.setattr(P, "HOME", tmp_path)
    monkeypatch.setattr(P, "IS_MAC", True)
    (tmp_path / ".profile").write_text("export A=1\n", encoding="utf-8")
    completion.install(["bash"], say=lambda _m: None)
    assert not (tmp_path / ".bash_profile").exists()  # it would hide ~/.profile
    assert completion.BEGIN in (tmp_path / ".profile").read_text(encoding="utf-8")
    (tmp_path / ".bash_profile").write_text("", encoding="utf-8")  # made later: the block is still found
    completion.remove(say=lambda _m: None)
    assert (tmp_path / ".profile").read_text(encoding="utf-8").strip() == "export A=1"


def test_a_remote_folder_added_again_in_another_case_leaves_no_server(monkeypatch, tmp_path):
    removed = []
    monkeypatch.setattr(remote, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(remote, "_remove_claude_key", removed.append)
    remote.save_folder("Web", tmp_path)
    remote.save_folder("Web", tmp_path)
    assert removed == []
    remote.save_folder("web", tmp_path)
    assert removed == ["Web"] and [f["name"] for f in remote.folders_saved()] == ["web"]


def test_a_preview_names_an_unknown_remote_folder_too(monkeypatch, tmp_path):
    monkeypatch.setattr(remote, "CONFIG", tmp_path / "config.json")
    monkeypatch.setattr(cli, "DRY", True)
    assert not cli.drop_remote_folder("nosuch")
    remote.save_folder("web", tmp_path)
    assert cli.drop_remote_folder("WEB") and remote.folders_saved()


def test_a_config_with_a_byte_order_mark_is_not_corrupt(tmp_path):
    path = tmp_path / "config.json"
    path.write_bytes(b'\xef\xbb\xbf{"jev_token": "secret"}')
    secret.write_config(path, {"a": 1})
    assert [p.name for p in tmp_path.iterdir() if not p.name.startswith(".")] == ["config.json"]


def test_skills_leave_a_switched_off_tool_alone(monkeypatch):
    monkeypatch.setattr(P, "detect", lambda deep=True: {p: {"installed": True} for p in P.PROVIDER_NAMES})
    monkeypatch.setattr(cli, "load_config", lambda: {"disconnected": ["codex"]})
    monkeypatch.setattr(cli, "link_hub", lambda: None)
    monkeypatch.setattr(cli, "scan_settings", lambda *a, **k: None)
    monkeypatch.setattr(cli, "FLAGS", {})
    monkeypatch.setattr(hub, "PROVIDERS", ())
    cli.run_skills()
    assert "codex" not in hub.PROVIDERS and "claude" in hub.PROVIDERS


def test_a_purge_that_could_not_delete_says_so(monkeypatch, capsys):
    monkeypatch.setattr(cli, "FLAGS", {"--all": True})
    monkeypatch.setattr(cli, "DRY", False)
    monkeypatch.setattr(cli, "YES", True)
    monkeypatch.setattr(cli, "scan_settings", lambda *a, **k: None)
    monkeypatch.setitem(hub.SCAN, "quarantine_days", 3)
    monkeypatch.setattr(cli.skillscan, "entries", lambda **_: [{"name": "a"}, {"name": "b"}])
    monkeypatch.setattr(cli.skillscan, "purge_expired", lambda **_: ["a"])
    assert cli.quarantine_purge({}) == 1 and "1 of 2" in capsys.readouterr().out


def test_a_file_that_cannot_be_written_does_not_stop_the_other_tools(tmp_path, home_paths, monkeypatch, capsys):
    paths, write = home_paths(tmp_path), P.write_backed_up

    def locked(path, *args, **kwargs):
        if path == paths["codex_hooks"]:
            raise PermissionError(13, "in use", str(path))
        write(path, *args, **kwargs)
    monkeypatch.setattr(P, "write_backed_up", locked)
    w = I.install(("codex", "antigravity"), apply=True, launcher=False, mcp=False)
    assert w.failed == 1 and I.has_router_hooks(paths["agy_hooks"]) and "[FAIL]" in capsys.readouterr().out

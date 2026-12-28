"""`doctor`'s hook and MCP sections against scratch config files, and the shared config.json reader."""
import datetime
import json
import re

import pytest

from trirouter import doctor, integrations, platforms as P


@pytest.fixture
def machine(tmp_path, monkeypatch):
    paths = {key: tmp_path / f"{key}.json" for key in ("claude_settings", "codex_hooks", "agy_hooks", "agy_mcp")}
    paths["codex_config"] = tmp_path / "config.toml"
    for key, path in paths.items():
        monkeypatch.setitem(P.PATHS, key, path)
    monkeypatch.setattr(P, "claude_desktop_config", lambda: tmp_path / "desktop.json")
    monkeypatch.setattr(doctor, "report_transport", lambda: None)
    monkeypatch.setattr(P, "find_exe", lambda exe: f"/bin/{exe}")
    return paths


def hooks(provider, events):
    return {"hooks": {e: [{"hooks": [{"type": "command", "command": integrations.hook_cmd(provider, e)}]}] for e in events}}


def test_hooks_report_names_what_is_missing(machine, capsys):
    events = integrations.HOOK_EVENTS["claude"]
    machine["claude_settings"].write_text(json.dumps(hooks("claude", events[:-1])), encoding="utf-8")
    machine["codex_hooks"].write_text(json.dumps(hooks("codex", ("UserPromptSubmit", "Stop"))), encoding="utf-8")
    doctor.report_hooks()
    out = capsys.readouterr().out
    assert f"[!!]  Claude prompt/stop/session hooks   missing {events[-1]}" in out
    assert "[OK]  Codex UserPromptSubmit + Stop" in out and "[!!]  Antigravity PreInvocation + Stop" in out


def test_mcp_report_finds_each_tools_entry(machine, tmp_path, capsys):
    entry = {"mcpServers": {integrations.MCP_NAME: {"command": "python"}}}
    (tmp_path / "desktop.json").write_text(json.dumps(entry), encoding="utf-8")
    machine["codex_config"].write_text(f"[mcp_servers.{integrations.MCP_NAME}]\ncommand = \"python\"\n", encoding="utf-8")
    doctor.report_mcp()
    out = capsys.readouterr().out
    assert "[OK]  Claude desktop (Chat/Cowork)" in out and "[OK]  Codex" in out and "[!!]  Antigravity" in out


def test_read_config_accepts_a_bom_and_never_raises(tmp_path):
    path = tmp_path / "config.json"
    assert P.read_config(path) == {}
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"remote_name": "Box"}).encode())
    assert P.read_config(path) == {"remote_name": "Box"}
    path.write_text("[1, 2]", encoding="utf-8")
    assert P.read_config(path) == {}
    path.write_text("{broken", encoding="utf-8")
    assert P.read_config(path) == {}


def write_logs(tmp_path, monkeypatch, **files):
    logs = tmp_path / "logs"
    logs.mkdir()
    for name, text in files.items():
        (logs / f"{name}.jsonl").write_text(text, encoding="utf-8")
    monkeypatch.setattr(doctor, "STATE", tmp_path)


def test_jsonl_readers_skip_torn_lines_and_unreadable_files(tmp_path):
    good = json.dumps({"ts": "2026-10-03T10:00:00", "session": "s", "agent_type": "a"})
    log = tmp_path / "subagents.jsonl"
    log.write_text("\n".join([good, 'iples"}', "", '{"ts": "2026-10-16T10:36:50", "provi', "[1]", good]) + "\n", encoding="utf-8")
    assert [r["agent_type"] for r in doctor._jsonl(log, 100)] == ["a", "a"]
    assert doctor._jsonl(tmp_path / "missing.jsonl", 100) == []
    assert doctor._jsonl(tmp_path, 100) == []   # a folder cannot be read as a file: OSError


def test_activity_report_survives_torn_subagent_and_guard_lines(tmp_path, monkeypatch, capsys):
    routed = {"ts": "2026-10-20T10:00:00", "provider": "claude", "session": "s", "prompt_id": "p",
              "target_agent": "opus-worker-high", "session_model": "opus"}
    started = {"ts": "2026-10-20T10:00:05", "session": "s", "prompt_id": "p", "agent_type": "opus-worker-high"}
    torn = ['{"ts": "2026-10-20T10:01:00", "provider": "claude", "session": "s", "prompt_id": "', 'iples"}', ""]
    write_logs(tmp_path, monkeypatch, routing=json.dumps(routed) + "\n" + "\n".join(torn),
               subagents="\n".join([json.dumps(started), *torn, json.dumps(started)]) + "\n",
               guard="\n".join([*torn, '{"ts": "2026-10-20T1']))
    doctor.report_activity()
    out = capsys.readouterr().out
    assert "Delegation compliance" in out and "1/1 turns used the advised worker" in out
    assert "Agent guard" in out and "Claude session model" in out


def share_rows(now, opus, other, days_ago=1):
    ts = (now - datetime.timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%S")
    return [{"ts": ts, "provider": "claude", "session_model": "claude-opus-5-5" if i % 2 else "opus"}
            for i in range(opus)] + [{"ts": ts, "provider": "claude", "session_model": "sonnet"} for _ in range(other)]


NOW = datetime.datetime(2026, 11, 27, 12, 0, 0)


def test_session_model_share_counts_recent_claude_prompts_on_opus_or_fable():
    rows = share_rows(NOW, 3, 1) + share_rows(NOW, 5, 0, days_ago=9)         # older than the window: left out
    rows += [{"ts": "2026-11-26T10:00:00", "provider": "claude", "session_model": "fable"},
             {"ts": "2026-11-26T10:00:00", "provider": "claude"},                 # no session model: not counted
             {"ts": "2026-11-26T10:00:00", "provider": "codex", "session_model": "opus"}]
    assert doctor.session_model_share(rows, now=NOW) == (4, 5)
    assert doctor.session_model_share([], now=NOW) == (0, 0)


def log_text(rows):
    return "\n".join(map(json.dumps, rows)) + "\n"


def test_session_model_line_hints_the_cheaper_main_model_above_half(tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(doctor.P.PATHS, "claude_settings", tmp_path / "settings.json")  # no default model set
    write_logs(tmp_path, monkeypatch, routing=log_text(share_rows(NOW, 6, 4)))
    doctor.report_session_model(NOW)
    out = capsys.readouterr().out
    assert "[!!]  Claude session model" in out and "6/10 Claude prompts (60%)" in out and "models --main=sonnet" in out


def test_session_model_line_is_a_plain_fact_at_or_below_half(tmp_path, monkeypatch, capsys):
    write_logs(tmp_path, monkeypatch, routing=log_text(share_rows(NOW, 5, 5)))
    doctor.report_session_model(NOW)
    out = capsys.readouterr().out
    assert "[OK]  Claude session model" in out and "5/10 Claude prompts (50%)" in out and "--main" not in out
    (tmp_path / "logs" / "routing.jsonl").write_text("", encoding="utf-8")
    doctor.report_session_model(NOW)
    assert "no Claude prompt logged" in capsys.readouterr().out


def test_session_model_line_says_the_sessions_were_switched_by_hand_when_sonnet_is_the_default(tmp_path, monkeypatch,
                                                                                               capsys):
    settings = tmp_path / "settings.json"
    settings.write_text('{"model": "sonnet"}', encoding="utf-8")
    monkeypatch.setitem(doctor.P.PATHS, "claude_settings", settings)
    write_logs(tmp_path, monkeypatch, routing=log_text(share_rows(NOW, 6, 4)))
    doctor.report_session_model(NOW)
    out = capsys.readouterr().out
    assert "already start on sonnet" in out and "switched by hand" in out and "--main" not in out


def test_empty_sections_and_a_foreign_encoding_are_reported_not_fatal(machine, capsys):
    machine["claude_settings"].write_text('{"hooks": null}', encoding="utf-8")
    machine["codex_hooks"].write_text('{"hooks": {"Stop": null}}', encoding="utf-8")
    machine["agy_mcp"].write_text('{"mcpServers": null}', encoding="utf-8")
    machine["codex_config"].write_bytes(b"# caf\xe9\n[mcp_servers.trirouter]\ncommand = \"python\"\n")
    doctor.report_hooks()
    doctor.report_mcp()
    assert re.search(r"\[OK\]  Codex +\n", capsys.readouterr().out)


def test_an_empty_hook_list_inside_a_group_is_no_error(machine):
    w = integrations.Writer(True)
    for text in ('{"hooks": {"Stop": [{"hooks": null}]}}', '{"mine": {"Stop": null}}'):
        for name in ("claude_settings", "agy_hooks"):
            machine[name].parent.mkdir(parents=True, exist_ok=True)
            machine[name].write_text(text, encoding="utf-8")
        assert not integrations.has_router_hooks(machine["claude_settings"])
        integrations.claude_codex_hooks(machine["claude_settings"], "claude", w, transport="command")
        if "mine" in text:
            integrations.antigravity_hooks(machine["agy_hooks"], w)
    assert w.failed == 0 and integrations.has_router_hooks(machine["agy_hooks"])


def test_an_accented_interpreter_of_codex_is_found(machine, tmp_path):
    exe = tmp_path / "\u00c1rp\u00e1d" / "python.exe"
    toml = f"[mcp_servers.trirouter]\ncommand = {json.dumps(str(exe))}\nargs = []\n"
    assert ("Codex MCP", str(exe)) in doctor.interpreters({}, toml)


def test_setup_fills_empty_sections_and_names_a_file_it_cannot_read(machine, capsys):
    machine["claude_settings"].write_text('{"hooks": null}', encoding="utf-8")
    machine["agy_mcp"].write_text('{"mcpServers": null}', encoding="utf-8")
    machine["codex_config"].write_bytes(b"# caf\xe9\n")
    w = integrations.install(apply=True, launcher=False)
    assert w.failed == 1 and f"[FAIL] {machine['codex_config']} is not readable as UTF-8" in capsys.readouterr().out
    assert integrations.has_router_hooks(machine["claude_settings"]) and machine["codex_config"].read_bytes() == b"# caf\xe9\n"

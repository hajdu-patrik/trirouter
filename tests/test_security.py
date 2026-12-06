"""Security and hardening regression tests: command injection, path traversal, daemon protocol, redaction and hot-path
performance. Everything runs in temporary folders with no network or real CLIs."""
import importlib.util
import json
import os
import socket
import tempfile
import threading
import time
from pathlib import Path

import pytest

from trirouter import catalog, core, daemon, hub, integrations, mcp_tools, platforms as P, remote, secret, skillscan


def _load_ask_cli():
    spec = importlib.util.spec_from_file_location("ask_cli_mod", P.PKG / "skills" / "cli-bridge" / "ask_cli.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_windows_link_dir_refuses_shell_metacharacters(tmp_path, monkeypatch):
    monkeypatch.setattr(P, "IS_WINDOWS", True)
    for bad in ("a&calc", "a|calc", "a%TEMP%", "a^b", 'a"b', "a\nb"):
        with pytest.raises(OSError, match="unsafe junction path"):
            P.link_dir(tmp_path / bad, tmp_path / "ok")
        with pytest.raises(OSError, match="unsafe junction path"):
            P.link_dir(tmp_path / "ok", tmp_path / bad)


def test_hub_skills_and_migrate_skip_unsafe_folder_names(tmp_path, monkeypatch):
    hub_dir, claude_dir = tmp_path / "hub", tmp_path / "claude"
    for base in (hub_dir, claude_dir):
        for name in ("good-skill", "bad&name", "bad%name"):
            (base / name).mkdir(parents=True)
            (base / name / "SKILL.md").write_text("---\nname: x\n---\n", encoding="utf-8")
    monkeypatch.setattr(hub, "HUB", hub_dir)
    monkeypatch.setattr(hub, "MIGRATE_SOURCES", {"claude": [claude_dir]})
    monkeypatch.setattr(hub, "PROVIDERS", ("claude",))
    assert [p.name for p in hub.hub_skills()] == ["good-skill"]
    movable, skipped = hub.migrate_plan()
    assert movable == []
    assert any("bad&name: unsafe folder name" in s for s in skipped)
    assert any("bad%name: unsafe folder name" in s for s in skipped)


def test_remote_powershell_and_batch_escape_metacharacters(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(P, "IS_WINDOWS", True)
    monkeypatch.setattr(remote, "BIN", tmp_path / "bin")
    monkeypatch.setattr(remote, "_ps", lambda script: calls.append(script) or (0, ""))
    (tmp_path / "bin").mkdir()
    wd = tmp_path / "dir$(calc)%TEMP%"
    wd.mkdir()
    args = ["remote-control", "--name", 'My %USER% "PC"\n&calc']
    remote._setup_claude('My %USER% "PC"\n&calc', r"C:\bin\claude.exe", wd, args)
    cmd_text = (tmp_path / "bin" / "claude-remote.cmd").read_bytes().decode("utf-8")
    assert 'cd /d "' + str(wd).replace("%", "%%") + '"' in cmd_text
    assert '"My %%USER%% PC &calc"' in cmd_text
    assert "\ncalc" not in cmd_text
    # PowerShell task registration uses single-quoted literals so $(...) is never evaluated.
    task_ps = calls[-1]
    assert f"-WorkingDirectory '{wd}'" in task_ps
    assert f"-TaskName '{remote.TASK_CLAUDE}'" in task_ps


def test_remote_win_loop_rejects_newline_or_quote_in_workdir(tmp_path, monkeypatch):
    monkeypatch.setattr(remote, "BIN", tmp_path)
    for bad in ('C:\\a"b', "C:\\a\nb", "C:\\a\x00b"):
        with pytest.raises(ValueError, match="unsafe working directory"):
            remote._win_loop("T", "t.cmd", bad, "echo hi", "")


def test_quarantine_restore_blocks_path_traversal_from_sidecar(tmp_path, monkeypatch):
    q = tmp_path / "quarantine"
    q.mkdir()
    monkeypatch.setattr(skillscan, "QUARANTINE", q)
    entry = q / "evil"
    entry.mkdir()
    (entry / "SKILL.md").write_text("x", encoding="utf-8")
    (q / "evil.json").write_text(json.dumps({"name": "../escaped", "quarantined_at": "2026-10-01T00:00:00Z"}),
                                 encoding="utf-8")
    restored, problems = skillscan.restore(["evil"], tmp_path / "hub", lambda msg, fn=None: fn and fn())
    assert restored == []
    assert any("unsafe quarantine entry" in p for p in problems)
    assert entry.is_dir() and not (tmp_path / "escaped").exists()


def test_is_bundled_requires_a_real_bundled_skill_name(tmp_path):
    bundled = tmp_path / "real" / "trirouter" / "skills"
    (bundled / "cli-bridge").mkdir(parents=True)
    fake = tmp_path / "other" / "trirouter" / "skills"
    (fake / "cli-bridge").mkdir(parents=True)
    (fake / "impostor").mkdir(parents=True)
    assert catalog.is_bundled(fake / "cli-bridge", bundled=bundled)
    assert not catalog.is_bundled(fake / "impostor", bundled=bundled)


def test_mcp_read_skill_blocks_unknown_roots_and_symlink_escapes(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    secret_file = outside / "secret.txt"
    secret_file.write_text("TOP_SECRET", encoding="utf-8")
    hub_dir = tmp_path / "hub"
    skill_dir = hub_dir / "s1"
    skill_dir.mkdir(parents=True)
    monkeypatch.setattr(catalog, "HUB", hub_dir)
    monkeypatch.setattr(catalog, "SOURCES", [(hub_dir, False, ["claude"], None)])
    assert "outside known skill roots" in mcp_tools.read_skill({"path": str(outside)})
    link = skill_dir / "SKILL.md"
    try:
        os.symlink(secret_file, link)
    except OSError:
        pytest.skip("symlinks not permitted here")
    out = mcp_tools.read_skill({"path": str(skill_dir)})
    assert "TOP_SECRET" not in out and "escapes skill folder" in out


def test_mcp_validates_provider_and_clamps_limit(tmp_path, monkeypatch):
    _, is_err = mcp_tools.tool_route_prompt({"prompt": "hello", "provider": "evil-provider"})
    assert is_err is True
    entries = [{"name": f"s{i}", "path": str(tmp_path), "native_in": ["claude"], "description": "d"} for i in range(150)]
    monkeypatch.setattr(mcp_tools.catalog, "load_catalog", lambda: entries)
    text, is_err = mcp_tools.tool_list_skills({"limit": -5})
    assert not is_err and len(text.splitlines()) == 1
    text, is_err = mcp_tools.tool_list_skills({"limit": 9999})
    assert not is_err and len(text.splitlines()) == mcp_tools.MAX_SKILL_LIMIT


def test_daemon_rejects_negative_content_length_excessive_trailers_and_non_loopback_host(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "STATE_DIR", tmp_path)
    monkeypatch.setattr(core, "BACKEND", "local")
    tok = "t" * 43
    srv = daemon.make_server(0, tok, runner=daemon.HookRunner(keepalive=False))
    thread = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    try:
        def send(raw):
            with socket.create_connection(("127.0.0.1", srv.server_port), timeout=5) as s:
                s.sendall(raw)
                return s.recv(256)

        # Negative Content-Length must be rejected with 400 instead of desyncing keep-alive.
        resp = send((f"POST /hook/claude/UserPromptSubmit HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                     f"{daemon.TOKEN_HEADER}: {tok}\r\nContent-Length: -5\r\n\r\n").encode())
        assert resp.startswith(b"HTTP/1.1 400")

        # Excessive chunked trailers must be bounded and rejected with 400.
        trailers = b"X-T: 1\r\n" * (daemon.MAX_TRAILERS + 5)
        resp = send((f"POST /hook/claude/UserPromptSubmit HTTP/1.1\r\nHost: 127.0.0.1\r\n"
                     f"{daemon.TOKEN_HEADER}: {tok}\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n").encode() + trailers + b"\r\n")
        assert resp.startswith(b"HTTP/1.1 400")

        # GET /health rejects non-loopback Host headers (DNS rebinding defense).
        resp = send(b"GET /health HTTP/1.1\r\nHost: attacker.example\r\n\r\n")
        assert resp.startswith(b"HTTP/1.1 403")
    finally:
        srv.shutdown()
        srv.server_close()


def test_daemon_stop_never_kills_an_unrecorded_spoofed_pid(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "STATE_DIR", tmp_path)
    daemon._write_state({"token": "t" * 43, "pid": 11111, "port": 55555})
    monkeypatch.setattr(daemon, "health", lambda port=None, timeout=0.2: {"service": "trirouter", "pid": 99999})
    monkeypatch.setattr(daemon, "_request", lambda *a, **k: (200, {}))
    killed = []
    monkeypatch.setattr(os, "kill", lambda pid, sig: killed.append(pid))
    daemon.stop(wait=0.05)
    assert killed == []


def test_secret_redact_catches_pem_basic_trirouter_token_and_runs_linearly():
    pem = "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA+abc/def123456\n-----END RSA PRIVATE KEY-----"
    assert "MIIEpAIBAAKCAQEA" not in secret.redact(pem)
    assert "[redacted]" in secret.redact("Authorization: Basic dXNlcjpwYXNzMTIz")
    assert "mysecretvalue" not in secret.redact("X-Trirouter-Token: mysecretvalue")
    # Linear time on long hyphenated non-secrets (would go quadratic with lookaheads).
    t0 = time.perf_counter()
    long_text = "a-" * 20000
    assert secret.redact(long_text) == long_text
    assert time.perf_counter() - t0 < 1.0


def test_ask_cli_deletes_only_temp_prompt_files_and_sets_codex_readonly(tmp_path, monkeypatch):
    ask = _load_ask_cli()
    argv, _ = ask.build("codex", "codex", "gpt-5.6-terra", "high", "hello")
    assert "-s" in argv and argv[argv.index("-s") + 1] == "read-only"

    # A file outside temp folders must NOT be deleted when passed to --prompt-file.
    monkeypatch.setenv("TRIROUTER_HOME", str(tmp_path / "state"))
    os_tmp = tmp_path / "ostmp"
    os_tmp.mkdir()
    monkeypatch.setattr(tempfile, "gettempdir", lambda: str(os_tmp))
    precious = tmp_path / "precious.txt"
    precious.write_text("keep me", encoding="utf-8")
    assert ask.read_prompt(precious) == "keep me"
    assert precious.exists()

    # A regular file inside TRIROUTER_HOME/tmp IS cleaned up as documented.
    temp_dir = tmp_path / "state" / "tmp"
    temp_dir.mkdir(parents=True)
    ephemeral = temp_dir / "prompt.txt"
    ephemeral.write_text("temp prompt", encoding="utf-8")
    assert ask.read_prompt(ephemeral) == "temp prompt"
    assert not ephemeral.exists()

    # A regular file inside OS temp dir is also cleaned up.
    os_ephemeral = os_tmp / "prompt.txt"
    os_ephemeral.write_text("os temp", encoding="utf-8")
    assert ask.read_prompt(os_ephemeral) == "os temp"
    assert not os_ephemeral.exists()


def test_core_rejects_non_http_loopback_scheme_and_catches_devops_destructive(monkeypatch):
    monkeypatch.setattr(core, "jev_endpoint", lambda: ("typesafe", "file://localhost/etc/passwd", "k", "m"))
    with pytest.raises(RuntimeError, match="https"):
        core.ask_jev("hello", {})
    for cmd in ("Remove-Item -Recurse -Force ./dist", "terraform destroy", "kubectl delete pod api",
                "aws s3 rm s3://bucket --recursive", "gh repo delete org/repo", "dd if=/dev/zero of=/dev/sda"):
        assert core.is_destructive(cmd), cmd


def test_atomic_write_handles_concurrent_threads_and_preserves_backup_mode(tmp_path):
    target = tmp_path / "shared.json"
    errors = []

    def writer(i):
        try:
            for j in range(10):
                P.atomic_write(target, json.dumps({"w": i, "j": j}), mode=0o600)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and json.loads(target.read_text(encoding="utf-8"))

    if not P.IS_WINDOWS:
        secret_cfg = tmp_path / "settings.json"
        P.atomic_write(secret_cfg, '{"token": "x"}', mode=0o600)
        P.write_backed_up(secret_cfg, '{"token": "y"}')
        bak = tmp_path / "settings.json.bak"
        assert (bak.stat().st_mode & 0o077) == 0


def test_shims_use_safe_python_and_shell_quoting(monkeypatch):
    monkeypatch.setattr(P, "REPO", Path('/tmp/bad"repo'))
    code = integrations.shim("trirouter.hooks", hook=True)
    compile(code, "<shim>", "exec")
    launcher = integrations.launcher_py(python='/opt/my "py" $x/python3', windows=False, repo='/tmp/bad"repo')
    compile(launcher, "<launcher>", "exec")
    assert '''exec '/opt/my "py" $x/python3' "$0" "$@"''' in launcher


def test_distilled_fast_path_is_scoped_to_claude(tmp_path, monkeypatch):
    monkeypatch.setattr(core, "STATE_DIR", tmp_path)
    monkeypatch.setattr(core, "BACKEND", "auto")
    monkeypatch.setenv("TYPESAFE_API_KEY", "k")
    monkeypatch.setattr(core, "_distilled_prediction", lambda own: {
        "task": "general", "level": 0, "tier": "main", "task_p": 0.99, "level_p": 0.99, "conf": 0.99, "confident": True})
    routes = core.load_json("routes.json", {})
    assert core._fast_path("write a note", "", [], routes["claude"], None, "claude")[0] == "distilled"
    assert core._fast_path("write a note", "", [], routes["codex"], None, "codex")[0] != "distilled"

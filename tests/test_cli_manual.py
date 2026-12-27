"""The command-line manual: flag validation, help pages, docs/cli.md in sync and the `trirouter` launcher. Nothing here
changes the machine: the PATH-editing functions are faked."""
import io
import os
import re
import sys
from pathlib import Path

import pytest

from trirouter import cli, cliparse, integrations as integ, manual, platforms as P

ROOT = Path(__file__).resolve().parent.parent
SECTIONS = ("NAME", "SYNOPSIS", "DESCRIPTION", "OPTIONS", "CHANGES", "EXAMPLES", "EXIT STATUS", "SEE ALSO")


@pytest.fixture(autouse=True)
def as_launcher(monkeypatch):
    monkeypatch.setenv("TRIROUTER_PROG", "trirouter")


def run(capsys, *argv):
    """(exit code, stdout, stderr) of cli.main for argv; only commands that change nothing are run through it."""
    try:
        code = cli.main(list(argv))
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    return code, out.out, out.err



@pytest.mark.parametrize("key", list(manual.COMMANDS))
def test_every_help_page_has_all_sections(key):
    page = manual.render_help(key, "trirouter")
    positions = [page.index(f"\n{s}\n") if s != "NAME" else page.index("NAME\n") for s in SECTIONS]
    assert positions == sorted(positions)
    assert f"trirouter {key} - " in page and "-h, --help" in page
    assert page.count("EXAMPLES\n") == 1 and len(manual.COMMANDS[key].examples) >= 1


@pytest.mark.parametrize("key", list(manual.COMMANDS))
def test_every_flag_is_documented_with_default_and_memory(key):
    page = manual.render_help(key, "trirouter")
    for f in manual.COMMANDS[key].flags:
        assert f.long in page and f.doc
        assert f"Default: {f.default}. Remembered in config.json: {f.remembered}." in page.replace("\n          ", " ")


def test_help_command_and_flag_forms_print_the_same_page(capsys):
    _, by_command, _ = run(capsys, "help", "skills")
    _, by_flag, _ = run(capsys, "skills", "--help")
    _, by_short, _ = run(capsys, "skills", "-h")
    assert by_command == by_flag == by_short and "OPTIONS" in by_command
    assert run(capsys, "help", "quarantine", "purge")[1] == run(capsys, "quarantine", "purge", "-h")[1]
    assert run(capsys, "quarantine", "--help")[1].startswith("NAME\n    trirouter quarantine - ")
    code, out, _ = run(capsys, "route", "--help")
    assert code == 0 and "trirouter route - " in out


def test_launcher_without_arguments_prints_the_overview(capsys):
    code, out, _ = run(capsys)
    assert code == 0 and "Run `trirouter help <command>` for details" in out
    assert all(f"  {c} " in out for c in manual.ORDER)


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_version_flag(capsys, flag):
    from trirouter import __version__
    assert run(capsys, flag) == (0, f"trirouter {__version__}\n", "")


def test_overview_lists_exactly_the_commands_and_the_version_flag(capsys):
    _, out, _ = run(capsys)
    for title, names in manual.GROUPS:
        rows = re.findall(r"^  (\w+) ", out.split(f"{title}:\n")[1].split("\n\n")[0], re.M)
        assert rows == list(names)
    assert sorted(c for _, names in manual.GROUPS for c in names) == sorted(manual.ORDER)
    assert max(map(len, out.splitlines())) < 80
    assert "-V, --version" in out and "-h, --help" in out


@pytest.mark.parametrize("old, replacement", [("detect", "trirouter doctor"), ("version", "trirouter --version"),
                                              ("completion", "trirouter setup")])
@pytest.mark.parametrize("extra", [[], ["--yes"], ["--help"], ["--shell=bash", "--install"]])
def test_removed_commands_give_a_usage_error_naming_the_replacement(capsys, old, replacement, extra):
    code, out, err = run(capsys, old, *extra)
    assert code == 2 and out == "" and f"{old} was removed" in err and replacement in err


def test_removed_models_probe_flag(capsys):
    code, out, err = run(capsys, "models", "--probe")
    assert code == 2 and out == "" and "--probe was removed" in err and "trirouter models" in err


def test_install_py_forms_of_the_removed_commands():
    for argv in (["detect"], ["--yes", "detect"], ["completion", "--install"], ["version"]):
        with pytest.raises(cliparse.UsageError, match="was removed"):
            cliparse.resolve(argv, "python install.py", True)
    assert cliparse.resolve(["--version"], "python install.py", True).kind == "version"


def test_unknown_help_topic_suggests(capsys):
    code, _, err = run(capsys, "help", "skils")
    assert code == 2 and "did you mean skills?" in err



def test_unknown_flag_is_exit_2_with_a_suggestion_and_a_pointer(capsys):
    code, out, err = run(capsys, "skills", "--aply")
    assert code == 2 and out == ""
    assert "unknown option --aply" in err and "did you mean --apply?" in err and "trirouter help skills" in err


def test_a_flag_of_another_command_is_not_applicable(capsys):
    code, _, err = run(capsys, "doctor", "--yes")
    assert code == 2 and "option --yes does not apply here" in err and "accepted by:" in err and "setup" in err
    code, _, err = run(capsys, "skills", "--providers=claude")
    assert code == 2 and "does not apply here" in err and "accepted by:" in err and "setup" in err


def test_value_flag_without_value_and_boolean_with_value_are_errors(capsys):
    assert "needs a value" in run(capsys, "setup", "--only")[2]
    assert "needs a value" in run(capsys, "setup", "--skip", "--yes")[2]
    assert run(capsys, "setup", "--yes=1")[0] == 2
    assert "does not take a value" in run(capsys, "skills", "--apply=yes")[2]
    assert "invalid value" in run(capsys, "skills", "--quarantine-days=abc")[2]
    assert "invalid value" in run(capsys, "skills", "--quarantine-days=-1")[2]
    assert "expected on or off" in run(capsys, "skills", "--scan-llm=maybe")[2]
    err = run(capsys, "setup", "--jev-token-stdin=sk-or-v1-key")[2]
    assert "does not take a value" in err and "sk-or-v1-key" not in err  # a key typed after the flag is never echoed


def test_short_flags_and_clusters():
    inv = cliparse.resolve(["skills", "-ay"], "trirouter", False)
    assert inv.flags == {"--apply": True, "--yes": True}
    assert cliparse.resolve(["setup", "-n"], "trirouter", False).flags == {"--dry-run": True}
    with pytest.raises(cliparse.UsageError):
        cliparse.resolve(["doctor", "-n"], "trirouter", False)
    with pytest.raises(cliparse.UsageError):
        cliparse.resolve(["skills", "-q"], "trirouter", False)


def test_each_command_accepts_exactly_its_flags():
    for key, c in manual.COMMANDS.items():
        if key in ("route", "help", "quarantine") or key == "quarantine restore":
            continue
        for f in c.flags:
            arg = [f.long + ("=1" if f.kind == "int" else ("=" + f.choices[0]) if f.choices else "=x")] if f.value else [f.long]
            cmd = key.split() + list(c.positional_choices[:1])
            assert cliparse.resolve(cmd + arg, "trirouter", False).flags[f.long]
    with pytest.raises(cliparse.UsageError):
        cliparse.resolve(["quarantine", "list", "--all"], "trirouter", False)
    assert cliparse.resolve(["quarantine", "purge", "--all", "-n"], "trirouter", False).key == "quarantine purge"


def test_value_forms_and_the_optional_remote_value():
    assert cliparse.resolve(["setup", "--remote"], "trirouter", False).flags["--remote"] is True
    assert cliparse.resolve(["setup", "--remote=My PC"], "trirouter", False).flags["--remote"] == "My PC"
    assert cliparse.resolve(["setup", "--remote", "My PC", "-y"], "trirouter", False).flags["--remote"] == "My PC"
    assert cliparse.resolve(["remote", "--name", "Box"], "trirouter", False).flags["--name"] == "Box"


def test_jev_token_stdin_stores_the_first_line_like_a_command_line_key(monkeypatch, capsys):
    monkeypatch.setattr(cli, "YES", True)
    for name in ("TYPESAFE_API_KEY", "JEV_OPENROUTER_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    def configured(flags, stdin=""):
        monkeypatch.setattr(cli, "FLAGS", flags)
        monkeypatch.setattr(sys, "stdin", io.StringIO(stdin))
        cfg = {}
        cli.configure_jev(cfg)
        return cfg, capsys.readouterr().out

    cfg, out = configured({"--jev-token-stdin": True}, "ts-secret\nignored\n")
    assert cfg == {"typesafe_api_key": "ts-secret"} and "ts-secret" not in out and "process listings" not in out
    assert configured({"--jev-token-stdin": True}, "  sk-or-v1-abc \r\n")[0] == {"openrouter_api_key": "sk-or-v1-abc"}
    cfg, out = configured({"--jev-token-stdin": True})
    assert cfg == {} and "no key on standard input" in out


def test_removed_setup_flags_name_their_replacement(capsys):
    for flag, hint in (("--jev-token=x", "--jev-token-stdin"), ("--openrouter-key=x", "--jev-token-stdin"),
                       ("--no-migrate", "--skip=migrate"), ("--no-completion", "--skip=completion")):
        code, _, err = run(capsys, "setup", flag)
        assert code == 2 and "was removed" in err and hint in err
    code, _, err = run(capsys, "uninstall", "--providers=codex")
    assert code == 2 and "providers disable" in err


def test_setup_steps_come_from_only_and_skip(capsys, monkeypatch):
    for name in ("FLAGS", "POSITIONAL", "YES", "DRY", "STEPS"):
        monkeypatch.setattr(cli, name, getattr(cli, name))  # restored afterwards

    def steps(*argv):
        cli.configure(cliparse.resolve(["setup", *argv], "trirouter", False))
        return cli.STEPS

    assert steps() == set(manual.STEPS)
    assert steps("--only=hooks,MCP") == {"hooks", "mcp"}
    assert steps("--skip=remote,dictation") == set(manual.STEPS) - {"remote", "dictation"}
    assert steps("--only=hooks,mcp", "--skip=mcp") == {"hooks"}
    code, _, err = run(capsys, "setup", "--skip=remot")
    assert code == 2 and "--skip must name only" in err and "did you mean remote?" in err


def test_providers_subcommands_take_tool_names():
    assert cliparse.resolve(["providers"], "trirouter", False).key == "providers status"
    inv = cliparse.resolve(["providers", "disable", "Codex", "antigravity", "codex", "-n"], "trirouter", False)
    assert inv.key == "providers disable" and inv.positional == ["codex", "antigravity"] and inv.flags == {"--dry-run": True}
    with pytest.raises(cliparse.UsageError, match="name at least one"):
        cliparse.resolve(["providers", "enable"], "trirouter", False)
    with pytest.raises(cliparse.UsageError, match="unknown name 'cdex'") as exc:
        cliparse.resolve(["providers", "enable", "cdex"], "trirouter", False)
    assert "did you mean codex?" in exc.value.hint
    with pytest.raises(cliparse.UsageError, match="unexpected argument"):
        cliparse.resolve(["providers", "status", "codex"], "trirouter", False)


def test_quarantine_subcommands():
    assert cliparse.resolve(["quarantine"], "trirouter", False).key == "quarantine list"
    inv = cliparse.resolve(["quarantine", "restore", "a", "b", "-n"], "trirouter", False)
    assert inv.key == "quarantine restore" and inv.positional == ["a", "b"] and inv.flags == {"--dry-run": True}
    with pytest.raises(cliparse.UsageError, match="at least one"):
        cliparse.resolve(["quarantine", "restore"], "trirouter", False)
    with pytest.raises(cliparse.UsageError, match="unknown subcommand"):
        cliparse.resolve(["quarantine", "purg"], "trirouter", False)
    with pytest.raises(cliparse.UsageError, match="unexpected argument"):
        cliparse.resolve(["skills", "extra"], "trirouter", False)


def test_unknown_command_suggests(capsys):
    code, _, err = run(capsys, "skils")
    assert code == 2 and "unknown command 'skils'" in err and "did you mean skills?" in err


def test_install_py_keeps_its_old_forms():
    """`python install.py` (no TRIROUTER_PROG): setup by default, flags before the command."""
    assert cliparse.resolve([], "python install.py", True).key == "setup"
    inv = cliparse.resolve(["--yes", "--providers=claude", "--skip=migrate"], "python install.py", True)
    assert inv.key == "setup" and set(inv.flags) == {"--yes", "--providers", "--skip"}
    assert cliparse.resolve(["--dry-run", "skills"], "python install.py", True).key == "skills"
    assert cliparse.resolve(["--name", "My PC", "remote"], "python install.py", True).flags == {"--name": "My PC"}
    assert cliparse.resolve(["models", "--discover"], "python install.py", True).flags == {"--discover": True}
    assert cliparse.resolve([], "trirouter", False).kind == "overview"
    with pytest.raises(cliparse.UsageError, match="unknown option --bogus"):
        cliparse.resolve(["setup", "--bogus"], "python install.py", True)


def test_route_takes_everything_after_the_double_dash_as_text():
    flags, words = cliparse.parse_flags(manual.COMMANDS["route"], ["--json", "--", "--not-an-option", "x"], "trirouter")
    assert flags == {"--json": True} and words == ["--not-an-option", "x"]
    with pytest.raises(cliparse.UsageError) as err:
        cliparse.parse_flags(manual.COMMANDS["route"], ["--jsn", "x"], "trirouter")
    assert "did you mean --json" in err.value.hint



def test_docs_cli_md_is_generated_from_the_manual():
    text = (ROOT / "docs" / "cli.md").read_bytes().decode("utf-8").replace("\r\n", "\n")
    assert text == manual.render_markdown(), "regenerate: python -m trirouter sync"


def test_markdown_has_contents_and_a_section_per_command():
    md = manual.render_markdown()
    for heading in ("## Getting started", "## Common tasks", "## Contents"):
        assert heading in md
    for key in manual.COMMANDS:
        assert f"\n{'###' if ' ' in key else '##'} {key}\n" in md


def test_every_command_in_docs_exists():
    """No doc or project-page file mentions a trirouter command or flag that does not exist."""
    import re
    known_flags = {f.long for c in manual.COMMANDS.values() for f in manual.all_flags(c)} | {t[0] for t in manual.TOP_FLAGS}
    site = [ROOT / "docs" / "index.html", ROOT / "docs" / "llms.txt"]
    for path in [ROOT / "README.md", ROOT / "CLAUDE.md", *(ROOT / "docs").glob("*.md"), *site]:
        text = path.read_text(encoding="utf-8")
        for m in re.finditer(r"(?:`|<code>|^\s*(?:\$ )?)(?:trirouter|python install\.py|python -m trirouter) ([a-z]+)", text, re.M):
            assert m.group(1) in manual.COMMANDS, (path.name, m.group(0))
        for flag in re.findall(r"(?:`|<code>)(?:trirouter|python install\.py)[^`<\n]*?(--[a-z-]+)", text):
            assert flag in known_flags, (path.name, flag)



def test_windows_launcher_uses_python_exe_and_passes_arguments():
    text = integ.launcher_cmd("C:/Python/python.exe")
    assert text.startswith("@echo off\r\n") and text.endswith("\r\n")
    assert '"C:/Python/python.exe" "%~dp0trirouter.py" %*' in text and "pythonw" not in text
    assert "TRIROUTER_PROG" in integ.launcher_py(windows=True) and 'run_module("trirouter"' in integ.launcher_py(windows=True)


def test_posix_launcher_has_a_shebang_and_the_repo_path():
    text = integ.launcher_py(python="/usr/bin/python3", windows=False)
    assert text.startswith("#!/usr/bin/python3\n") and str(P.REPO) in text and "TRIROUTER_PROG" in text
    spaced = integ.launcher_py(python="/opt/my py/python3", windows=False)
    assert spaced.startswith("#!/bin/sh\n") and 'exec "/opt/my py/python3" "$0" "$@"' in spaced
    compile(text, "trirouter", "exec")
    compile(spaced, "trirouter", "exec")


def test_user_path_editing_is_idempotent_and_keeps_everything_else():
    entry = r"C:\Users\x\.trirouter\bin"
    base = r"C:\Windows;%USERPROFILE%\bin;"
    once = integ.path_with(base, entry)
    assert once == r"C:\Windows;%USERPROFILE%\bin;" + entry
    assert integ.path_with(once, entry) == once
    assert integ.path_with(once, entry.lower() + "\\") == once  # same folder, different spelling: no duplicate
    assert integ.path_with("", entry) == entry
    assert integ.path_without(once, entry) == r"C:\Windows;%USERPROFILE%\bin"
    assert integ.path_without(base, entry) == r"C:\Windows;%USERPROFILE%\bin"


@pytest.fixture
def fake_windows(tmp_path, monkeypatch):
    """Windows behavior on any OS, with a fake user PATH instead of the registry."""
    monkeypatch.setattr(P, "IS_WINDOWS", True)
    monkeypatch.setattr(P, "python_exe", lambda: "C:/Python/python.exe")
    monkeypatch.setattr(integ, "BIN", tmp_path / "bin")
    store = {"path": (r"C:\Windows;%USERPROFILE%\bin", 2), "broadcast": 0}
    monkeypatch.setattr(integ, "user_path_read", lambda: store["path"])
    monkeypatch.setattr(integ, "user_path_write", lambda value, kind: store.update(path=(value, kind)))
    monkeypatch.setattr(integ, "broadcast_env_change", lambda: store.update(broadcast=store["broadcast"] + 1))
    return store


def test_install_launcher_on_windows_dry_run_apply_and_idempotence(fake_windows, tmp_path, capsys):
    integ.install_launcher(integ.Writer(apply=False))
    out = capsys.readouterr().out
    assert "[DRY] trirouter command: create" in out and "to your user PATH" in out
    assert not (tmp_path / "bin").exists() and fake_windows["path"][0] == r"C:\Windows;%USERPROFILE%\bin"

    w = integ.Writer(apply=True)
    integ.install_launcher(w)
    out = capsys.readouterr().out
    assert "[DO]  trirouter command: create" in out and "reopen" in out and w.changes == 3
    assert (tmp_path / "bin" / "trirouter.cmd").read_bytes().startswith(b"@echo off\r\n")
    value, kind = fake_windows["path"]
    assert value == r"C:\Windows;%USERPROFILE%\bin;" + str(tmp_path / "bin") and kind == 2  # REG_EXPAND_SZ kept
    assert fake_windows["broadcast"] == 1

    w = integ.Writer(apply=True)
    integ.install_launcher(w)
    assert "[OK]  trirouter command: up to date" in capsys.readouterr().out and w.changes == 0
    assert fake_windows["path"][0] == value and fake_windows["broadcast"] == 1

    integ.uninstall_launcher(integ.Writer(apply=True))
    assert not (tmp_path / "bin" / "trirouter.cmd").exists() and not (tmp_path / "bin" / "trirouter.py").exists()
    assert fake_windows["path"][0] == r"C:\Windows;%USERPROFILE%\bin"
    integ.uninstall_launcher(integ.Writer(apply=True))
    assert "not installed" in capsys.readouterr().out


def test_launcher_status_reports_missing_and_present(fake_windows):
    ok, detail = integ.launcher_status()
    assert not ok and "missing" in detail
    integ.install_launcher(integ.Writer(apply=True))
    ok, detail = integ.launcher_status()
    assert ok and "on PATH" in detail
    fake_windows["path"] = (r"C:\Windows", 2)
    assert not integ.launcher_status()[0]


@pytest.mark.skipif(sys.platform.startswith("win"), reason="needs symlinks and POSIX permissions")
def test_install_launcher_on_posix_links_into_local_bin(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(integ, "BIN", tmp_path / "bin")
    monkeypatch.setattr(integ, "LOCAL_BIN", tmp_path / "local-bin")
    monkeypatch.setenv("PATH", "/usr/bin")
    integ.install_launcher(integ.Writer(apply=True))
    out = capsys.readouterr().out
    exe, link = tmp_path / "bin" / "trirouter", tmp_path / "local-bin" / "trirouter"
    assert os.access(exe, os.X_OK) and link.is_symlink() and os.path.realpath(link) == os.path.realpath(exe)
    assert 'export PATH="$HOME/.local/bin:$PATH"' in out and "shell profile" in out
    monkeypatch.setenv("PATH", f"/usr/bin:{tmp_path / 'local-bin'}")
    integ.install_launcher(integ.Writer(apply=True))
    assert "[OK]  trirouter command: up to date" in capsys.readouterr().out
    integ.uninstall_launcher(integ.Writer(apply=True))
    assert not exe.exists() and not link.is_symlink()


@pytest.mark.skipif(sys.platform.startswith("win"), reason="needs symlinks")
def test_a_foreign_file_in_local_bin_is_left_alone(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(integ, "BIN", tmp_path / "bin")
    monkeypatch.setattr(integ, "LOCAL_BIN", tmp_path / "local-bin")
    (tmp_path / "local-bin").mkdir()
    (tmp_path / "local-bin" / "trirouter").write_text("mine", encoding="utf-8")
    integ.install_launcher(integ.Writer(apply=True))
    assert (tmp_path / "local-bin" / "trirouter").read_text(encoding="utf-8") == "mine"
    assert "left alone" in capsys.readouterr().out
    integ.uninstall_launcher(integ.Writer(apply=True))
    assert (tmp_path / "local-bin" / "trirouter").read_text(encoding="utf-8") == "mine"


def test_command_hint_follows_the_launcher(monkeypatch, tmp_path):
    monkeypatch.delenv("TRIROUTER_PROG")
    monkeypatch.setattr(P, "launcher_path", lambda: tmp_path / "nope")
    assert P.command_hint("doctor") == "python install.py doctor"
    (tmp_path / "there").write_text("x", encoding="utf-8")
    monkeypatch.setattr(P, "launcher_path", lambda: tmp_path / "there")
    assert P.command_hint("doctor") == "trirouter doctor"


def test_help_inside_a_combined_short_flag_shows_the_page():
    assert cliparse.resolve(["setup", "-nh"], "trirouter").kind == "help"
    assert cliparse.resolve(["help", "-h"], "trirouter").kind == "overview"


def test_a_non_ascii_digit_is_a_usage_error():
    with pytest.raises(cliparse.UsageError):
        cliparse.resolve(["skills", "--quarantine-days=²"], "trirouter")


@pytest.mark.parametrize("argv, key, pos", [
    (["daemon", "-n", "enable"], "daemon enable", []),
    (["quarantine", "--all", "purge"], "quarantine purge", []),
    (["quarantine", "-n", "restore", "x"], "quarantine restore", ["x"]),
    (["quarantine", "--quarantine-days", "5", "purge"], "quarantine purge", []),
])
def test_a_subcommand_may_follow_flags(argv, key, pos):
    inv = cliparse.resolve(argv, "trirouter")
    assert (inv.key, inv.positional) == (key, pos)


def test_choices_are_lower_cased_and_numbers_are_capped():
    assert cliparse.resolve(["models", "--main=SONNET"], "trirouter").flags["--main"] == "sonnet"
    assert cliparse.resolve(["skills", "--quarantine-days=36500"], "trirouter").flags["--quarantine-days"] == "36500"
    with pytest.raises(cliparse.UsageError, match="36501"):
        cliparse.resolve(["skills", "--quarantine-days=36501"], "trirouter")


def test_an_unknown_command_points_at_help_not_at_setup():
    with pytest.raises(cliparse.UsageError) as exc:
        cliparse.resolve(["bogus"], "python install.py", install_py=True)
    assert "`python install.py help`" in exc.value.hint

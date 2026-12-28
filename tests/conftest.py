"""Repository root on sys.path, and inherited settings dropped before trirouter reads them at import: the user's
ROUTER_* (the tests run with the defaults, as in CI), the mark of a cloud session (it routes everything inline), another vendor behind Claude Code, and git's GIT_DIR, which
a commit hook in a linked worktree gets and which would turn every `git -C <temporary repo>` of a test into a change of
the real repository."""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

for _name in [n for n in os.environ if n.startswith(("ROUTER_", "GIT_", "ANTHROPIC_"))
              or n in ("CLAUDE_CODE_REMOTE", "CLAUDE_CODE_EFFORT_LEVEL", "KIMI_CODE_HOME")]:
    del os.environ[_name]


@pytest.fixture(autouse=True)
def no_distilled_model(monkeypatch):
    """A model trained on the real traffic (~/.trirouter) must never change a test's routing; the distill tests
    switch it back on against a temporary state folder."""
    monkeypatch.setenv("ROUTER_DISTILLED", "0")


@pytest.fixture(autouse=True)
def isolated_machine(tmp_path_factory, monkeypatch):
    """No test may reach the real shim folders, ~/.local/bin, the Windows user PATH or a scheduled task. A test
    that exercises one of them patches it itself (a later monkeypatch wins)."""
    from trirouter import integrations, remote
    base = tmp_path_factory.mktemp("machine")
    monkeypatch.setattr(integrations, "BIN", base / "bin")
    monkeypatch.setattr(integrations, "LOCAL_BIN", base / "local-bin")
    for name, file in (("SHIM_HOOK", "run_hook.py"), ("SHIM_MCP", "mcp_server.py"), ("SHIM_ROUTE", "route.py")):
        monkeypatch.setattr(integrations, name, base / "bin" / file)
    store = {"path": ("C:/Windows", 2)}
    monkeypatch.setattr(integrations, "user_path_read", lambda: store["path"])
    monkeypatch.setattr(integrations, "user_path_write", lambda value, kind: store.update(path=(value, kind)))
    monkeypatch.setattr(integrations, "broadcast_env_change", lambda: None)
    monkeypatch.setattr(remote, "_ps", lambda script, *a, **k: (1, ""))
    monkeypatch.setattr(remote, "_rc_help", lambda claude: "")  # never start a real `claude remote-control --help`
    # the hooks start the daily model check in a detached process: never for real in a test
    from trirouter import platforms
    monkeypatch.setattr(platforms, "spawn_detached", lambda *a, **k: False)
    monkeypatch.setitem(platforms.PATHS, "claude_agents", base / "claude-agents")  # the guard reads agent files
    for name in ("kimi_config", "kimi_mcp"):
        monkeypatch.setitem(platforms.PATHS, name, base / name)
    from trirouter import cli
    for name in ("FLAGS", "POSITIONAL", "YES", "DRY", "STEPS"):  # cli.main() sets these globals: never across tests
        if hasattr(cli, name):
            monkeypatch.setattr(cli, name, getattr(cli, name))
    # the hooks read ~/.claude/settings.json for the session's model and log decisions, guarded errors and the
    # agent guard's actions: never into the real ~/.trirouter/logs
    from trirouter import hooks
    monkeypatch.setattr(hooks, "CLAUDE_SETTINGS", base / "claude-settings.json")
    for name, file in (("LOG_FILE", "routing.jsonl"), ("SUBAGENT_LOG", "subagents.jsonl"), ("GUARD_LOG", "guard.jsonl")):
        monkeypatch.setattr(hooks, name, base / "logs" / file)
    # the user's own config.json (e.g. hooks.transport = "http" after `daemon enable`) must not change a test
    from trirouter import core
    monkeypatch.setattr(core, "STATE_DIR", base / "state")
    monkeypatch.setattr(core, "tool_unavailable", lambda tool: "")  # the other tools count as installed, as in the eval
    monkeypatch.setattr(core, "TIMEOUT_S", 30.0)  # a busy machine misses the real one; a test about it sets its own
    monkeypatch.setenv("TRIROUTER_HOME", str(base / "state"))  # the modules that look the folder up per call
    # generated agents and the skill catalog (the daily check refreshes them): never the real ~/.claude, ~/.codex,
    # ~/.gemini or ~/.skills
    from trirouter import catalog, hub
    for name in ("CLAUDE_AGENTS", "CODEX_AGENTS", "AGY_AGENTS"):
        monkeypatch.setattr(hub, name, base / name.lower())
    monkeypatch.setattr(hub, "CODEX_CONFIG", base / "codex-config.toml")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(base / "xdg"))
    monkeypatch.setattr(catalog, "HUB", base / "skills")
    monkeypatch.setattr(catalog, "CATALOG", base / "skills" / "catalog.json")
    monkeypatch.setattr(catalog, "SOURCES", [(base / "skills", False, catalog.PROVIDERS, None)])


@pytest.fixture
def hook_state(tmp_path, monkeypatch):
    """The hook's logs, queue state and user config directly in tmp_path; the local classifier, no JEV key."""
    from trirouter import core, hooks
    for name, file in (("LOG_FILE", "routing.jsonl"), ("SUBAGENT_LOG", "subagents.jsonl"), ("GUARD_LOG", "guard.jsonl")):
        monkeypatch.setattr(hooks, name, tmp_path / file)
    monkeypatch.setattr(core, "STATE_DIR", tmp_path)
    monkeypatch.setattr(core, "BACKEND", "local")
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)


@pytest.fixture
def home_paths(tmp_path_factory, monkeypatch):
    """Moves platforms.PATHS under a scratch home and returns them; a path already in pytest's temp root stays put
    (on Linux and macOS that root lies outside HOME, so relative_to(HOME) would fail)."""
    from trirouter import platforms
    temp_root = tmp_path_factory.getbasetemp().resolve()

    def move(home):
        paths = {}
        for key, value in platforms.PATHS.items():
            path = Path(value)
            paths[key] = path if path.resolve().is_relative_to(temp_root) else home / path.relative_to(platforms.HOME)
        monkeypatch.setattr(platforms, "PATHS", paths)
        return paths
    return move


@pytest.fixture
def scans(tmp_path, monkeypatch):
    """A fake scanner: verdict by skill name; returns the list of scanned names."""
    from skillscan_helpers import REPORTS
    from trirouter import skillscan
    calls = []
    monkeypatch.setattr(skillscan, "QUARANTINE", tmp_path / "quarantine")
    monkeypatch.setattr(skillscan, "CACHE", tmp_path / "state" / "skillscan.json")
    monkeypatch.setattr(skillscan, "find_scanner", lambda: "skillspector")
    monkeypatch.setattr(skillscan, "scanner_version", lambda exe: "2.12.0")

    def fake(exe, skill_dir, llm):
        calls.append(skill_dir.name)
        return dict(REPORTS[skill_dir.name], llm_available=llm)
    monkeypatch.setattr(skillscan, "run_scan", fake)
    return calls


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A hub with Google and other skills, one bundled skill, empty tool folders, a temp state folder."""
    from skillscan_helpers import GOOGLE, OTHERS, make_skill
    from trirouter import catalog, hub, platforms as P, skillscan
    hub_dir, repo, claude, codex = tmp_path / ".skills", tmp_path / "repo-skills", tmp_path / "claude", tmp_path / "codex"
    for name in GOOGLE + OTHERS:
        make_skill(hub_dir, name)
    make_skill(repo, "gke-bundled")  # matches gke-*, but ships with trirouter
    P.link_dir(hub_dir / "gke-bundled", repo / "gke-bundled")
    claude.mkdir()
    codex.mkdir()
    for name, value in (("HUB", hub_dir), ("REPO_SKILLS", repo), ("CLAUDE_SKILLS", claude), ("CODEX_SKILLS", codex),
                        ("LEGACY_CODEX_SKILLS", tmp_path / "legacy"), ("PROVIDERS", ("claude", "codex")),
                        ("APPLY", True), ("SCAN", {"llm": False, "allow": ()}), ("CHOOSE", lambda items: None),
                        ("LINK", {"catalog_only": ()})):
        monkeypatch.setattr(hub, name, value)
    monkeypatch.setattr(skillscan, "find_scanner", lambda: None)
    monkeypatch.setattr(catalog, "HUB", hub_dir)
    monkeypatch.setattr(catalog, "CATALOG", hub_dir / "catalog.json")
    monkeypatch.setattr(catalog, "SOURCES", [(hub_dir, False, catalog.PROVIDERS, None)])
    monkeypatch.setattr(catalog, "BUNDLED", repo)
    state = tmp_path / "state"
    state.mkdir()
    monkeypatch.setenv("TRIROUTER_HOME", str(state))
    return tmp_path

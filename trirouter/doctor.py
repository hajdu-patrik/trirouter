"""Read-only health report (`trirouter doctor`)."""
import datetime
import json
import os
import re
from pathlib import Path

from . import catalog, core, integrations, platforms as P, remote, secret, skillscan, vendors

HOME = P.HOME
STATE = P.STATE
CLAUDE_EVENTS = integrations.HOOK_EVENTS["claude"]
NOT_INSTALLED = "not installed (optional)"


def line(ok, label, detail=""):
    print(f"[{'OK' if ok else '!!'}]  {label:<34} {detail}")


def tool_line(provider, ok, label, detail=""):
    """line(), except for a tool `providers disable` switched off on purpose, or one that is not installed."""
    if provider in core.disconnected():
        line(True, label, f"switched off - {P.command_hint('providers enable ' + provider)} connects it again")
    elif not ok and not P.find_exe(P.PROVIDERS[provider]["exe"]):
        line(True, label, NOT_INSTALLED)
    else:
        line(ok, label, detail)


def jload(p):
    return P.read_json(p, encoding="utf-8-sig", kind=dict)


def _hooks(cfg, event):
    return [h for g in ((cfg or {}).get("hooks") or {}).get(event) or [] for h in g.get("hooks") or []]


def _commands(cfg, event):
    return [h.get("command", "") for h in _hooks(cfg, event)]


def has_hook(cfg, event):
    """A router hook for the event: a command running our shim, or an http hook to the daemon."""
    return any(integrations.is_router_hook(h) for h in _hooks(cfg, event))


def mcp_entry(cfg):
    return ((cfg or {}).get("mcpServers") or {}).get(integrations.MCP_NAME)


def interpreters(claude_settings, codex_toml):
    """A Python update that removes the registered interpreter silently stops every hook."""
    found = []
    hook = next((c for e in CLAUDE_EVENTS for c in _commands(claude_settings, e)
                 if integrations.is_router_cmd(c)), "")
    if hook:
        m = re.match(r'\s*"([^"]+)"|\s*\'([^\']+)\'|\s*(\S+)', hook)
        found.append(("Claude hook", next(g for g in m.groups() if g)))
    for label, cfg in (("Antigravity MCP", jload(P.PATHS["agy_mcp"])), ("Kimi MCP", jload(P.PATHS["kimi_mcp"])),
                       ("Claude desktop MCP", jload(P.claude_desktop_config()))):
        cmd = (mcp_entry(cfg) or {}).get("command")
        if cmd:
            found.append((label, cmd))
    m = re.search(r'\[mcp_servers\.' + re.escape(integrations.MCP_NAME) + r'\]\ncommand = ("(?:[^"\\]|\\.)+")', codex_toml or "")
    if m:
        try:
            found.append(("Codex MCP", json.loads(m.group(1))))  # written with \\ and \u00fa escapes
        except ValueError:
            pass
    return found


# Older Claude Code versions resolve the `haiku` alias (sessions, workers, the Agent tool) to Haiku 4.5: their model
# catalog does not know Haiku 5.5 yet.
CLAUDE_MIN_VERSION = (2, 1, 301)


def _version_tuple(text):
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def report_tools():
    print("== Tools (Antigravity is asked for its model list to check its login: this can take a minute)")
    for info in P.detect().values():
        li = {True: "logged in", False: "NOT logged in", None: ""}[info["logged_in"]]
        line(True, info["label"], f"{info['version'] or ''}  {li}".strip() if info["installed"] else NOT_INSTALLED)
        version = _version_tuple(info["version"]) if info["provider"] == "claude" and info["installed"] else None
        if version and version < CLAUDE_MIN_VERSION:
            line(False, "Claude Code version", f"below {'.'.join(map(str, CLAUDE_MIN_VERSION))}: `haiku` still means "
                                               "Haiku 4.5 -- run `claude update`")


def report_hooks():
    print("\n== Router hooks")
    line(integrations.SHIM_HOOK.is_file(), "hook shim", str(integrations.SHIM_HOOK))
    cs, cx = jload(P.PATHS["claude_settings"]), jload(P.PATHS["codex_hooks"])
    agy = (jload(P.PATHS["agy_hooks"]) or {}).get("router", {})
    missing = [e for e in CLAUDE_EVENTS if not has_hook(cs, e)]
    tool_line("claude", not missing, "Claude prompt/stop/session hooks",
         f"missing {', '.join(missing)} - re-run: {P.command_hint('setup --yes')}" if missing else "")
    tool_line("codex", has_hook(cx, "UserPromptSubmit") and has_hook(cx, "Stop"), "Codex UserPromptSubmit + Stop",
              "(trust once: codex -> /hooks)")
    tool_line("antigravity", "PreInvocation" in agy and "Stop" in agy, "Antigravity PreInvocation + Stop")
    kimi = {event for event, _command in integrations.kimi_router_hooks(P.PATHS["kimi_config"])}
    tool_line("kimi", kimi >= set(integrations.KIMI_EVENTS), "Kimi Code prompt/stop hooks")
    report_transport()
    report_vendor(cs)
    return cs


def report_vendor(claude_settings):
    """Claude Code pointed at another vendor's model: who it is, and what keeps the router's effort from working."""
    own = (claude_settings or {}).get("env")
    env = {**os.environ, **{k: v for k, v in (own if isinstance(own, dict) else {}).items() if isinstance(v, str)}}
    if found := vendors.detect(env):
        advice = vendors.advice(env)
        line(not advice, "Claude Code model vendor", "; ".join(advice) or core.vendor_spec(found)["label"])


def report_transport():
    """One line: command hooks, or http hooks and whether the daemon answers."""
    try:
        from . import daemon
        s = daemon.status() if daemon.transport() == "http" else {"transport": "command"}
    except Exception as exc:  # noqa: BLE001 - a read-only report never fails
        line(False, "Claude hook transport", f"unreadable ({type(exc).__name__})")
        return
    if s["transport"] != "http":
        line(True, "Claude hook transport", f"command (one Python process per hook; faster: {P.command_hint('daemon enable')})")
    elif s["token"] == "mismatch":
        line(False, "Claude hook transport", f"http, but settings.json carries another token - run: {P.command_hint('daemon enable')}")
    elif s["running"]:
        line(True, "Claude hook transport", f"http, daemon pid {s['pid']} on 127.0.0.1:{s['port']} ({s['latency_ms']} ms)")
    else:
        line(False, "Claude hook transport", f"http, but no daemon on 127.0.0.1:{s['port']} (the next Claude session "
             f"starts it, or run: {P.command_hint('daemon start')})")


def report_mcp():
    print("\n== MCP router (hook-less modes)")
    ok = bool(mcp_entry(jload(P.claude_desktop_config())))
    line(ok, "Claude desktop (Chat/Cowork)", "" if ok else "missing - the app rewrites its config from memory: "
         f"close the Claude app, run {P.command_hint('setup --yes')}, reopen it")
    cfg_toml = P.PATHS["codex_config"].read_text(encoding="utf-8", errors="replace") if P.PATHS["codex_config"].exists() else ""
    tool_line("codex", f"[mcp_servers.{integrations.MCP_NAME}]" in cfg_toml, "Codex")
    tool_line("antigravity", bool(mcp_entry(jload(P.PATHS["agy_mcp"]))), "Antigravity")
    tool_line("kimi", bool(mcp_entry(jload(P.PATHS["kimi_mcp"]))), "Kimi Code")
    return cfg_toml


def count_in(folder, test):
    return sum(1 for p in folder.iterdir() if test(p)) if folder.is_dir() else 0


def report_skills(cfg_toml):
    print("\n== Skill hub + agents")
    n_hub = count_in(catalog.HUB, catalog.is_skill_dir)
    line(n_hub > 0, "~/.skills", f"{n_hub} skills")
    for provider, label in (("claude", "Claude links"), ("codex", "Codex links")):
        n = count_in(P.PATHS[f"{provider}_skills"], P.is_link)
        tool_line(provider, n > 0, label, f"{n} links")
    agy_skills = jload(P.PATHS["agy_skills_json"]) or {}
    tool_line("antigravity", any(e.get("path", "").endswith("/.skills") for e in agy_skills.get("entries", [])),
              "Antigravity skills.json")
    cat = jload(catalog.CATALOG) or {}
    line(bool(cat.get("skills")), "catalog.json", f"{len(cat.get('skills', []))} skills, generated {cat.get('generated', '-')}")
    ca = list(P.PATHS["claude_agents"].glob("*-worker-*.md")) if P.PATHS["claude_agents"].is_dir() else []
    tool_line("claude", len(ca) > 0, "Claude worker agents", f"{len(ca)}")
    tool_line("codex", "[agents." in cfg_toml, "Codex worker roles", f"{cfg_toml.count('[agents.')}")
    n_agy = count_in(P.PATHS["agy_agents"], lambda p: (p / "agent.md").is_file())
    tool_line("antigravity", n_agy > 0, "Antigravity worker agents", f"{n_agy}")


def report_command():
    print("\n== trirouter command and quarantine")
    ok, detail = integrations.launcher_status()
    line(ok, "trirouter command", detail)
    try:
        rows = skillscan.entries(apply=False)
    except Exception as exc:  # noqa: BLE001 - a read-only report never fails
        line(False, "quarantine", f"unreadable ({type(exc).__name__})")
        return
    if not rows:
        line(True, "quarantine", "empty")
        return
    due = [r for r in rows if r["purge_at"]]
    nxt = min(due, key=lambda r: r["purge_at"]) if due else None
    tail = f"next purge {nxt['purge_at']:%Y-%m-%d} ({nxt['name']})" if nxt else "retention off, never purged"
    line(True, "quarantine", f"{len(rows)} skill(s); {tail}")


def report_config():
    print("\n== Configuration (~/.trirouter/config.json)")
    cfg = P.read_config(STATE / "config.json")
    line(True, "Decision backend", core.jev_label(cfg)
         + ("" if core.jev_access(cfg)[0] else f" ({P.command_hint('setup --jev-token-stdin')})"))
    report_keys(cfg)
    line(True, "Remote access name", cfg.get("remote_name") or f"not set up ({P.command_hint('remote')})")
    line(True, "Per-account model overrides", "yes" if (STATE / "models.local.json").exists()
         else f"no ({P.command_hint('models')})")
    report_discovery(cfg)
    report_targets()
    return cfg


def report_keys(cfg):
    """How the saved API keys are stored; never prints a key."""
    try:
        for field in secret.KEY_FIELDS:
            state = secret.status(cfg.get(field))
            if state == secret.NONE:
                continue
            label = f"Stored key ({field.split('_')[0]})"
            if state == secret.PROTECTED:
                line(True, label, "protected (Windows DPAPI, this account only)")
            elif state == secret.UNREADABLE:
                line(False, label, "cannot be decrypted on this account - set it again with "
                     f"{P.command_hint('setup --jev-token-stdin')}")
            elif secret.protection_available():
                line(False, label, f"plaintext in config.json - protect it with {P.command_hint('setup --yes')}")
            else:
                private = secret.mode_is_private(STATE / "config.json")
                line(private, label, "plaintext, config.json is owner-only (mode 0600)" if private else
                     f"plaintext and config.json is readable by others - run {P.command_hint('setup --yes')}")
        for bak in secret.backups_with_plaintext(STATE / "config.json"):
            line(False, f"Plaintext key in {bak.name}", f"remove it with {P.command_hint('setup --yes')}")
    except Exception as exc:  # noqa: BLE001 - a read-only report never fails
        line(False, "Stored keys", f"unreadable ({type(exc).__name__})")


def report_discovery(cfg):
    """The daily model check: on or off, and when it last ran with what outcome."""
    try:
        from . import discovery
        auto = discovery.auto_enabled(cfg)
        last = discovery.last_check()
    except Exception as exc:  # noqa: BLE001 - a read-only report never fails
        line(False, "Daily model check", f"unreadable ({type(exc).__name__})")
        return
    mode = "on" if auto else f"off ({P.command_hint('models --auto=on')})"
    if not last:
        line(True, "Daily model check", f"{mode}; no check yet ({P.command_hint('models --discover')})")
        return
    when, changed, results = last
    unchecked = sorted(p for p, r in results.items() if r.get("status") != "checked")
    detail = f"{mode}; last {when.replace('T', ' ')}, {'models changed' if changed else 'no change'}"
    if unchecked:
        detail += f"; could not check {', '.join(unchecked)}"
    line(True, "Daily model check", detail)


def report_targets():
    """Models targets.json names that their tool no longer offers, with the model the router uses instead."""
    try:
        from . import discovery
        named, warnings = discovery.check_targets()
    except Exception as exc:  # noqa: BLE001 - a read-only report never fails
        line(False, "Target models", f"unreadable ({type(exc).__name__})")
        return
    if not warnings:
        line(True, "Target models", f"all {named} models named in targets.json are available")
    for text in warnings:
        line(False, "Target model", text)


def report_interpreters(claude_settings, cfg_toml):
    found = interpreters(claude_settings, cfg_toml)
    if found:
        print("\n== Interpreter used by hooks and MCP")
    for label, exe in found:
        line(Path(exe).is_file(), label, exe if Path(exe).is_file() else
             f"{exe} is gone (Python updated or removed?) - re-run: {P.command_hint('setup --yes')}")


def report_sync():
    """Generated files that no longer match the sources (read-only: sync.items with apply=False)."""
    from . import sync
    print("\n== Generated files (tab completion, agents, skill catalog"
          + (", docs/cli.md, pre-commit hook)" if sync.is_checkout() else ")"))
    for label, stale, detail in sync.items(apply=False):
        optional = label in sync.LOCAL_SETTINGS and not detail.startswith("failed")
        hint = f" - {'only to change trirouter itself' if optional else 'run'}: {P.command_hint('sync')}" if stale else ""
        line(not stale or optional, label, detail + hint)


def report_remote(cfg):
    if not cfg.get("remote_name"):
        return
    print(f"\n== Remote access \"{cfg['remote_name']}\"")
    for tool, ok, detail in remote.status():
        line(ok, tool, detail)


def last_prompts(log):
    """{provider: time of its newest routed prompt} over the log's last 500 lines. A row without a provider (a
    swallowed hook error is logged as just a time and a message) is no provider's prompt and is left out."""
    return {e["provider"]: e.get("ts") for e in _jsonl(log, 500) if isinstance(e.get("provider"), str)}


def _jsonl(path, limit):
    """The JSON objects among the file's last `limit` lines; a line that is not one is skipped."""
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-limit:]
    except OSError:
        return []
    rows = []
    for raw in lines:
        try:
            row = json.loads(raw)
        except ValueError:  # a torn line: two hooks wrote at once
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def delegation_compliance(routed, subagents):
    """{"followed", "elsewhere", "in_session"} over the routed Claude turns that named a worker: did the
    model start that worker before the session's next prompt? Matched by prompt_id when both have one."""
    counts = {"followed": 0, "elsewhere": 0, "in_session": 0}
    turns = [e for e in routed if e.get("provider") == "claude" and e.get("session") and e.get("ts")]
    for i, e in enumerate(turns):
        if not e.get("target_agent"):
            continue
        nxt = next((t["ts"] for t in turns[i + 1:] if t["session"] == e["session"]), "9999")
        started = [s.get("agent_type") for s in subagents if s.get("session") == e["session"]
                   and s.get("event") != "PostToolUse"
                   and ((s.get("prompt_id") == e["prompt_id"]) if s.get("prompt_id") and e.get("prompt_id")
                        else e["ts"] <= s.get("ts", "") < nxt)]
        key = "followed" if e["target_agent"] in started else "elsewhere" if started else "in_session"
        counts[key] += 1
    return counts


def _days_ago(days, now=None):
    """The timestamp `days` days before `now` (default: the current time), as the logs write it."""
    return ((now or datetime.datetime.now()) - datetime.timedelta(days=days)).strftime(P.TIMESTAMP)


GUARD_DAYS = 7


def guard_summary(rows, days=GUARD_DAYS, now=None):
    """{"deny", "model", "prompts"} over the guard log's last `days` days: subagent calls denied over the routed
    budget, agents on the session's model given the routed worker's family, and the distinct prompts involved."""
    since = _days_ago(days, now)
    recent = [r for r in rows if isinstance(r, dict) and str(r.get("ts", "")) >= since]
    return {"deny": sum(r.get("action") == "deny" for r in recent),
            "model": sum(r.get("action") == "model" for r in recent),
            "prompts": len({r.get("prompt_id") for r in recent if r.get("prompt_id")})}


def report_guard(cfg=None):
    """The PreToolUse agent guard's actions (~/.trirouter/logs/guard.jsonl), next to the delegation compliance."""
    guard = (cfg or {}).get("guard")
    if isinstance(guard, dict) and guard.get("agents") is False:
        line(True, "Agent guard", "off (config.json guard.agents = false)")
        return
    c = guard_summary(_jsonl(STATE / "logs" / "guard.jsonl", 5000))
    line(True, "Agent guard", f"last {GUARD_DAYS} days: {c['deny']} subagent call(s) denied over the routed budget, "
         f"{c['model']} given the routed worker's model ({c['prompts']} prompt(s))")


SESSION_MODEL_DAYS = 7
OPUS_SHARE_HINT_PCT = 50
COSTLY_FAMILIES = ("opus", "fable")


def session_model_share(rows, days=SESSION_MODEL_DAYS, now=None):
    """(prompts that ran in an opus or fable session, Claude prompts with a known session model) in the last `days` days."""
    since = _days_ago(days, now)
    models = [r["session_model"] for r in rows if r.get("provider") == "claude" and r.get("session_model")
              and str(r.get("ts", "")) >= since]
    return sum(core.claude_family(m) in COSTLY_FAMILIES for m in models), len(models)


def report_session_model(now=None):
    """Share of the week's Claude prompts in an opus or fable session: the biggest cost lever is the session's model."""
    costly, total = session_model_share(_jsonl(STATE / "logs" / "routing.jsonl", 5000), now=now)
    if not total:
        line(True, "Claude session model", f"no Claude prompt logged in the last {SESSION_MODEL_DAYS} days")
        return
    pct = round(100 * costly / total)
    detail = f"last {SESSION_MODEL_DAYS} days: {costly}/{total} Claude prompts ({pct}%) ran in an opus or fable session"
    default = core.claude_family(P.read_json(P.PATHS["claude_settings"], {}, "utf-8-sig", dict).get("model"))
    if pct > OPUS_SHARE_HINT_PCT and default in ("haiku", "sonnet"):
        detail += f" - new sessions already start on {default}: these were switched by hand (/model or the app's menu)"
    elif pct > OPUS_SHARE_HINT_PCT:
        detail += f" - sessions on sonnet cost less, the router still escalates: {P.command_hint('models --main=sonnet')}"
    line(pct <= OPUS_SHARE_HINT_PCT, "Claude session model", detail)


def report_activity():
    print("\n== Router activity (~/.trirouter/logs/routing.jsonl)")
    last = last_prompts(STATE / "logs" / "routing.jsonl")
    for p, ts in sorted(last.items()):
        line(True, f"last {p} prompt", ts)
    if not last:
        line(True, "no routed prompt logged yet", "start a new session in a connected tool")
    sub_log = STATE / "logs" / "subagents.jsonl"
    if not sub_log.exists():
        line(True, "Delegation compliance", "no SubagentStart data yet")
    else:
        c = delegation_compliance(_jsonl(STATE / "logs" / "routing.jsonl", 500), _jsonl(sub_log, 2000))
        total = sum(c.values())
        line(True, "Delegation compliance", f"{c['followed']}/{total} turns used the advised worker, "
             f"{c['elsewhere']} another agent, {c['in_session']} answered in-session" if total else "no advised worker yet")
    report_session_model()
    report_guard(P.read_config(STATE / "config.json"))


def main():
    report_tools()
    claude_settings = report_hooks()
    cfg_toml = report_mcp()
    report_skills(cfg_toml)
    report_command()
    report_sync()
    cfg = report_config()
    report_interpreters(claude_settings, cfg_toml)
    report_remote(cfg)
    report_activity()

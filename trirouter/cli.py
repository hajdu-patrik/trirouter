"""trirouter command line (`trirouter <command>`, `python -m trirouter <command>`, `python install.py`, which runs setup
without a command). Commands and help texts live in manual.py, flag validation in cliparse.py."""
import json
import os
import sys
from pathlib import Path

from . import (__version__, banner, catalog, cliparse, completion, core, discovery, doctor, hub, integrations,
               interrupt, manual, platforms as P, remote, secret, skillscan, sync)

CONFIG = P.STATE / "config.json"
ALL = P.PROVIDER_NAMES
ON_WORDS = ("on", "1", "true", "yes")

FLAGS, POSITIONAL, YES, DRY = {}, [], False, False
STEPS = set(manual.STEPS)  # the setup steps this run takes (--only / --skip)


def program_name():
    """`trirouter` when started through the launcher (it sets TRIROUTER_PROG), else how it was started."""
    if os.environ.get("TRIROUTER_PROG"):
        return os.environ["TRIROUTER_PROG"]
    name = Path(sys.argv[0] or "").name.lower()
    if name in ("trirouter", "trirouter.exe", "trirouter.py"):  # the launcher or a pip console script
        return "trirouter"
    return "python install.py" if name == "install.py" else "python -m trirouter"


def configure(inv):
    """Publishes a parsed invocation to the module-level state the commands read."""
    global FLAGS, POSITIONAL, YES, DRY, STEPS
    FLAGS, POSITIONAL = inv.flags, inv.positional
    YES = "--yes" in FLAGS
    DRY = "--dry-run" in FLAGS
    only = name_list("--only", manual.STEPS, inv.key)
    STEPS = set(only or manual.STEPS) - set(name_list("--skip", manual.STEPS, inv.key) or ())


def name_list(flag, allowed, command):
    """A comma-separated flag's names, or None when it is not given; an unknown name is a usage error."""
    value = FLAGS.get(flag)
    if not value:
        return None
    names = list(dict.fromkeys(p.strip().lower() for p in value.split(",") if p.strip()))
    bad = [p for p in names if p not in allowed]
    if not names or bad:
        raise cliparse.UsageError(f"{command}: {flag} must name only {', '.join(allowed)}",
                                  cliparse.suggest(bad[0], allowed) if bad else "")
    return names


def say(msg=""):
    print(msg, flush=True)


def interactive():
    """stdin is a real console, not a pipe, a file or NUL."""
    return P.is_terminal(sys.stdin)


ask_line = interrupt.ask_line  # input() that steps the Ctrl+D key watcher aside; Ctrl+D / Ctrl+C end the command


def ask(question, default="y"):
    """--yes answers every question with its default; without a terminal every answer is "no"."""
    if YES:
        return default.lower().startswith("y")
    if not interactive():
        return False
    ans = ask_line(f"{question} [{'Y/n' if default.lower().startswith('y') else 'y/N'}] ").strip().lower()
    return (ans or default).startswith("y")


def load_config():
    return P.read_config(CONFIG)


def save_config(cfg):
    if not DRY:
        secret.write_config(CONFIG, cfg)


def report(lines, indent=""):
    """Prints the (tool, ok, message) lines; the number that failed."""
    for tool, ok, msg in lines:
        say(f"{indent}[{'OK' if ok else '!!'}] {tool}: {msg}")
    return sum(not ok for _, ok, _ in lines)


def print_report(found):
    say(f"\n{'Tool':<26}{'Installed':<11}{'Logged in':<11}Version")
    for info in found.values():
        li = {True: "yes", False: "NO", None: "unknown"}[info["logged_in"]] if info["installed"] else "-"
        say(f"{info['label']:<26}{'yes' if info['installed'] else 'no':<11}{li:<11}{info['version'] or ''}")


def wait_for_login(provider, info):
    """Asks until the tool is logged in or the user skips it; `info` is refreshed in place."""
    spec = P.PROVIDERS[provider]
    while info["logged_in"] is False and not YES and interactive():
        say(f"\n  {spec['label']} is installed but NOT logged in. In another terminal run:\n      {spec['login']}")
        if ask_line("  Press Enter when done (s = skip this tool): ").strip().lower() == "s":
            break
        info.update(P.detect_one(provider))


def detect_and_login(chosen, skip=()):
    say("== 1/5  Detecting AI tools (this can take a minute: Antigravity is asked for its model list)")
    found = P.detect()
    print_report(found)
    wanted = [p for p in found if p not in skip and (chosen is None or p in chosen)]
    for p in wanted:
        if found[p]["installed"]:
            wait_for_login(p, found[p])
        else:
            say(f"\n  {P.PROVIDERS[p]['label']} is not installed - optional. Install: {P.PROVIDERS[p]['install']}")
    ready = [p for p in wanted if found[p]["installed"] and found[p]["logged_in"] is not False]
    if DRY and chosen is not None and ready != chosen:  # a preview of named tools works without them (CI)
        say(f"\n  Dry run: previewing {', '.join(p for p in chosen if p not in ready)} as well; "
            "a real run skips a tool that is not installed or not logged in.")
        ready = list(chosen)
    say(f"\n  Tools to connect: {', '.join(ready) or 'none'}")
    return ready


def store_jev_key(cfg, key):
    """An OpenRouter key (sk-or-...) reaches JEV through OpenRouter, anything else is a TypeSafe token."""
    cfg["openrouter_api_key" if key.startswith("sk-or-") else "typesafe_api_key"] = key


def jev_backend_label(cfg):
    label = core.jev_label(cfg)
    return label if core.jev_access(cfg)[0] else \
        f"{label} (add JEV later: pipe a TypeSafe token or OpenRouter key into `trirouter setup --jev-token-stdin`)"


def configure_jev(cfg):
    say("\n== 2/5  JEV / TypeSafe (the routing decision engine)")
    token = None
    if "--jev-token-stdin" in FLAGS:
        token = read_stdin().partition("\n")[0].strip()
        if not token:
            say("  --jev-token-stdin: no key on standard input.")
    if token:
        store_jev_key(cfg, token)
    elif any(os.environ.get(env) for _, env, _ in core.JEV_KEYS):
        say("  Using the JEV key from the environment.")
    elif core.jev_access(cfg)[0]:
        say("  A JEV key is already configured.")
    elif secret.UNREADABLE in (secret.status(cfg.get(k)) for k in secret.KEY_FIELDS):
        say("  The stored JEV key cannot be decrypted on this account (copied from another machine or user?): "
            "give it again with --jev-token-stdin.")
    elif not YES and interactive():
        token = interrupt.ask_secret("  TypeSafe token or OpenRouter key (input hidden; Enter = built-in local model): ").strip()
        if token:
            store_jev_key(cfg, token)
    say("  Backend: " + jev_backend_label(cfg))


def scan_settings(cfg, persist):
    """config.json's skillscan block plus --allow-skill / --scan-llm; flags are saved only when applying."""
    sc = dict(cfg.get("skillscan") or {})
    if names := FLAGS.get("--allow-skill"):
        sc["allow"] = sorted(set(sc.get("allow") or []) | {n.strip() for n in names.split(",") if n.strip()})
    if llm := FLAGS.get("--scan-llm"):
        sc["llm"] = llm in ON_WORDS
    if days := FLAGS.get("--quarantine-days"):
        sc["quarantine_days"] = int(days)
    if persist and sc != (cfg.get("skillscan") or {}):
        cfg["skillscan"] = sc
        save_config(cfg)
    link_settings(cfg, persist)
    hub.SCAN = {"llm": bool(sc.get("llm")), "allow": tuple(sc.get("allow") or ()),
                "accept_flagged": "--accept-flagged" in FLAGS,  # one-off, never saved
                "quarantine_days": skillscan.configured_days({"skillscan": sc})}
    hub.CHOOSE = choose_quarantine


def link_settings(cfg, persist):
    """config.json skills.catalog_only plus --catalog-only (`none` clears it); saved only when applying."""
    sk = dict(cfg.get("skills") or {})
    if value := FLAGS.get("--catalog-only"):
        sk["catalog_only"] = [] if value.strip().lower() == "none" else catalog.parse_patterns(value)
        names = hub.catalog_only_matches(sk["catalog_only"])
        say(f"  Catalog-only: {len(names)} hub skill(s) match {', '.join(sk['catalog_only']) or '(no pattern)'}"
            + (" - not linked into Claude/Codex, served through the catalog" if names else ""))
    if persist and sk != (cfg.get("skills") or {}):
        cfg["skills"] = sk
        save_config(cfg)
    hub.LINK = {"catalog_only": tuple(catalog.parse_patterns(sk.get("catalog_only") or []))}


def choose_quarantine(items):
    """One question for all undecided DO_NOT_INSTALL skills: the set of names to quarantine, or None when
    nobody can be asked (--yes, no terminal). Anything but an explicit choice keeps the skills."""
    if YES or not interactive():
        return None
    say(f"\n{len(items)} skill(s) rated {skillscan.BLOCK} (review one: {skillscan.EXE} scan \"<path>\"):")
    for n, it in enumerate(items, 1):
        say(f"  {n}. {it['name']} (risk {it['score']}, max {it['max_severity']})")
    names = [it["name"] for it in items]
    while True:
        ans = ask_line("Quarantine these skills? [a]ll / [n]one / [s]elect (default: none) ").strip().lower()
        if ans in ("", "n", "none"):
            return set()
        if ans in ("a", "all"):
            return set(names)
        if ans not in ("s", "select"):
            say("  Please answer a, n or s.")
            continue
        picked = select_numbers(len(items))
        if picked is None:
            continue
        chosen = {names[i] for i in picked}
        say("  quarantine: " + (", ".join(n for n in names if n in chosen) or "-"))
        say("  keep:       " + (", ".join(n for n in names if n not in chosen) or "-"))
        if ask_line("Go ahead? [y/N] ").strip().lower().startswith("y"):
            return chosen


def select_numbers(count):
    """Asks for numbers like 1,3,5-8 until they are valid; the zero-based indexes, or None when the answer is empty."""
    while True:
        text = ask_line("Numbers to quarantine (e.g. 1,3,5-8; Enter = none): ").strip()
        if not text:
            return None
        try:
            picked = skillscan.parse_selection(text, count)
        except ValueError as exc:
            say(f"  {exc}.")
            continue
        if picked:
            return picked


def skipped(*steps):
    """Says so when none of these setup steps runs this time."""
    if STEPS.isdisjoint(steps):
        say(f"  Skipped (--only / --skip): {', '.join(steps)}")
        return True
    return False


def connect(providers, cfg):
    """Setup steps 3 and 4: (files that could not be written, files changed)."""
    say("\n== 3/5  Hooks + MCP server + the trirouter command")
    w = integrations.install(providers, apply=not DRY, quiet=True, launcher="launcher" in STEPS,
                             hooks="hooks" in STEPS, mcp="mcp" in STEPS)
    changes = w.changes + setup_completion()
    if not skipped("hooks", "mcp", "launcher", "completion") and not changes and not w.failed:
        say("  Already connected: nothing to change.")
    say("\n== 4/5  Shared skill folder (~/.skills) and worker agents")
    if skipped("migrate", "skills", "agents"):
        return w.failed, changes
    hub.PROVIDERS = tuple(providers)
    hub.APPLY = not DRY
    scan_settings(cfg, persist=not DRY)
    hub.SCAN["brief"] = True
    hub.FAILED.clear()
    if "migrate" in STEPS:
        migrate_skills()
    link_hub(brief=True, skills="skills" in STEPS, agents="agents" in STEPS)
    return w.failed + len(hub.FAILED), changes


def migrate_skills():
    """Preview, one question, move; silent when no tool has a skill outside the hub."""
    movable, skipped = hub.migrate_plan()
    hub.APPLY = False
    if movable or skipped:
        say("  Skills that would move into ~/.skills (each replaced by a link, so every tool keeps it):")
        hub.cmd_migrate()
    hub.APPLY = not DRY and bool(movable) and ask("  Move them now?", "y")
    if hub.APPLY:
        hub.cmd_migrate()
    hub.APPLY = not DRY


def link_hub(brief=False, skills=True, agents=True):
    """Setup step 4 and `skills`: link the scanned hub, purge the expired quarantine, regenerate the agents and
    rebuild the catalog (when applying), then report the skill folders."""
    if skills:
        hub.cmd_link()
        skillscan.purge_expired(apply=hub.APPLY, days=hub.SCAN.get("quarantine_days"))
    if agents:
        hub.cmd_agents()
    if skills and hub.APPLY:
        hub.cmd_catalog()
    hub.cmd_doctor(brief)


def ask_remote_name(cfg):
    default = cfg.get("remote_name") or P.hostname()
    if YES or not interactive():
        return default
    return ask_line(f"  Name shown on your other devices [{default}]: ").strip() or default


def extras(providers, cfg, changed):
    """Setup step 5, whose questions only a run that connected something asks; the number of steps that failed."""
    say("\n== 5/5  Optional extras")
    failed = 0
    if skipped("remote", "dictation"):
        return failed
    name = FLAGS.get("--remote") if "remote" in STEPS else None
    offer_remote = "remote" in STEPS and changed and not YES and not cfg.get("remote_name")
    if name or (offer_remote and ask("  Set up remote access (control this computer from a phone / another device)?", "n")):
        if not isinstance(name, str):
            name = ask_remote_name(cfg)
        failed = report(remote.setup(name, providers, apply=not DRY, workdir=remote_workdir(cfg)), indent="  ")
    elif not offer_remote and "remote" in STEPS:
        say(f"  Remote access: `{P.command_hint('remote')}`")
    if "dictation" not in STEPS:
        return failed
    say("  Speech-to-text (dictation into any app): see docs/speech-to-text.md")
    offer_handy = changed and P.IS_WINDOWS and not YES and not DRY and not P.find_exe("handy")
    if offer_handy and ask("  Install Handy (offline dictation) with winget now?", "n"):
        with interrupt.question():
            P.call(["winget", "install", "--id", "cjpais.Handy", "-e", "--accept-source-agreements",
                    "--accept-package-agreements"])
    return failed


def remote_workdir(cfg):
    wd = FLAGS.get("--workdir")
    return str(Path(wd).expanduser().resolve()) if wd else (cfg.get("remote_workdir") or str(P.REPO))


def next_steps(providers, failed, changed):
    """The one-time steps follow a run that changed something; after any other a line says all is well."""
    done = f"\nDone, but {failed} step(s) failed: see [FAIL] / [!!] above." if failed else "\nDone."
    if not changed:
        say(f"{done} Connected: {', '.join(providers)}. Decisions: {core.jev_label(load_config())}.")
        say(f"  Health check any time: {P.command_hint('doctor')}")
        return
    say(f"{done} Next steps:")
    if "codex" in providers:
        say("  * Codex runs a new or changed hook only after you trust it once: run `codex`, type /hooks, trust the router hooks.")
    if "claude" in providers:
        say("  * Claude desktop Chat/Cowork: restart the app, then add to Settings > Profile > Personal preferences:")
        say('      "Before answering any new request, call the trirouter route_prompt tool with my message and follow its instructions."')
    if not DRY and "launcher" in STEPS:
        say("  * The `trirouter` command is installed: reopen your terminal (a new PATH is only seen by new terminals), "
            "then run `trirouter help`.")
    if "completion" in STEPS and not DRY:
        say("  * Tab completion is installed: in a new terminal type `trirouter ` and press Tab to complete commands, "
            "flags and values (`trirouter uninstall` removes it).")
    say(f"  * New and retired models are picked up once a day by themselves; `{P.command_hint('models')}` checks "
        "now which models your accounts can use.")
    say(f"  * Health check any time: {P.command_hint('doctor')}")


def set_model_auto(value):
    cfg = load_config()
    on = value.strip().lower() in ON_WORDS
    cfg["model_discovery"] = dict(cfg.get("model_discovery") or {}, auto=on)
    save_config(cfg)
    say(f"Daily model check: {'on' if on else 'off'}" + (" (dry run: not saved)" if DRY else " (saved in config.json)"))


def set_claude_models(main, sub):
    """`models --main / --subagent-model`: Claude Code's default model for new sessions (settings.json `model`) and for
    subagents that name none (env CLAUDE_CODE_SUBAGENT_MODEL); remembered and re-applied by setup, "off" removes it."""
    try:
        w = integrations.Writer(not DRY)
        integrations.claude_model_settings(w, main, sub)
    except (ValueError, integrations.BadConfig) as exc:
        say(f"[!!]  {exc}")
        return 1
    if not DRY:
        cfg = load_config()
        claude = dict(cfg.get("claude") or {})
        for key, value in (("main_model", main), ("subagent_model", sub)):
            if value is not None:
                claude[key] = value
        cfg["claude"] = claude
        save_config(cfg)
    if main and main != "off":
        say(f"New Claude Code sessions start on {main}; the router hands harder work to stronger workers. "
            "A running session keeps its model until /model.")
    return 0


def apply_model_settings():
    """--main / --subagent-model / --auto; the exit status when they were the whole command, None when a check follows."""
    main, sub, auto = (FLAGS.get(f) for f in ("--main", "--subagent-model", "--auto"))
    check_follows = "--discover" in FLAGS
    if main or sub:
        code = set_claude_models(main and main.strip().lower(), sub and sub.strip().lower())
        if code or not (check_follows or auto):
            return code
    if auto:
        set_model_auto(auto)
        if not check_follows:
            return 0
    return None


def run_models():
    code = apply_model_settings()
    if code is not None:
        return code
    mode = "discover" if "--discover" in FLAGS else "probe"
    say(("Daily model check" if mode == "discover" else "Full model check (every Codex model gets a one-word prompt, "
         "about 10-60 s each)") + (" - dry run, nothing is saved" if DRY else ""))
    if not DRY and not discovery.acquire_lock():
        say("Another model check is running (perhaps the daily one in the background); try again in a few minutes.")
        return 1
    try:
        outcome = discovery.run(mode, apply=not DRY, say=say)
    finally:
        if not DRY:
            discovery.release_lock()
    say("\nResult:")
    for line in discovery.summary_lines(outcome["results"]):
        say(f"  {line}")
    if outcome["changed"]:
        say(f"{'Would save' if DRY else 'Saved'} to {discovery.local_file()}")
    else:
        say("Nothing to change.")
    for text in discovery.check_targets()[1]:
        say(f"[!!]  {text}")
    return 0


def run_daemon(key):
    from . import daemon
    sub = key.split()[1] if " " in key else "status"
    if sub in ("enable", "disable"):
        said = []
        getattr(daemon, sub)(apply=not DRY, say=lambda m: (said.append(m), say(m)))
        return 1 if any(m.startswith("[!!]") for m in said) else 0
    if sub == "start":
        ok = daemon.start()
        say(f"hook daemon: {'running' if ok else 'did not start'} (127.0.0.1:{daemon.configured_port()})"
            + ("" if ok else f" - see {daemon.log_file()}"))
        return 0 if ok else 1
    if sub == "stop":
        ok = daemon.stop()
        say("hook daemon: stopped" if ok else "hook daemon: still running")
        return 0 if ok else 1
    st = daemon.status()
    say(f"transport: {st['transport']}")
    if st["running"]:
        say(f"daemon:    running, pid {st['pid']}, 127.0.0.1:{st['port']}, answered in {st['latency_ms']} ms, "
            f"since {st['started']}")
    else:
        say(f"daemon:    not running (127.0.0.1:{st['port']})")
    say(f"token:     {st['token']}")
    return 0


def run_learn():
    from . import distill
    rep = distill.train(apply=not DRY)
    for line in distill.report_lines(rep):
        say(line)
    if DRY:
        say("Dry run: nothing saved.")
    return 0


def setup_completion():
    """Setup step: tab completion for the current shell (and PowerShell on Windows); the number of files changed. Without
    the step the profiles are left alone and only scripts installed earlier are refreshed to match the commands."""
    if "completion" not in STEPS:
        return len(completion.refresh(apply=not DRY, say=lambda m: say("  " + m)))
    shells, lines = completion.setup_shells(), []
    changes = completion.install(shells, apply=not DRY, say=lines.append)
    shown = [line for line in lines if not line.startswith("[OK]")]
    if shown:
        say(f"  Tab completion ({', '.join(shells)}):")
    for line in shown:
        say("  " + line)
    return changes


def run_skills():
    found = P.detect(deep=False)
    cfg = load_config()
    hub.PROVIDERS = tuple(p for p, i in found.items() if i["installed"] and p not in core.disconnected(cfg))
    hub.APPLY = "--apply" in FLAGS and not DRY
    scan_settings(cfg, persist=hub.APPLY)
    hub.FAILED.clear()
    link_hub()
    if not hub.APPLY:
        say(f"\nPreview only. Re-run with --apply to write the changes: {P.command_hint('skills --apply')}")
    return 1 if hub.FAILED else 0


ROUTE_KEYS = ("provider", "model", "effort", "thinking", "agent", "tier", "task", "difficulty", "extra_agents",
              "destructive", "skill", "verify", "lang", "backend", "text", "note")


def read_stdin():
    """'' for an interactive terminal: never wait for typing."""
    stream = sys.stdin
    if stream is None or P.is_terminal(stream):
        return ""
    data = stream.buffer.read() if hasattr(stream, "buffer") else stream.read()
    return data.decode("utf-8-sig", errors="replace") if isinstance(data, bytes) else data


def route_decision(prompt, provider):
    """No side effects: no queue state, no routing log. #norouter / #privat never leave this machine."""
    out = dict.fromkeys(ROUTE_KEYS)
    out.update(provider=provider, extra_agents=0, text="")
    if core.is_private(prompt):
        out.update(destructive=core.is_destructive(prompt), lang=core.lang.detect(prompt), note=core.PRIVATE_NOTE)
        return out
    d, text, hit, error = core.route(prompt, provider)
    out.update(model=d.get("route_model"), effort=d.get("route_effort") or d.get("effort"),
               thinking=d.get("thinking"), agent=d.get("target_agent"), tier=d["primary"],
               task=d["task"], difficulty=d["level"], extra_agents=d.get("extra_agents", 0), destructive=bool(hit),
               skill=d.get("skill"), verify=d.get("verify") or None, lang=d["lang"], backend=d.get("backend"), text=text)
    if error:  # only the exception type: its message could carry request details
        out["note"] = f"JEV unavailable ({error.split(':', 1)[0]}); the built-in classifier decided."
    return out


def run_route(argv):
    """Exit codes: 0 success, 2 usage error, 1 unexpected error. The prompt is every non-flag word (or stdin)."""
    prog = program_name()
    try:
        flags, words = cliparse.parse_flags(manual.COMMANDS["route"], argv, prog)
    except cliparse.UsageError as exc:
        return usage_error(exc, prog)
    if flags.get("--help"):
        print(manual.render_help("route", prog))
        return 0
    try:
        prompt = (" ".join(words) if words else read_stdin()).strip()
        if not prompt:
            return usage_error(cliparse.UsageError("route: empty prompt (give it as arguments or on stdin)",
                                                   f"Run `{prog} help route` for the usage."), prog)
        result = route_decision(prompt, flags.get("--provider", "claude"))
    except Exception as exc:  # noqa: BLE001 - stable exit code; never print details (could hold secrets)
        print(type(exc).__name__, file=sys.stderr)
        return 1
    if "--json" in flags:
        print(json.dumps(result))  # ASCII-escaped, safe for any console code page
    elif result["text"]:
        print(result["text"])
    return 0


def welcome():
    """The banner; a status line that says whether setup has run. False, and nothing, outside a terminal."""
    if any(integrations.has_router_hooks(path()) for path in integrations.HOOK_FILES.values()):
        status = f"Active, decisions by: {core.jev_label(load_config())}"
    else:
        status = "Not set up yet: run `python install.py`"
    text = banner.render(status)
    if text:
        say(text)
    return bool(text)


def run_setup():
    if not (YES or DRY or interactive() or "--jev-token-stdin" in FLAGS):
        say("setup rewrites your tools' config files, so it runs only from a terminal or with --yes: nothing changed.\n"
            f"Preview: {P.command_hint('setup --dry-run')}")
        return 1
    welcome()
    say("trirouter setup" + (" (dry run - nothing will be changed)" if DRY else ""))
    chosen = name_list("--providers", ALL, "setup")
    off = core.disconnected(load_config())
    if chosen is None and off:
        say(f"Left alone, switched off by `providers disable`: {', '.join(off)} "
            f"(`{P.command_hint('providers enable ' + ' '.join(off))}` connects them again).")
    providers = detect_and_login(chosen, skip=off if chosen is None else ())
    if not providers:
        say("\nNo logged-in tool found. Install and log in to at least one of them, then run this again.")
        return 1
    cfg = load_config()
    if "jev" in STEPS:
        configure_jev(cfg)
        save_config(cfg)
    else:
        say("\n== 2/5  JEV / TypeSafe (the routing decision engine)")
        skipped("jev")
    if not DRY:  # setup also migrates: plaintext keys in older backups of config.json are removed
        for p, _fields in secret.scrub_backups(CONFIG, apply=True):
            say(f"  Removed the plaintext key from {p.name}.")
    failed, changes = connect(providers, cfg)
    if not DRY and set(off) & set(providers):
        save_disconnected([p for p in off if p not in providers])
    failed += extras(providers, load_config() if not DRY else cfg, changes > 0)
    next_steps(providers, failed, changes > 0)
    return 1 if failed else 0


def add_remote_folder(value):
    """--add-folder NAME=DIR; False (and why) when NAME or DIR is not usable."""
    name, sep, wd = value.partition("=")
    name, wd = name.strip(), wd.strip()
    if not sep or not remote.valid_folder_name(name) or not wd:
        say(f"--add-folder needs NAME=DIR, NAME made of letters, digits, '.', '_' or '-' (got {value!r})")
        return False
    folder = Path(wd).expanduser().resolve()
    if not folder.is_dir():
        say(f"--add-folder: {folder} is not a folder")
        return False
    if not DRY:
        remote.save_folder(name, folder)
    say(f"{'[DRY] would add' if DRY else 'Added'} remote folder \"{name}\": {folder}")
    return True


def drop_remote_folder(name):
    known = any(f["name"].lower() == name.lower() for f in remote.folders_saved())
    if known and DRY:
        say(f"[DRY] would remove remote folder \"{name}\" and stop its server")
        return True
    if not known or not remote.remove_folder(name):
        say(f"--remove-folder: no remote folder named {name!r}")
        return False
    say(f"Removed remote folder \"{name}\" and its server")
    return True


def change_remote_folders():
    """Applies --remove-folder, then --add-folder, before the services are (re)created; False on a bad value."""
    add, drop = FLAGS.get("--add-folder"), FLAGS.get("--remove-folder")
    return (not drop or drop_remote_folder(drop)) and (not add or add_remote_folder(add))


def run_remote():
    if "--remove" in FLAGS:
        if DRY:
            say("Dry run: would remove the remote-access services (scheduled tasks / launchd / systemd) "
                "and stop the Antigravity and Codex remote daemons.")
            return 0
        lines = remote.remove()
        if not lines:
            say("Remote access was not set up by trirouter: nothing to remove.")
        return 1 if report(lines) else 0
    found = P.detect(deep=False)
    cfg = load_config()
    providers = [p for p, i in found.items() if i["installed"] and p in remote.TOOLS and p not in core.disconnected(cfg)]
    if not providers:
        say("No AI tool is installed: nothing to reach remotely. Install Claude Code, Codex or Antigravity first.")
        return 1
    if not change_remote_folders():
        return 1
    name = FLAGS.get("--name") or cfg.get("remote_name") or P.hostname()
    start = FLAGS.get("--start-session")
    start = start in ON_WORDS if start else None  # None: the saved choice
    return 1 if report(remote.setup(name, providers, apply=not DRY, workdir=remote_workdir(cfg), start_session=start)) else 0


def forget_connections(cfg):
    """Nothing is connected any more: a new setup starts with every tool and with command hooks."""
    before = json.dumps(cfg)
    cfg.pop("disconnected", None)
    if isinstance(cfg.get("hooks"), dict):
        cfg["hooks"].pop("transport", None)
    if json.dumps(cfg) != before:
        save_config(cfg)


def run_uninstall():
    failed = integrations.install(ALL, apply=not DRY, uninstall=True).failed
    hub.APPLY, hub.PROVIDERS = not DRY, ALL
    hub.FAILED.clear()
    hub.remove_agents()
    failed += len(hub.FAILED)
    completion.remove(apply=not DRY, say=say)
    if DRY:
        say("[DRY] remote access: would remove the services and stop the daemons")
        say("[DRY] hook daemon: would stop it")
        say("Dry run: nothing was removed.")
        return 1 if failed else 0
    failed += report(remote.remove())
    from . import daemon  # lazy: no other command needs it
    if not daemon.stop():
        failed += 1
        say("[!!]  hook daemon: still running")
    forget_connections(load_config())
    say("Not everything could be removed: see the [FAIL] / [!!] lines above." if failed else
        "Hooks, MCP entries, worker agents and remote access removed. Your skills stay in ~/.skills (and linked), your "
        "settings, key and log in ~/.trirouter: delete that folder once no open session of a tool uses it any more.")
    return 1 if failed else 0


def run_providers(key):
    if key == "providers disable":
        return disconnect(POSITIONAL)
    if key == "providers enable":
        return reconnect(POSITIONAL)
    found, off = P.detect(deep=False), core.disconnected(load_config())
    say(f"{'TOOL':<14}{'INSTALLED':<11}{'HOOKS':<11}STATE")
    for p in ALL:
        hooked = integrations.has_router_hooks(integrations.HOOK_FILES[p]())
        state = "switched off" if p in off else ("connected" if hooked else "not connected")
        say(f"{p:<14}{'yes' if found[p]['installed'] else 'no':<11}{'yes' if hooked else 'no':<11}{state}")
    say(f"\nSwitch one off / on: {P.command_hint('providers disable <name>')} / "
        f"{P.command_hint('providers enable <name>')}")
    return 0


def reconnect(names):
    """`providers enable`: hooks, MCP entries, skill links, worker agents and (when set up) remote access."""
    found, cfg = P.detect(deep=False), load_config()
    ready, missing = connectable(names, found)
    if not ready:
        return 1
    failed = integrations.install(ready, apply=not DRY, launcher=False).failed
    off = [p for p in core.disconnected(cfg) if p not in ready]
    usable = [p for p in ALL if found[p]["installed"] or p in ready]
    failed += relink_hub(tuple(p for p in usable if p not in off), cfg)
    if cfg.get("remote_name"):
        failed += report(remote.setup(cfg["remote_name"], ready, apply=not DRY, workdir=remote_workdir(cfg)))
    if DRY:
        say("Dry run: nothing was changed.")
        return 1 if failed or missing else 0
    save_disconnected(off)
    say(f"Connected: {', '.join(ready)}.")
    if "codex" in ready:
        say("Codex runs a new hook only after you trust it once: run `codex`, type /hooks, trust the router hooks.")
    return 1 if failed or missing else 0


def connectable(names, found):
    """(the tools to connect, the named ones that are not installed and were reported); a dry run previews them all."""
    missing = [p for p in names if not found[p]["installed"]]
    for p in missing:
        say(f"[!!]  {P.PROVIDERS[p]['label']} is not installed: {P.PROVIDERS[p]['install']}")
    return (list(names) if DRY else [p for p in names if p not in missing]), missing


def save_disconnected(names):
    """Stores the switched-off tools in config.json; the key goes when none is left."""
    cfg = load_config()
    cfg.pop("disconnected", None)
    if names:
        cfg["disconnected"] = names
    save_config(cfg)


def relink_hub(providers, cfg):
    """Skill links and worker agents for exactly these tools, with the saved scan settings; how many could not be made."""
    hub.PROVIDERS = providers
    hub.APPLY = not DRY
    scan_settings(cfg, persist=False)
    hub.SCAN["brief"] = True
    hub.FAILED.clear()
    hub.cmd_link()
    hub.cmd_agents()
    return len(hub.FAILED)


def disconnect(names):
    """`providers disable`: only these tools' hooks, MCP entries and remote services; setup remembers them."""
    w = integrations.install(names, apply=not DRY, uninstall=True, launcher=False)
    if DRY:
        say(f"[DRY] remote access of {', '.join(names)}: would remove the services and stop the daemons")
        say("Dry run: nothing was removed.")
        return 1 if w.failed else 0
    failed = w.failed + report(remote.remove(names))
    save_disconnected(core.disconnected({"disconnected": core.disconnected(load_config()) + names}))
    say(f"Switched off: {', '.join(names)}. setup, remote and the daily model check leave them alone until "
        f"`{P.command_hint('providers enable ' + ' '.join(names))}` connects them again.")
    return 1 if failed else 0


def run_quarantine(key):
    cfg = load_config()
    if key == "quarantine list":
        return quarantine_list(cfg)
    if key == "quarantine restore":
        return quarantine_restore(cfg)
    return quarantine_purge(cfg)


def quarantine_list(cfg):
    rows = skillscan.entries(apply=False, days=skillscan.configured_days(cfg))
    if not rows:
        say("Quarantine is empty.")
        return 0
    now = skillscan.utcnow()
    say(f"{'NAME':<30}{'QUARANTINED':<13}{'PURGED':<28}RISK")
    for r in rows:
        left = f"{r['purge_at']:%Y-%m-%d} ({skillscan.human_left(r['purge_at'] - now)})" if r["purge_at"] else "never"
        risk = f"{r['risk']} ({r['max_severity']})" if r["risk"] is not None else "-"
        say(f"{r['name']:<30}{r['quarantined_at']:%Y-%m-%d}   {left:<28}{risk}")
    say(f"\n{len(rows)} skill(s). Restore one: {P.command_hint('quarantine restore <name>')}")
    return 0


def quarantine_restore(cfg):
    hub.APPLY = not DRY
    restored, problems = skillscan.restore(POSITIONAL, hub.HUB, hub.act)
    for msg in problems:
        say(f"[!!]  {msg}")
    if restored and not DRY:
        sc = dict(cfg.get("skillscan") or {})
        sc["allow"] = sorted(set(sc.get("allow") or []) | set(restored))
        cfg["skillscan"] = sc
        save_config(cfg)
    if restored:
        say(f"Restored {', '.join(restored)}: {'now in' if not DRY else 'would go to'} {hub.HUB} and allowed in "
            f"config.json. Link {'it' if len(restored) == 1 else 'them'} into the tools with "
            f"`{P.command_hint('skills --apply')}`.")
    return 1 if problems else 0


def quarantine_purge(cfg):
    scan_settings(cfg, persist=not DRY)
    days = hub.SCAN["quarantine_days"]
    everything = "--all" in FLAGS
    if everything:
        rows = skillscan.entries(apply=False, days=days)
        if not rows:
            say("Quarantine is empty.")
            return 0
        if not DRY and not YES:
            say(f"This permanently deletes {len(rows)} quarantined skill(s): {', '.join(r['name'] for r in rows)}")
            if not (interactive() and ask_line("Delete them all? [y/N] ").strip().lower().startswith("y")):
                say("Cancelled: nothing deleted.")
                return 1
    elif not days:
        say("Retention is off (quarantine_days = 0): nothing expires. Use --all to delete everything.")
        return 0
    purged = skillscan.purge_expired(apply=not DRY, days=days, everything=everything)
    if everything and len(purged) < len(rows):
        say(f"Not deleted: {len(rows) - len(purged)} of {len(rows)} skill(s), see above.")
        return 1
    if not purged:
        say("Nothing expired.")
    return 0


def show_help(inv, head=True):
    prog = program_name()
    page = manual.render_overview(prog, head) if inv.kind == "overview" else manual.render_help(inv.key, prog)
    say(banner.paint(page))
    return 0


def usage_error(exc, prog):
    print(f"{prog}: {exc}", file=sys.stderr)
    if exc.hint:
        print("  " + exc.hint.replace("\n", "\n  "), file=sys.stderr)
    return 2


def main(argv=None):
    """Runs a command; Ctrl+C / Ctrl+D end it with exit status 130 (see interrupt.run_guarded), a reader that closes the
    pipe early (`| head`) with 1."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # a name outside the code page of a redirected output
    try:
        code = interrupt.run_guarded(_main, argv)
        if sys.stdout:
            sys.stdout.flush()
        return code
    except OSError:
        if not _output_closed():
            raise
        return 1


def _output_closed():
    """True when stdout's reader is gone (Windows reports a plain EINVAL); the unsent rest then goes to the null device,
    or Python would report it again at exit."""
    try:
        print(flush=True)  # a real write: after the failed one the buffer can be empty, and a flush alone succeeds
        return False
    except OSError:
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return True


def _main(argv):
    prog = program_name()
    if argv[:1] == ["route"]:  # before parsing: the prompt text is free-form
        return run_route(argv[1:])
    try:
        inv = cliparse.resolve(argv, prog, install_py=prog == "python install.py")
    except cliparse.UsageError as exc:
        sys.exit(usage_error(exc, prog))
    if inv.kind in ("help", "overview"):
        return show_help(inv, head=bool(argv) or not welcome())
    if inv.kind == "version":
        say(f"trirouter {__version__}")
        return 0
    try:
        configure(inv)
    except cliparse.UsageError as exc:
        return usage_error(exc, prog)
    commands = {"setup": run_setup, "doctor": doctor.main, "skills": run_skills, "models": run_models,
                "remote": run_remote, "uninstall": run_uninstall, "learn": run_learn,
                "sync": lambda: sync.main(FLAGS, say)}
    try:
        if inv.key.startswith("quarantine"):
            return run_quarantine(inv.key)
        if inv.key.startswith("daemon"):
            return run_daemon(inv.key)
        if inv.key.startswith("providers"):
            return run_providers(inv.key)
        return commands[inv.key]() or 0
    except cliparse.UsageError as exc:
        return usage_error(exc, prog)

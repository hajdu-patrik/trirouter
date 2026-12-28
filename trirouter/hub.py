"""Shared skill hub (~/.skills: a link per skill into Claude, Codex and Kimi Code, a skills.json entry for Antigravity) and the
generated worker agents. Never deletes a real folder: only links it can prove it owns are replaced."""
import itertools
import json
import os
import re
from pathlib import Path

from . import catalog, core, platforms as P, skillscan

HOME = P.HOME
HUB = catalog.HUB
REPO_SKILLS = P.PKG / "skills"
AGENT_TEMPLATES = P.PKG / "templates" / "agents"
CLAUDE_SKILLS = P.PATHS["claude_skills"]
CODEX_SKILLS = P.PATHS["codex_skills"]
LEGACY_CODEX_SKILLS = P.CODEX_HOME / "skills"  # Codex's old location, served from ~/.agents/skills
AGY_SKILLS_JSON = P.PATHS["agy_skills_json"]
CLAUDE_AGENTS = P.PATHS["claude_agents"]
CODEX_AGENTS = P.PATHS["codex_agents"]
CODEX_CONFIG = P.PATHS["codex_config"]
AGY_AGENTS = P.PATHS["agy_agents"]
DEFAULT_ROLE = "balanced"
PROVIDERS = P.PROVIDER_NAMES  # narrowed by the installer to what is installed
APP_MANAGED = {"synced"}  # owned by the Claude desktop app
GEN_MARK = "generated-by: trirouter"
TOML_BEGIN, TOML_END = "# >>> trirouter agents (generated - edit trirouter/config/targets.json, not this block)", "# <<< trirouter agents"

APPLY = False
SCAN = {"llm": False, "allow": ()}  # skillscan settings, set by the installer from config.json + flags
# Catalog-only skills (config.json skills.catalog_only) are not linked into Claude or Codex, so their descriptions stay
# out of every session; Antigravity reads the whole hub and keeps seeing them.
LINK = {"catalog_only": ()}
CHOOSE = lambda items: None  # noqa: E731 - the installer's quarantine question: names to quarantine, None: nobody to ask


FAILED = []  # what could not be done in this run


def fail(msg):
    FAILED.append(msg)
    print(f"[FAIL] {msg}")


def act(msg, fn=None):
    print(("[DO]  " if APPLY else "[DRY] ") + msg)
    if APPLY and fn:
        try:
            fn()
        except OSError as exc:  # one folder that cannot be changed must not stop the rest
            fail(f"{msg}: {exc}")


def target_of(p):
    try:
        return Path(os.path.realpath(p))
    except OSError:
        return None


def _first_hop(link):
    """Where the link itself points, a further link there not followed."""
    try:
        raw = os.readlink(link).removeprefix("\\\\?\\")
    except OSError:  # Windows, Python before 3.12: is_link() is also true for a cloud placeholder
        return Path(link)
    hop = Path(link).parent / raw
    return Path(os.path.realpath(hop.parent)) / hop.name


def owned(link):
    """A link we created: it points to the skill of its own name in the hub or in the repo's skills/. Any other link
    into the hub is the user's."""
    if not P.is_link(link):
        return False
    link, target, hop = Path(link), target_of(link), _first_hop(link)
    if target is None:
        return False
    if hop.name == link.name and hop.parent == target_of(HUB):  # a bundled skill there is a link itself: realpath
        return True                                             # ends outside the hub
    if target.name != link.name:
        return False
    return target.parent in (target_of(HUB), target_of(REPO_SKILLS)) or catalog.is_bundled(target, REPO_SKILLS)  # a moved clone's


def _norm_parts(path):
    return tuple(os.path.normcase(x) for x in Path(path).parts)


def _is_checkout_skills_dir(path):
    """<anything>/trirouter/skills, by path components."""
    return _norm_parts(path)[-2:] == (os.path.normcase("trirouter"), "skills")


def ensure_link(link, target, label):
    if P.is_link(link):
        if target_of(link) == target_of(target):
            return
        if owned(link) or not link.exists():
            act(f"{label}: re-point {link} -> {target}", lambda: (P.unlink_dir(link), P.link_dir(link, target)))
        else:
            print(f"[SKIP] {label}: {link} is a foreign link -> {target_of(link)}")
        return
    if link.exists():
        print(f"[SKIP] {label}: {link} is a real folder (name collision with the hub) - resolve manually")
        return
    act(f"{label}: link {link} -> {target}", lambda: P.link_dir(link, target))


def hub_skills():
    return sorted(p for p in HUB.iterdir() if catalog.safe_dir_name(p.name) and catalog.is_skill_dir(p)) if HUB.is_dir() else []


def repo_skills():
    return sorted(p for p in REPO_SKILLS.iterdir() if catalog.safe_dir_name(p.name) and catalog.is_skill_dir(p))


# Real skill folders here are moved into the hub and replaced by a link. App-managed folders stay put.
MIGRATE_SOURCES = {"claude": [CLAUDE_SKILLS], "codex": [CODEX_SKILLS, LEGACY_CODEX_SKILLS],
                   "antigravity": [P.AGY_CONFIG / "skills"]}


def migrate_plan():
    """(folders that can move into the hub, why the other skill folders cannot)."""
    movable, skipped, planned = [], [], set()
    sources = [src for p in PROVIDERS for src in MIGRATE_SOURCES.get(p, [])]
    for d in (d for src in sources if src.is_dir() for d in sorted(src.iterdir())):
        if d.name in APP_MANAGED or d.name.startswith(".") or P.is_link(d) or not d.is_dir():
            continue
        if not catalog.is_skill_dir(d):
            skipped.append(f"{d.name}: no SKILL.md")
        elif not catalog.safe_dir_name(d.name):
            skipped.append(f"{d.name}: unsafe folder name")
        elif (HUB / d.name).exists():
            skipped.append(f"{d.name}: already exists in the hub - resolve manually")
        elif d.name.lower() in planned:  # moved second, it would land inside the first one
            skipped.append(f"{d}: another tool's skill of this name moves into the hub - resolve manually")
        else:
            planned.add(d.name.lower())
            movable.append(d)
    return movable, skipped


def cmd_migrate():
    import shutil
    movable, skipped = migrate_plan()
    for reason in skipped:
        print(f"[SKIP] {reason}")
    for d in movable:
        dest = HUB / d.name

        def move(d=d, dest=dest):
            HUB.mkdir(parents=True, exist_ok=True)
            shutil.move(str(d), str(dest))
            try:
                P.link_dir(d, dest)
            except OSError:  # without the link the tool would lose its skill
                shutil.move(str(dest), str(d))
                raise
        act(f"move {d} -> {dest} (+ junction back)", move)
    print(f"migrate: {len(movable)} skill folder(s) {'moved' if APPLY else 'would be moved'}")


def cmd_link():
    for d in repo_skills():
        ensure_link(HUB / d.name, d, f"hub <- repo '{d.name}'")
    for link in HUB.iterdir() if HUB.is_dir() else []:
        if owned(link) and not link.exists():
            act(f"remove the link to a skill trirouter no longer ships {link}", lambda link=link: P.unlink_dir(link))
    blocked = _scan_hub_skills()
    names = _link_hub_skills(blocked)
    _drop_stale_links(names)
    if "antigravity" in PROVIDERS:
        _register_hub_with_antigravity()
        if still_there := sorted(s.name for s in hub_skills() if s.name in blocked):
            print(f"[WARN] Antigravity reads the whole {HUB} folder, blocked skills included: move them out to hide "
                  f"them there too ({', '.join(still_there)})")


def _scan_hub_skills():
    """Bundled skills ship with trirouter and are reviewed in this repository, so only the others are scanned."""
    if HUB.is_dir() and (odd := sorted(p.name for p in HUB.iterdir() if catalog.is_skill_dir(p) and not catalog.safe_dir_name(p.name))):
        print(f"[WARN] left out, rename the folder to letters, digits, . _ - only: {', '.join(map(repr, odd))}")
    skillscan.restore_allowed(HUB, SCAN.get("allow", ()), act)
    bundled = target_of(REPO_SKILLS)
    third_party = [s for s in hub_skills() if bundled is None or bundled not in (target_of(s) or s).parents]
    return skillscan.gate(third_party, act, APPLY, llm=SCAN.get("llm", False), allow=SCAN.get("allow", ()),
                          choose=CHOOSE if APPLY else (lambda items: None),
                          accept_flagged=SCAN.get("accept_flagged", False), brief=SCAN.get("brief", False))


def _catalog_only_skills(patterns):
    """Hub skills (never the bundled ones) whose folder name matches a pattern."""
    return [s for s in hub_skills() if catalog.is_catalog_only(s, patterns, REPO_SKILLS)]


def catalog_only_matches(patterns):
    """Names of the current hub skills a pattern list would make catalog-only (a preview for the CLI)."""
    return sorted(s.name for s in _catalog_only_skills(catalog.parse_patterns(patterns)))


def _link_hub_skills(blocked=frozenset()):
    names = set()
    claude_is_hub, codex_is_hub = (target_of(d) == target_of(HUB) for d in (CLAUDE_SKILLS, CODEX_SKILLS))
    skipped = {s.name for s in _catalog_only_skills(catalog.parse_patterns(LINK.get("catalog_only")))}
    # a dry run has not linked the repo skills into the hub yet: plan their tool links too
    pending = [] if APPLY else [HUB / d.name for d in repo_skills()]
    for s in hub_skills() + pending:
        # a skipped skill is not in `names`, so _drop_stale_links removes the links we own for it
        if s.name in names or s.name in blocked or s.name in skipped:
            continue
        names.add(s.name)
        if "claude" in PROVIDERS and not claude_is_hub:
            ensure_link(CLAUDE_SKILLS / s.name, s, "claude")
        if ("codex" in PROVIDERS or "kimi" in PROVIDERS) and not codex_is_hub:  # Kimi Code reads ~/.agents/skills too
            ensure_link(CODEX_SKILLS / s.name, s, "codex")
    return names


def _drop_stale_links(names):
    seen = {target_of(HUB)}  # a tool's folder may be a link to the hub or to another tool's
    for base in (CLAUDE_SKILLS, CODEX_SKILLS, LEGACY_CODEX_SKILLS):
        links = list(base.iterdir()) if base.is_dir() and target_of(base) not in seen else []
        seen.add(target_of(base))
        for link in links:
            if owned(link) and (base == LEGACY_CODEX_SKILLS or link.name not in names or not link.exists()):
                act(f"remove stale/legacy link {link}", lambda link=link: P.unlink_dir(link))


def _register_hub_with_antigravity():
    """Absolute paths only: agy 1.2.9 rejects "~/.skills" at runtime, despite its docs."""
    cfg = P.read_json(AGY_SKILLS_JSON, None, encoding="utf-8-sig", kind=dict) if AGY_SKILLS_JSON.exists() else {}
    entries = (cfg.get("entries") or []) if cfg is not None else None
    if not isinstance(entries, list):
        fail(f"{AGY_SKILLS_JSON}: not a JSON object with an \"entries\" list - fix it, then re-run")
        return
    repo_path = str(REPO_SKILLS).replace("\\", "/")
    hub_path = str(HUB).replace("\\", "/")

    def ours(entry):
        path = str(entry.get("path", "")) if isinstance(entry, dict) else ""
        return path in (repo_path, hub_path, "~/.skills") or _is_checkout_skills_dir(path)
    # The repo's skills/ is listed too: agy does not follow directory junctions inside an entry.
    kept = [e for e in entries if not ours(e)]
    new_entries = kept + [{"path": hub_path}, {"path": repo_path}]
    if new_entries != entries:
        cfg["entries"] = new_entries
        act(f"{AGY_SKILLS_JSON}: entries -> {new_entries}",
            lambda: P.write_backed_up(AGY_SKILLS_JSON, json.dumps(cfg, indent=2) + "\n", newline=P.line_end(AGY_SKILLS_JSON)))


_TEMPLATE_FRONTMATTER = re.compile(r"---[ \t]*\n(.*?)\n---[ \t]*\n", re.S)
_TEMPLATE_FIELD = re.compile(r"^(\w+):(.*)$", re.M)


def _split_template(path):
    text = path.read_text(encoding="utf-8")
    m = _TEMPLATE_FRONTMATTER.match(text)
    fm = {k: v.strip() for k, v in _TEMPLATE_FIELD.findall(m.group(1))} if m else {}
    return fm, (text[m.end():] if m else text).strip()


def _template(name, model):
    """(description without its final period, body) of a worker template."""
    tpl = AGENT_TEMPLATES / f"{name}.md"
    fm, body = _split_template(tpl) if tpl.exists() else ({}, "Do the delegated task carefully.")
    return (fm.get("description") or f"{model} worker").rstrip("."), body


def _role_template(mdef):
    return f"{mdef.get('role') or DEFAULT_ROLE}-worker"


def _generic_variants(provider, generic):
    for model, mdef in core.models_for(provider).items():
        for effort in mdef["levels"]:
            yield generic, model, effort, _role_template(mdef)


def _tier_variants(provider, tiers, generic):
    """Tier-specific agents (test-worker-*), on the closest selectable model when the tier's own is not."""
    specs = [s for s in tiers.values() if isinstance(s, dict) and s.get("agent") and s["agent"] != generic]
    for spec in specs:
        model = core.available_model(provider, spec["model"])
        for effort in spec.get("efforts", []):
            yield spec["agent"], model, effort, spec["agent"].split("-{")[0]


def planned_agents():
    """[(provider, name, model, effort, description, body)]: every selectable model x allowed effort,
    so whatever JEV picks has a matching fixed agent, plus the tier-specific agents (test-worker-*)."""
    targets = core.load_json("targets.json", {})
    out = _antigravity_agents(targets) if "antigravity" in PROVIDERS else []
    seen = set()
    for provider in (p for p in ("claude", "codex") if p in PROVIDERS):
        cfg = targets.get(provider, {})
        generic = cfg.get("agent_template")
        variants = itertools.chain(_generic_variants(provider, generic), _tier_variants(provider, cfg.get("tiers", {}), generic))
        for agent_tpl, model, effort, tpl_name in variants:
            name = agent_tpl.format(model=model, model_=model.replace(".", "_"), effort=effort)
            if (provider, name) in seen or not catalog.safe_dir_name(name):  # a file name and a TOML key
                continue
            seen.add((provider, name))
            desc, body = _template(tpl_name, model)
            out.append((provider, name, model, effort,
                        f"{desc}. Fixed model {model}, reasoning effort {effort}. Use when the [router] context names {name}.", body))
    return out


def _antigravity_agents(targets):
    """One agent per model tier: an Antigravity agent pins only a tier, never an effort."""
    agent_tpl = targets.get("antigravity", {}).get("agent_template")
    if not agent_tpl:
        return []
    out, seen = [], set()
    tiered = [(m, d) for m, d in core.models_for("antigravity").items() if d.get("agent_tier")]
    for model, mdef in tiered:
        name = agent_tpl.format(tier=mdef["agent_tier"])
        if name in seen:
            continue
        seen.add(name)
        desc, body = _template(f"{mdef.get('agent_role') or mdef.get('role') or DEFAULT_ROLE}-worker", model)
        out.append(("antigravity", name, mdef["agent_tier"], None,
                    f"{desc}. Model tier {mdef['agent_tier']} ({model}); Antigravity sets the reasoning effort. "
                    f"Use when the [router] context names {name}.", body))
    return out


def _write_if_changed(path, content):
    if not path.exists() or path.read_text(encoding="utf-8") != content:
        act(f"write {path}", lambda: P.atomic_write(path, content))


def _remove_stale(folder, pattern, want, label, name_of=lambda f: f.stem, remove=lambda f: f.unlink()):
    """Removes generated files that are no longer planned, never a hand-written one."""
    for f in folder.glob(pattern) if folder.is_dir() else []:
        if name_of(f) not in want and GEN_MARK in f.read_text(encoding="utf-8", errors="replace"):
            act(f"remove stale generated {label} {f}", lambda f=f: remove(f))


def _remove_agent_folder(agent_md):
    agent_md.unlink()
    if not any(agent_md.parent.iterdir()):
        agent_md.parent.rmdir()


def cmd_agents():
    plan = planned_agents()
    _write_claude_agents([a for a in plan if a[0] == "claude"])
    if "codex" in PROVIDERS:
        _write_codex_agents([a for a in plan if a[0] == "codex"])
    if "antigravity" in PROVIDERS:
        _write_antigravity_agents([a for a in plan if a[0] == "antigravity"])


def _write_antigravity_agents(plan):
    """Subagents only: selected as the main agent (`agy --agent`), agy keeps the session's model."""
    for _, name, tier, _, desc, body in plan:
        _write_if_changed(AGY_AGENTS / name / "agent.md",
                          f"---\nname: {name}\ndescription: {json.dumps(desc)}\nmodel: {tier}\nsubagent: true\n"
                          f"mainAgent: false\n# {GEN_MARK}\n---\n# Instructions\n{body}\n")
    _remove_stale(AGY_AGENTS, "*/agent.md", {a[1] for a in plan}, "antigravity agent",
                  name_of=lambda f: f.parent.name, remove=_remove_agent_folder)


def _write_claude_agents(plan):
    for _, name, model, effort, desc, body in plan:
        _write_if_changed(CLAUDE_AGENTS / f"{name}.md",
                          f"---\nname: {name}\ndescription: {desc}\nmodel: {model}\neffort: {effort}\n# {GEN_MARK}\n---\n{body}\n")
    if "claude" in PROVIDERS:
        _remove_stale(CLAUDE_AGENTS, "*.md", {a[1] for a in plan}, "agent")


def _write_codex_agents(plan):
    found = _codex_config_without_roles({a[1] for a in plan})
    if not found:
        return
    cfg, before, after = found
    taken = {name for t in _TABLE_START.split(before + after) if (name := _role_name(t))}  # TOML allows a table once
    plan = [a for a in plan if a[1] not in taken]
    block = [TOML_BEGIN]
    for _, name, model, effort, desc, body in plan:
        path = CODEX_AGENTS / f"{name}.toml"
        _write_if_changed(path, f"# {GEN_MARK}\nmodel = {json.dumps(model)}\nmodel_reasoning_effort = {json.dumps(effort)}\n"
                                f"developer_instructions = {json.dumps(body)}\n")
        block += [f"[agents.{name}]", f"description = {json.dumps(desc)}",
                  f"config_file = {json.dumps(str(path).replace(chr(92), '/'))}", ""]
    names = {a[1] for a in plan} | taken
    _remove_stale(CODEX_AGENTS, "*.toml", names, "codex role")
    new_cfg = before + ("" if not before or before.endswith("\n\n") else "\n" if before.endswith("\n") else "\n\n")
    new_cfg += "\n".join([*block, TOML_END]) + "\n" + after
    _write_codex_config(cfg, new_cfg, f"update [agents.*] block ({len(plan)} roles)")


def _write_codex_config(cfg, new_cfg, what):
    if new_cfg == cfg:
        return
    if error := P.toml_error(new_cfg):
        fail(f"{CODEX_CONFIG}: the worker agents cannot be written next to what it holds ({error}) - fix it, then re-run")
        return
    act(f"{CODEX_CONFIG}: {what}", lambda: P.write_backed_up(CODEX_CONFIG, new_cfg, newline=P.line_end(CODEX_CONFIG)))


_TABLE_START = re.compile(r"(?m)^(?=\[)")
_ROLE_RE = re.compile(r"""\[agents\.["']?([^\]"'.]+)["']?\]""")
_ROLE_FILE_RE = re.compile(r"""(?m)^[ \t]*config_file[ \t]*=[ \t]*["'](.+?)["']""")


def _role_name(table):
    m = _ROLE_RE.match(table)
    return m.group(1) if m else None


def _is_our_role(table, names):
    """A [agents.*] table of our block that we wrote: a planned name, or a role file that is generated or gone (also one
    of a home folder that was moved)."""
    name, path = _role_name(table), _ROLE_FILE_RE.search(table)
    if not name or name in names or not path:
        return name in names
    path = Path(path.group(1))
    if path.name != f"{name}.toml" or path.parent.name != CODEX_AGENTS.name:
        return False
    return not path.exists() or GEN_MARK in path.read_text(encoding="utf-8", errors="replace")


def _codex_config_without_roles(names):
    """(config.toml, its text before our [agents.*] block, the text after it), or None when it cannot be read. Codex
    appends its own tables (e.g. [hooks.state] = the user's hook trust) at the end of the file, which can land inside the
    block, as can a role of the user's: they go to the end."""
    try:
        cfg = CODEX_CONFIG.read_text(encoding="utf-8") if CODEX_CONFIG.exists() else ""
    except (OSError, UnicodeDecodeError) as exc:
        fail(f"{CODEX_CONFIG} is not readable as UTF-8 ({type(exc).__name__}) - fix it, then re-run")
        return None
    # match the marker by its stable prefix: older versions wrote a different hint after it
    old = re.search(r"# >>> trirouter agents[^\n]*\n[\s\S]*?" + re.escape(TOML_END) + r"\n?", cfg)
    if not old:
        return cfg, cfg.rstrip("\n") + "\n" if cfg.strip() else "", ""
    tables = _TABLE_START.split(old.group(0).replace(TOML_END, ""))
    foreign = "".join(t for t in tables if t.startswith("[") and not _is_our_role(t, names)).strip("\n")
    after = cfg[old.end():]
    return cfg, cfg[:old.start()], after.rstrip("\n") + "\n\n" + foreign + "\n" if foreign else after


def remove_agents():
    """Uninstall: every generated worker agent and Codex's block of roles."""
    _remove_stale(CLAUDE_AGENTS, "*.md", (), "agent")
    if found := _codex_config_without_roles({a[1] for a in planned_agents() if a[0] == "codex"}):
        cfg, before, after = found
        if TOML_END in cfg:
            _write_codex_config(cfg, before.rstrip("\n") + "\n" + after if before.strip() else after.lstrip("\n"), "remove the [agents.*] block")
        _remove_stale(CODEX_AGENTS, "*.toml", (), "codex role")
    _remove_stale(AGY_AGENTS, "*/agent.md", (), "antigravity agent",
                  name_of=lambda f: f.parent.name, remove=_remove_agent_folder)


def catalog_only_setting():
    """The patterns the installer passed in; without any, the saved config.json setting (the catalog is also
    rebuilt by paths that never configure LINK). None makes the catalog builder read config.json itself."""
    return list(LINK.get("catalog_only") or ()) or None


def cmd_catalog():
    items = catalog.write_catalog(catalog_only=catalog_only_setting())
    by = {}
    for s in items:
        for p in s["native_in"]:
            by[p] = by.get(p, 0) + 1
    print(f"catalog: {len(items)} skills -> {catalog.CATALOG}  (native: {by})")


def _check_skill_folder(base):
    problems = 0
    for p in base.iterdir():
        if p.name in APP_MANAGED or p.is_file():
            continue
        if P.is_link(p) and not p.exists():
            print(f"[FAIL] broken link: {p}")
            problems += 1
        elif p.is_dir() and not catalog.is_skill_dir(p):
            print(f"[WARN] no SKILL.md: {p}")
    return problems


def cmd_doctor(brief=False):
    problems = 0
    for provider, base in (("claude", CLAUDE_SKILLS), ("codex", CODEX_SKILLS), (None, HUB)):
        if base.is_dir():
            problems += _check_skill_folder(base)
        elif (APPLY or not brief) and (not provider or provider in PROVIDERS):  # a preview has not created it yet
            print(f"[WARN] missing: {base}")
    if brief:
        if problems:
            print(f"skill folders: {problems} problem(s)")
        return
    names = {}
    for s in catalog.build_catalog(catalog_only_setting()):
        names.setdefault(s["name"].split(":")[-1], []).append(s["name"])
    for full in names.values():
        if len(full) > 1:
            print(f"[INFO] same skill name from several sources: {', '.join(full)}")
    only = catalog_only_matches(catalog_only_setting() or catalog.catalog_only_patterns())
    if only:
        print(f"[INFO] {len(only)} of {len(hub_skills())} hub skill(s) are catalog-only: not linked into Claude/Codex, "
              f"served by the router and the MCP get_skill tool (Antigravity still lists them)")
    print(f"skill folders: {problems} problem(s)")


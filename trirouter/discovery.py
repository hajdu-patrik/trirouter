"""Model discovery: which models each tool offers today (`codex debug models`, `agy models`, `claude --help`) against
what the router knows; results go to models.local.json only, a check that cannot run changes nothing."""
import copy
import json
import os
import re
import sys
import time

from . import catalog as skills, core, platforms as P, store

ALL = ("claude", "codex", "antigravity")  # Kimi Code runs whatever its config.toml names: no list to check
LABELS = {"claude": "Claude Code", "codex": "Codex", "antigravity": "Antigravity"}
EXE = {p: P.PROVIDERS[p]["exe"] for p in ALL}
LEVELS = ("minimal", "low", "medium", "high", "xhigh", "max", "ultra")
DEFAULT_LEVELS = ["low", "medium", "high"]
INTERVAL_S = 24 * 3600
LOCK_WAIT_S = 10              # the background process waits this long for the hook to hand over the lock
PROBE_PROMPT = "#norouter Reply with exactly: OK"
PROBE_TIMEOUT_S = 180
CHILD_ENV = "TRIROUTER_DISCOVERY_CHILD"
LOG_MAX = 64 * 1024          # model_discovery.log is cut to its newer half beyond this
# A model the service refuses (as opposed to a call that failed for another reason: auth, network, quota).
REJECT_MARKERS = ("not supported", "does not exist", "model_not_found", "not_found_error", "no such model",
                  "unknown model", "invalid model", "may not exist", "issue with the selected model",
                  '"status":404', "status 404", "404 not found")
LIMIT_MARKERS = ("usage limit", "rate limit", "quota", "too many requests", "status 429", '"status":429')


class Unchecked(Exception):
    """The provider could not be checked; nothing about it is changed."""


def local_file():
    return core.STATE_DIR / "models.local.json"


def state_file():
    return core.STATE_DIR / "state" / "model_discovery.json"


def lock_file():
    return core.STATE_DIR / "state" / "model_discovery.lock"


def note_file():
    return core.STATE_DIR / "state" / "model_discovery_note.txt"


def log_file():
    return core.STATE_DIR / "logs" / "model_discovery.log"


def read_state():
    return P.read_json(state_file(), {}, kind=dict)


def write_state(state):
    P.atomic_write(state_file(), json.dumps(state, indent=2))


def load_local():
    """models.local.json; Unchecked when it exists but is not a JSON object (it is then never overwritten)."""
    path = local_file()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise Unchecked(f"{path.name} is not valid JSON ({type(exc).__name__}); fix or delete it") from exc
    if not isinstance(data, dict):
        raise Unchecked(f"{path.name} does not hold a JSON object; fix or delete it")
    return data


def save_local(data):
    P.atomic_write(local_file(), json.dumps(data, indent=2) + "\n")


def auto_enabled(cfg=None):
    """config.json model_discovery.auto; on unless switched off with `models --auto=off`."""
    cfg = core.user_config() if cfg is None else cfg
    return (cfg.get("model_discovery") or {}).get("auto", True) is not False


_held = None  # the lock this process holds, while it does


def acquire_lock(wait_s=0.0):
    """True when this process now holds the lock; it ends with the process."""
    global _held
    lock = store.FileLock(lock_file())
    if lock.acquire(wait_s):
        _held = lock
    return _held is lock


def release_lock():
    global _held
    if _held:
        _held.release()
        _held = None


def due(now=None):
    """The daily check is switched on and the last one started 24 hours ago or more (or never)."""
    now = time.time() if now is None else now
    if not auto_enabled():
        return False
    try:
        last = float(read_state().get("last_start") or 0)
    except (TypeError, ValueError):
        last = 0.0
    return not 0 <= now - last < INTERVAL_S


def child_env():
    """The background check's environment: marked (so its own probes never start another check), and without
    the variables that tell Claude Code it runs inside another Claude Code session."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CLAUDECODE") and k != "CLAUDE_CODE_ENTRYPOINT"}
    env[CHILD_ENV] = "1"
    return env


def background_argv():
    return [P.python_exe_windowless(), "-m", "trirouter.discovery", "--scheduled"]


def maybe_start(now=None):
    """Hook side: starts the background check when it is due. Returns at once, True when one was started;
    never raises. The start time is stamped under the lock, so parallel sessions start it only once."""
    try:
        if os.environ.get(CHILD_ENV) or core.is_cloud():
            return False
        now = time.time() if now is None else now
        if not due(now) or not acquire_lock():
            return False
        try:
            if not due(now):  # another session started it while we waited for the lock
                return False
            state = read_state()
            state["last_start"] = now
            write_state(state)
            return P.spawn_detached(background_argv(), env=child_env(), cwd=str(P.REPO))
        finally:
            release_lock()
    except Exception:  # noqa: BLE001 - called from hooks: never block or crash the host tool
        return False


def pending_note():
    """The one-line note about the last check's changes, once: it is removed when read. '' when none."""
    path = note_file()
    try:
        text = path.read_text(encoding="utf-8").strip()
        path.unlink()
        return text
    except OSError:
        return ""


def _last_line(text):
    return (text.strip().splitlines() or ["no output"])[-1][:160]


def list_codex(exe):
    """{slug: {levels, description, hidden}} from `codex debug models`."""
    code, out = P.run([exe, "debug", "models"], timeout=120)
    start = out.find("{")
    if code != 0 or start < 0:
        raise Unchecked(f"`codex debug models` failed: {_last_line(out)}")
    try:
        data, _ = json.JSONDecoder().raw_decode(out[start:])
    except ValueError as exc:
        raise Unchecked("`codex debug models` printed no readable JSON") from exc
    found = {}
    for m in (data.get("models") if isinstance(data, dict) else None) or []:
        slug = m.get("slug") if isinstance(m, dict) else None  # becomes a file name and a TOML key (hub.py)
        if not skills.safe_dir_name(slug):
            continue
        levels = [entry.get("effort") for entry in m.get("supported_reasoning_levels") or [] if isinstance(entry, dict)]
        name, desc = m.get("display_name") or slug, (m.get("description") or "").strip().rstrip(".")
        found[slug] = {"levels": [lvl for lvl in levels if lvl in LEVELS], "hidden": m.get("visibility") not in (None, "list"),
                       "description": f"{name} - {desc}" if desc else name}
    if not found:
        raise Unchecked("`codex debug models` listed no model")
    return found


_AGY_LEVEL = re.compile(r"(.+)-(" + "|".join(LEVELS) + r")")
_PAREN_LEVEL = re.compile(r"\s*\((?:" + "|".join(LEVELS) + r")\)\s*$", re.I)


def list_antigravity(exe):
    """{model id: {levels, description, slugs}} from `agy models` (one `<slug> <name>` line per model and effort)."""
    code, out = P.run([exe, "models"], timeout=120)
    low = out.lower()
    if code != 0 or "not logged in" in low or "sign in" in low:
        raise Unchecked(f"`agy models` failed: {_last_line(out)}")
    found = {}
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) < 2 or line.startswith("Fetching") or not skills.safe_dir_name(parts[0]):
            continue
        slug, name = parts
        m = _AGY_LEVEL.fullmatch(slug)
        base, level = (m.group(1), m.group(2)) if m else (slug, None)
        entry = found.setdefault(base, {"levels": [], "slugs": [], "description": _PAREN_LEVEL.sub("", name).strip()})
        entry["slugs"].append(slug)
        if level and level not in entry["levels"]:
            entry["levels"].append(level)
    if not found:
        raise Unchecked("`agy models` listed no model")
    for entry in found.values():
        entry["levels"].sort(key=LEVELS.index)
    return found


def _option_block(text, option):
    """The help text of one option, joined into one line ('' when the option is not there)."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if re.match(r"\s*(?:-\w,\s*)?" + re.escape(option) + r"(?=[\s=]|$)", line):
            block = [line]
            for nxt in lines[i + 1:]:
                if not nxt.strip() or re.match(r"\s*-", nxt):
                    break
                block.append(nxt)
            return " ".join(" ".join(block).split())
    return ""


def parse_claude_help(text):
    """(model names quoted in --model's help, effort levels of --effort's help)."""
    names = re.findall(r"'([^'\s]+)'", _option_block(text, "--model"))
    m = re.search(r"\(([^)]*)\)", _option_block(text, "--effort"))
    levels = [lvl.strip() for lvl in m.group(1).split(",")] if m else []
    return list(dict.fromkeys(n.lower() for n in names)), [lvl for lvl in levels if lvl in LEVELS]


def list_claude(exe, catalog):
    """({alias: {levels, description}}, [(name, reason)] rejected by the policy) from `claude --help`."""
    code, out = P.run([exe, "--help"], timeout=60)
    if code != 0:
        raise Unchecked(f"`claude --help` failed: {_last_line(out)}")
    names, levels = parse_claude_help(out)
    if not names:
        raise Unchecked("`claude --help` names no model alias")
    excluded = catalog.get("claude", {}).get("excluded_families", [])
    found, rejected = {}, []
    for n in names:
        if core.claude_alias_allowed(n, catalog):
            found[n] = {"levels": levels, "description": f"Claude {n.capitalize()} - generic Claude Code alias"}
        else:
            reason = "excluded family" if any(x in n for x in excluded) else "not a generic family alias"
            rejected.append((n, reason))
    return found, rejected


def verdict(code, out):
    """True: the model answered; False: the service refused the model; None: the call failed otherwise."""
    if any(m in (out or "").lower() for m in REJECT_MARKERS):
        return False
    return True if code == 0 else None


def failure_reason(code, out):
    """Why a probe could not tell (verdict None), short enough for one line."""
    if code is None:
        return "timed out"
    text = (out or "").lower()
    return "usage limit reached" if any(m in text for m in LIMIT_MARKERS) else _last_line(out or "")


_why = {}  # model id -> failure_reason() of its last undecided probe


def _try_model(model_id, argv):
    """verdict() of the probe call `argv` (it carries model_id); False, without any call, for an unsafe id. It starts in
    our own folder: `claude -p` runs the hooks of the project it starts in without asking whether that is trusted."""
    if not core.MODEL_ID_RE.fullmatch(model_id):
        return False
    work = core.STATE_DIR / "tmp"
    P.ensure_dir(work)
    code, out = P.run(argv, timeout=PROBE_TIMEOUT_S, env=child_env(), cwd=str(work))
    ok = verdict(code, out)
    if ok is None:
        _why[model_id] = failure_reason(code, out)
    return ok


def probe_codex(exe, model_id):
    return _try_model(model_id, [exe, "exec", "--skip-git-repo-check", "-s", "read-only", "-m", model_id, "-c",
                                 "model_reasoning_effort=low", PROBE_PROMPT])


def probe_claude(exe, alias):
    return _try_model(alias, [exe, "-p", "--model", alias, PROBE_PROMPT])


PROBES = {"codex": probe_codex, "claude": probe_claude, "antigravity": lambda exe, model_id: True}


def infer_role(model_id, text=""):
    s = f"{model_id} {text}".lower()
    if re.search(r"\b(pro|opus|ultra|strongest|most capable|frontier)\b", s):
        return "deep"
    if re.search(r"\b(lite|mini|nano)\b", s):
        return "fast"
    return "balanced"


def new_entry(provider, model_id, info, ok, today, banned):
    levels = [lvl for lvl in info.get("levels") or [] if lvl in LEVELS and lvl not in banned]
    if provider != "antigravity":  # Antigravity: no suffix means one fixed setting, not "unknown"
        levels = levels or [lvl for lvl in DEFAULT_LEVELS if lvl not in banned]
    entry = {"selectable": bool(ok), "listed": True, "discovered": today, "role": infer_role(model_id, info.get("description", "")),
             "levels": levels, "description": f"{info.get('description') or model_id} (discovered {today})"}
    if provider == "antigravity":
        entry["slug"] = "{id}-{effort}" if levels else "{id}"
    if info.get("hidden"):
        entry["hidden"] = True
    return entry


def _selectable(cat_model, entry):
    if cat_model is not None and not cat_model.get("routable", True):
        return False
    if isinstance(entry, dict) and "selectable" in entry:
        return bool(entry["selectable"])
    return bool(cat_model and cat_model.get("selectable"))


def _is_listed(provider, model_id, cat_model, listing):
    if model_id in listing:
        return True
    if provider == "antigravity" and cat_model is not None:
        slugs = {s for e in listing.values() for s in e["slugs"]}
        tpl = cat_model.get("slug") or "{id}"
        return bool({tpl.format(id=model_id, effort=e) for e in (cat_model.get("levels") or [""])} & slugs)
    return False


def _whole_new_generation(listing):
    """Antigravity replaces all its models within weeks: a list of several models of known vendors is believed even
    when it names none of the old ones."""
    return len(listing) > 1 and all(core.model_vendor(i) in ("gemini", "claude", "gpt") for i in listing)


def _word(ok, model_id=""):
    if ok is None and _why.get(model_id):
        return f"could not check ({_why[model_id]})"
    return {True: "available", False: "not available", None: "could not check"}[ok]


def _check_new(provider, exe, listing, known, loc, res, today, banned, say):
    """Models the list names and the router does not know: a hidden one is only recorded, the others are probed."""
    for model_id, info in listing.items():
        if model_id in known or model_id in loc:
            continue
        if info.get("hidden"):
            loc[model_id] = new_entry(provider, model_id, info, False, today, banned)
            res["hidden"].append(model_id)
            say(f"  {model_id:<28} new, hidden in the model picker: recorded, not selected")
            continue
        ok = PROBES[provider](exe, model_id)
        say(f"  {model_id:<28} new, {_word(ok, model_id)}")
        if ok is None:
            res["pending"].append(model_id)
            continue
        loc[model_id] = new_entry(provider, model_id, info, ok, today, banned)
        res["added" if ok else "found_unavailable"].append(model_id)


def _check_known(provider, exe, model_id, cat, loc, listed, full, res, today, say):
    """One model the router knows: probed on a full check or when offered again, retired when no longer offered."""
    entry = loc.get(model_id)
    was = _selectable(cat, entry)
    hidden = isinstance(entry, dict) and entry.get("hidden")
    again = listed and isinstance(entry, dict) and entry.get("listed") is False
    if (full and not hidden) or (not full and again):
        ok = PROBES[provider](exe, model_id)
        say(f"  {model_id:<28} {'' if full else 'offered again, '}{_word(ok, model_id)}")
        if ok is None:
            res["pending"].append(model_id)
            return
        _set(loc, model_id, selectable=ok, listed=listed, today=today)
        if ok and (not full or not was):
            res["restored"].append(model_id)
        elif full and was and not ok:
            res["removed"].append(model_id)
    elif not full and not listed and was and provider != "claude":  # Claude's help names examples only: never retired
        _set(loc, model_id, selectable=False, listed=False, today=today)
        res["removed"].append(model_id)
        say(f"  {model_id:<28} no longer offered: removed from the selection")


def check_provider(provider, exe, catalog, local, mode, today, say):
    """Updates local[provider] in place; returns the result. Raises Unchecked when nothing could be learnt."""
    res = unchecked(provider, status="checked")
    banned = set(catalog.get("policy", {}).get("excluded_efforts", ["ultra"]))
    if provider == "claude":
        listing, res["rejected"] = list_claude(exe, catalog)
    else:
        listing = list_codex(exe) if provider == "codex" else list_antigravity(exe)
    known = {m["id"]: m for m in catalog.get(provider, {}).get("models", [])}
    loc = local.setdefault(provider, {})
    ids = list(known) + [i for i in loc if i not in known]
    selected = [i for i in ids if _selectable(known.get(i), loc.get(i))]
    if selected and not any(_is_listed(provider, i, known.get(i), listing) for i in selected) \
            and not (provider == "antigravity" and _whole_new_generation(listing)):
        raise Unchecked("the list names none of the models in use; not trusted")
    _check_new(provider, exe, listing, known, loc, res, today, banned, say)
    full = mode == "probe" and provider == "codex"
    for model_id in ids:
        cat = known.get(model_id)
        if cat is None or cat.get("routable", True):
            _check_known(provider, exe, model_id, cat, loc, _is_listed(provider, model_id, cat, listing), full, res,
                         today, say)
    if not loc:
        local.pop(provider, None)
    return res


def _set(loc, model_id, selectable, listed, today):
    entry = dict(loc.get(model_id) or {})
    entry.update(selectable=bool(selectable), listed=bool(listed))
    if selectable:
        entry.pop("removed", None)
    elif not listed:
        entry.setdefault("removed", today)
    loc[model_id] = entry


# result list -> its label in the summary, in summary order; "rejected" holds (name, reason) pairs
SUMMARY = {"added": "new", "restored": "back", "removed": "removed", "found_unavailable": "found but not available",
           "hidden": "new hidden (not selected)", "rejected": "policy rejected", "pending": "retry next time"}


def unchecked(provider, reason="", status="unchecked"):
    """A provider's result with empty lists ("checked" fills them in)."""
    return {"provider": provider, "status": status, "reason": reason, **{key: [] for key in SUMMARY}}


def run(mode="discover", apply=False, say=print, providers=ALL):
    """mode "discover" tries only new (or returning) models, "probe" also every known Codex model; with apply the
    results are saved and the worker agents regenerated. -> {"results": [...], "changed": bool, "local": {...}}."""
    say = say or (lambda *_a, **_k: None)
    catalog = core.load_json("models.json", {})
    today = time.strftime("%Y-%m-%d")
    try:
        local = load_local()
    except Unchecked as exc:
        results = [unchecked(p, str(exc)) for p in providers]
        if apply:
            record(results, False, mode)
        return {"results": results, "changed": False, "local": None}
    new_local = copy.deepcopy(local)
    results = []
    off = core.disconnected()
    for provider in (p for p in providers if p not in off):
        exe = P.find_exe(EXE[provider])
        if not exe:
            results.append(unchecked(provider, f"`{EXE[provider]}` is not installed"))
            continue
        say(f"{LABELS[provider]}: checking the model list...")
        trial = copy.deepcopy(new_local)
        try:
            res = check_provider(provider, exe, catalog, trial, mode, today, say)
            new_local = trial
        except Unchecked as exc:
            res = unchecked(provider, str(exc))
        except Exception as exc:  # noqa: BLE001 - one provider's surprise must not stop the others
            res = unchecked(provider, f"unexpected {type(exc).__name__}")
        results.append(res)
    changed = new_local != local
    if apply:
        if changed:
            save_local(new_local)
        record(results, changed, mode)
        if changed:
            regenerate_agents(say)
    return {"results": results, "changed": changed, "local": new_local}


def regenerate_agents(say):
    from . import hub  # lazy: the hooks never need it
    hub.APPLY = True
    hub.PROVIDERS = tuple(p for p in ALL if P.find_exe(EXE[p])) or ALL
    say("Regenerating the worker agents:")
    hub.cmd_agents()


def summary_lines(results):
    out = []
    for r in results:
        label = f"{LABELS[r['provider']]:<12}"
        if r["status"] != "checked":
            out.append(f"{label} could not check: {r['reason']} (nothing changed)")
            continue
        parts = [f"{text}: {', '.join(n if key != 'rejected' else n[0] for n in r[key])}"
                 for key, text in SUMMARY.items() if r[key]]
        out.append(f"{label} " + ("; ".join(parts) or "no change"))
    return out


def note_text(results):
    added = [f"{LABELS[r['provider']]} {m}" for r in results for m in r["added"] + r["restored"]]
    removed = [f"{LABELS[r['provider']]} {m}" for r in results for m in r["removed"]]
    if not added and not removed:
        return ""
    parts = ([f"new model available: {', '.join(added)}"] if added else []) + \
            ([f"removed (no longer offered): {', '.join(removed)}"] if removed else [])
    return "[trirouter] Model list updated - " + "; ".join(parts) + ". The worker agents were regenerated."


def record(results, changed, mode):
    """State (last check, per-provider outcome), one log line, and the note for the next session."""
    now = time.time()
    state = read_state()
    state.update(last_start=max(float(state.get("last_start") or 0), now), last_finished=now,
                 last_run=P.timestamp(), mode=mode, changed=changed,
                 results={r["provider"]: {k: r[k] for k in ("status", "reason", "added", "removed", "restored")}
                          for r in results})
    write_state(state)
    _log(f"{state['last_run']} {mode}: " + " | ".join(" ".join(line.split()) for line in summary_lines(results)))
    note = note_text(results)
    if note:
        P.atomic_write(note_file(), note + "\n")


def _log(line):
    P.append_line(log_file(), line, max_bytes=LOG_MAX)


def last_check():
    """(time text, changed, results) of the last finished check, or None."""
    state = read_state()
    return (state["last_run"], state.get("changed"), state.get("results") or {}) if state.get("last_run") else None


def named_models():
    """{(tool, model): [where, ...]}: the models targets.json names; a `cli:` tier and a verify line name another
    tool's model, and claude-chat names the same models as claude."""
    named = {}

    def add(tool, model, where):
        if model:
            named.setdefault((tool, model), []).append(where)

    for provider, cfg in core.load_json("targets.json", {}).items():
        if not isinstance(cfg, dict) or core.base_provider(provider) != provider:
            continue
        add(provider, cfg.get("machine_default_model"), f"{provider} default")
        home = "claude" if provider == core.VENDOR else provider  # its worker is one of Claude Code's agents
        for tier, spec in (cfg.get("tiers") or {}).items():
            if isinstance(spec, dict):
                add(core.tier_provider(tier, home), spec.get("model"), f"{provider} {tier}")
        for tool, text in (cfg.get("verify") or {}).items():
            add(tool, core.verify_pinned_model(tool, str(text))[0], f"{provider} verify {tool}")
    return named


def check_targets():
    """(how many models targets.json names, one warning per model its tool does not offer): the router uses the
    closest offered model instead, which may belong to another vendor."""
    named, warnings = named_models(), []
    for (tool, model), where in named.items():
        pool = core.models_for(tool)
        if not pool or model in pool:
            continue
        substitute = core.available_model(tool, model, pool)
        vendor = " (another vendor)" if core.model_vendor(substitute) != core.model_vendor(model) else ""
        warnings.append(f"{model} ({LABELS.get(tool, tool)}; {', '.join(where)}) is not available: the router uses "
                        f"{substitute}{vendor} instead - look for newer models with {P.command_hint('models --discover')}")
    return len(named), warnings


def run_scheduled():
    if not acquire_lock(LOCK_WAIT_S):
        return
    try:
        try:
            run("discover", apply=True, say=None)
        finally:
            learn_routing()
            from . import sync
            sync.user_side()  # tab completion, agents and the skill catalog follow a pulled checkout and changed skills
    finally:
        release_lock()


def learn_routing():
    """The same daily job also lets the local routing model learn from the JEV answers that piled up in the log
    (distill.maybe_retrain: at most once a day, only with enough new answers). Never a reason for the check to fail."""
    try:
        from . import distill
        distill.maybe_retrain()
    except Exception:  # noqa: BLE001
        pass


def main(argv=None):
    """Always 0. Started detached by maybe_start; every error ends up in the log."""
    args = list(sys.argv[1:] if argv is None else argv)
    if "--scheduled" not in args:
        print("usage: python -m trirouter.discovery --scheduled   (run `trirouter models --discover` by hand)")
        return 0
    if sys.stdout is None:  # pythonw: no console
        sys.stdout = sys.stderr = open(os.devnull, "w", encoding="utf-8")
    P.NO_WINDOW = True
    try:
        run_scheduled()
    except Exception as exc:  # noqa: BLE001
        _log(f"{P.timestamp()} error: {type(exc).__name__}: {exc}"[:300])
    return 0


if __name__ == "__main__":
    sys.exit(main())

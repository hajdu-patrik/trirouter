"""SkillSpector gate for the hub (https://github.com/NVIDIA/SkillSpector): hub skills are scanned before they are
linked; flagged ones go into one question, the chosen move to ~/.trirouter/quarantine. Unattended runs only warn."""
import hashlib
import json
import os
import stat
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import catalog, platforms as P
from .cliparse import MAX_INT

STATE = P.STATE
QUARANTINE = STATE / "quarantine"
CACHE = STATE / "state" / "skillscan.json"
CONFIG = STATE / "config.json"
DEFAULT_DAYS = 3  # quarantine retention; 0 = never purge
EXE = "skillspector"
SOURCE = "git+https://github.com/NVIDIA/skillspector.git@v2.12.0"
INSTALL_HINT = f"uv tool install {SOURCE}"
SAFE, CAUTION, BLOCK = "SAFE", "CAUTION", "DO_NOT_INSTALL"
TIMEOUT_S = {False: 600, True: 1800}  # static / with LLM analysis; large skills take minutes
_GIT_SKIP = frozenset({"objects", "logs", "refs"})


def find_scanner():
    return P.find_exe(EXE)


UV_TOOL_HINT = ("SkillSpector's uv tool folder is probably not visible to this Python (a packaged Python on "
                "Windows virtualizes %APPDATA%). Reinstall it outside AppData: set UV_TOOL_DIR to e.g. "
                r"%USERPROFILE%\.local\share\uv\tools and run "
                f"`uv tool install --force {SOURCE}` "
                "(`uv tool upgrade` then needs the same UV_TOOL_DIR).")


class StartError(str):
    """scanner_version() result when the scanner does not start: the first line of its output."""


def scanner_version(exe):
    """The version; "unknown" when it starts but prints nothing usable; a StartError when it does not start."""
    code, out = P.run([exe, "--version"], timeout=30)
    out = (out or "").strip()
    if code != 0:
        return StartError(out.splitlines()[0][:200] if out else f"exit {code}")
    return out.split()[-1] if out else "unknown"


def _hash_link(h, rel, full):
    h.update(b"L\0" + rel.as_posix().encode("utf-8", errors="replace") + b"\0<link>\0")
    try:
        target = os.readlink(full).encode("utf-8", errors="replace")
    except OSError:
        target = b"?"
    h.update(target + b"\0")


def _hash_file(h, rel, full):
    h.update(b"F\0" + rel.as_posix().encode("utf-8", errors="replace") + b"\0")
    try:
        h.update(hashlib.sha256(full.read_bytes()).digest())  # fixed length: content can never pose as the next file
    except OSError:
        h.update(b"<unreadable>")


def fingerprint(skill_dir):
    """Content hash of the whole skill folder: any edit, link or added script triggers a new scan. Left out is what
    merely using it changes: `__pycache__` and the object store of its own `.git`."""
    h = hashlib.sha256()
    root = Path(skill_dir)
    for dirpath, dirnames, filenames in os.walk(root):
        parts = Path(dirpath).relative_to(root).parts
        in_git = parts == (".git",)
        keep = []
        for d in sorted(dirnames):
            full = Path(dirpath, d)
            if P.is_link(full):
                _hash_link(h, full.relative_to(root), full)
            elif d != "__pycache__" and not (in_git and d in _GIT_SKIP):
                keep.append(d)
        dirnames[:] = keep
        for f in sorted(filenames):
            full = Path(dirpath, f)
            rel = full.relative_to(root)
            if P.is_link(full):
                _hash_link(h, rel, full)
            else:
                _hash_file(h, rel, full)
    return h.hexdigest()


def scan_command(exe, skill_dir, report, llm):
    """The real folder: SkillSpector refuses a Windows junction."""
    return [exe, "scan", os.path.realpath(skill_dir), "--format", "json", "--output", str(report)] + ([] if llm else ["--no-llm"])


def run_scan(exe, skill_dir, llm):
    """{recommendation, score, max_severity, llm_available}, or {error}. The JSON decides, not the exit code."""
    import tempfile
    fd, report = tempfile.mkstemp(prefix="skillscan-", suffix=".json")
    os.close(fd)
    try:
        code, out = P.run(scan_command(exe, skill_dir, report, llm), timeout=TIMEOUT_S[bool(llm)])
        try:
            data = json.loads(Path(report).read_text(encoding="utf-8"))
            risk = data["risk_assessment"]
            return {"recommendation": risk["recommendation"], "score": risk.get("score"),
                    "max_severity": risk.get("max_issue_severity"),
                    "llm_available": bool((data.get("metadata") or {}).get("llm_available"))}
        except (OSError, ValueError, KeyError, TypeError):
            last = out.strip().splitlines()[-1:] if out else []
            return {"error": f"exit {code}: {last[0][:200] if last else 'no report'}"}
    finally:
        Path(report).unlink(missing_ok=True)


def load_cache():
    return P.read_json(CACHE, {})


def save_cache(cache):
    P.atomic_write(CACHE, json.dumps(cache, indent=1, sort_keys=True))


def _scan(exe, skill_dir, llm):
    """(result, cacheable): a static fallback for a missing LLM provider is not cached."""
    result = run_scan(exe, skill_dir, llm)
    if llm and "error" not in result and not result.get("llm_available"):
        print(f"[WARN] skillscan: {Path(skill_dir).name}: LLM analysis unavailable (check SKILLSPECTOR_PROVIDER "
              "and its key) - static verdict used, not cached", flush=True)
        return run_scan(exe, skill_dir, False), False
    return result, True


def _progress(done, total):
    if P.is_terminal(sys.stdout):
        print(f"\r  scanned {done}/{total}", end="\n" if done == total else "", flush=True)


ERROR_KEPT_S = 86400  # a scan can fail after ten minutes, so not at every run; its cause may be gone tomorrow


def verdicts(skills, exe, version, llm, cache, cache_errors=True):
    """{name: result}, cached per content hash, scanner version and scan mode (a failed scan for a day, not
    at all with `cache_errors` False). Each scan is its own process, so new or changed skills run P.WORKERS at a time."""
    out, todo = {}, []
    for s in skills:
        key = f"{fingerprint(s)}:{version}:{'llm' if llm else 'static'}"
        hit = cache.get(s.name)
        failed = hit and "error" in (hit.get("result") or {})
        if hit and hit.get("key") == key and (not failed or (cache_errors and time.time() - hit.get("at", 0) < ERROR_KEPT_S)):
            out[s.name] = dict(hit["result"], accepted=hit.get("accepted", False))
        else:
            todo.append((s, key))
    if not todo:
        return out
    from concurrent.futures import ThreadPoolExecutor, as_completed
    workers = min(P.WORKERS, len(todo))
    print(f"skillscan: scanning {len(todo)} new or changed skill(s), {workers} at a time", flush=True)
    started = time.monotonic()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(_scan, exe, s, llm): (s, key) for s, key in todo}
        for done, future in enumerate(as_completed(futures), 1):
            (s, key), (result, cacheable) = futures[future], future.result()
            out[s.name] = result
            if cacheable and (cache_errors or "error" not in result):
                cache[s.name] = {"key": key, "result": result, **({"at": int(time.time())} if "error" in result else {})}
            _progress(done, len(todo))
    print(f"skillscan: scanned in {time.monotonic() - started:.0f} s")
    return out


_TS = "%Y-%m-%dT%H:%M:%SZ"


def utcnow():
    return datetime.now(timezone.utc)


def _iso(dt):
    return dt.astimezone(timezone.utc).strftime(_TS)


def _parse_iso(text):
    try:
        return datetime.strptime(text, _TS).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def configured_days(cfg=None):
    """`skillscan.quarantine_days` of config.json (or of a parsed `cfg`); never raises."""
    try:
        if cfg is None:
            cfg = P.read_config(CONFIG)
        days = cfg["skillscan"]["quarantine_days"]
        return min(days, MAX_INT) if isinstance(days, int) and not isinstance(days, bool) and days >= 0 else DEFAULT_DAYS
    except (KeyError, TypeError):
        return DEFAULT_DAYS


def configured_strict(cfg=None):
    """`skillscan.strict` of config.json (or of a parsed `cfg`); never raises."""
    try:
        if cfg is None:
            cfg = P.read_config(CONFIG)
        return bool((cfg.get("skillscan") or {}).get("strict"))
    except (AttributeError, TypeError):
        return False


def uncleared(skills):
    """Names of the third-party hub skills strict mode keeps out of the catalog: never scanned, failed, or flagged and
    neither allowed nor kept by the user. Empty without strict mode."""
    cfg = P.read_config(CONFIG)
    if not configured_strict(cfg):
        return set()
    allow, cache = (cfg.get("skillscan") or {}).get("allow") or (), load_cache()

    def cleared(name):
        entry = cache.get(name) or {}
        return name in allow or entry.get("accepted") or (entry.get("result") or {}).get("recommendation") in (SAFE, CAUTION)
    return {s.name for s in skills if not cleared(s.name)}


def _quarantine_dest(name):
    if not catalog.safe_dir_name(name):
        raise OSError(f"refusing unsafe quarantine name: {name!r}")
    dest = QUARANTINE / name
    # `foo.json` would sit where the sidecar of a skill `foo` goes
    return dest if not dest.exists() and dest.suffix.lower() != ".json" else QUARANTINE / f"{name}@{time.strftime('%Y%m%d-%H%M%S')}"


def sidecar(entry):
    return QUARANTINE / f"{Path(entry).name}.json"


def write_sidecar(entry, name, risk, max_severity, quarantined_at):
    meta = {"name": name, "quarantined_at": _iso(quarantined_at), "risk": risk, "max_severity": max_severity}
    P.atomic_write(sidecar(entry), json.dumps(meta, indent=1))


def _move(src, dst):
    """shutil.move, but a link moves as a link: a relative one breaks in another folder and is made again, and to another
    drive shutil would copy a junction's target."""
    import shutil
    if not P.is_link(src):
        shutil.move(str(src), str(dst))
        return
    if os.path.isabs(os.readlink(src)):
        try:
            os.rename(src, dst)
            return
        except OSError:
            pass  # another drive
    P.link_dir(dst, os.path.realpath(src))
    P.unlink_dir(src)


def _move_to_quarantine(skill, dest, risk, max_severity):
    QUARANTINE.mkdir(parents=True, exist_ok=True)
    _move(skill, dest)
    write_sidecar(dest, Path(skill).name, risk, max_severity, utcnow())


def entries(apply=False, days=None):
    """Quarantine entries, oldest first: [{entry, name, quarantined_at, purge_at, risk, max_severity}]; purge_at =
    quarantined_at + the retention now in force (None: never). A missing sidecar falls back to the folder's mtime."""
    days = configured_days() if days is None else days
    out = []
    if not QUARANTINE.is_dir():
        return out
    for e in sorted(QUARANTINE.iterdir()):
        if not e.is_dir():
            continue
        meta = P.read_json(sidecar(e), {}, kind=dict)
        when = _parse_iso(meta.get("quarantined_at"))
        if when is None:
            try:
                when = datetime.fromtimestamp(e.lstat().st_mtime, timezone.utc).replace(microsecond=0)
            except OSError:
                continue
            if apply and not P.is_link(e):
                try:
                    write_sidecar(e, e.name.split("@")[0], None, None, when)
                except OSError:
                    pass
        out.append({"entry": e, "name": meta.get("name") or e.name.split("@")[0], "quarantined_at": when,
                    "purge_at": when + timedelta(days=days) if days else None,
                    "risk": meta.get("risk"), "max_severity": meta.get("max_severity")})
    return sorted(out, key=lambda r: r["quarantined_at"])


def inside_quarantine(path):
    """True only for a real entry directly inside the quarantine folder: no link, no escape."""
    try:
        p = Path(path)
        if P.is_link(p) or not p.exists():
            return False
        root = QUARANTINE.resolve(strict=True)
        return p.resolve(strict=True).parent == root and p.parent.resolve(strict=True) == root
    except (OSError, RuntimeError):
        return False


def linked_entry(path):
    """True for a link directly inside the quarantine folder (the hub skill was one): only the link is moved or removed."""
    try:
        return P.is_link(path) and Path(path).parent.resolve(strict=True) == QUARANTINE.resolve(strict=True)
    except (OSError, RuntimeError):
        return False


def _clear_readonly(func, path, *_):
    if not P.is_link(path):
        os.chmod(path, stat.S_IRWXU)
    func(path)


def _unlink_inner_links(root):
    """Links inside a skill (a junction, a symlink) are removed as links, so nothing ever follows them out."""
    for dirpath, dirnames, filenames in os.walk(root):
        for d in list(dirnames):
            full = Path(dirpath, d)
            if P.is_link(full):
                dirnames.remove(d)
                try:
                    P.unlink_dir(full)
                except OSError:
                    full.unlink()
        for f in filenames:
            full = Path(dirpath, f)
            if full.is_symlink():
                full.unlink()


def _delete_entry(entry):
    import shutil
    entry = Path(entry)
    if linked_entry(entry):
        P.unlink_dir(entry)
    elif not inside_quarantine(entry):
        raise OSError(f"refusing to delete {entry}: not an entry of the quarantine folder")
    else:
        _unlink_inner_links(entry)
        if sys.version_info >= (3, 12):
            shutil.rmtree(entry, onexc=_clear_readonly)
        else:
            shutil.rmtree(entry, onerror=_clear_readonly)
    side = sidecar(entry)
    if side.is_file() and not side.is_symlink():
        side.unlink()


def _purge_entry(r, apply, say):
    """Deletes one quarantine entry (a dry run only reports it); False when it could not be deleted."""
    try:
        if apply:
            _delete_entry(r["entry"])
        say(("[DO]  " if apply else "[DRY] ") + f"skillscan: purge {r['name']} (quarantined {r['quarantined_at']:%Y-%m-%d})")
    except OSError as exc:
        say(f"[WARN] skillscan: could not purge {r['name']}: {exc}")
        return False
    return True


def _drop_orphan_metadata():
    """Deletes the quarantine's .json files whose skill folder is gone."""
    if QUARANTINE.is_dir():
        for f in QUARANTINE.glob("*.json"):
            if f.is_file() and not f.is_symlink() and not (QUARANTINE / f.stem).exists():
                f.unlink()


def purge_expired(apply, now=None, days=None, say=print, everything=False):
    """Deletes quarantine entries older than the retention (all of them with `everything`); returns the
    names purged (or that a dry run would purge). `say=None` is silent (the hook). Never raises."""
    now, say = now or utcnow(), say or (lambda _line: None)
    purged = []
    try:
        days = configured_days() if days is None else days
        if not days and not everything:
            return purged
        due = [r for r in entries(apply, days) if everything or (r["purge_at"] and r["purge_at"] <= now)]
        purged += [r["name"] for r in due if _purge_entry(r, apply, say)]
        if apply:
            _drop_orphan_metadata()
    except Exception as exc:  # noqa: BLE001 - housekeeping must never break its caller
        say(f"[WARN] skillscan: purge failed: {type(exc).__name__}")
    return purged


def human_left(delta):
    secs = int(delta.total_seconds())
    if secs <= 0:
        return "expired"
    days, hours = secs // 86400, secs % 86400 // 3600
    if days:
        return f"in {days} day{'s' if days != 1 else ''} {hours} h"
    return f"in {hours} h" if hours else "in under 1 h"


def find_copies(name):
    """Quarantine entries for a skill name (or one exact entry name), newest last."""
    return [r for r in entries() if name in (r["name"], r["entry"].name)]


def restore(names, hub, act):
    """Moves the newest quarantined copy of each name back to hub/<name> (unless that name is taken).
    Returns (restored names, problems)."""
    restored, problems = [], []
    for name in names:
        copies = find_copies(name)
        if not copies:
            problems.append(f"{name}: not in quarantine")
            continue
        src, skill = copies[-1]["entry"], copies[-1]["name"]
        if not (inside_quarantine(src) or linked_entry(src)) or not catalog.safe_dir_name(skill):
            problems.append(f"{name}: refusing unsafe quarantine entry {skill!r}")
            continue
        hub_root = Path(hub)
        dest = hub_root / skill
        if dest.parent.resolve() != hub_root.resolve():
            problems.append(f"{name}: refusing restore outside {hub_root}")
            continue
        if dest.exists() or P.is_link(dest):
            problems.append(f"{name}: {dest} already exists - remove or rename it first")
            continue
        act(f"skillscan: restore {src} -> {dest}", lambda s=src, d=dest: (
            Path(hub).mkdir(parents=True, exist_ok=True), _move(s, d),
            sidecar(s).unlink(missing_ok=True)))
        restored.append(skill)
    return restored, problems


def parse_selection(text, count):
    """'1,3,5-8' -> {0, 2, 4, 5, 6, 7} (zero-based); ValueError with a user-facing message otherwise."""
    picked = set()
    for part in text.replace(" ", "").split(","):
        if not part:
            continue
        lo, dash, hi = part.partition("-")
        if not lo.isdigit() or (dash and not hi.isdigit()):
            raise ValueError(f"'{part}' is not a number or a range like 5-8")
        a, b = int(lo), int(hi) if dash else int(lo)
        if a > b:
            raise ValueError(f"'{part}' is a backwards range")
        if a < 1 or b > count:
            raise ValueError(f"'{part}' is out of range: choose from 1 to {count}")
        picked.update(range(a - 1, b))
    return picked


def restore_allowed(hub, allow, act):
    """An allowed skill comes back from quarantine (the newest copy) unless the hub has that name again."""
    for name in sorted(allow):
        if find_copies(name):
            restore([name], hub, act)


def _resolve_flagged(flagged, act, choose, cache):
    """The one decision for the undecided DO_NOT_INSTALL skills: [outcome, ...] in order, each
    "quarantined", "kept" or "unasked" (choose() is None: nobody to ask)."""
    items = [{"name": s.name, "score": r.get("score"), "max_severity": r.get("max_severity"), "path": str(s)}
             for s, r in flagged]
    chosen = choose(items)
    out = []
    for s, r in flagged:
        if chosen is None:
            out.append("unasked")
        elif s.name in chosen:
            dest = _quarantine_dest(s.name)
            act(f"skillscan: {s.name}: {BLOCK} (risk {r.get('score')}, max {r.get('max_severity')}) "
                f"- quarantine -> {dest}",
                lambda s=s, r=r, dest=dest: _move_to_quarantine(s, dest, r.get("score"), r.get("max_severity")))
            out.append("quarantined")
        else:
            cache.get(s.name, {})["accepted"] = True
            out.append("kept")
    return out


def _summary(strict=False):
    """One summary line per outcome instead of a line per skill: a large hub has dozens of CAUTION verdicts."""
    unasked = (f"{BLOCK}, {'blocked (strict)' if strict else 'linked'} - decide in an interactive "
               f"`{P.command_hint('skills --apply')}`, or keep all of them after a review with --accept-flagged")
    return (("unasked", unasked),
            ("kept", f"{BLOCK}, linked - kept by you (asked again only if it changes)"),
            ("accepted", f"{BLOCK}, linked - accepted with --accept-flagged (asked again only if it changes)"),
            ("kept earlier", f"{BLOCK}, linked - kept by you earlier"),
            ("allowed", f"{BLOCK}, linked - allowed in config"),
            (CAUTION, f"{CAUTION}, linked"),
            ("failed", "scan failed, blocked (strict)" if strict else "scan failed, linked unscanned until they change"))


def _usable_scanner(count, strict=False):
    """(executable, version) of a SkillSpector that starts; (None, None) after warning that `count` skills go unscanned."""
    action = "blocked (strict)" if strict else "linked unscanned"
    exe = find_scanner()
    if not exe:
        print(f"[WARN] skillscan: SkillSpector not found - {count} skill(s) {action}. Install: {INSTALL_HINT}")
        return None, None
    version = scanner_version(exe)
    if isinstance(version, StartError):
        hint = f" {UV_TOOL_HINT}" if "trampoline" in version.lower() else ""
        print(f"[WARN] skillscan: SkillSpector does not start ({version}) - {count} skill(s) {action}.{hint}")
        return None, None
    return exe, version


def _outcome(name, r, allow, accept_flagged, cache):
    """(group, label) of one verdict: (None, None) for a safe skill, "flagged" for a blocked one still to decide."""
    rec, label = r.get("recommendation"), f"{name} ({r.get('score')})"
    if "error" in r:
        return "failed", f"{name} ({r['error']})"
    if rec == SAFE:
        return None, None
    if rec == CAUTION:
        return CAUTION, label
    if rec != BLOCK:
        return "unknown", f"{name} ({rec!r})"
    if name in allow:
        return "allowed", label
    if r.get("accepted"):
        return "kept earlier", label
    if accept_flagged:
        cache.get(name, {})["accepted"] = True
        return "accepted", label
    return "flagged", label


def _print_groups(groups, brief, hub, strict=False):
    """One warning line per outcome group; `brief` counts the CAUTION skills instead of naming them."""
    unknown = ("unknown", "unknown verdict, blocked (strict)" if strict else "unknown verdict, linked")
    for outcome, text in _summary(strict) + (unknown,):
        if brief and outcome == CAUTION and groups.get(outcome):
            print(f"[WARN] skillscan: {len(groups[outcome])} {text} (`{P.command_hint('skills')}` names them)")
        elif groups.get(outcome):
            print(f"[WARN] skillscan: {len(groups[outcome])} {text}: {', '.join(groups[outcome])}")
    if (groups.get(CAUTION) and not brief) or groups.get("unasked"):
        print(f"  Review one: {EXE} scan \"{hub / '<name>'}\"")


def _group_names(groups, *keys):
    return {label.split(" (")[0] for key in keys for label in groups.get(key, ())}


def gate(skills, act, apply, llm=False, allow=(), choose=lambda items: None, accept_flagged=False,
         brief=False, strict=None):
    """Scans the hub skills; returns the names that must not be linked. `choose(items)` picks, once and after all verdicts,
    the flagged skills to quarantine (a set of names; None: nobody to ask). `brief` counts CAUTION skills, not names."""
    allow = set(allow)
    if not skills:
        return set()
    strict = configured_strict() if strict is None else bool(strict)
    exe, version = _usable_scanner(len(skills), strict=strict)
    if not exe:
        if strict:
            return {s.name for s in skills}
        return set()
    cache = load_cache()
    print(f"skillscan: SkillSpector {version}, {'static + LLM' if llm else 'static'} analysis of {len(skills)} skill(s)")
    results, groups, flagged = verdicts(skills, exe, version, llm, cache, cache_errors=not strict), {}, []
    for s in skills:
        outcome, label = _outcome(s.name, results[s.name], allow, accept_flagged, cache)
        if outcome == "flagged":
            flagged.append((s, results[s.name]))
        elif outcome:
            groups.setdefault(outcome, []).append(label)
    if flagged:
        for (s, r), outcome in zip(flagged, _resolve_flagged(flagged, act, choose, cache)):
            groups.setdefault(outcome, []).append(f"{s.name} ({r.get('score')})")
    _print_groups(groups, brief, skills[0].parent, strict=strict)
    blocked = _group_names(groups, "quarantined")
    if blocked:
        print(f"skillscan: {len(blocked)} skill(s) quarantined: {', '.join(sorted(blocked))}; "
              f"restore one with `{P.command_hint('quarantine restore <name>')}`")
    if strict:
        extra = _group_names(groups, "unasked", "failed", "unknown")
        if extra:
            print(f"[WARN] skillscan: strict mode - blocking {len(extra)} skill(s): {', '.join(sorted(extra))}")
            blocked |= extra
    if apply:
        save_cache(cache)
    return blocked


def main(argv=None):
    """`python -m trirouter.skillscan --purge-expired`: the purge the Claude SessionStart hook starts in a detached
    process (a large quarantined skill takes seconds to delete). Always 0."""
    args = list(sys.argv[1:] if argv is None else argv)
    if args != ["--purge-expired"]:
        print("usage: python -m trirouter.skillscan --purge-expired   (by hand: `trirouter quarantine purge`)")
        return 0
    P.NO_WINDOW = True
    purge_expired(apply=True, say=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())

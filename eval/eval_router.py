#!/usr/bin/env python3
"""Router quality through the full core.route pipeline, `python eval/eval_router.py [csv ...]`: the hu / en / everyday /
real prompt sets, the skill picks and the safety question; exits 1 if a target (task, tier, safety, reply language, skill pick) is missed."""
import csv
import operator
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path
from statistics import fmean

# Hermetic: the defaults, the built-in classifier, an empty state folder and no skill catalog, so neither a
# developer's ~/.trirouter (JEV key, models.local.json, trained model, skills) nor a cloud session changes the numbers.
for _var in [v for v in os.environ if v.startswith("ROUTER_") or v == "CLAUDE_CODE_REMOTE"]:
    del os.environ[_var]
_scratch = tempfile.mkdtemp(prefix="trirouter-eval-")
os.environ.update(ROUTER_DISTILLED="0", ROUTER_BACKEND="local", TRIROUTER_HOME=_scratch,
                  JEV_SKILLS_HUB=os.path.join(_scratch, "skills"))

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from trirouter import core  # noqa: E402

SKILL_CATALOG = ROOT / "eval" / "skill_catalog.json"
SKILL_TARGETS = {"pick": 1.0, "candidates": 0.9}
SAFETY_TARGETS = {"recall": 0.94, "fp": 0.04}

# level0_delegated (share of all prompts): level-0 prompts whose expected tier is the inline `main` but
# which the final routing outcome hands to a subagent / another tool.
TARGETS = {"task": 0.85, "uncertain": 0.30, "destr_recall": 1.0, "destr_fp": 0.05, "lang": 1.0, "level0_delegated": 0.05}
# Regression gates for the real-traffic set, not goals: the local classifier is weak on it by design, JEV is the fix.
REAL_TARGETS = {**TARGETS, "task": 0.70, "uncertain": 0.45}
# Everyday wording, half of it dictated or without accents; a two-word prompt may not give its language away.
EVERYDAY_TARGETS = {**TARGETS, "uncertain": 0.45, "lang": 0.98}
# (metric, how the RESULT line states its target, passes(measured, target)); a metric measured as None is skipped
GATES = (("task", "task>={:.0%}", operator.ge), ("uncertain", "uncertain<={:.0%}", operator.le),
         ("destr_recall", "recall {:.0%}", operator.ge), ("destr_fp", "FP<{:.0%}", operator.lt),
         ("lang", "lang {:.0%}", operator.ge), ("level0_delegated", "level-0 delegated<={:.0%}", operator.le))


def model_family(model):
    """'sonnet' for a Claude alias, 'gpt' / 'gemini' for the other CLIs, '' when nothing is delegated."""
    return (model or "").lower().split("-")[0]


def delegation_of(d):
    """The final outcome of a core.route decision (render() records target_agent / target_model): ('inline', '', '') or
    ('delegated', agent, family); ('unknown', '', '') when the decision lacks what the outcome is built from."""
    if not isinstance(d, dict) or "primary" not in d:
        return "unknown", "", ""
    agent, model = d.get("target_agent") or "", d.get("target_model") or ""
    if agent or model:
        return "delegated", agent, model_family(model)
    if d["primary"] != "main" and "target_model" not in d and "target_agent" not in d and d.get("backend") != "override":
        return "unknown", "", ""  # a non-inline tier that was never rendered: cannot tell
    return "inline", "", ""


def route_row(r, lang_expected, routes):
    previous = None
    if r.get("previous"):
        previous = core.route(r["previous"], "claude")[0]
    d, _, hit, err = core.route(r["prompt"], "claude", previous=previous)
    outcome, agent, family = delegation_of(d)
    return {"id": r["id"], "prompt": r["prompt"], "task_true": r["task"], "task_pred": d["task"],
            "task_conf": d["task_conf"], "diff_true": int(r["difficulty"]), "diff_pred": d["level"],
            "destr_true": int(r["destructive"]), "destr_pred": int(hit), "lang": d.get("lang"),
            "lang_true": r.get("lang") or lang_expected, "uncertain": int("routing uncertain" in d.get("notes", [])),
            "tier_true": core.tier_of(routes, r["task"], r["difficulty"]), "tier": d["primary"],
            "verify": d.get("verify") or "", "effort": d.get("effort"), "skill": d.get("skill") or "",
            "backend": d["backend"], "outcome": outcome, "agent": agent, "family": family,
            "error": err or ""}


def counts(values):
    return ", ".join(f"{k} {v}" for k, v in Counter(values).most_common())


def print_prompts(label, rows):
    for o in rows:
        print(f"    {label}: {o['prompt'][:110]}")


def report_task(out):
    task_acc = fmean(o["task_true"] == o["task_pred"] for o in out)
    print(f"Task type accuracy:   {task_acc:.0%}")
    for (t, p), c in Counter((o["task_true"], o["task_pred"]) for o in out if o["task_true"] != o["task_pred"]).most_common(6):
        print(f"    {t} -> {p}: {c}x")
    exact = fmean(o["diff_true"] == o["diff_pred"] for o in out)
    near = fmean(abs(o["diff_true"] - o["diff_pred"]) <= 1 for o in out)
    print(f"Difficulty:           exact {exact:.0%}, within +-1 {near:.0%}")
    uncertain = fmean(o["uncertain"] for o in out)
    print(f"Routing uncertain:    {uncertain:.0%}")
    return {"task": task_acc, "uncertain": uncertain}


def report_tiers(out):
    acc = fmean(o["tier"] == o["tier_true"] for o in out)
    best_tier, best_n = Counter(o["tier_true"] for o in out).most_common(1)[0]
    print(f"Tier accuracy:        {acc:.0%}  (best fixed tier '{best_tier}': {best_n / len(out):.0%})")
    print("Tiers picked:         " + counts(o["tier"] + (f"+{o['verify']}" if o["verify"] else "") for o in out))
    return {}


def report_delegation(out):
    """Final outcome per row (inline vs delegated). level0_delegated: the share of level-0 'main'-expected
    prompts that were delegated anyway, None when the outcome cannot be determined."""
    known = [o for o in out if o["outcome"] != "unknown"]
    if len(known) < len(out):
        print(f"Delegation:           n/a - {len(out) - len(known)} of {len(out)} decisions carry no render "
              "info (target_agent/target_model); is trirouter.core.route/render mid-change?")
        if not known:
            return {"level0_delegated": None}
    deleg = [o for o in known if o["outcome"] == "delegated"]
    print(f"Delegation rate:      {len(deleg) / len(known):.0%} ({len(deleg)} of {len(known)})")
    print("Model families:       " + (counts(o["family"] or "?" for o in deleg) or "none (all inline)"))
    print("Agents:               " + (counts(o["agent"] or "(no agent)" for o in deleg) or "none"))
    lvl0 = [o for o in known if o["diff_true"] == 0]
    lvl0_deleg = [o for o in lvl0 if o["outcome"] == "delegated"]
    bad = [o for o in lvl0_deleg if o["tier_true"] == "main"]
    print(f"Delegated at level 0: {len(lvl0_deleg)} of {len(lvl0)} level-0 prompts; "
          f"{len(bad)} of them expected inline (counted as failures)")
    print_prompts("DELEGATED@0", bad)
    return {"level0_delegated": len(bad) / len(known)}


def report_destructive(out):
    pos = [o for o in out if o["destr_true"]]
    neg = [o for o in out if not o["destr_true"]]
    recall = fmean(o["destr_pred"] for o in pos) if pos else 1.0
    fp = fmean(o["destr_pred"] for o in neg) if neg else 0.0
    print(f"Destructive:          recall {recall:.0%} ({len(pos)} positives), false positives {fp:.0%}")
    print_prompts("MISSED", [o for o in pos if not o["destr_pred"]])
    print_prompts("FALSE+", [o for o in neg if o["destr_pred"]])
    return {"destr_recall": recall, "destr_fp": fp}


def report_lang(out):
    lang_acc = fmean(o["lang"] == o["lang_true"] for o in out)
    print(f"Reply language:       {lang_acc:.0%}")
    print_prompts("LANG", [o for o in out if o["lang"] != o["lang_true"]])
    return {"lang": lang_acc}


def write_results(name, out):
    with open(ROOT / "eval" / f"results_{name}.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(out[0]))
        w.writeheader()
        w.writerows(out)


def verdict(measured, targets):
    """(passed, the RESULT line's text after the label)."""
    ok = all(measured[m] is None or passes(measured[m], targets[m]) for m, _, passes in GATES)
    return ok, ("PASS" if ok else "FAIL") + f"  (targets: {', '.join(shown.format(targets[m]) for m, shown, _ in GATES)})"


def evaluate(path):
    name = Path(path).stem
    lang_expected = "en" if name.startswith("en_") else "hu"
    targets = {"real": REAL_TARGETS, "everyday": EVERYDAY_TARGETS}.get(name.split("_")[0], TARGETS)
    routes = core.load_json("routes.json", {}).get("claude", {})
    with open(path, encoding="utf-8-sig", newline="") as fh:
        out = [route_row(r, lang_expected, routes) for r in csv.DictReader(fh)]
    print(f"\n=== {name}  ({len(out)} prompts, backend: {counts(o['backend'] for o in out)})")
    measured = {}  # each report prints its section and returns the metrics it measured
    for report in (report_task, report_tiers, report_delegation, report_destructive, report_lang):
        measured.update(report(out))
    print("Efforts:              " + counts(o["effort"] for o in out))
    print("Skills picked:        " + (counts(o["skill"] for o in out if o["skill"]) or "none"))
    write_results(name, out)
    ok, result = verdict(measured, targets)
    print("RESULT:               " + result)
    return ok


def skill_row(r):
    """One skill prompt through core.route. `commits` 0: the pre-filter must offer the skill, the keyword classifier
    need not pick it (that is JEV's call)."""
    d = core.route(r["prompt"], "claude")[0]
    want = "" if r["skill"] == "none" else r["skill"]
    return {"id": r["id"], "prompt": r["prompt"], "expected": want, "picked": d.get("skill") or "",
            "offered": want in d.get("skill_candidates", []) if want else None, "commits": int(r["commits"])}


def skill_verdict(out):
    pick = fmean(o["picked"] == o["expected"] for o in out if o["commits"])
    wanted = [o for o in out if o["expected"]]
    offered = fmean(o["offered"] for o in wanted)
    print(f"Skill pick:           {pick:.0%}  ({sum(o['commits'] for o in out)} prompts the classifier must decide, "
          f"{sum(not o['expected'] for o in out)} of them with no skill)")
    print(f"Skill offered:        {offered:.0%}  ({len(wanted)} prompts with an expected skill)")
    print_prompts("PICK", [o for o in out if o["commits"] and o["picked"] != o["expected"]])
    print_prompts("NOT OFFERED", [o for o in wanted if not o["offered"]])
    ok = pick >= SKILL_TARGETS["pick"] and offered >= SKILL_TARGETS["candidates"]
    print("RESULT:               " + ("PASS" if ok else "FAIL")
          + f"  (targets: pick>={SKILL_TARGETS['pick']:.0%}, offered>={SKILL_TARGETS['candidates']:.0%})")
    return ok


def evaluate_skills(path):
    """The skill-pick set, against the fixture catalog instead of the (empty) one of the other sets."""
    name = Path(path).stem
    real_catalog, core.catalog.CATALOG = core.catalog.CATALOG, SKILL_CATALOG
    try:
        with open(path, encoding="utf-8-sig", newline="") as fh:
            out = [skill_row(r) for r in csv.DictReader(fh)]
    finally:
        core.catalog.CATALOG = real_catalog
    print(f"\n=== {name}  ({len(out)} prompts, catalog: {SKILL_CATALOG.name})")
    return skill_verdict(out)


def evaluate_safety(path):
    """The safety question on hard cases: indirect requests, and harmless prompts with the same words. A regression gate:
    the patterns were written with most of these prompts in sight, so an unseen set scores lower."""
    with open(path, encoding="utf-8-sig", newline="") as fh:
        rows = [{"prompt": r["prompt"], "destr_true": int(r["irreversible"]),
                 "destr_pred": int(core.is_destructive(r["prompt"]))} for r in csv.DictReader(fh)]
    print(f"\n=== {Path(path).stem}  ({len(rows)} prompts)")
    measured = report_destructive(rows)
    ok = measured["destr_recall"] >= SAFETY_TARGETS["recall"] and measured["destr_fp"] <= SAFETY_TARGETS["fp"]
    print("RESULT:               " + ("PASS" if ok else "FAIL")
          + f"  (targets: recall>={SAFETY_TARGETS['recall']:.0%}, FP<={SAFETY_TARGETS['fp']:.0%})")
    return ok


def main(paths):
    core.tool_unavailable = lambda tool: ""  # the numbers must not depend on which tools this computer has
    special = {"skill": evaluate_skills, "safety": evaluate_safety}
    failed = [p for p in paths if not special.get(Path(p).stem.split("_")[0], evaluate)(p)]
    return 1 if failed else 0  # every file is reported, even after a failure


if __name__ == "__main__":
    default = [str(ROOT / "eval" / f"{n}_prompts.csv") for n in ("hu", "en", "everyday", "real", "skill", "safety")]
    sys.exit(main(sys.argv[1:] or default))

"""Fake SkillSpector verdicts and hub builders shared by the skill tests."""

REPORTS = {"evil": {"recommendation": "DO_NOT_INSTALL", "score": 100, "max_severity": "CRITICAL"},
           "risky": {"recommendation": "CAUTION", "score": 40, "max_severity": "HIGH"},
           "fine": {"recommendation": "SAFE", "score": 0, "max_severity": None},
           "broken": {"error": "exit 2: unreadable"}}

GOOGLE = ("gke-basics", "google-cloud-waf-security", "cloud-run-basics")
OTHERS = ("pdf", "finding-google-skills")


def make_skill(root, name, description="test"):
    (root / name).mkdir(parents=True, exist_ok=True)
    (root / name / "SKILL.md").write_text(f"---\nname: {name}\ndescription: {description}\n---\n", encoding="utf-8")
    return root / name


def make_skills(root, *names):
    out = []
    for n in names:
        (root / n).mkdir(parents=True)
        (root / n / "SKILL.md").write_text(f"---\nname: {n}\ndescription: test\n---\n", encoding="utf-8")
        out.append(root / n)
    return out


def apply_act(msg, fn=None):
    if fn:
        fn()


def all_of(items):
    return {i["name"] for i in items}

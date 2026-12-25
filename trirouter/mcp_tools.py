"""MCP tool definitions and handlers; reloaded by mcp_server whenever the package source changes."""
import json
from pathlib import Path

from . import catalog, core, platforms

MAX_SKILL_CHARS = 20000
MAX_SKILL_LIMIT = 100
PROVIDERS = ("claude-chat", *platforms.PROVIDER_NAMES)

TOOLS = [
    {"name": "route_prompt",
     "description": "Call FIRST for every new user request. Returns the router's decision (task type, difficulty, "
                    "recommended model and reasoning effort, safety flag, reply language) and, if a skill fits, that "
                    "skill's instructions. Follow the returned instructions.",
     "inputSchema": {"type": "object", "required": ["prompt"], "properties": {
         "prompt": {"type": "string", "description": "The user's request, verbatim."},
         "provider": {"type": "string", "enum": list(PROVIDERS),
                      "description": "Which tool is asking (default claude-chat: Claude desktop Chat/Cowork)."}}}},
    {"name": "list_skills",
     "description": "List skills available on this machine (shared hub + every tool's own skills), best matches first.",
     "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}, "limit": {"type": "integer"}}}},
    {"name": "get_skill",
     "description": "Return the full SKILL.md instructions of one skill by name (as listed by list_skills).",
     "inputSchema": {"type": "object", "required": ["name"], "properties": {"name": {"type": "string"}}}},
]


def read_skill(entry):
    raw_path = entry.get("path")
    if not catalog.known_path(raw_path):
        return f"(refused to read {raw_path!r}: outside known skill roots)"
    try:
        root = Path(raw_path).resolve(strict=True)
        if not catalog.known_resolved_path(root):
            return f"(refused to read {raw_path!r}: symlink escapes known skill roots)"
        skill_md = (root / "SKILL.md").resolve(strict=True)
        if not skill_md.is_relative_to(root):
            return f"(refused to read {raw_path}/SKILL.md: symlink escapes skill folder)"
        text = skill_md.read_text(encoding="utf-8", errors="replace")
    except (OSError, RuntimeError) as exc:
        return f"(could not read {raw_path}/SKILL.md: {exc})"
    return text[:MAX_SKILL_CHARS] + ("\n...[truncated]" if len(text) > MAX_SKILL_CHARS else "")


def tool_route_prompt(args):
    prompt = str(args.get("prompt", "")).strip()
    provider = args.get("provider") or "claude-chat"
    if not isinstance(provider, str) or provider not in PROVIDERS:
        return f"Unknown provider {provider!r} (expected one of {', '.join(sorted(PROVIDERS))}).", True
    if not prompt:
        return "Empty prompt - nothing to route.", True
    if core.is_private(prompt):
        return core.PRIVATE_NOTE, False
    d, text, _, error = core.route(prompt, provider)
    decision = {k: d.get(k) for k in ("task", "level", "primary", "skill", "lang", "backend", "skill_candidates")}
    decision.update(model=d.get("route_model"), effort=d.get("route_effort") or d.get("effort"), agent=d.get("target_agent"))
    out = [text, "", "Decision: " + json.dumps(decision, ensure_ascii=False)]
    if error:
        out.append(f"(JEV unavailable, local router used: {error})")
    if d.get("skill"):
        entry = next((s for s in catalog.load_catalog() if s["name"] == d["skill"]), None)
        if entry:
            out += ["", f"=== Skill `{entry['name']}` (SKILL.md) ===", read_skill(entry)]
    return "\n".join(out), False


def tool_list_skills(args):
    cat = catalog.load_catalog()
    try:
        limit = int(args.get("limit") or 20)
    except (TypeError, ValueError):
        limit = 20
    limit = max(1, min(limit, MAX_SKILL_LIMIT))
    q = core.clip(str(args.get("query") or "").strip())
    items = [s for _, s in catalog.prefilter(q, cat, limit, min_score=0.5)] if q else cat[:limit]
    if not items:
        return "No matching skill.", False
    return "\n".join(f"- {s['name']} [{', '.join(s['native_in'])}]: {s['description'][:200]}" for s in items), False


def tool_get_skill(args):
    name = str(args.get("name", "")).strip()
    entry = next((s for s in catalog.load_catalog() if s["name"] == name or s["name"].split(":")[-1] == name), None)
    if not entry:
        return f"Unknown skill '{name}'. Use list_skills.", True
    return f"Skill `{entry['name']}` - folder: {entry['path']}\n\n{read_skill(entry)}", False


HANDLERS = {"route_prompt": tool_route_prompt, "list_skills": tool_list_skills, "get_skill": tool_get_skill}

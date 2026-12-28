"""Kimi, DeepSeek, GLM and local models behind Claude Code or Codex: how a session is recognised, and the effort, agent
count and worker the router advises there."""
import json

import pytest

from hook_helpers import hook_json
from trirouter import core, doctor, queue_state, vendors

HARD = ("Redesign the architecture of the whole system: backend api, frontend and database migration, and prove that "
        "the locking is correct")
FIX = "fix the login bug in src/auth.py"
WORKERS = {"name": "glm", "workers": True}


def env(url, model=None, **more):
    return {"ANTHROPIC_BASE_URL": url, **({"ANTHROPIC_MODEL": model} if model else {}), **more}


@pytest.mark.parametrize("environment, expected", [
    ({}, None),
    (env("https://api.anthropic.com"), None),
    (env("https://eu.gateway.example/anthropic"), None),  # a gateway in front of Claude itself
    (env("https://eu.gateway.example/anthropic", "claude-opus-latest"), None),
    (env("https://eu.gateway.example/anthropic", "opusplan"), None),
    (env("https://api.kimi.ai/coding/", "k3[1m]"), "kimi"),
    (env("https://api.moonshot.ai/anthropic"), "kimi"),
    (env("https://api.deepseek.com/anthropic"), "deepseek"),
    (env("https://API.Z.AI/api/anthropic"), "glm"),
    (env("https://open.bigmodel.cn/api/anthropic"), "glm"),
    (env("https://notz.ai/anthropic"), None),
    (env("https://openrouter.ai/api", "deepseek/deepseek-v4-pro"), "deepseek"),
    (env("https://openrouter.ai/api", "z-ai/glm-5.3[1m]"), "glm"),
    (env("https://openrouter.ai/api", "some/unknown-model"), "other"),
    (env("http://localhost:11434"), "local"),
    (env("http://127.0.0.1:1234"), "local"),
    (env("http://localhost:8080"), None),  # a local proxy in front of Claude
    (env("http://localhost:8080", "qwen3-coder"), "local"),
    (env("http://192.168.1.20:8000", "glm-air"), "local"),
    (env("http://gpu-box:8000", "gemma4"), "local"),
    (env("http://[::1]:11434"), "local"),
    (env("http://localhost:11434", "glm-5.3:cloud"), "glm"),  # Ollama only forwards it
    (env("http://localhost:4000", "glm-5.3", ROUTER_VENDOR="GLM"), "glm"),
    (env("http://localhost:4000", "glm-5.3", ROUTER_VENDOR="nonsense"), "local"),
    (env("not a url"), None),
    (env("http://[broken"), None),
    (env("http://localhost:notaport", "x"), None),
])
def test_claude_code_session_is_recognised_by_its_environment(environment, expected):
    found = vendors.detect(environment)
    assert (found and found["name"]) == expected


@pytest.mark.parametrize("extra, workers", [
    ({}, False), ({"ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.3"}, True),
    ({"ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.3", "CLAUDE_CODE_EFFORT_LEVEL": "max"}, False),
])
def test_a_worker_needs_the_opus_alias_and_a_free_effort(extra, workers):
    assert vendors.detect(env("https://api.z.ai/api/anthropic", **extra)) == {"name": "glm", "workers": workers}
    assert vendors.detect(env("http://localhost:11434", "gemma4", **extra))["workers"] is False


@pytest.mark.parametrize("model, expected", [
    (None, None), ("", None), ("gpt-5.6-sol", None), ("gpt-5.6-codex", None), ("codex-mini", None), ("o4-mini", None),
    ("kimi-k3", "kimi"), ("k3.2-flash", "kimi"), ("deepseek-v4-pro", "deepseek"), ("glm-5.4", "glm"),
    ("gpt-oss:20b", "local"), ("deepseek-r1:8b", "local"), ("glm-5.3:cloud", "glm"), ("qwen/qwen3-coder", "local"),
    ("openai/gpt-5.5", None), ("deepseek/deepseek-v4:free", "deepseek"), ("z-ai/glm-5.3:free", "glm"), ("moonshotai/kimi-k3:nitro", "kimi"),
    ("huihui_ai/deepseek-r1-abliterated:8b", "local"), ("hf.co/unsloth/GLM-4.7-Flash-GGUF:Q4_K_M", "local"), ("hf.co/unsloth/GLM-4.7-GGUF", "local"),
])
def test_codex_session_is_recognised_by_its_model(model, expected):
    found = vendors.from_codex_model(model)
    assert (found and found["name"]) == expected


def test_every_codex_model_of_the_catalog_is_openais_own():
    for model in core.load_json("models.json", {})["codex"]["models"]:
        assert vendors.from_codex_model(model["id"]) is None, model["id"]


def route(prompt, vendor, provider="claude"):
    d, text, _hit, error = core.route(prompt, provider, backend="local", vendor=vendor)
    assert error is None
    return d, text


@pytest.mark.parametrize("vendor, prompt, effort, agents", [
    ("kimi", "What is TCP?", "low", 0), ("kimi", FIX, "high", 0), ("kimi", HARD, "max", None),
    ("deepseek", HARD, "max", None), ("glm", HARD, "max", 2),
    ("local", "What is TCP?", "low", 0), ("local", FIX, "high", 0), ("local", HARD, "high", 0),
])
def test_effort_and_agents_follow_the_difficulty_and_the_vendor(vendor, prompt, effort, agents):
    d, text = route(prompt, vendor)
    uncapped = core.route(prompt, "claude", backend="local")[0]["extra_agents"]
    assert d["route_effort"] == effort and f"vendor={vendor} effort={effort}" in text
    assert d["extra_agents"] == (uncapped if agents is None else min(agents, uncapped))
    assert d["route_model"] is None and not any(f in text for f in ("haiku", "sonnet", "fable", "claude"))


def test_a_local_model_is_told_whether_to_think():
    assert "effort=low thinking=off." in route("What is TCP?", "local")[1]
    assert "effort=high thinking=on." in route(FIX, "local")[1]
    assert "thinking=" not in route(FIX, "glm")[1]


def test_hard_work_goes_to_a_worker_only_where_one_can_run(monkeypatch):
    d, text = route(HARD, WORKERS)
    assert d["target_agent"] == "opus-worker-max" and "`opus-worker-max`" in text
    d, text = route(HARD, {"name": "glm", "workers": False})
    assert "target_agent" not in d and "stay in this session" in text
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    assert "target_agent" not in route(HARD, WORKERS)[0]


@pytest.mark.parametrize("tag, effort", [("#fast", "low"), ("#haiku", "low"), ("#main", "high"), ("#opus", "max")])
def test_override_tags_choose_the_effort(tag, effort):
    assert route(f"{tag} {FIX}", "glm")[0]["route_effort"] == effort


def test_another_tool_stays_reachable_with_its_own_model():
    d, text = route(f"#codex {FIX}", "glm")
    assert d["primary"] == "cli:codex" and d["route_model"].startswith("gpt-") and "vendor=" not in text


def test_the_safety_question_stays_in_a_vendor_session():
    for vendor in ("kimi", "local"):
        assert "SAFETY:" in route("delete every file in the production bucket", vendor)[1]


@pytest.mark.parametrize("vendor", core.vendor_specs())
def test_vendor_specs_are_complete_and_never_exceed_the_routers_own_cap(vendor):
    spec = core.vendor_specs()[vendor]
    assert spec["label"] and spec["efforts"] and set(spec["efforts"]) <= {"low", "medium", "high", "xhigh", "max"}
    assert set(spec.get("thinking", spec["efforts"])) == set(spec["efforts"])
    assert spec["max_extra_agents"] is None or 0 <= spec["max_extra_agents"] <= core.MAX_EXTRA_AGENTS


@pytest.fixture
def session(hook_state, monkeypatch, capsys):
    def run(event, payload, provider="claude"):
        out = hook_json(monkeypatch, capsys, provider, event, {"session_id": "s", "cwd": "/w", **payload})
        return ((out or {}).get("hookSpecificOutput") or {}).get("additionalContext", "")
    return run


def test_the_session_start_records_the_vendor_for_later_prompts(session, monkeypatch):
    for name, value in env("https://api.z.ai/api/anthropic", "glm-5.3", ANTHROPIC_DEFAULT_OPUS_MODEL="glm-5.3").items():
        monkeypatch.setenv(name, value)
    session("SessionStart", {"source": "startup"})
    for name in ("ANTHROPIC_BASE_URL", "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL"):
        monkeypatch.delenv(name)  # the daemon that answers the prompt has another environment
    assert "vendor=glm effort=max" in session("UserPromptSubmit", {"prompt": HARD})
    assert "vendor=" not in session("UserPromptSubmit", {"prompt": HARD, "session_id": "another"})


def test_a_resumed_session_forgets_a_vendor_it_no_longer_uses(session, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://localhost:11434")
    session("SessionStart", {"source": "startup"})
    monkeypatch.delenv("ANTHROPIC_BASE_URL")
    session("SessionStart", {"source": "resume"})
    assert "vendor=" not in session("UserPromptSubmit", {"prompt": FIX})


def test_a_model_chosen_on_the_command_line_names_the_vendor(session, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example")
    session("SessionStart", {"source": "startup", "model": "glm-5.3"})
    session("SessionStart", {"source": "compact"})  # names no model
    assert "vendor=glm" in session("UserPromptSubmit", {"prompt": FIX})
    session("SessionStart", {"source": "startup", "model": "claude-opus-5"})
    assert "vendor=" not in session("UserPromptSubmit", {"prompt": FIX})


def test_a_session_without_a_vendor_writes_no_state(session):
    session("SessionStart", {"source": "startup"})
    assert not list(core.STATE_DIR.rglob("*session_vendors*"))


def test_a_go_ahead_keeps_the_vendor_and_the_effort(session, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://api.deepseek.com/anthropic")
    session("SessionStart", {"source": "startup"})
    session("UserPromptSubmit", {"prompt": HARD})
    session("Stop", {})
    assert "vendor=deepseek effort=max" in session("UserPromptSubmit", {"prompt": "go ahead"})


def test_a_local_session_gets_no_subagent_budget(session, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "http://localhost:11434")
    session("SessionStart", {"source": "startup"})
    session("UserPromptSubmit", {"prompt": HARD, "prompt_id": "p"})
    assert queue_state.PROMPTS.get(core.STATE_DIR, "p")["budget"] == 0


def test_a_codex_session_on_another_model_is_routed_by_effort(session):
    text = session("UserPromptSubmit", {"prompt": FIX, "model": "deepseek-v4-pro"}, "codex")
    assert "vendor=deepseek effort=high" in text and "gpt-" not in text
    assert "vendor=" not in session("UserPromptSubmit", {"prompt": FIX, "model": "gpt-5.6-sol", "session_id": "o"}, "codex")


def test_doctor_names_what_keeps_the_effort_from_working(monkeypatch, capsys):
    settings = {"env": env("https://api.z.ai/api/anthropic", CLAUDE_CODE_EFFORT_LEVEL="max")}
    doctor.report_vendor(settings)
    out = capsys.readouterr().out
    assert out.startswith("[!!]") and "CLAUDE_CODE_EFFORT_LEVEL" in out and "ANTHROPIC_DEFAULT_OPUS_MODEL" in out
    doctor.report_vendor({"env": env("https://api.z.ai/api/anthropic", ANTHROPIC_DEFAULT_OPUS_MODEL="glm-5.3")})
    assert capsys.readouterr().out.split() == ["[OK]", "Claude", "Code", "model", "vendor", "GLM"]
    for harmless in (None, {}, {"env": "broken"}, {"env": {"ANTHROPIC_BASE_URL": 5}}):
        doctor.report_vendor(harmless)
        assert capsys.readouterr().out == ""


def test_route_json_answers_for_a_vendor(monkeypatch, capsys):
    from trirouter import cli
    monkeypatch.setattr(core, "BACKEND", "local")
    assert cli.main(["route", "--json", "--provider", "local", "What", "is", "TCP?"]) in (0, None)
    out = json.loads(capsys.readouterr().out)
    assert (out["provider"], out["model"], out["effort"], out["thinking"], out["agent"]) == ("local", None, "low", "off", None)

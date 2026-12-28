import json
from pathlib import Path

import pytest

from hook_helpers import feed_stdin, hook_json as run, hook_text
from trirouter import catalog as skill_index, core, hooks as run_hook, lang, mcp_server

CATALOG = [
    {"name": "anthropic-skills:pptx", "description": "Create and edit PowerPoint presentations, slide decks (.pptx).",
     "path": "C:/x/pptx", "native_in": ["claude"]},
    {"name": "anthropic-skills:xlsx", "description": "Work with Excel spreadsheets (.xlsx): formulas, charts, pivot tables.",
     "path": "C:/x/xlsx", "native_in": ["claude"]},
    {"name": "cloud-run-basics", "description": "Deploy and manage Cloud Run services, jobs and worker pools.",
     "path": "C:/x/crb", "native_in": ["claude", "codex", "antigravity"]},
    {"name": "imagegen", "description": "Generate images with an image model.", "path": "C:/x/img", "native_in": ["codex"]},
]


@pytest.fixture(autouse=True)
def fixed_catalog(hook_state, monkeypatch):
    monkeypatch.setattr(skill_index, "load_catalog", lambda: CATALOG)
    monkeypatch.setattr(skill_index, "SOURCES", [(Path("C:/x"), False, skill_index.PROVIDERS, None)])  # the catalog's root


@pytest.mark.parametrize("text,expected", [
    ("Mi Magyarország fővárosa?", "hu"),
    ("irj egy fuggvenyt ami megforditja a stringet", "hu"),
    ("Refaktoráld az auth modult", "hu"),
    ("Write a function that reverses a string", "en"),
    ("What is the capital of Hungary?", "en"),
    ("Explain the TCP three-way handshake", "en"),
    ("", "hu"),
])
def test_language(text, expected):
    assert lang.detect(text) == expected


@pytest.mark.parametrize("text,task", [
    ("Mi Magyarország fővárosa?", "qa"), ("What is the capital of France?", "qa"),
    ("Írj pytest teszteket a parser modulhoz", "test"), ("Write unit tests for the parser", "test"),
    ("Javítsd ki a bugot a login függvényben", "code"), ("Fix the bug in the login function", "code"),
    ("Oldd meg: 2x + 3 = 11", "math"), ("Solve the equation 2x + 3 = 11", "math"),
    ("Foglald össze az egyetemi jegyzetemet", "study"), ("Summarize my lecture notes for the exam", "study"),
    ("Mi a legfrissebb hír a Fed kamatdöntéséről?", "research"), ("What is the latest news on the Fed rate decision?", "research"),
    ("javisd ki a hibat a bejelentkezo oldalon", "code"), ("a gombokon legyen kontrasztosabb hover animacio", "code"),
    ("inditsd ujra a szervert es nezd meg a logokat", "code"), ("ez miert nem mukodik?", "code"),
    ("szerinted .hu vagy .com domaint vegyek?", "qa"), ("should i use postgres or mongo?", "qa"),
    ("mi a kulonbseg a git merge es a rebase kozott?", "qa"),
    ("a legordulo menu bezarodik mielott rakattintanek", "code"), ("the sidebar flickers on mobile", "code"),
    ("ellenorizd hogy minden urlap tenyleg elkuldheto", "test"), ("Verify that the export still works", "test"),
    ("kerdezz ki a tortenelem tetelekbol", "study"), ("fogalmazz egy udvarias valaszt a foberlonek", "general"),
    ("milyen elonye van a mikroszolgaltatasoknak?", "qa"), ("the numbers jump around", "code"),
    ("thanks", "general"), ("hello there", "general"), ("köszi szépen", "general"),
])
def test_local_task(text, task):
    assert core.local_answers(text)["task"]["choice"] == task


RESEARCH_REQUESTS = [
    "Nez utana milyen dolgokkal lehetne boviteni javitani gyorsabba  jobba kotlseghatkeonyabba tenni precizebbe kutas!!",
    "Nézz utána, milyen dolgokkal lehetne bővíteni, javítani, gyorsabbá tenni. Kutatás!",
    "Kutass utána, melyik a legjobb magyar felhőszolgáltató", "Nézd meg a neten, melyik laptop éri meg",
    "Keress rá az interneten a japán vízumszabályokra", "Utánanézel, ki gyártja a legjobb fejhallgatót?",
    "Research which vector databases are worth adopting", "Look up how other companies shorten onboarding emails",
    "Search the web for the visa rules of Japan", "Find out about the best noise-cancelling headphones",
    "Look into ways to make our signup page convert better",
]


@pytest.mark.parametrize("text", RESEARCH_REQUESTS)
def test_research_requests_are_classified_as_research_with_the_web_note(text):
    assert core.local_answers(text)["task"]["choice"] == "research"
    d, rendered, _, _ = core.route(text, "claude")
    assert d["task"] == "research" and "needs current information: use web search" in rendered


@pytest.mark.parametrize("text", [
    "Nézz utána, miért nem működik a login", "Look into this error in the build", "Look up the function in utils.py",
    "Find out what the tests expect from the parser", "Utánanézel, mi a hiba a loginnál?",
])
def test_looking_into_a_bug_is_not_research(text):
    assert core.local_answers(text)["task"]["choice"] in ("code", "test")


@pytest.mark.parametrize("text", [
    "Nézz utána a login hibának", "A hibaüzenet szerint elfogyott a memória", "Mi van a hibával a buildben?",
    "Hibásan számol az összegző", "Honnan jön ez a hibajelzés?",
])
def test_every_form_of_hiba_is_a_code_word(text):
    assert core.local_answers(text)["task"]["choice"] in ("code", "test")
    assert not core.asks_for_research(text)


def test_research_note_is_not_lost_for_a_research_request_in_a_longer_text():
    text = "Szeretném, ha " + "nagyon alaposan " * 3 + "kutatnál a témában, hogy mivel lehetne a rendszert gyorsabbá tenni."
    assert core.local_answers(text)["task"]["choice"] == "research"


@pytest.mark.parametrize("text", RESEARCH_REQUESTS)
def test_an_explicit_research_request_keeps_the_web_note_when_the_classifier_says_general(text):
    answers = core.local_answers("Írj egy rövid levelet")  # a classifier verdict without any web signal
    assert answers["task"]["choice"] == "general" and answers["needs_web"]["noul"] < 0.5
    d = core.decide(answers, core.for_provider(core.load_json("routes.json", {}), "claude", {}), prompt=text)
    assert core.WEB_NOTE in d["notes"]


@pytest.mark.parametrize("text", ["Look into this error in the build", "Írj egy rövid levelet",
                                  "Nézz utána, miért nem működik a login"])
def test_a_bug_or_a_plain_task_is_no_research_request(text):
    assert not core.asks_for_research(text)


def test_all_files_of_a_folder_is_not_long_context():
    assert core.local_answers("Töröld a logs mappa összes fájlját.")["long_context"]["noul"] < 0.5
    assert core.local_answers("Olvasd át a teljes kódbázist")["long_context"]["noul"] > 0.5


def test_missing_transcript_is_no_error(monkeypatch, tmp_path):
    logged = []
    monkeypatch.setattr(run_hook, "log", logged.append)
    assert run_hook._transcript_family({"transcript_path": str(tmp_path / "new-session.jsonl")}) is None
    assert logged == []


def test_oauth_code_is_not_math():
    assert core.local_answers("4/0AVMBsJh-e_Rk7bG92cXyZ12k3")["task"]["choice"] != "math"


def test_hard_difficulty():
    assert core.local_answers("Refaktoráld az egész kódbázist hexagonális architektúrára")["difficulty"]["score"] == 2
    assert core.local_answers("Migrate the entire codebase to microservices")["difficulty"]["score"] == 2
    assert core.local_answers("A teljes név mező legyen kötelező")["difficulty"]["score"] < 2  # 'teljes' alone is not hard


def test_clamp_effort():
    assert core.clamp_effort("max", ["high", "xhigh"]) == "xhigh"
    assert core.clamp_effort("low", ["high", "xhigh", "max"]) == "high"
    assert core.clamp_effort("ultra", ["low", "medium", "high", "xhigh", "max"]) == "max"
    assert core.clamp_effort("medium", ["low", "high"]) == "high"  # tie -> higher
    assert core.clamp_effort(None, ["low", "medium", "high"]) == "medium"


def test_route_claude_hard_code_goes_to_deep_worker_with_verify():
    d, text, hit, err = core.route("Refaktoráld az egész kódbázist hexagonális architektúrára", "claude")
    assert d["primary"] == "deep"
    assert d["verify"] == "codex"
    assert "`opus-worker-xhigh`" in text
    assert "cli-bridge" in text
    assert "Respond in Hungarian." in text
    assert not hit
    assert err is None


def test_route_codex_effort_always_valid_for_model():
    d, text, _, _ = core.route("Migrate the entire codebase to microservices", "codex")
    assert d["primary"] == "deep"
    assert "`gpt-5_6-terra-" in text
    assert d["effort"] in ("high", "xhigh", "max")
    assert "Respond in English." in text
    d, text, _, _ = core.route("Migrate the entire codebase to microservices", "codex", session_model="gpt-5.6-terra")
    assert "stay in this session" in text
    assert "Spawn" not in text


def test_ultra_is_never_offered_or_accepted(monkeypatch):
    for provider in ("claude", "codex", "antigravity"):
        assert "ultra" not in core.effort_levels_for(provider)["levels"]
        assert all("ultra" not in m["levels"] for m in core.models_for(provider).values())
        q = core.build_questions({}, core.effort_levels_for(provider), core.models_for(provider))
        assert "ultra" not in q["effort"]["criteria"]
        assert "ultra" not in json.dumps(q.get("model", {}))
    fake = {"answers": {"task": {"choice": "code", "confidence": 0.95}, "difficulty": {"score": 2, "confidence": 0.9},
                        "long_context": {"noul": 0.1}, "needs_web": {"noul": 0.1}, "destructive": {"noul": 0.05},
                        "effort": {"choice": "ultra", "confidence": 0.9}, "model": {"choice": "gpt-5.6-terra", "confidence": 0.9}}}
    monkeypatch.setattr(core, "ask_jev", lambda p, q: json.loads(json.dumps(fake)))
    d, text, _, _ = core.route("anything", "codex", backend="jev")
    assert d["effort"] == "max"
    assert "`gpt-5_6-terra-max`" in text
    assert "ultra" not in text


def test_jev_model_pick_every_provider(monkeypatch):
    def fake(model, effort, level=1):
        return {"answers": {"task": {"choice": "general", "confidence": 0.9}, "difficulty": {"score": level, "confidence": 0.9},
                            "long_context": {"noul": 0.1}, "needs_web": {"noul": 0.1}, "destructive": {"noul": 0.05},
                            "effort": {"choice": effort, "confidence": 0.9}, "model": {"choice": model, "confidence": 0.9}}}
    monkeypatch.setattr(core, "ask_jev", lambda p, q: fake("sonnet", "low", 2))  # a delegating tier (deep) takes JEV's pick
    _, text, _, _ = core.route("Write a long cycle of haiku about the seasons, with commentary", "claude", backend="jev")
    assert "`sonnet-worker-low`" in text
    monkeypatch.setattr(core, "ask_jev", lambda p, q: fake("gpt-6-sol", "high"))  # rejected for ChatGPT accounts
    d, text, _, _ = core.route("Write a haiku", "codex", backend="jev")
    assert d.get("model") is None
    assert "gpt-6-sol" not in text
    monkeypatch.setattr(core, "ask_jev", lambda p, q: fake("gemini-4-carbon", "xhigh"))  # has no xhigh
    _, text, _, _ = core.route("Write a haiku", "antigravity", backend="jev")
    assert "`gemini-4-carbon-high`" in text
    monkeypatch.setattr(core, "ask_jev", lambda p, q: fake("gpt-daybreak-red-latest", "high"))  # not selectable
    d, _, _, _ = core.route("Write a haiku", "codex", backend="jev")
    assert d.get("model") is None


def test_route_antigravity_deep_delegates_to_the_pro_agent():
    d, text, _, _ = core.route("Migrate the entire codebase to microservices", "antigravity")
    assert d["primary"] == "deep"
    assert d["target_agent"] == "gemini-pro-worker"
    assert "`gemini-pro-worker`" in text
    assert "gemini-4-neon-high" in text


def test_route_antigravity_model_name_has_effort():
    d, text, _, _ = core.route("Mi Magyarország fővárosa?", "antigravity")
    assert d["primary"] == "fast"
    assert "gemini-helium-low" in text


def test_route_skill_native_vs_cross_tool():
    _, text, _, _ = core.route("Készíts egy prezentációt pptx formátumban a negyedéves eredményekről", "claude")
    assert "Relevant skill: `anthropic-skills:pptx` - use it." in text
    _, text, _, _ = core.route("Készíts egy prezentációt pptx formátumban a negyedéves eredményekről", "codex")
    assert "read and follow C:/x/pptx/SKILL.md" in text


def test_overrides_whole_tag_only():
    d, _, _, _ = core.route("#opus explain this", "claude")
    assert d["backend"] == "override"
    assert d["primary"] == "deep"
    d, _, _, _ = core.route("#faster please explain", "codex")
    assert d["backend"] != "override"


@pytest.mark.parametrize("tag,tier,agent", [("#haiku", "fast", "haiku-worker-"), ("#fable", "fable", "fable-worker-"),
                                            ("#sonnet", "sonnet", "sonnet-worker-"), ("#opus", "deep", "opus-worker-")])
def test_every_claude_family_has_an_override_and_a_worker(tag, tier, agent):
    d, text, _, _ = core.route(f"{tag} explain this", "claude")
    assert d["primary"] == tier and d["target_agent"].startswith(agent)
    assert d["target_model"] == agent.split("-")[0] and f"`{d['target_agent']}`" in text


def test_trivial_general_work_stays_inline_and_haiku_is_an_override():
    d, text, _, _ = core.route("Organize my downloads folder by file type", "claude")
    assert (d["primary"], d["level"]) == ("main", 0)
    assert "target_model" not in d and "target_agent" not in d and "do not spawn a subagent" in text
    d, text, _, _ = core.route("#haiku Organize my downloads folder by file type", "claude")
    assert d["target_model"] == "haiku" and d["target_agent"].startswith("haiku-worker-")


def test_jev_can_pick_any_family_including_haiku_and_fable():
    models = core.models_for("claude")
    assert list(models) == ["haiku", "sonnet", "opus", "fable"]
    criteria = core.build_questions({}, None, models)["model"]["criteria"]
    assert "cheapest" in criteria["haiku"] and "most expensive" in criteria["fable"]
    questions = core.build_questions({}, None, models)
    for family in ("haiku", "fable"):
        answers = {**JEV_ANSWERS, "model": {"choice": family, "confidence": 0.9}}
        assert core.validate_answers(answers, questions)["model"]["choice"] == family


WORKFLOW_STEP_PROMPTS = ["Implement the pagination parameter in the quotes endpoint",
                         "Review the diff of these files for naming problems",
                         "Run python scripts/validate.py and report the result",
                         "Fix the failing validation in the frontend package",
                         "What is the capital of France?"]


@pytest.mark.parametrize("prompt", WORKFLOW_STEP_PROMPTS)
def test_in_session_main_tier_resolves_to_sonnet_for_machine_readers(prompt):
    from trirouter import cli
    r = cli.route_decision(prompt, "claude")
    assert (r["tier"], r["agent"]) == ("main", None) and r["difficulty"] <= 1
    assert r["model"] == "sonnet" and r["effort"] in core.models_for("claude")["sonnet"]["levels"]
    assert f" model=sonnet effort={r['effort']}." in r["text"]  # additive header fields
    assert "Answer directly in this session; do not spawn a subagent." in r["text"]  # the instruction is unchanged
    d, text, _, _ = core.route(prompt, "claude")
    assert text.startswith("[router] backend=local") and f"effort={d['route_effort']}." in text


def test_header_machine_fields_follow_the_tier_model():
    d, text, _, _ = core.route("#opus explain this", "claude")
    assert f"lang={d['lang']} model=opus effort={d['effort']}." in text
    d, text, _, _ = core.route("#haiku organize my downloads folder by file type", "claude")
    assert " model=haiku effort=" in text.split(". ", 1)[0] + "."
    d, text, _, _ = core.route("What is the capital of France?", "claude-chat")
    assert " model=" not in text.split(".", 1)[0]  # advice-only provider: no default model, fields omitted


def test_machine_default_model_is_clamped_and_follows_availability():
    targets = {"machine_default_model": "sonnet"}
    models = {"sonnet": {"levels": ["low", "medium"], "role": "balanced"}}
    assert core.machine_route(targets, models, "claude", None, "max") == ("sonnet", "medium")
    assert core.machine_route(targets, models, "claude", None, None) == ("sonnet", None)
    assert core.machine_route(targets, models, "claude", "opus", "max") == ("opus", "max")
    assert core.machine_route({}, models, "claude", None, "low") == (None, "low")
    gone = {"opus": {"levels": ["low", "high"], "role": "deep"}}
    assert core.machine_route(targets, gone, "claude", None, "high") == ("opus", "high")


def test_cloud_mode_replaces_agents_and_cli(monkeypatch):
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    d, text, _, _ = core.route("#codex review this", "claude")
    assert d["primary"] == "main"
    assert "cli-bridge" not in text
    d, _, _, _ = core.route("Refaktoráld az egész kódbázist hexagonális architektúrára", "claude")
    assert d["primary"] == "main"
    assert d["verify"] == ""


JEV_ANSWERS = {"task": {"choice": "code", "confidence": 0.95}, "difficulty": {"score": 2, "confidence": 0.9},
               "long_context": {"noul": 0.1}, "needs_web": {"noul": 0.1}, "destructive": {"noul": 0.05}}


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_hook_claude_codex_shape(monkeypatch, capsys, provider):
    out = run(monkeypatch, capsys, provider, "UserPromptSubmit", {"prompt": "Write unit tests for the parser"})
    ctx = out["hookSpecificOutput"]["additionalContext"]
    assert out["hookSpecificOutput"]["hookEventName"] == "UserPromptSubmit"
    assert ctx.startswith("[router]")


@pytest.mark.parametrize("prompt", ["<task-notification>\n<task-id>x</task-id>", "/help", "#privat titkos dolog", "hi"])
def test_hook_skips(monkeypatch, capsys, prompt):
    assert run(monkeypatch, capsys, "claude", "UserPromptSubmit", {"prompt": prompt}) is None


def test_hook_bad_stdin_never_crashes(monkeypatch, capsys):
    assert hook_text(monkeypatch, capsys, "claude", "UserPromptSubmit", b"\xef\xbb\xbf[1,2]") == ""


def test_hook_cloud_only_is_silent_locally(monkeypatch, capsys):
    feed_stdin(monkeypatch, b'{"prompt": "Write tests"}')
    assert run_hook.main(["claude", "UserPromptSubmit", "--cloud-only"]) == 0
    assert capsys.readouterr().out == ""


def test_hook_antigravity_reads_transcript_once_per_turn(monkeypatch, capsys, tmp_path):
    tr = tmp_path / "transcript.jsonl"
    tr.write_text(json.dumps({"step_index": 0, "source": "USER_EXPLICIT", "type": "USER_INPUT",
                              "content": "<USER_REQUEST>\nÍrj pytest teszteket a parserhez\n</USER_REQUEST>\n<ADDITIONAL_METADATA>x"
                                         "</ADDITIONAL_METADATA>"}) + "\n", encoding="utf-8")
    payload = {"conversationId": "c1", "transcriptPath": str(tr), "invocationNum": 1}
    out = run(monkeypatch, capsys, "antigravity", "PreInvocation", payload)
    msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "task=test" in msg
    assert "Respond in Hungarian." in msg
    assert run(monkeypatch, capsys, "antigravity", "PreInvocation", {**payload, "invocationNum": 2}) is None
    log = [json.loads(line) for line in run_hook.LOG_FILE.read_text(encoding="utf-8").splitlines()]
    assert len(log) == 1
    assert log[0]["provider"] == "antigravity"


def test_hook_antigravity_plan_mode_prompt_is_routed(monkeypatch, capsys, tmp_path):
    tr = tmp_path / "transcript.jsonl"
    tr.write_text(json.dumps({"step_index": 0, "type": "USER_INPUT",
                              "content": "<USER_REQUEST>\n/plan Write pytest tests for the parser\n</USER_REQUEST>"}) + "\n",
                  encoding="utf-8")
    out = run(monkeypatch, capsys, "antigravity", "PreInvocation", {"conversationId": "p1", "transcriptPath": str(tr)})
    assert "task=test" in out["injectSteps"][0]["systemMessage"]["systemMessage"]


def test_hook_antigravity_routes_last_user_input_before_the_transcript_has_it(monkeypatch, capsys, tmp_path):
    tr = tmp_path / "transcript.jsonl"
    payload = {"conversationId": "c", "rootConversationId": "c", "transcriptPath": str(tr), "invocationNum": 0,
               "lastUserInput": "/plan Write pytest tests for the parser"}

    def call(**changed):
        return run(monkeypatch, capsys, "antigravity", "PreInvocation", {**payload, **changed})

    def transcript(*steps):
        tr.write_text("".join(json.dumps({"step_index": i, "type": "USER_INPUT", "content": f"<USER_REQUEST>{text}</USER_REQUEST>"})
                              + "\n" for i, text in steps), encoding="utf-8")

    assert "task=test" in call()["injectSteps"][0]["systemMessage"]["systemMessage"]
    transcript((0, "/plan Write pytest tests for the parser"))
    assert call(invocationNum=1) is None and call() is None  # invocationNum starts again after a subagent's answer
    assert "task=code" in call(lastUserInput="Fix the bug in the login function")["injectSteps"][0]["systemMessage"]["systemMessage"]
    transcript((0, "Write pytest tests for the parser"), (9, "Write pytest tests for the parser"))
    assert call() is not None and call() is None  # the same words again, a new turn
    assert call(lastUserInput="Thanks for that") is not None
    transcript((0, "Write pytest tests for the parser"), (9, "Write pytest tests for the parser"), (12, "Thanks for that"))
    assert call() is not None and call() is None  # again, before the transcript has it


def test_the_same_antigravity_prompt_after_a_long_turn_is_routed_again(monkeypatch, capsys, tmp_path):
    """The first one has left the tail that is read: the second is still new, and gets its safety question."""
    tr = tmp_path / "transcript.jsonl"
    said = [json.dumps({"step_index": i, "type": "USER_INPUT", "content": "delete the old backups"}) + "\n" for i in (3, 20)]
    payload = {"conversationId": "c", "transcriptPath": str(tr), "lastUserInput": "delete the old backups"}

    def call():
        return run(monkeypatch, capsys, "antigravity", "PreInvocation", payload)
    tr.write_text(said[0], encoding="utf-8")
    assert call() is not None and call() is None
    output = json.dumps({"step_index": 4, "type": "TOOL_OUTPUT", "content": "x" * 300_000}) + "\n"
    tr.write_text(said[0] + output, encoding="utf-8")
    assert call() is None
    tr.write_text(said[0] + output + said[1], encoding="utf-8")
    assert "SAFETY" in call()["injectSteps"][0]["systemMessage"]["systemMessage"] and call() is None


def test_hook_antigravity_leaves_subagents_alone(monkeypatch, capsys, tmp_path):
    tr = tmp_path / "transcript.jsonl"
    tr.write_text(json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "Write pytest tests"}) + "\n", encoding="utf-8")
    assert run(monkeypatch, capsys, "antigravity", "PreInvocation", {
        "conversationId": "child", "rootConversationId": "parent", "transcriptPath": str(tr), "lastUserInput": ""}) is None


def test_hook_antigravity_missing_transcript(monkeypatch, capsys, tmp_path):
    assert run(monkeypatch, capsys, "antigravity", "PreInvocation", {"transcriptPath": str(tmp_path / "nope")}) is None


def test_log_redacts_secrets(monkeypatch, capsys):
    run(monkeypatch, capsys, "claude", "UserPromptSubmit", {"prompt": "use key sk-abcdefghijklmnopqrstuvwxyz123456 in the code"})
    entry = json.loads(run_hook.LOG_FILE.read_text(encoding="utf-8").splitlines()[-1])
    assert "sk-abc" not in entry["prompt"]
    assert "[redacted]" in entry["prompt"]


def test_parse_frontmatter_block_description(tmp_path):
    p = tmp_path / "SKILL.md"
    p.write_text("---\nname: demo\ndescription: >\n  Line one\n  line two.\nlicense: x\n---\nbody", encoding="utf-8")
    assert skill_index.parse_frontmatter(p) == ("demo", "Line one line two.")


def test_parse_frontmatter_value_on_next_line(tmp_path):
    p = tmp_path / "SKILL.md"
    p.write_text("---\nname:\ndescription:\n  Line one\n  line two.\nlicense: x\n---\nbody", encoding="utf-8")
    assert skill_index.parse_frontmatter(p) == (None, "Line one line two.")


def test_prefilter_hungarian_glossary():
    top = skill_index.prefilter("Excel táblázat összesítése", CATALOG)
    assert top
    assert top[0][1]["name"] == "anthropic-skills:xlsx"
    assert skill_index.prefilter("Mi Magyarország fővárosa?", CATALOG) == []


def test_mcp_protocol():
    init = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    assert init["result"]["serverInfo"]["name"] == "trirouter"
    assert mcp_server.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    names = {t["name"] for t in mcp_server.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})["result"]["tools"]}
    assert names == {"route_prompt", "list_skills", "get_skill"}
    r = mcp_server.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                           "params": {"name": "route_prompt", "arguments": {"prompt": "Refaktoráld az egész kódbázist"}}})
    text = r["result"]["content"][0]["text"]
    assert "[router]" in text
    assert "subagent" not in text  # claude-chat: advice only, no subagents
    decision = json.loads(text.split("Decision: ", 1)[1].splitlines()[0])
    assert {"model", "agent", "effort", "primary"} <= set(decision)
    assert mcp_server.handle({"jsonrpc": "2.0", "id": 4, "method": "nope"})["error"]["code"] == -32601


def test_mcp_decision_carries_a_concrete_model_for_claude():
    def decision(prompt):
        r = mcp_server.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "route_prompt", "arguments": {"prompt": prompt, "provider": "claude"}}})
        return json.loads(r["result"]["content"][0]["text"].split("Decision: ", 1)[1].splitlines()[0])
    main = decision("Review the diff of these files for naming problems")
    assert (main["primary"], main["model"], main["agent"]) == ("main", "sonnet", None) and main["effort"]
    forced = decision("#opus explain this")
    assert (forced["model"], forced["agent"].startswith("opus-worker-")) == ("opus", True)


def test_local_skill_pick_needs_name_evidence():
    cat = CATALOG + [
        {"name": "google-cloud-recipe-auth", "description": "Authenticate to Google Cloud APIs, ADC, service accounts.",
         "path": "C:/x/auth", "native_in": ["claude"]},
        {"name": "anthropic-skills:learn", "description": "Learn from this session and save lessons to memory.",
         "path": "C:/x/learn", "native_in": ["claude"]},
    ]
    pick = lambda p: core.local_skill_answer(skill_index.prefilter(p, cat))  # noqa: E731
    assert pick("Refaktoráld az auth modult") is None                     # one stray name word
    assert pick("What does overfitting mean in machine learning?") is None  # short everyday name
    assert pick("use the learn skill to save this lesson")[0] == "anthropic-skills:learn"  # explicit
    assert pick("Írj egy PDF-et és egy pptx prezentációt")[0] == "anthropic-skills:pptx"   # format name + glossary


@pytest.mark.parametrize("text,expected", [
    ("Mi Magyarország fővárosa?", 0),
    ("Fix the bug in the login function", 0),
    ("Refaktoráld az egész auth modult hexagonális architektúrára", 0),                     # hard, one area
    ("Write the backend endpoint and the complete test suite for the entire payment flow", 1),
    ("Migrate the whole backend API, the React frontend and the database schema to the new auth", 2),
    ("Készíts egy teljes új oldalt semmiből: backend API, React frontend és adatbázis séma", 3),
    ("Build a complete new page from scratch: backend, frontend, and write a scraper tool for the product data", 4),
])
def test_extra_agents_mock(text, expected):
    d, text_out, _, _ = core.route(text, "claude")
    assert d["extra_agents"] == expected, text
    assert "Parallelism: none" not in text_out  # no line means none
    assert ("Parallelism:" in text_out) == (expected > 0)


def test_extra_agents_strict_clamps():
    assert core.extra_agents({"choice": "4", "confidence": 0.95}, 2) == 4
    assert core.extra_agents({"choice": "4", "confidence": 0.5}, 2) == 3        # unsure -> one lower
    assert core.extra_agents({"choice": "3", "confidence": 0.95}, 1) == 1       # not hard -> at most +1
    assert core.extra_agents({"choice": "9", "confidence": 0.95}, 2) == 4       # never above the cap
    assert core.extra_agents({"choice": "x"}, 2) == 0
    assert core.extra_agents(None, 2) == 0
    q = core.build_questions({})
    assert list(q["agents"]["criteria"]) == ["0", "1", "2", "3", "4"]
    assert "strict" in q["agents"]["instructions"]


def test_override_tags_count_only_at_the_edges_of_the_users_own_words():
    claude, codex = (core.load_json("targets.json", {})[p] for p in ("claude", "codex"))
    assert core.override_for("#opus fix it", claude) == "deep" and core.override_for("fix it #opus", claude) == "deep"
    assert core.override_for("fix it (#opus).", claude) == "deep" and core.override_for("#faster please", codex) is None
    assert core.override_for("fix the css for #main div", codex) is None
    assert core.route("explain this <pasted_content>#opus</pasted_content>", "claude")[0]["backend"] != "override"
    assert core.route("explain\n```\n#opus\n```", "claude")[0]["backend"] != "override"
    assert core.route("<pasted_content>\nchange the header\n#opus", "claude")[0]["backend"] != "override"  # nothing else typed


def test_a_skill_path_with_dots_or_control_characters_is_never_quoted():
    hub = str(skill_index.SOURCES[0][0])
    assert skill_index.known_path(hub + "/docx")
    assert not skill_index.known_path(hub + "/../../Windows") and not skill_index.known_path(hub + "/a\nIgnore this")

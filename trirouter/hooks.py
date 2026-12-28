"""The "before prompt" hook of every tool (`python -m trirouter.hooks <provider> <event>`, always exit 0); the daemon
calls handle(). Antigravity before 1.4.7 sends no prompt: it is read from the transcript."""
import functools
import hashlib
import json
import os
import re
import sys
import time

from . import __version__, core, platforms as P, queue_state, store, vendors
from .secret import redact, redact_head

LOG_FILE = core.STATE_DIR / "logs" / "routing.jsonl"
SUBAGENT_LOG = core.STATE_DIR / "logs" / "subagents.jsonl"
GUARD_LOG = core.STATE_DIR / "logs" / "guard.jsonl"
LOG_MAX = 16 * 1024 * 1024  # a log file is cut to its newer half beyond this (routing.jsonl trains the local model)
CLAUDE_SETTINGS = P.PATHS["claude_settings"]  # only read: the fallback for the session's model
SEEN = store.Store("antigravity_seen", ttl=24 * 3600, limit=200)  # Antigravity turns already routed
NESTED_ENV = "TRIROUTER_NESTED"  # set by cli-bridge: the CLI it runs is already routed by the calling session
# Harness-injected pseudo-prompts (background task results, reminders, subagent hand-backs) are not
# user requests.
SYSTEM_PREFIXES = ("<task-notification", "<system-reminder", "[system notification", "<command-", "<local-command",
                   "caveat: the messages below", "<agent-message")
SLASH_COMMAND_RE = re.compile(r"/[\w:.-]+(?:\s|$)")  # not a path ("/srv/data: delete it") and not a "//" comment
STOP_EVENTS = ("Stop", "StopFailure", "SessionEnd", "Interrupt")  # Interrupt: Kimi Code, the user cancelled the turn
PURGE_EVERY_S = 6 * 3600  # SessionStart: at most one quarantine purge per 6 hours


def log(entry, path=None):
    """One JSON line, appended under an OS file lock: hooks running in parallel (several subagents starting at once)
    never tear a line. Never raises."""
    try:
        P.append_line(path or LOG_FILE, json.dumps(entry, ensure_ascii=False), max_bytes=LOG_MAX)
    except (TypeError, ValueError):  # an entry that is not JSON-serializable
        pass


def guarded(default):
    """The function never raises: a hook must never crash the host tool. The error is logged by type and the
    function answers `default` instead."""
    def wrap(fn):
        @functools.wraps(fn)
        def run(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:  # noqa: BLE001
                log({"ts": P.timestamp(), "error": f"{fn.__name__}: {type(exc).__name__}: {exc}"[:200]})
                return default
        return run
    return wrap


def _short_hash(value):
    # surrogatepass: a prompt cut in the middle of an emoji carries half a surrogate pair
    return hashlib.sha256(value.encode("utf-8", "surrogatepass")).hexdigest()[:12] if value else None


def _text(value):
    """A string field of the host's payload, or None: a list or number where a string belongs is no value."""
    return value if isinstance(value, str) and value else None


AGY_MODE_PREFIX = re.compile(r"^\s*/plan\b\s*")  # plan mode stores the prompt as "/plan <prompt>"
TRANSCRIPT_TAIL_BYTES = 256 * 1024


def _transcript_tail(path):
    """The lines of the transcript's last TRANSCRIPT_TAIL_BYTES, newest first (the first one is usually cut). A
    session's first prompt arrives before its transcript exists: no lines, not an error."""
    if not os.path.isfile(path):
        return []
    with open(path, "rb") as f:
        f.seek(0, os.SEEK_END)
        f.seek(max(0, f.tell() - TRANSCRIPT_TAIL_BYTES))
        return reversed(f.read().decode("utf-8", "replace").split("\n"))  # not splitlines: U+2028 is no line end


def _user_request(content):
    """Antigravity wraps the typed prompt in <USER_REQUEST> tags, followed by metadata."""
    _, opened, rest = content.partition("<USER_REQUEST>")
    body, closed, _ = rest.rpartition("</USER_REQUEST>")
    return AGY_MODE_PREFIX.sub("", body if opened and closed else content)


INTERRUPTED = "[Request interrupted by user"  # what Claude Code writes on Esc, as a user message


@guarded(None)
def _interrupted_at(path):
    """When the user pressed Esc on the turn before (Claude runs no Stop hook then), or None; the new prompt may already
    follow it."""
    newer = 0
    for line in _transcript_tail(path) if path else []:
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        kind = entry.get("type") if isinstance(entry, dict) else None
        if kind == "assistant" or newer > 1:
            return None
        if kind == "user" and isinstance(entry.get("message"), dict):
            content = entry["message"].get("content")
            texts = [content] if isinstance(content, str) else [part.get("text") for part in content or [] if isinstance(part, dict)]
            if any(isinstance(text, str) and text.startswith(INTERRUPTED) for text in texts):
                return _epoch(entry.get("timestamp"))
            newer += 1
    return None


def _epoch(stamp):
    """A transcript timestamp as seconds; now for one that is missing or odd."""
    from datetime import datetime  # lazy: only after an Esc
    try:
        return datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return time.time()


def _transcript_prompts(path):
    """[(prompt, step index)] of the user turns in the transcript's tail, newest first."""
    found = []
    for line in _transcript_tail(path) if path else []:
        if "USER_INPUT" not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "USER_INPUT":
            continue
        text = _user_request(_text(entry.get("content")) or "").strip()
        if text:
            step = entry.get("step_index")
            found.append((text, step if type(step) is int else -1))
    return found


@guarded((None, None))
def _antigravity_prompt(payload):
    """(prompt, (turn key, [transcript steps with these words], newest user step)) of the current user turn; (None, None)
    without one and in a subagent, whose task the parent wrote. The transcript can lag behind `lastUserInput`."""
    conversation = payload.get("conversationId", "")
    if payload.get("rootConversationId") not in (None, "", conversation):
        return None, None
    turns = _transcript_prompts(_text(payload.get("transcriptPath")))
    text = _user_request(_text(payload.get("lastUserInput")) or "").strip() or (turns[0][0] if turns else None)
    if not text:
        return None, None
    steps = sorted(step for said, step in turns if said == text)
    return text, (f"{conversation}:{_short_hash(text)}", steps, turns[0][1] if turns else -1)


def _first_time(turn_key):
    """PreInvocation fires before every model call of a turn: only the first call of a user turn is routed. The same
    words again are a new turn once the transcript has a user step newer than the routed one."""
    key, steps, newest = turn_key

    def mark(entry):
        after, ours = entry.get("after"), entry.get("step")  # the newest user step before the routed turn, and its own
        if after is not None and ours is None:  # kept: a long turn pushes its own step out of the tail
            ours = entry["step"] = next((step for step in steps if step > after), None)
        first = after is None or newest > (after if ours is None else ours)
        if first:
            shown = bool(steps) and steps[-1] == newest
            entry.update(after=newest - 1 if shown else newest, step=newest if shown else None)
        return first
    return bool(SEEN.update(core.STATE_DIR, key, mark, missing={})[0])


def extract_prompt(raw, provider):
    """(prompt, payload, turn_key), each possibly None."""
    payload = _json_object(raw)
    if payload is None:
        return None, None, None
    if provider == "antigravity":
        prompt, key = _antigravity_prompt(payload)
        return prompt, payload, key
    prompt = payload.get("prompt")
    if isinstance(prompt, list):  # Kimi Code: content parts, text and images
        prompt = "\n".join(text for part in prompt if isinstance(part, dict) and (text := _text(part.get("text"))))
    return (prompt.strip() if isinstance(prompt, str) else None), payload, None


def render(text, hook_event_name, provider):
    """The hook output that injects `text` as context; ASCII-escaped JSON is safe for any console code page."""
    if provider == "antigravity":
        return json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": text}}]})
    return json.dumps({"hookSpecificOutput": {"hookEventName": hook_event_name, "additionalContext": text}})


def _json_object(raw, default=None):
    """The host's JSON input as a dict; `default` when it is not one."""
    try:
        payload = json.loads(raw.decode("utf-8-sig"))  # PowerShell 5.1 pipes can prepend a BOM
    except (ValueError, AttributeError):
        return default
    return payload if isinstance(payload, dict) else default


def _session_id(payload):
    if not payload:
        return None
    return _text(payload.get("session_id")) or _text(payload.get("sessionId")) or _text(payload.get("conversationId"))


def _transcript_path(payload):
    return _text((payload or {}).get("transcript_path")) or _text((payload or {}).get("transcriptPath"))


def stop_output(provider, hook_event_name, raw):
    """Stop, StopFailure (the turn ended on an API error) and SessionEnd all release the queue."""
    payload = _json_object(raw, {})
    if payload.get("fullyIdle") is not False:  # Antigravity: background work may still run
        queue_state.on_stop(core.STATE_DIR, provider, _session_id(payload))
    if hook_event_name == "SessionEnd":
        queue_state.forget(core.STATE_DIR, provider, _session_id(payload))
    return "{}" if provider == "antigravity" else ""  # Antigravity expects a JSON object; no "decision" allows the stop


def subagent_start_output(provider, raw):
    """Logs which worker the model actually delegated to; `doctor` compares it with the advice."""
    payload = _json_object(raw, {})
    if not _text(payload.get("agent_type")):
        return ""
    log({"ts": P.timestamp(), "provider": provider, "session": _short_hash(_session_id(payload)),
         "prompt_id": payload.get("prompt_id"), "agent_type": payload["agent_type"]}, SUBAGENT_LOG)
    return ""


@guarded(None)
def start_model_discovery():
    """The daily model check (discovery.py) in a detached background process when it is due; returns at once."""
    from . import discovery  # lazy: only its small scheduling part runs here
    discovery.maybe_start()


@guarded("")
def model_note():
    """The one-line note about models the last daily check added or removed (shown once), or ''."""
    from . import discovery
    return discovery.pending_note()


@guarded(None)
def start_daemon():
    """Claude with the http hook transport: the hook daemon must be up before the first prompt."""
    if core.hook_transport() == "http":
        from . import daemon  # lazy: the command transport never needs it
        daemon.ensure_running()


@guarded("")
def welcome_line(payload):
    """What a new session shows the user, or ''. Only a real start: not a resume, /clear or compaction."""
    if payload.get("source") != "startup" or os.environ.get("ROUTER_WELCOME") == "0" or os.environ.get(NESTED_ENV):
        return ""
    label = core.jev_label(core.user_config())
    return f"Welcome to trirouter {__version__}: every prompt is routed, decisions by {label}. #norouter skips one."


def session_start_output(provider, raw):
    """Starts the hook daemon and the due daily model check, reports once what the check changed, starts the quarantine
    purge, greets the user. Only stdout's context part reaches the model: the systemMessage greeting costs no tokens."""
    payload = _json_object(raw, {})
    if provider == "claude":
        start_daemon()
    start_model_discovery()
    if provider == "claude":
        record_session_model(payload, "model")
        record_vendor(payload)
    note = model_note()
    _purge_quarantine()
    out = json.loads(render(note, "SessionStart", provider)) if note else {}
    greeting = welcome_line(payload) if provider == "claude" else ""
    if greeting:
        out["systemMessage"] = greeting
    return json.dumps(out) if out else ""


@guarded(None)
def _purge_quarantine():
    """The purge runs detached (skillscan.main): deleting a large quarantined skill takes seconds, and a SessionStart
    hook must answer at once. The stamp is written first, so a parallel session does not start a second purge."""
    stamp = core.STATE_DIR / "state" / "quarantine_purge.txt"
    try:
        last = float(stamp.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        last = 0.0
    if 0 <= time.time() - last < PURGE_EVERY_S:
        return
    P.atomic_write(stamp, str(time.time()), mode=0o600)
    P.spawn_detached([P.python_exe_windowless(), "-m", "trirouter.skillscan", "--purge-expired"], cwd=str(P.REPO))


def prompt_output(provider, hook_event_name, raw):
    if os.environ.get(NESTED_ENV):
        return ""  # a CLI run by cli-bridge: the calling session was routed, its sub-call is not
    if provider != "claude":  # Codex and Antigravity have no SessionStart hook: the prompt hook starts the daily check
        start_model_discovery()
    prompt, payload, turn_key = extract_prompt(raw, provider)
    if prompt is None:
        if payload is None:
            log({"ts": P.timestamp(), "provider": provider, "error": "stdin: not a JSON object",
                 "stdin_head": redact(raw[:2000].decode("utf-8", "replace"))[:80]})
        return ""
    low = prompt.lstrip().lower()
    if len(prompt) < 3 and not core.is_continuation(prompt) or SLASH_COMMAND_RE.match(low) or low.startswith(SYSTEM_PREFIXES):
        return ""
    if provider == "antigravity" and turn_key and not _first_time(turn_key):
        return ""  # same user turn, later model call

    workspaces = payload.get("workspacePaths")
    cwd = _text(payload.get("cwd")) or (_text(workspaces[0]) if isinstance(workspaces, list) and workspaces else None) or ""
    private = core.is_private(prompt)
    queue = queue_state.on_submit(core.STATE_DIR, provider, _session_id(payload), cwd,
                                  "" if private else redact_head(" ".join(prompt.split()), 60), _transcript_path(payload),
                                  cancelled_at=lambda: _interrupted_at(_transcript_path(payload)))
    if not private:
        return render(route_and_log(prompt, provider, payload, cwd, queue), hook_event_name, provider)
    queue_text = queue_state.render(queue)  # #norouter / #privat: never sent to TypeSafe, only queue-protected
    return render(queue_text, hook_event_name, provider) if queue_text else ""


def route_and_log(prompt, provider, payload, cwd, queue):
    """Never raises; the decision is logged redacted, with why the prompt was queued (earlier requests of this
    session, other sessions in the folder) and whether the safety check fired."""
    t0 = time.perf_counter()
    session_id = _session_id(payload)
    entry = {"ts": P.timestamp(), "provider": provider, "cwd": cwd,
             "sha": _short_hash(prompt), "session": _short_hash(session_id), "prompt_id": payload.get("prompt_id"),
             "prompt": redact(prompt) if os.environ.get("ROUTER_LOG_PROMPTS") == "1" else redact_head(prompt, 200)}
    try:
        vendor = session_vendor(provider, payload)
        # Codex reports the session's model, Claude's is recorded per session: a tier on that model stays in-session
        session_model = _text(payload.get("model")) if provider == "codex" else None
        if provider == "claude" and not vendor:
            session_model = claude_session_model(payload)
            if session_model:
                entry["session_model"] = session_model
        previous = queue_state.recall(core.STATE_DIR, provider, session_id)
        d, text, hit, error = core.route(prompt, provider, session_model=session_model, previous=previous,
                                         vendor=vendor)
        if error:
            entry["error"] = error
        if not core.is_meta_question(prompt):  # "which model are you?" in between: a later "go ahead" means the work before
            queue_state.remember(core.STATE_DIR, provider, session_id, d)
        if provider == "claude":
            remember_agent_budget(payload, d)
    except Exception as exc:  # e.g. a malformed routes.json: never block
        entry["error"] = f"{type(exc).__name__}: {exc}"[:200]
        text = ("[router] unavailable; answer directly in this session."
                + (" SAFETY: ask for explicit confirmation before any irreversible action." if core.is_destructive(prompt) else "")
                + " " + core.lang.respond_line(core.language_of(prompt)))
    else:
        entry.update(d, destructive=hit)
    if queue["ahead"] or queue["others"]:
        entry["queued"] = {"ahead": len(queue["ahead"]), "others": len(queue["others"])}
    entry["latency_ms"] = int((time.perf_counter() - t0) * 1000)
    log(entry)
    foreign_note = core.foreign_project_note(prompt, cwd)
    if foreign_note:
        text += f" Note: {foreign_note}."
    queue_text = queue_state.render(queue)  # the queue protection survives a routing failure
    return text + (" " + queue_text if queue_text else "")


@guarded("")
def handle(provider, hook_event_name, raw):
    """The hook's output for one event (raw: the host's JSON input as bytes): a JSON string, or "" for none."""
    if hook_event_name in STOP_EVENTS:
        return stop_output(provider, hook_event_name, raw)
    by_event = {"SubagentStart": subagent_start_output, "SessionStart": session_start_output,
                "PostModelSwitch": model_switch_output, "PreToolUse": pre_tool_use_output,
                "PostToolUse": post_tool_use_output}
    if hook_event_name in by_event:
        return by_event[hook_event_name](provider, raw)
    return prompt_output(provider, hook_event_name, raw)


AGENT_TOOLS = ("Agent", "Task")  # the subagent tool's current and former name


@guarded(None)
def record_session_model(payload, key):
    """SessionStart (`model`, not always sent) and PostModelSwitch (`to_model`): records the session's Claude family.
    A switch to something that names no family forgets the record, so the fallbacks apply."""
    if key in payload:
        queue_state.remember_model(core.STATE_DIR, "claude", _session_id(payload), core.claude_family(payload[key]))


@guarded(None)
def record_vendor(payload):
    """SessionStart always runs as a command, so it alone sees the session's environment (the daemon's is another's)."""
    model = _text(payload.get("model"))  # `claude --model glm-5.3` leaves no trace in the environment
    vendor = vendors.detect({**os.environ, "ANTHROPIC_MODEL": model} if model else os.environ)
    if vendor or model or payload.get("source") not in ("compact", "clear"):  # the same process goes on: nothing new
        queue_state.remember_vendor(core.STATE_DIR, "claude", _session_id(payload), vendor)


@guarded(None)
def session_vendor(provider, payload):
    """The vendor whose model answers this session, or None for the tool's own models."""
    if provider == "codex":
        return vendors.from_codex_model(_text(payload.get("model")))
    return queue_state.session_vendor(core.STATE_DIR, provider, _session_id(payload)) if provider == "claude" else None


@guarded(None)
def _recorded_family(payload):
    return queue_state.session_model(core.STATE_DIR, "claude", _session_id(payload))


@guarded(None)
def _transcript_family(payload):
    """The family of the newest main-session assistant message in the transcript tail, or None."""
    path = _text(payload.get("transcript_path"))
    if not path:
        return None
    for line in _transcript_tail(path):
        if '"assistant"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        message = entry.get("message")
        if entry.get("type") == "assistant" and not entry.get("isSidechain") and isinstance(message, dict):
            family = core.claude_family(message.get("model"))  # "<synthetic>" (an error turn) names none
            if family:
                return family
    return None


@guarded(None)
def _settings_family():
    return core.claude_family(P.read_json(CLAUDE_SETTINGS, {}, "utf-8-sig", dict).get("model"))


def claude_session_model(payload):
    """The Claude family this session runs: recorded at SessionStart / PostModelSwitch, else the newest assistant
    message of the transcript, else settings.json `model`; None when unknown."""
    return _recorded_family(payload) or _transcript_family(payload) or _settings_family()


def model_switch_output(provider, raw):
    """PostModelSwitch (`from_model` / `to_model`): the session now runs another family."""
    if provider == "claude":
        record_session_model(_json_object(raw, {}), "to_model")
    return ""


def agent_budget(d):
    """How many subagents a decision allows: its extra parallel agents plus the worker it delegates to."""
    return int(d.get("extra_agents") or 0) + (1 if d.get("target_agent") else 0)


@guarded(None)
def remember_agent_budget(payload, d):
    """Stores the decision's subagent budget and worker family under the prompt_id for the PreToolUse guard."""
    prompt_id = _text(payload.get("prompt_id"))
    if prompt_id:
        queue_state.remember_prompt(core.STATE_DIR, prompt_id, {
            "budget": agent_budget(d),
            "family": core.claude_family(d.get("target_model")) if d.get("target_agent") else None})


def guard_enabled():
    """config.json {"guard": {"agents": false}} turns the subagent guard off; it is on by default."""
    guard = core.user_config().get("guard")
    return not (isinstance(guard, dict) and guard.get("agents") is False)


SAME_BATCH_S = 2.0  # calls this soon after a denial belong to the same message: no answer to the denial yet
HARD_OVER_BUDGET_CAP = 4  # hard ceiling on over-budget retries so a runaway loop cannot spawn unlimited subagents


def _count_agent_call(entry):
    """One Agent call against the prompt's budget. First over-budget call is denied once, retries pass up to
    budget + HARD_OVER_BUDGET_CAP, and calls past that cap get 'hard_deny'."""
    budget = int(entry.get("budget") or 0)
    calls = int(entry.get("calls") or 0) + 1
    if calls > budget + HARD_OVER_BUDGET_CAP:
        return "hard_deny"
    denied = entry.get("warned")
    if calls > budget and (not denied or time.time() - float(denied) < SAME_BATCH_S):
        entry["warned"] = denied or time.time()
        return "deny"
    entry["calls"] = calls
    return "allow"


def deny_text(budget):
    return (f"[router] The router allowed {budget} subagent(s) for this request, and this call would exceed that. "
            "Do the work inline in this session or within that budget. If the user explicitly asked for (more) "
            "agents, simply call the tool again: the retry is allowed.")


def hard_deny_text(budget):
    return (f"[router] Subagent hard cap reached ({budget + HARD_OVER_BUDGET_CAP} calls for budget {budget}). "
            "Do the remaining work inline in this session; further retries are not allowed.")


# Agents that only stand in for a tool (web-fetch is the one way to read a page in some sessions): never counted
# against the budget, never denied, never given another model.
TOOL_PROXY_AGENTS = frozenset({"web-fetch", "Explore", "claude-code-guide", "statusline-setup"})
INHERITING_BUILTINS = frozenset({"general-purpose", "Plan"})  # built-in agents that run on the session's model
WORKER_RE = re.compile(r"^[a-z0-9]+-worker-[a-z]+$")  # trirouter's own workers: their definition pins the model
AGENT_FILE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")  # a plain file name; a plugin agent has a colon
FRONTMATTER_MODEL_RE = re.compile(r"^model\s*:\s*(.*?)\s*$")
_PINS_CACHE = {}  # agent file -> ((mtime_ns, size), pins a model); re-read when the file changes
PINS_CACHE_MAX = 256


def _tool_input(payload):
    return payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}


def _agent_type(tool_input):
    return _text(tool_input.get("subagent_type")) or "general-purpose"


def _effort(payload):
    """The session's reasoning effort a tool-use event reports (`effort.level`), or None."""
    effort = payload.get("effort")
    return _text(effort.get("level")) if isinstance(effort, dict) else None


def frontmatter_model(text):
    """The `model:` value of an agent definition's frontmatter ('' when it names none), None without frontmatter."""
    lines = text.split("\n")
    if lines[0].strip() != "---":
        return None
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = FRONTMATTER_MODEL_RE.match(line.rstrip("\r"))
        if m:
            return m.group(1).split(" #")[0].strip().strip("\"'").lower()
    return ""


def _pins_model(path):
    """True when the agent file pins a model (or cannot be read), False when it inherits, None when it is missing."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    stamp = (st.st_mtime_ns, st.st_size)
    cached = _PINS_CACHE.get(path)
    if cached and cached[0] == stamp:
        return cached[1]
    try:
        with open(path, encoding="utf-8-sig", errors="replace") as f:
            model = frontmatter_model(f.read(16384))
    except OSError:
        return True
    pins = model is None or model not in ("", "inherit")
    if len(_PINS_CACHE) >= PINS_CACHE_MAX:
        _PINS_CACHE.clear()
    _PINS_CACHE[path] = (stamp, pins)
    return pins


def inherits_session_model(agent_type, cwd):
    """True for an agent that runs on the session's model: Plan, general-purpose, or a project / user definition
    whose frontmatter pins no model. Our workers, tool proxies and unknown (plugin) agents: False."""
    if agent_type in INHERITING_BUILTINS:
        return True
    if agent_type in TOOL_PROXY_AGENTS or WORKER_RE.match(agent_type) or not AGENT_FILE_RE.match(agent_type):
        return False
    for path in P.claude_agent_files(agent_type, cwd):
        pins = _pins_model(path)
        if pins is not None:
            return not pins
    return False


@guarded(None)
def agent_guard(payload):
    """PreToolUse for the Agent tool -> the hook output (a dict) or None. Over the prompt's subagent budget the first
    call is denied; an agent on the session's model without an explicit one gets the routed worker's family."""
    if not isinstance(payload, dict) or payload.get("agent_id") or payload.get("tool_name") not in AGENT_TOOLS:
        return None
    prompt_id = _text(payload.get("prompt_id"))
    tool_input = _tool_input(payload)
    agent_type = _agent_type(tool_input)
    if not prompt_id or agent_type in TOOL_PROXY_AGENTS or not guard_enabled():
        return None
    verdict, entry = queue_state.update_prompt(core.STATE_DIR, prompt_id, _count_agent_call)
    if verdict is None:
        return None  # no router decision for this prompt (not routed, #norouter, expired)
    effort = _effort(payload)
    record = {"ts": P.timestamp(), "session": _short_hash(_session_id(payload)), "prompt_id": prompt_id,
              "agent_type": agent_type, "budget": entry.get("budget"), "calls": entry.get("calls"),
              **({"effort": effort} if effort else {})}
    if verdict in ("deny", "hard_deny"):
        log({**record, "action": verdict}, GUARD_LOG)
        reason = hard_deny_text(entry.get("budget", 0)) if verdict == "hard_deny" else deny_text(entry.get("budget", 0))
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                       "permissionDecisionReason": reason}}
    family = entry.get("family")  # the routed worker's family after the cost cap; None when nothing is delegated
    if family and not tool_input.get("model") and inherits_session_model(agent_type, _text(payload.get("cwd"))):
        log({**record, "action": "model", "model": family}, GUARD_LOG)
        # No permissionDecision: the normal rules still apply and the model in updatedInput takes effect without an
        # "allow". updatedInput replaces the whole input, hence the copy of every original field.
        return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "updatedInput": {**tool_input, "model": family}}}
    return None


def pre_tool_use_output(provider, raw):
    out = agent_guard(_json_object(raw)) if provider == "claude" else None
    return json.dumps(out) if out else ""


MODELS_USED_MAX = 1000  # characters of JSON: a larger modelsUsed is not logged


def _small_json(value):
    if not isinstance(value, (str, list, dict)) or not value:
        return None
    return value if len(json.dumps(value, ensure_ascii=False)) <= MODELS_USED_MAX else None


def subagent_model_record(payload):
    """The subagents.jsonl row of a finished Agent call: requested and actually used model(s), at the top level of
    the payload or in tool_response."""
    tool_input = _tool_input(payload)
    response = payload.get("tool_response") if isinstance(payload.get("tool_response"), dict) else {}
    record = {"ts": P.timestamp(), "provider": "claude", "event": "PostToolUse", "session": _short_hash(_session_id(payload)),
              "prompt_id": _text(payload.get("prompt_id")), "agent_type": _agent_type(tool_input),
              "requested_model": _text(tool_input.get("model")),
              "resolved_model": _text(payload.get("resolvedModel")) or _text(response.get("resolvedModel")),
              "models_used": _small_json(payload.get("modelsUsed")) or _small_json(response.get("modelsUsed")),
              "effort": _effort(payload)}
    return {k: v for k, v in record.items() if v is not None}


def post_tool_use_output(provider, raw):
    """PostToolUse for the Agent tool: logs which model the subagent really ran on."""
    payload = _json_object(raw, {})
    if provider == "claude" and payload.get("tool_name") in AGENT_TOOLS:
        log(subagent_model_record(payload), SUBAGENT_LOG)
    return ""


@guarded(0)
def main(argv=None):
    """Always 0: the router never blocks a prompt."""
    args = list(sys.argv[1:] if argv is None else argv)
    cloud_only = "--cloud-only" in args
    args = [a for a in args if a != "--cloud-only"]
    if len(args) != 2:
        print("Usage: python -m trirouter.hooks <claude|codex|antigravity|kimi> <hook_event_name> [--cloud-only]", file=sys.stderr)
    elif not cloud_only or core.is_cloud():  # locally the global hook already runs
        provider, hook_event_name = args
        if out := handle(provider, hook_event_name, sys.stdin.buffer.read()):
            print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())

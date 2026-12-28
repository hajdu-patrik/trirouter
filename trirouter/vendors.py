"""Which vendor's model answers a session: Kimi, DeepSeek, GLM or a local model run inside Claude Code (through
ANTHROPIC_BASE_URL) or Codex (a custom model provider). config/vendors.json says what the router may advise there."""
import re

from . import core

VENDOR_VAR = "ROUTER_VENDOR"  # the user's own word, for a gateway whose address does not tell the vendor
EFFORT_VAR = "CLAUDE_CODE_EFFORT_LEVEL"  # set, it overrides the effort every worker agent pins
OPUS_VAR = "ANTHROPIC_DEFAULT_OPUS_MODEL"  # unset, a worker asks the vendor for a Claude model
MODEL_VARS = ("ANTHROPIC_MODEL", OPUS_VAR, "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL")
LOCAL_PORTS = (11434, 1234)  # Ollama, LM Studio
CLOUD_TAG = re.compile(r"[:-]cloud$")  # Ollama forwards such a model to its cloud
OPENROUTER_TAG = re.compile(r"/[^:]+:(?:free|nitro|floor|thinking|online|extended|exacto|beta)$")  # no Ollama tag
OPENAI_MODEL = re.compile(r"(?!gpt-oss)(gpt-|codex|o\d)[^:/]*$")


def _base_url(env):
    """(host, port) of ANTHROPIC_BASE_URL; ("", None) when it is unset or no URL."""
    from urllib.parse import urlsplit  # lazy: only a session start needs it
    try:
        url = urlsplit(env.get("ANTHROPIC_BASE_URL") or "")
        return (url.hostname or "").rstrip("."), url.port
    except ValueError:
        return "", None


def _is_local_host(host):
    import ipaddress
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return "." not in host or host.endswith(".local")


def _by_host(host):
    return next((name for name, spec in core.vendor_specs().items()
                 if any(host == h or host.endswith("." + h) for h in spec["hosts"])), None)


def _by_model(model):
    """The vendor a model id names (`glm-5.3[1m]`, `moonshotai/kimi-k3`), or None."""
    name = model.lower().rsplit("/", 1)[-1]
    return next((n for n, spec in core.vendor_specs().items() if spec["models"] and re.match(spec["models"], name)), None)


def _is_claude(model):
    return bool(core.claude_family(model)) or model.strip().lower() in core.CLAUDE_MODE_ALIASES


def _by_address(env):
    host, port = _base_url(env)
    if not host or host == "anthropic.com" or host.endswith(".anthropic.com"):
        return None
    if name := _by_host(host):
        return name
    foreign = [env[v] for v in MODEL_VARS if env.get(v) and not _is_claude(env[v])]
    if _is_local_host(host) and not any(CLOUD_TAG.search(m) for m in foreign):
        return "local" if foreign or port in LOCAL_PORTS else None  # else a proxy in front of Claude
    return (_by_model(foreign[0]) or "other") if foreign else None


def detect(env):
    """The vendor behind a Claude Code session with this environment as {"name", "workers"}, or None for Claude itself.
    workers: a worker agent reaches the vendor's own model at the effort the agent pins."""
    name = (env.get(VENDOR_VAR) or "").strip().lower()
    if name not in core.vendor_specs() and not (name := _by_address(env)):
        return None
    return {"name": name, "workers": name != "local" and bool(env.get(OPUS_VAR)) and not env.get(EFFORT_VAR)}


def from_codex_model(model):
    """The vendor behind the model id a Codex session reports, or None for OpenAI's own. An Ollama tag
    (`gpt-oss:20b`) is a local model whatever its name says."""
    name = (model or "").strip().lower()
    if not name or OPENAI_MODEL.match(name.removeprefix("openai/").partition(":")[0] if "/" in name else name):
        return None
    if (":" in name and not CLOUD_TAG.search(name) and not OPENROUTER_TAG.search(name)) or name.startswith(("hf.co/", "huggingface.co/")):
        return {"name": "local", "workers": False}
    return {"name": _by_model(name) or "local", "workers": False}


def advice(env):
    """What keeps the router from working fully in Claude Code with this environment, as sentences for `doctor`."""
    found = detect(env)
    if not found or found["name"] == "local":
        return []
    out = []
    if env.get(EFFORT_VAR):
        out.append(f"{EFFORT_VAR} gives every worker agent the same effort: remove it and use /effort")
    if not env.get(OPUS_VAR):
        out.append(f"set {OPUS_VAR} to the vendor's model: hard work can then go to a worker with its own effort")
    return out

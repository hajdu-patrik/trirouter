# Kimi, DeepSeek, GLM and local models

Other vendors' models work with trirouter in two ways: **Kimi Code CLI** is a supported tool of its own, and **Claude Code**
or **Codex** can run on another vendor's endpoint. There is no model to choose then, so the router decides the rest:

| Model behind the session | Effort levels it uses | Extra agents | Hard work |
| --- | --- | --- | --- |
| Kimi | low, high, max | the router's own cap | worker agent in Claude Code, else in the session |
| DeepSeek | low, high, max | the router's own cap | worker agent in Claude Code, else in the session |
| GLM | low, high, max | at most 2 | worker agent in Claude Code, else in the session |
| Local (Ollama, LM Studio, vLLM, ...) | low = thinking off, high = thinking on | none | in the session |
| Any other model | low, high | at most 1 | worker agent in Claude Code, else in the session |

The safety question, the queue protection, the skill and the answer's language work as everywhere. The line the model sees:

```
[router] ... lang=en vendor=glm effort=max. Delegate the work to the `opus-worker-max` subagent (this session's own vendor, effort max). ...
[router] ... lang=en vendor=local effort=low thinking=off. Simple request: answer directly and briefly in this session. ...
```

A hook cannot change the effort of a running session: set it with `/effort` in Claude Code and Kimi Code. A worker agent
always runs at the effort in its name.

The addresses and model names below come from the vendors' documentation, December 2026. Check them there if one stops working.

## Kimi Code CLI

```bash
npm install -g @moonshot-ai/kimi-code
kimi login
trirouter setup --providers=kimi     # or: trirouter providers enable kimi
kimi doctor                          # the config file is valid
```

Setup adds `[[hooks]]` tables to `~/.kimi-code/config.toml` and the MCP server to `mcp.json` next to it. Skills arrive through
`~/.agents/skills`. Kimi Code's subagents inherit the session's model and effort, so it has no worker agents.

## In Claude Code

Keep each vendor in its own settings file and start Claude Code with it. Your normal sessions stay on Claude.

```bash
claude --settings ~/.claude/glm.json
```

`~/.claude/glm.json` for GLM:

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "https://api.z.ai/api/anthropic",
    "ANTHROPIC_AUTH_TOKEN": "<your key>",
    "ANTHROPIC_MODEL": "glm-5.3[1m]",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "glm-5.3[1m]",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "glm-5.3-flash[1m]",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "glm-5.3-flash[1m]"
  }
}
```

The others differ in these values:

| | `ANTHROPIC_BASE_URL` | Key variable | Strong model | Fast model |
| --- | --- | --- | --- | --- |
| Kimi | `https://api.kimi.ai/coding/` | `ANTHROPIC_API_KEY` | `k3.1-pro` (by plan) | `k3.2-flash[1m]` |
| DeepSeek | `https://api.deepseek.com/anthropic` | `ANTHROPIC_AUTH_TOKEN` | `deepseek-v4-pro` | `deepseek-flash[1m]` |
| Ollama | `http://localhost:11434` | `ANTHROPIC_AUTH_TOKEN` = `ollama` | your model | your model |
| LM Studio | `http://localhost:1234` | `ANTHROPIC_AUTH_TOKEN` = `lmstudio` | your model | your model |

- **Set `ANTHROPIC_DEFAULT_OPUS_MODEL`.** The router's worker agents are pinned to the `opus` alias; without this variable
  hard work stays in the session.
- **Do not set `CLAUDE_CODE_EFFORT_LEVEL`.** It overrides the effort of every worker agent.
- **Set the context window.** Claude Code assumes a window of 1M tokens for a model it does not know. Give it the real one in
  `CLAUDE_CODE_MAX_CONTEXT_TOKENS`, for a local model the context length the server runs with. Ollama recommends at least 64k
  tokens for Claude Code; in a much smaller window the system prompt and the tools leave little room for the work.
- **No Anthropic login?** Setup skips a tool that is not logged in. `trirouter providers enable claude` connects it anyway.
- **A gateway on your own computer** counts as a local model. `"ROUTER_VENDOR": "glm"` in the `env` block says what it really
  serves.

`ollama launch claude` works without a settings file. `trirouter doctor` shows the vendor when the variables are in
`~/.claude/settings.json` or in your shell.

## In Codex

Codex needs an endpoint that speaks the Responses API. In `~/.codex/config.toml`, for GLM:

```toml
model = "glm-5.4"
model_provider = "zai"

[model_providers.zai]
name = "Z.ai"
base_url = "https://api.z.ai/api/v1"
env_key = "ZAI_API_KEY"
wire_api = "responses"
```

DeepSeek: `https://api.deepseek.com/` with `deepseek-flash`; Kimi: `https://api.kimi.ai/coding/v1`. A local model needs no
provider table: `codex --oss -m gpt-oss:20b`. trirouter recognises the vendor by the model's name, and a name it does not know
counts as a local model. Hard work stays in the session, because the generated Codex roles name OpenAI models.

## From a script

```bash
trirouter route --json --provider glm "fix the flaky login test"
```

`effort` is the level, `thinking` is `on` or `off` for a local model, `extra_agents` the number of agents.

## Sources

[Kimi Code](https://www.kimi.com/code) · [DeepSeek](https://api-docs.deepseek.com/) · [Z.ai](https://docs.z.ai/) ·
[Ollama](https://docs.ollama.com/integrations/claude-code) · [LM Studio](https://lmstudio.ai/docs/integrations/claude-code) ·
[Claude Code model configuration](https://code.claude.com/docs/en/model-config)

# The trirouter package

Module map, the traps the code does not show, and what was verified about the tools. Repo-wide conventions: `../CLAUDE.md`.

## Where things are

- `core.py` is the router: `route()` = override tag, continuation, classify (JEV, else the local keyword classifier /
  `distill.py`), `decide()` (`config/routes.json`, cost cap), `render()` (`config/targets.json`). JEV client, answer
  validation, decision cache and circuit breaker live here too. `safety.py` is the regex net of the safety question: a
  danger word counts unless its own clause asks about it, builds it, reports it broken or negates it, or it removes code or deploys
  to a test environment; what the next clause says never excuses it. `lang.py` detects the language, `catalog.py` holds
  the skill catalog and its pre-filter.
- `vendors.py` recognises Kimi, DeepSeek, GLM or a local model behind Claude Code (`ANTHROPIC_BASE_URL`, models) or Codex (the
  payload's model); `config/vendors.json` holds their effort levels and agent cap, the `vendor` sections of `routes.json` and
  `targets.json` their tiers. `core.fit_vendor` applies them, for Kimi Code always.
- `hooks.py` is the hook for every tool (`handle()` per event, `main()` for the command transport); `queue_state.py`
  and `store.py` keep its per-session state; `daemon.py` serves the same `handle()` over http for Claude, `hotreload.py`
  reloads the package under it and under `mcp_server.py` (tools in `mcp_tools.py`).
- `cli.py` runs the commands; `manual.py` is their only definition (parser, help pages, completion, `docs/cli.md`);
  `cliparse.py` validates; `interrupt.py` turns Ctrl+C / Ctrl+D into exit 130; `banner.py` draws the terminal-only banner
  and colours the help pages (`manual.GROUPS` groups the overview).
- `hub.py` (skills, worker agents: a link is ours only when it carries the name of the skill it points to, a Codex role only
  when its file is generated or gone), `integrations.py` (hooks, MCP entries, shims, launcher), `skillscan.py` (SkillSpector
  gate and quarantine), `discovery.py` (daily model check), `remote.py`, `completion.py`, `sync.py`, `doctor.py`,
  `secret.py` (key protection, redaction), `platforms.py` (OS abstraction; `platforms.STATE` is the state folder,
  `TRIROUTER_HOME` in tests).

## Traps

- The daemon and the MCP server re-import the package when a file changes: module-level state must survive that, and
  `keep=` in `HotReloader` names the modules that are never purged.
- `store.Store` rewrites a state file only under its lock. Without the lock a hook works on what it read: a lost
  update is fine, a rewrite from a stale read is not.
- `store.FileLock` is the operating system's lock on a file that stays in `state/`: never delete a `.lock` file, a second
  process would lock its successor. Its age means nothing; a dead holder's lock is free at once.
- On Windows a bare program name finds the current folder first: importing `platforms.py` turns that off for this process
  and its children (`NoDefaultCurrentDirectoryInExePath`), and lookups go through `P.which` / `P.find_exe`. `ask_cli.py`
  is run on its own and repeats both.
- `append_line` and, on Windows, `store.load` trust this process's own last write while `P.file_identity` is unchanged; a
  write by another process changes it.
- The daemon's environment belongs to whichever session started it: what a session's own `ANTHROPIC_*` says is recorded at
  SessionStart, always a command hook, and read back per session (`queue_state.session_vendor`).
- Kimi Code rewrites `config.toml` without its comments, and one unknown key in a `[[hooks]]` table makes it refuse the
  file: our hooks are recognised by their command alone, never by a marker.
- `route()` itself does not look for `#norouter` / `#privat`: every caller asks `core.is_private` first.
- Every pattern that sees a prompt must be linear: a host stops the hook after 10 s and the safety question is lost with
  it (`\d\d\s*x`, not `\d{2,}\s*x`; `test_no_pasted_text_keeps_the_hook_past_its_time_limit`).
- cmd.exe reads a batch file in the console's code page: a path with an accent goes in as `%USERPROFILE%` or after
  `chcp 65001`.
- Quarantine deletes only entries directly inside `~/.trirouter/quarantine` and never follows links (a hub skill that is a
  link is moved, restored and removed as a link); SkillSpector runs
  static (`--no-llm`) unless `skillscan.llm` is on, and without it skills are linked unscanned with a warning
  (`skillscan.strict`: neither linked nor in the catalog). A
  packaged Windows Python does not see uv's tool folder under `%APPDATA%`: the hint tells the user to reinstall
  SkillSpector with `UV_TOOL_DIR` outside AppData.
- The daemon binds 127.0.0.1 only. `GET /health`, `POST /hook/<provider>/<event>` and `POST /shutdown` (every POST
  with the `X-Trirouter-Token` header from `state/daemon.json`); a failing handler answers 200 empty. Claude's
  `SessionStart` stays a command hook because it starts the daemon.
- Hub layout: `~/.skills/<name>` is the real folder; `~/.claude/skills/<name>` and `~/.agents/skills/<name>` (Codex, Kimi Code)
  link to it, Antigravity reads `~/.gemini/config/skills.json`. One link per skill, never one for the whole folder.
- Windows: a terminal inside a packaged (MSIX) app writes HKCU only to the app's private copy, so registry changes and
  the Antigravity setup run in a one-shot scheduled task; `codex remote-control start` cannot detach inside a Job
  Object, so a scheduled task runs the app server.

## Verified facts about the tools

- Claude Code (2.1.357): `claude --help` lists `--effort low|medium|high|xhigh|max` and `--model` aliases; `haiku` works
  too, but versions before 2.1.301 resolve it to Haiku 4.5. A SessionStart hook's `systemMessage` shows in the terminal
  as `SessionStart:startup says: ...` and in the desktop app's Code tab, and stays out of the context.
  That app saves `claude_desktop_config.json` in its own format, without a final newline.
- Codex (0.163.0): ChatGPT-plan logins reject gpt-6-astra, gpt-6-sol, gpt-5.6-sol and gpt-5.5 (`model_not_found`);
  a used-up quota says "You've hit your usage limit ... try again at Jan 22nd, 2027 10:00 AM" (cli-bridge notes the date);
  `codex debug models` lists the CLI's whole catalog, not what an account may use. A new hook runs only after it is
  trusted once (`codex` -> `/hooks`). Roles are `[agents.<model_>-<effort>]` in `config.toml` (`.` becomes `_`).
- Antigravity (agy 1.6.4): the effort is part of the model slug; an agent's `model` accepts only inherit / flash (runs
  Gemini 4 Hydrogen) / pro (Gemini Helium) / flash_lite and pins no effort; `agy --agent` keeps the session's model.
  `skills.json` paths must be absolute and links inside an entry are not followed; hooks run through `cmd /c`, so the
  hook calls the space-free shim. `PreInvocation` fires before every model call: `lastUserInput` holds the prompt each
  time (empty in a subagent, whose `rootConversationId` differs), `invocationNum` starts again at 0 after a subagent's
  answer, and the transcript (a `USER_INPUT` line with `<USER_REQUEST>`) can lag behind. The hook
  injects `{"systemMessage": {"systemMessage": text}}` (`ephemeralMessage` is deprecated): it stays in the history, so only a
  turn's first call may get one.
- Kimi Code (2.9.1): hooks live in `~/.kimi-code/config.toml` (`KIMI_CODE_HOME` moves it), run through the shell, and get the
  prompt as a list of content parts; `additionalContext` reaches the model. Subagents inherit the session's model and thinking
  level, an agent file cannot pin either, so there are no Kimi workers. `kimi doctor` validates the file.
- Claude Code (2.1.358) on another vendor's endpoint sends `output_config.effort` for unknown models too. A worker pinned to
  `opus` reaches `ANTHROPIC_DEFAULT_OPUS_MODEL` at its own effort; `CLAUDE_CODE_EFFORT_LEVEL` overrides every worker's.
  Command hooks see the `env` of `settings.json` and `--settings`.
- By their documentation: Kimi, DeepSeek and GLM know the efforts low, high and max and map the others onto these. Ollama
  serves one request at a time by default.

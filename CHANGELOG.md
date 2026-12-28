# Changelog

All notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/); one line per
change, what changed rather than how; dates are ISO 8601.

## [Unreleased]

## [3.3.0] – 2026-12-28

### Added
- A project page at trirouter.vercel.app with examples, an install guide and a machine-readable llms.txt.
- `trirouter` and `setup` open with a banner and a status line on a real terminal; pipes and scripts stay plain.
- New Claude Code sessions show a one-line welcome that stays out of the model's context (`ROUTER_WELCOME=0` turns it off).
- Tab completion in cmd.exe: when Clink starts with cmd.exe, `setup` installs a Clink script next to the other shells'.
- `providers disable NAME...` switches the router off in single tools and `providers enable NAME...` on again;
  `providers` shows which tools are installed, connected or switched off. `setup`, `remote`, `doctor` and the daily
  model check leave a switched-off tool alone.
- `setup --only=STEP,...` / `--skip=STEP,...` choose its steps (jev, hooks, mcp, launcher, completion, migrate,
  skills, agents, remote, dictation).
- `trirouter help` lists the commands in groups, and help pages show colours on a terminal (`NO_COLOR` turns them off).
- Tab completion in PowerShell and Clink describes the subcommands.
- Tab completion offers the tool names after `providers enable` / `providers disable`.
- `remote --add-folder NAME=DIR` / `--remove-folder NAME` give several folders their own Claude Remote Control server,
  each opening its own named session at logon with `--start-session=on`.
- `doctor` and `models` warn when a model named in the routing targets is no longer available and name its substitute.
- `doctor` shows how many recent Claude prompts ran in an Opus or Fable session and points to `models --main=sonnet`,
  or says the sessions were switched by hand when Sonnet already is the default.
- A `PostToolUse` hook logs the model each subagent really ran on; the guard log records the session's effort
  (run `setup` again to add the hook).
- The routing evaluation also checks skill selection, against a fixed sample catalog.
- `skillscan.strict` in `config.json`: opt-in fail-closed skill scanning that blocks unscanned, failed-scan,
  unknown-verdict or undecided `DO_NOT_INSTALL` skills from being linked and from the router's skill catalog.
- `TRIROUTER_HOTRELOAD=0` turns off runtime hot-reloading in the hook daemon and MCP server.
- JEV requests are restricted to `api.typesafe.ai`, `openrouter.ai` and loopback hosts by default
  (`TRIROUTER_ALLOW_CUSTOM_JEV_URL=1` allows a custom endpoint).
- Kimi Code CLI is the fourth supported tool: `setup` connects its hooks, MCP entry and the shared skills.
- Kimi, DeepSeek, GLM and local models behind Claude Code or Codex are recognised: the router then sets the effort level
  (or thinking on / off) and the number of agents for that model instead of naming a Claude or GPT model.
- `route --provider` also takes `kimi`, `deepseek`, `glm`, `local` and `other`; `--json` has a `thinking` field.
- `ROUTER_VENDOR` names the vendor behind a gateway whose address does not tell it.
- `doctor` says which vendor's model Claude Code runs and which setting keeps the effort choice from working.

### Removed
- `setup --no-migrate` and `--no-completion` (use `--skip=migrate` / `--skip=completion`), `setup --jev-token` and
  `--openrouter-key` (use `--jev-token-stdin`); each now says what replaces it.

### Changed
- Antigravity routes to the current Gemini models (Helium, Hydrogen, Neon, Carbon) instead of the retired ones.
- Antigravity gets its routing line as a system message, once per turn, instead of the deprecated ephemeral message.
- A tool that is switched off, not installed or out of quota is no longer named for a cross-check or a hand-over; an
  override tag such as `#codex` still reaches it.
- Without JEV, everyday Hungarian and English requests (dictated, without accents, about what is on the screen) get the
  right task type far more often, and the routing evaluation measures them.
- The safety question no longer comes up when a prompt only asks about, builds, fixes or negates a deletion, a payment or a
  message ("why does the delete button not work?"), and removing code from the repository does not trigger it.
- The safety question also covers everyday Hungarian and dictated wording, deployments to production, releases, bookings,
  cancellations, replies, invitations, shared documents and revoked keys.
- The routing evaluation measures the safety question on its own set of hard prompts.
- Agents that only stand in for a tool (web-fetch, Explore, claude-code-guide, statusline-setup) are no longer held
  to the subagent budget.
- Agents that run on the session's model (Plan, custom agents without a pinned model) get the routed worker's model,
  not only general-purpose ones.
- A retired model falls back to one of the same vendor first, so a missing Gemini model no longer turns into Claude
  Opus inside Antigravity; the Antigravity cross-check names the model actually available.
- The local distilled model is judged on the whole decision (tier, delegated effort, web note) before it may skip
  JEV, never decides a research request, and an older model file is retrained.
- The hook daemon and the MCP server load the distilled model right after a start or a reload, so the first prompt
  does not wait for it.
- JEV gets 1.2 s instead of 1.8 s before the local classifier decides, and a busy decision cache no longer delays
  the answer.
- `config.json` is read the same way everywhere: a file saved with a byte-order mark or holding something other
  than an object no longer breaks a command or silently drops the settings.
- A huge pasted prompt is routed faster: plain-ASCII text skips the accent folding and the safety check runs once.
- A `setup` re-run reports only what changed: no up-to-date lines, no one-time steps, no repeated questions except a
  missing JEV key, and the CAUTION skills are counted (`trirouter skills` names them).
- `setup` asks to move skills only when there is one to move.
- `python -m trirouter` without a command shows the overview; only `python install.py` starts setup.
- The hook and every `trirouter` command start and finish faster: slow modules load only when needed, and the state
  locks no longer wait for a virus scanner.
- The project page is tested in Chromium, Firefox and WebKit, and is isolated from the windows that open it.
- The pre-commit hook also runs pyflakes and runs the test files side by side.
- The package declares its license as an SPDX expression and builds without setuptools deprecation warnings
  (setuptools 77 or newer); the test extra needs pytest 9.

### Fixed
- Linked skills are scanned at their real folder, which SkillSpector needs on Windows, and a failed scan is tried again
  after a day.
- A pasted log of megabytes is routed about twice as fast, so its safety question is not lost on a busy machine.
- The safety question also comes for payments, orders and messages that mention a local or test address.
- An Antigravity request repeated after a very long turn gets its routing and safety question again.
- `cli-bridge` no longer passes Claude's API key and login token on to the Codex or Antigravity CLI.
- Models downloaded from other people's Ollama namespaces and Hugging Face count as local.
- `trirouter uninstall` also removes the generated worker agents, Codex's roles and the hook daemon.
- Setup keeps what you wrote yourself: Codex MCP settings next to ours, your own Codex roles, Antigravity hooks and skill
  folders, links into `~/.skills` under another name, and Windows line ends.
- Setup recognises its Codex MCP entry in every TOML spelling and refuses a file it would make invalid.
- A settings file of an unexpected shape, or one that is locked, is reported and the other tools are still connected.
- A tool's skill folder that is itself a link to the hub or to another tool's folder keeps its skills.
- `trirouter skills` leaves a switched-off tool alone, and failed links, purges and unknown remote folders are reported.
- On macOS, tab completion goes into the login profile you already have instead of a new one that hides it.
- Tab completion works after a flag whose value is a separate word.
- A secret that sits where a long paste or prompt is cut no longer reaches JEV half masked, and an access key with a line
  break is refused instead of showing up in an error text.
- A prompt that starts with a file path or `//` is routed; only a real slash command is skipped.
- Two-letter go-aheads ("ok", "go") continue the previous request and count as work in progress.
- After Esc the next prompt is no longer told to finish the cancelled request first, and a session whose subagent is
  still working keeps its protection.
- Subagent calls that arrive together count against the budget one by one.
- The hook daemon answers very long prompts and many open sessions, and ignores the marks of the session that started it.
- A state file that cannot be read for a moment, or a file system without locks, no longer loses the sessions' state.
- Models named through a gateway (`z-ai/glm-5.3:free`) are recognised as their vendor's.
- A switched-off local routing model no longer slows every prompt down.
- `doctor` no longer reports missing parts of tools that are not installed, the git hook only trirouter's developers need or
  a fresh, unused install as problems, and names the PATH line to add on macOS and Linux.
- `setup --dry-run` no longer warns about folders that the real run creates.
- The daily model check drops retired Antigravity models also when all of them were replaced at once.
- Antigravity routes a prompt that its transcript does not hold yet, and leaves its subagents' own calls alone.
- cli-bridge says until when a tool has no quota left.
- Two hooks can no longer hold the same state lock when an earlier holder was slow, for example after the computer slept
  (#23).
- On Windows a program planted in the current folder (`codex.cmd`, `node.exe`, `git.exe`) is never started instead of
  the installed one, neither by trirouter nor by `cli-bridge`.
- `models` tries out models in trirouter's own folder, so it never runs the hooks of the project it was started in.
- `cli-bridge` only sends prompt files from the temporary folders to the other vendor, refuses a batch-file
  Antigravity and reports a prompt that is too long for the command line.
- A third-party skill can no longer take another skill's name, match every prompt with a one-letter name or change
  unnoticed after its scan.
- The safety question also covers more commands that cannot be undone: force pushes in any form, `git restore`, volume
  removal, piped install scripts, database resets, `terraform apply`, unpublishing a package.
- A commit from a linked git worktree no longer lets the test run change the settings of the real repository.
- The MCP server answers a deeply nested or malformed request with an error instead of stopping.
- Secrets with a Hungarian label, in JSON or under a bare `token` / `secret` label are masked before logging and JEV.
- The safety question also covers deleting git branches and stashes, dropping a named table, formatting a drive by its
  letter, emptying the trash and closing an account.
- A prompt cut in the middle of an emoji, or a transcript path with a null character, no longer loses its routing, and
  such a request no longer stops the MCP server.
- `#norouter` / `#privat` also hold for the MCP tool `route_prompt`: such a prompt is not sent to JEV.
- A long pasted block of digits, base64 or one repeated command no longer keeps the hook busy past its time limit, which
  lost the safety question.
- The safety question also covers git commands with `-C` / `-c`, combined short flags, mirrored pushes and more forms of
  `git clean`, `git restore` and the Hungarian verbs for deleting.
- A question about the session ("which model are you?") no longer makes the next "go ahead" forget the work before it.
- An override tag inside pasted text no longer picks the model.
- Secrets after `:=` or `=>`, under `PGPASSWORD`-like names and in a URL without a user name are masked too; a JEV key
  with a trailing line end works and stays out of the error text.
- A hub skill that is itself a link is recognised, quarantined, restored and purged as a link: only the link moves or goes.
- Two tools' skills of the same name no longer end up inside each other when `setup` moves them to the hub.
- `uninstall` creates no missing config file, keeps other tools' Antigravity hooks and, like `providers disable`, exits
  with status 1 when something could not be removed.
- `setup` and `doctor` cope with empty (`null`) hook or MCP sections, and name a Codex config that is not UTF-8.
- The Windows launcher, restart loops and PowerShell completion work from a profile folder with an accent, a
  Claude Code hook path with an apostrophe or `&` is quoted, and a PowerShell profile keeps its byte-order mark.
- A skill folder whose name `skills` cannot scan or link is named in a warning and stays out of the catalog.
- `cli-bridge` never starts an Antigravity CLI found in the current project, and ends the whole
  process tree of the other CLI on a timeout or Ctrl+C.
- Output cut short by a reader (`| head`) or holding a character outside the console's code page ends without a traceback.
- `route` cut short by a reader stays silent with an unbuffered output (`PYTHONUNBUFFERED`) too.
- The tests and the routing evaluation give the same result inside a cloud session as anywhere else.
- `sync` finds the git hooks of a linked worktree and ignores an inherited `GIT_DIR`.
- The project page is rebuilt when any commit of a push changed it, and an edited stylesheet reaches returning visitors.
- Security hardening across skill linking, remote-access scripts, quarantine restore, MCP skill reads and provider
  validation, launcher/completion quoting, hot-reload symlink checks, backup/state permissions, secret redaction and
  `cli-bridge` prompt-file handling (caps the prompt size).
- The hook daemon rejects non-loopback `Host` and browser `Origin` headers, enforces strict HTTP framing and
  connection limits, verifies its recorded PID before stopping, and scrubs HTTP hook tokens from `settings.json.bak`.
- Destructive-command detection ignores zero-width characters and covers additional irreversible shell, cloud,
  container and Windows commands; the subagent guard caps over-budget retries per prompt.
- Faster prompt routing and lower hook daemon overhead, most of all for long pasted text.
- Research requests ("nézz utána", "kutatás", "look it up", "research ...") are recognised, with or without accents,
  and keep the web-search note even when JEV files them as general requests.
- Every form of the Hungarian "hiba" (error) counts as a coding word ("hibának", "hibaüzenet", "hibásan"), so
  "nézz utána a hibának" is a bug, not a web search.
- On Windows a log line that cannot get the file lock is skipped instead of overwriting another line, and the log
  readers skip a damaged line.
- README lists `providers` and `uninstall` among the everyday commands.
- Switching Antigravity off on Windows also ends its daemon when it was started hidden, not only through its own stop.
- CI: the installer dry run uses `--skip=migrate`, and a full install, hook call and uninstall run end to end on Linux and macOS.
- `models` says why a model could not be checked (for example a reached usage limit) instead of only "could not check".
- The local classifier recognises accent-less, everyday Hungarian coding and opinion prompts ("javisd ki a hibat",
  "szerinted", "should i") instead of filing them as general requests.
- "All files of a folder" no longer counts as a long text, so a simple folder task stays in the session instead of
  going to Antigravity.
- A new session's first prompt no longer logs a missing-transcript error.
- `setup` without a terminal and without `--yes` changes nothing; before, a stray run rewrote config files.
- The same JSON saved in another format (the Claude desktop app's own style) no longer counts as a change, so setup
  stops warning about the running app for nothing.
- The MCP server answers resource and prompt list requests with an empty list instead of an error, so clients that
  ask anyway (Codex) no longer log one.
- Tab completion offers quarantined skill names after `quarantine restore`, the tools for `--providers` (also after a
  comma), folders for `--workdir` in zsh and fish, and complete, readable flag descriptions.
- Fish completion no longer mixes up commands when a later word names another command (`help setup`, a route prompt).
- PowerShell: calling `TabExpansion2` without a cursor column works again with the completion loaded.
- `setup --providers` skips a tool that is not installed or not logged in instead of connecting it.
- `setup`, `remote` and `daemon enable` exit with status 1 when a step failed; `remote` says so when no tool is
  installed or nothing was set up to remove.
- A `config.json` that is not valid JSON is kept as `config.json.corrupt` before a command writes a new one.
- `remote`, `uninstall` and `remote --remove` stop only trirouter's own restart loops and the servers they started;
  a Claude remote-control session started by hand or by another task keeps running. Removal deletes the loop scripts
  and forgets the remote name, so `doctor` no longer reports a removed setup.
- `setup --dry-run --providers=...` still previews the named tools when they are not installed.
- `--quarantine-days` accepts at most 36500; a larger saved value no longer breaks `quarantine` and `doctor`.
- Choice values are case-insensitive end to end (`route --provider=CODEX` routes like `codex`).
- A subcommand may follow flags (`daemon -n enable`), as the conventions say.
- `quarantine purge --all --yes` documents that it deletes without asking.
- `setup --dry-run` no longer claims tab completion was installed; `models --main=off` creates no empty
  `settings.json`; the skill catalog is rewritten only when it changed; `learn` says when it saved nothing.
- Usage errors of `route` (empty prompt) and `sync --check --pre-commit` go to stderr with the program name, and an
  unknown command points at `help` instead of the setup command.

## [3.2.0] – 2026-10-23 · trirouter

### Added
- Renamed from jev-router to **trirouter** everywhere: package `trirouter/`, state folder `~/.trirouter/`, MCP server
  `trirouter`, remote-access tasks `\Automations\Trirouter - *`. An install from before the rename is not
  migrated: copy `~/.jev-router/config.json` to `~/.trirouter/`, run `python install.py` (it writes the hooks, MCP
  entries, launcher and services fresh), then delete `~/.jev-router`.
- The `trirouter` command (launcher in `~/.trirouter/bin`, on the user PATH / linked from `~/.local/bin`) with
  man-page help for every command (`trirouter help <command>`, `--help`), flag validation with "did you mean" hints,
  short flags `-y -n -a`, `--version`, and shell tab completion for PowerShell, bash, zsh and fish.
- `trirouter sync`: refreshes the generated files (tab completion, worker agents, skill catalog, docs/cli.md) and sets
  the git pre-commit hook, which runs `sync --pre-commit` (sync, tests, routing evaluation). `--check` for CI.
- `trirouter daemon enable`: Claude Code's hooks go over http to one resident router process (tens of milliseconds
  per hook instead of a Python start); hot-reloads source and config; `SessionStart` stays a command hook.
- `trirouter models --main=FAMILY --subagent-model=FAMILY`: Claude Code's default session and subagent model; a
  `PreToolUse` guard holds each prompt to its routed subagent budget and gives model-less `general-purpose` calls the
  routed worker's family.
- `trirouter learn`: a local Naive Bayes model distilled from JEV's logged decisions; when cross-validation shows it
  routes like JEV, confident prompts skip the network call. Retrained daily.
- Daily model discovery: new and retired models of all three tools, tried once, recorded in `models.local.json`;
  `trirouter models [--discover] [--auto=on|off]`.
- Skill security scan with SkillSpector before a skill is linked; a quarantine with a 3-day retention and the
  `quarantine list | restore | purge` commands; `--allow-skill`, `--accept-flagged`, `--scan-llm`, `--catalog-only`.
- Continuations: a go-ahead ("mehet", "yes, do it", "commit it") keeps the previous decision; questions about the
  session are answered inline; pasted blocks never decide the language or the task.
- JEV through OpenRouter (`JEV_OPENROUTER_API_KEY` or an `sk-or-` key); a circuit breaker after two failures; answers
  validated against their questions and cached by request hash; secrets redacted before anything leaves the machine.
- `trirouter route [--json]`: the routing decision for one prompt, side-effect free, also through the
  `~/.trirouter/bin/route.py` shim.
- `trirouter remote --start-session=on|off`; at logon only the connection opens, sessions start on demand.
- Clean interruption of every command (Ctrl+C / Ctrl+D: exit 130, children ended, files written atomically).
- Claude hooks `StopFailure`, `SessionEnd`, `SubagentStart`, `PostModelSwitch`; `doctor` reports delegation compliance
  and the agent guard's actions.
- Machine-readable `model=` / `effort=` fields in the `[router]` header; `route --json` and the MCP `Decision:` line.
- Haiku is routable like the other families; a `fast` tier on haiku, `#haiku` / `#fable` overrides.

### Changed
- Cost-aware routing: the in-session tier never delegates, trivial requests stay in-session, a cost cap per
  difficulty limits the model family, short plain prompts never run above Haiku.
- Lower latency: JEV timeout 1.8 s, short or locally certain prompts skip the network call, very long prompts are
  clipped for classification, the skill index is cached.
- Logs rotate and are owner-only; state writes are atomic and locked; a hook that cannot take a lock proceeds
  without rewriting shared state.
- Windows remote access runs windowless from logon (`conhost --headless`), with a watchdog task every 30 minutes.
- Worker templates are per role (`fast`, `balanced`, `deep`, `test`), chosen by each model's `role` in models.json.
- Setup stores the JEV key protected (Windows DPAPI, mode 0600 elsewhere), scrubs old backups and prints a note when a
  key is given on the command line (`--jev-token-stdin` is the safe form).
- `setup --yes` answers every question with its default; `--providers` validates its names and asks only those tools
  to log in; `--no-completion` leaves the shell profiles alone.
- Override tags count only at the start or the end of the user's own words, never inside prose, pasted or quoted text.
- The documentation is short: README, guides and CLAUDE.md files cut to the essentials; docs/cli.md is generated.

### Removed
- The `jev_router` compatibility package, `legacy.py` and every rename-aware code path (old task, MCP and PATH names).
- The `keys` command (`setup` protects the key, `doctor` reports it), `help --markdown` (`sync` generates docs/cli.md),
  `sync --dry-run` (`--check`), the `detect`, `completion` and `version` commands, `models --probe`. The old
  invocations give a usage error that names the replacement.

### Fixed
- Secrets were redacted after the queue summary and the log line were cut, so a cut key could slip through.
- A routing failure dropped the QUEUE / CONCURRENCY protection and the foreign-project note.
- Transcript lines were split on U+2028 / U+2029 as well, losing the newest Antigravity prompt or the session model.
- A skill path with `..` or control characters could be quoted to the model; a damaged `models.local.json` crashed
  rendering; the keep-alive retry could take another stale pooled connection; the MCP server died on a failed
  first load; `doctor` and the daemon failed on wrongly typed JSON.
- `-nh` ran the command instead of showing help; `--quarantine-days=²` crashed; `sync --pre-commit --check` wrote
  files; `uninstall -n` claimed to have removed things; `--workdir=~/x` was not expanded.
- The routing evaluation ran against the developer's real `~/.trirouter` (JEV key, catalog, trained model).
- Antigravity turns are de-duplicated under the store lock; hub config writes keep a `.bak`.

## [3.1.0] – 2026-09-24
- Standard package layout (`jev_router/` with relative imports, `pyproject.toml`), one CLI, `skills` and `doctor`
  commands; duplicate scripts removed.

## [3.0.1] – 2026-09-24
- Cross-platform fixes: macOS launchd and Linux systemd services, queue entries of a silent session, installer
  robustness, shell-safe hook commands, real-path link ownership.

## [3.0.0] – 2026-09-24
- Open-source release (MIT): cross-platform installer, queue protection, OS abstraction, remote access, per-account
  model availability, CI on Windows, macOS and Linux.

## [2.3.0] – 2026-09-24
- Parallel-agent decision, JEV model question, model-named workers, `ultra` banned.

## [2.0.0] – 2026-09-23
- Global hooks for all three tools, shared skill folder and catalog, MCP server, language detection, evaluation sets.

## [1.0.0] – 2026-09-23
- Initial router: Claude Code hook, routing table, subagents, cloud mode, local classifier with JEV fallback.

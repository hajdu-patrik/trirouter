"""Remote access from another device through each tool's own remote feature, started at logon under one machine name
(Windows: scheduled tasks, macOS: launchd, Linux: systemd --user); no console window opens on Windows."""
import base64
import json
import os
import plistlib
import re
import time
import urllib.parse
from pathlib import Path

from . import core, platforms as P, secret

STATE = P.STATE
BIN = STATE / "bin"
RUN_SUBKEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_KEY = "HKCU:\\" + RUN_SUBKEY  # the same key as PowerShell names it
AGY_RUN_VALUE = "AntigravityCliDaemon"
CONFIG = STATE / "config.json"
# Windows: the scheduled tasks live in this Task Scheduler folder as "Trirouter - <what>", each with a Description
TASK_FOLDER = "\\Automations\\"
TASK_CLAUDE, TASK_CODEX, TASK_WATCHDOG = "Trirouter - Claude Remote", "Trirouter - Codex Remote", "Trirouter - Watchdog"
TASK_ONCE = "Trirouter - Setup"
TASK_DESCRIPTIONS = {
    TASK_CLAUDE: "trirouter: keeps the Claude Code Remote Control server running hidden from logon (restart with backoff).",
    TASK_CODEX: "trirouter: keeps the Codex app server with remote control running hidden from logon (restart with backoff).",
    TASK_WATCHDOG: "trirouter: at logon and every 30 minutes re-hides the Antigravity autostart entry and restarts "
                   "a stopped remote-access task.",
}
LAUNCHD_LABEL = "com.trirouter.claude-remote"
LAUNCHD = P.HOME / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist"
LOG = STATE / "logs" / "claude-remote.log"
SYSTEMD = P.HOME / ".config" / "systemd" / "user" / "trirouter-claude-remote.service"


def load_config():
    return P.read_config(CONFIG)


def save_name(name, workdir=None, start_session=None):
    cfg = load_config()
    cfg["remote_name"] = name
    if workdir:
        cfg["remote_workdir"] = str(workdir)
    if start_session is not None:
        cfg["remote_start_session"] = bool(start_session)
    secret.write_config(CONFIG, cfg)


def start_session_saved():
    """config.json remote_start_session: pre-create a Claude session at logon (default: no, only the connection)."""
    return load_config().get("remote_start_session") is True


FOLDER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,39}$")  # part of a task, script and service name


def valid_folder_name(name):
    return isinstance(name, str) and bool(FOLDER_NAME.match(name))


def folders_saved():
    """config.json remote_folders: [{name, workdir}], each with its own Claude Remote Control server."""
    raw = load_config().get("remote_folders")
    return [f for f in raw if isinstance(f, dict) and valid_folder_name(f.get("name"))
            and isinstance(f.get("workdir"), str)] if isinstance(raw, list) else []


def save_folder(name, workdir):
    """Adds the folder, or moves the one with the same name (case-insensitive) to `workdir`."""
    cfg = load_config()
    rest = [f for f in folders_saved() if f["name"].lower() != name.lower()]
    cfg["remote_folders"] = rest + [{"name": name, "workdir": str(workdir)}]
    secret.write_config(CONFIG, cfg)


def remove_folder(name):
    """Forgets the folder and removes its server; False when no folder has that name."""
    folders = folders_saved()
    gone = [f for f in folders if f["name"].lower() == name.lower()]
    if not gone:
        return False
    cfg = load_config()
    cfg["remote_folders"] = [f for f in folders if f not in gone]
    secret.write_config(CONFIG, cfg)
    for f in gone:
        _remove_claude_key(f["name"])
    return True


def _folder_task(key):
    return f"{TASK_CLAUDE} - {key}" if key else TASK_CLAUDE


def _folder_script(key):
    return f"claude-remote-{key}.cmd" if key else "claude-remote.cmd"


def _launchd_service(key):
    """(label, plist path) of the macOS agent; key "" is the single server."""
    label = f"{LAUNCHD_LABEL}.{key}" if key else LAUNCHD_LABEL
    return label, LAUNCHD.with_name(f"{label}.plist")


def _systemd_service(key):
    return SYSTEMD.with_name(f"trirouter-claude-remote-{key}.service") if key else SYSTEMD


_RC_HELP = {}


def _rc_help(claude):
    """`claude remote-control --help`, read once per executable ("" when it cannot be read)."""
    if claude not in _RC_HELP:
        code, out = P.run([claude, "remote-control", "--help"], timeout=60)
        _RC_HELP[claude] = out if code == 0 else ""
    return _RC_HELP[claude]


def claude_rc_args(claude, name, start_session=False):
    """The arguments after `claude`: by default the server only holds the connection (no session pre-created); with
    start_session, or a Claude Code too old for the flags, the classic `--name` pre-creates one."""
    help_text = _rc_help(claude)
    # without --spawn a server in a git repository asks for the spawn mode and waits in its hidden console
    spawn = ["--spawn", "same-dir"] if "--spawn <mode>" in help_text else []
    if start_session or "create-session-in-dir" not in help_text:  # listed as --[no-]create-session-in-dir
        return ["remote-control", "--name", str(name), *spawn]
    args = ["remote-control", *spawn, "--no-create-session-in-dir"]
    if "--remote-control-session-name-prefix" in help_text:
        args += ["--remote-control-session-name-prefix", str(name)]
    return args


_PLAIN_ARG = re.compile(r"^[\w./:=-]+$")
_CALL_META_RE = re.compile(r"[&|<>^!]")
_PS_SMART_QUOTES = re.compile(r"([\u2018-\u201b])")
_UNSAFE_SCRIPT_CHARS = '"\r\n\x00&|<>^%!'


def _cmd_escape(value, strip_meta=False):
    """Sanitizes a value for a double-quoted slot in a Windows .cmd file (no line breaks or quotes, `%` doubled)."""
    s = _one_line(value).replace("\x00", "").replace('"', "").replace("%", "%%")
    return _CALL_META_RE.sub("", s) if strip_meta else s


def _cmd_args(args, for_call=False):
    """Arguments for a .cmd line: plain words stay bare, everything else is quoted with batch `%` escaped."""
    out = []
    for a in args:
        s = _cmd_escape(a, strip_meta=for_call)
        out.append(s if _PLAIN_ARG.match(s) else f'"{s}"')
    return " ".join(out)


def _ps(script):
    return P.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script], timeout=60)


def _psq(value):
    """PowerShell single-quoted literal; smart quotes terminate PS single-quoted strings so they become [char]0x...."""
    text = str(value).replace("\x00", "")
    if not _PS_SMART_QUOTES.search(text):
        return "'" + text.replace("'", "''") + "'"
    parts = [f"[char]0x{ord(c):04x}" if len(c) == 1 and "\u2018" <= c <= "\u201b" else "'" + c.replace("'", "''") + "'"
             for c in _PS_SMART_QUOTES.split(text) if c]
    if parts[0].startswith("[char]"):
        parts.insert(0, "''")
    return "(" + " + ".join(parts) + ")"


def _check_script_path(path):
    """Rejects batch/shell metacharacters, quotes and control characters in a generated script path."""
    if any(ch in str(path) for ch in _UNSAFE_SCRIPT_CHARS):
        raise ValueError(f"unsafe script path: {path!r}")


def _task(name):
    """-TaskPath/-TaskName of one of our scheduled tasks (in TASK_FOLDER)."""
    return f"-TaskPath {_psq(TASK_FOLDER)} -TaskName {_psq(name)}"


def _unregister(name):
    _ps(f'Stop-ScheduledTask {_task(name)} -ErrorAction SilentlyContinue; '
        f'Unregister-ScheduledTask {_task(name)} -Confirm:$false -ErrorAction SilentlyContinue')


def _conhost():
    """A console that is never shown, not even handed to Windows Terminal (a plain `cmd.exe` task
    opens a terminal window at every logon)."""
    return str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "conhost.exe")


def _hidden_ps(script):
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    return _conhost(), f"--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -EncodedCommand {encoded}"


def _run_once(script, wait_s=30):
    """Last output line of a PowerShell script run by the Task Scheduler ("" on timeout): a packaged (MSIX) app writes
    only to a private copy of HKCU, so HKCU writes must come from outside. The result goes through a file."""
    result = STATE / "state" / "setup-task.txt"
    result.parent.mkdir(parents=True, exist_ok=True)
    result.unlink(missing_ok=True)
    exe, args = _hidden_ps(f"& {{ {script} }} | Select-Object -Last 1 | Set-Content -LiteralPath {_psq(result)}")
    _ps(f'$a = New-ScheduledTaskAction -Execute {_psq(exe)} -Argument {_psq(args)}; '
        f'Register-ScheduledTask {_task(TASK_ONCE)} -Action $a -RunLevel Limited -Force | Out-Null; '
        f'Start-ScheduledTask {_task(TASK_ONCE)}')
    for _ in range(int(wait_s * 2)):
        time.sleep(0.5)
        if result.exists() and (out := result.read_text(encoding="utf-8", errors="replace").strip()):
            break
    else:
        out = ""
    _unregister(TASK_ONCE)
    result.unlink(missing_ok=True)
    return out


# agy registers a console program under HKCU\...\Run, which opened a terminal window at every logon.
_PS_WRAP_AGY = (
    f"$k = {_psq(RUN_KEY)}; $v = (Get-ItemProperty $k -ErrorAction SilentlyContinue).{AGY_RUN_VALUE}; "
    r"""$agyOk = $v -and $v -match '^(?:"[^"]+\\conhost\.exe"\s+--headless\s+)?"?(?:[^"\r\n;&|`$<>]+\\)?agy\.exe"?\s+remote-control\s+serve\b' """
    r"-and $v -notmatch '[\r\n;&|`$<>]'; "
    f"if ($agyOk -and $v -notlike '*--headless*') {{ $v = '\"' + $conhost + '\" --headless ' + $v; "
    f"Set-ItemProperty $k {AGY_RUN_VALUE} $v }}")
# `agy remote-control stop` misses a daemon started headless through conhost (watchdog, setup): it is ended by name
_PS_STOP_AGY = ("Get-CimInstance Win32_Process -Filter \"Name='agy.exe'\" | "
                "? { $_.CommandLine -match 'remote-control serve' } | % { Stop-Process -Id $_.ProcessId -Force }")
# Restart from the wrapped entry: a daemon without a console makes Windows open a terminal window
# for every console program it runs (hooks, MCP).
_PS_RESTART_AGY = ("if ($agyOk) { " + _PS_STOP_AGY + "; "
                   "Start-Process -FilePath $conhost -ArgumentList ('--headless ' + ($v -replace '^\"[^\"]+\" --headless ', '')) }")


def _setup_agy_windows(agy, name):
    """Runs in a scheduled task, outside any MSIX container (see _run_once)."""
    out = _run_once(
        f"$conhost = {_psq(_conhost())}; $agy = {_psq(agy)}; "
        "& $agy remote-control stop *> $null; "
        f"$o = & $agy remote-control start --name {_psq(name)} --session 2>&1 | Out-String; "
        "if ($LASTEXITCODE -ne 0) { 'error: ' + ($o -replace '\\s+', ' ').Trim(); return }; "
        f"{_PS_WRAP_AGY}; "
        "if (-not $agyOk) { if (-not $v) { 'no autostart entry' } else { 'unexpected autostart entry' }; return }; "
        f"{_PS_RESTART_AGY}; 'ok'", wait_s=120)
    if out == "ok":
        return True, f"daemon \"{name}\" (antigravity.google.com), starts hidden at logon"
    return False, out or "no answer from the setup task within 2 minutes"


def _watchdog_script(tasks=(TASK_CLAUDE, TASK_CODEX)):
    """Runs at logon and every 30 minutes: an agy update rewrites the autostart entry, and a daemon
    or remote task can stop."""
    return f"""# generated by trirouter's installer - keeps remote access running and windowless
$ErrorActionPreference = 'SilentlyContinue'
$conhost = {_psq(_conhost())}
# at logon (explorer just started): let the autostart entries and tasks start first
$e = (Get-Process explorer | Sort-Object StartTime | Select-Object -First 1).StartTime
if (-not $e -or ((Get-Date) - $e).TotalMinutes -lt 3) {{ Start-Sleep -Seconds 60 }}
{_PS_WRAP_AGY}
if ($agyOk -and -not (Get-CimInstance Win32_Process -Filter "Name='agy.exe'" | ? {{ $_.CommandLine -match 'remote-control serve' }})) {{
    {_PS_RESTART_AGY}
}}
foreach ($t in {", ".join(_psq(t) for t in tasks)}) {{
    $s = Get-ScheduledTask -TaskPath {_psq(TASK_FOLDER)} -TaskName $t
    if ($s -and $s.State -ne 'Running') {{ Start-ScheduledTask -TaskPath {_psq(TASK_FOLDER)} -TaskName $t }}
}}
"""


def _setup_watchdog():
    script = BIN / "remote-watchdog.ps1"
    _check_script_path(script)
    folders = tuple(_folder_task(f["name"]) for f in folders_saved())
    P.atomic_write(script, _watchdog_script((TASK_CLAUDE, TASK_CODEX) + folders))
    return _win_task(TASK_WATCHDOG, _conhost(), f'--headless powershell.exe -NoProfile -ExecutionPolicy Bypass -File "{script}"',
                     str(P.HOME), repeat_min=30)


def _loop_body(command):
    """cmd restart loop: wait 30 s, doubling to 10 min while `command` exits fast; reset after a run >= 5 min."""
    secs = 'for /f "tokens=1-3 delims=:.," %%a in ("%time: =0%") do set /a {}=(1%%a-100)*3600+(1%%b-100)*60+(1%%c-100)'
    return ("rem backoff: 30 s, doubling to 10 min while it exits fast; reset after a run >= 5 min\n"
            'set "w=15"\n:loop\n' + secs.format("t0") + "\n" + command + "\n" + secs.format("t1") + "\n"
            'set /a d=t1-t0\nif %d% lss 0 set /a d+=86400\nif %d% geq 300 set "w=15"\n'
            'set /a w*=2\nif %w% gtr 600 set "w=600"\ntimeout /t %w% /nobreak >nul\ngoto loop\n')


def _stop_loop(script_name, tail=""):
    """PowerShell that ends our restart loop running `script_name`, everything it started, and a server an earlier loop
    left behind (a command line ending in `tail`); a remote-control session the user started is never matched."""
    orphan = f' -or "$($_.CommandLine)".TrimEnd().EndsWith({_psq(tail)})' if tail else ""
    return ('$all = @(Get-CimInstance Win32_Process); '
            f'$ids = @($all | ? {{ ($_.Name -eq "cmd.exe" -and $_.CommandLine -match {_psq(re.escape(script_name))}){orphan} }} '
            '| % ProcessId); '
            'do { $more = @($all | ? { $ids -notcontains $_.ProcessId -and $ids -contains $_.ParentProcessId } | % ProcessId); '
            '$ids += $more } while ($more.Count); '
            '$ids | % { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }')


def _script_tail(script):
    """The server's arguments in one of our loop scripts ('' when it has none)."""
    try:
        lines = script.read_text(encoding="utf-8").splitlines()
    except OSError:
        return ""
    line = next((x for x in lines if " remote-control" in x or "app-server" in x), "")
    return line.split('" ', 1)[1] if '" ' in line else ""


def _win_loop(task, script_name, workdir, command, tail):
    """Keeps `command` running from logon in a restart loop; `tail` is how its server's command line ends. The previous
    loop is stopped first: the scheduler ignores Start while it still runs."""
    wd = str(workdir)
    if any(ch in wd for ch in ('"', "\r", "\n", "\x00")):
        raise ValueError(f"unsafe working directory: {wd!r}")
    script = BIN / script_name
    _check_script_path(script)
    P.atomic_write(script, f'@echo off\nsetlocal DisableDelayedExpansion\ncd /d "{wd.replace("%", "%%")}"\n'
                   + _loop_body(command), newline="\r\n")
    _ps(f'Stop-ScheduledTask {_task(task)} -ErrorAction SilentlyContinue; ' + _stop_loop(script_name, tail))
    return _win_task(task, _conhost(), f'--headless cmd.exe /c "{script}"', wd)


def _win_task(name, execute, argument, workdir, repeat_min=None):
    repeat = (f'$t.Repetition = (New-ScheduledTaskTrigger -Once -At (Get-Date) '
              f'-RepetitionInterval (New-TimeSpan -Minutes {repeat_min})).Repetition; ') if repeat_min else ""
    description = _psq(TASK_DESCRIPTIONS.get(name, "trirouter remote access"))
    return _ps(
        f'$a = New-ScheduledTaskAction -Execute {_psq(execute)} -Argument {_psq(argument)} -WorkingDirectory {_psq(workdir)}; '
        '$t = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\\$env:USERNAME"; ' + repeat +
        '$s = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero); '
        f'Register-ScheduledTask {_task(name)} -Description {description} -Action $a -Trigger $t -Settings $s '
        '-RunLevel Limited -Force | Out-Null; '
        f'Start-ScheduledTask {_task(name)}')


def claude_trusts(folder):
    """Remote Control refuses untrusted folders, and the home directory is never trusted."""
    try:
        projects = json.loads((P.HOME / ".claude.json").read_text(encoding="utf-8")).get("projects", {})
    except (OSError, ValueError):
        return False

    def norm(p):
        return str(p).replace("\\", "/").rstrip("/").lower()
    return any(norm(k) == norm(folder) and v.get("hasTrustDialogAccepted") for k, v in projects.items())


def _launchd_plist(name, claude, workdir, args=None, label=LAUNCHD_LABEL, log=LOG):
    """PATH is copied from this process so an npm/Homebrew/nvm `claude` script finds node."""
    return plistlib.dumps({
        "Label": label,
        "ProgramArguments": [str(claude), *(args or ["remote-control", "--name", str(name)])],
        "WorkingDirectory": str(workdir),
        "EnvironmentVariables": {"PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/sbin:/sbin")},
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,
        "StandardOutPath": str(log),
        "StandardErrorPath": str(log),
    })


def _one_line(value):
    return " ".join(str(value).splitlines())


def _sd_quote(value, dollar=True):
    """`$` is doubled only where the setting expands variables (ExecStart=)."""
    value = _one_line(value).replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    if dollar:
        value = value.replace("$", "$$")
    return f'"{value}"'


def _systemd_unit(name, claude, workdir, args=None):
    path = os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    args = args or ["remote-control", "--name", str(name)]
    argv = " ".join(a if _PLAIN_ARG.match(a) else _sd_quote(a) for a in args)
    return f"""[Unit]
Description=Claude Code Remote Control ({_one_line(name).replace("%", "%%")})

[Service]
ExecStart={_sd_quote(claude)} {argv}
WorkingDirectory={_one_line(workdir).replace("%", "%%")}
Environment={_sd_quote("PATH=" + path, dollar=False)}
Restart=always
RestartSec=30

[Install]
WantedBy=default.target
"""


def _setup_launchd(name, claude, workdir, args, key):
    label, plist = _launchd_service(key)
    log = LOG.with_name(f"claude-remote-{key}.log") if key else LOG
    plist.parent.mkdir(parents=True, exist_ok=True)
    log.parent.mkdir(parents=True, exist_ok=True)  # launchd does not create the log folder
    P.atomic_write(plist, _launchd_plist(name, claude, workdir, args, label, log))
    domain = f"gui/{os.getuid()}"
    P.run(["launchctl", "bootout", f"{domain}/{label}"])  # fails harmlessly when not loaded
    code, out = 1, ""
    for _ in range(3):  # bootout finishes asynchronously; bootstrap may briefly fail right after it
        _, out = P.run(["launchctl", "bootstrap", domain, str(plist)])
        code, _ = P.run(["launchctl", "print", f"{domain}/{label}"])
        if code == 0:
            break
        time.sleep(1)
    return code, out


def _setup_systemd(name, claude, workdir, args, key):
    unit = _systemd_service(key)
    unit.parent.mkdir(parents=True, exist_ok=True)
    P.atomic_write(unit, _systemd_unit(name, claude, workdir, args))
    P.run(["systemctl", "--user", "daemon-reload"])
    P.run(["systemctl", "--user", "enable", unit.name])
    # restart, not start: a changed name or workdir must take effect on re-run
    return P.run(["systemctl", "--user", "restart", unit.name])


def _setup_claude(name, claude, workdir, args, key=""):
    """One Claude Remote Control server; `key` names a folder's own server ("" is the single one)."""
    if P.IS_WINDOWS:
        is_batch = str(claude).lower().endswith((".cmd", ".bat"))
        cmd_exe = _cmd_escape(claude, strip_meta=is_batch)
        cmd_args = _cmd_args(args, for_call=is_batch)
        prefix = "call " if is_batch else ""
        code, out = _win_loop(_folder_task(key), _folder_script(key), workdir, f'{prefix}"{cmd_exe}" {cmd_args}',
                              cmd_args)
    elif P.IS_MAC:
        code, out = _setup_launchd(name, claude, workdir, args, key)
    else:
        code, out = _setup_systemd(name, claude, workdir, args, key)
    return code == 0, out


def _remove_claude_key(key):
    """Stops and removes one Claude server set up by _setup_claude; nothing happens when it does not exist."""
    if P.IS_WINDOWS:
        script = BIN / _folder_script(key)
        _unregister(_folder_task(key))
        if script.exists():
            _ps(_stop_loop(script.name, _script_tail(script)))
            script.unlink(missing_ok=True)
    elif P.IS_MAC:
        label, plist = _launchd_service(key)
        if plist.exists():
            P.run(["launchctl", "bootout", f"gui/{os.getuid()}/{label}"])  # fails when not loaded
            plist.unlink()
    elif (unit := _systemd_service(key)).exists():
        P.run(["systemctl", "--user", "disable", "--now", unit.name])
        unit.unlink()
        P.run(["systemctl", "--user", "daemon-reload"])


def _what_opens(args, start_session):
    if "--no-create-session-in-dir" in args:
        return "only the connection opens at logon; start sessions from the Claude app or claude.ai/code"
    if start_session:
        return "one session is pre-created at logon"
    return "one session is pre-created at logon (this Claude Code is too old for connection-only: `claude update`)"


def _untrusted(workdir):
    return (f"{workdir} is not a trusted Claude Code folder: run `claude` there once, "
            f"accept the trust dialog, then re-run `{P.command_hint('remote')}`")


def _remote_claude_folders(claude, folders, start_session):
    """One server per saved folder, named after it; the single --workdir server gives way to them."""
    _remove_claude_key("")
    report = []
    for f in folders:
        name, workdir = f["name"], f["workdir"]
        if not claude_trusts(workdir):
            report.append(("claude", False, f"{name}: {_untrusted(workdir)}"))
            continue
        args = claude_rc_args(claude, name, start_session)
        ok, out = _setup_claude(name, claude, workdir, args, key=name)
        report.append(("claude", ok, f"Remote Control \"{name}\" in {workdir}: {_what_opens(args, start_session)}"
                                     if ok else f"{name}: {out[:200]}"))
    return report


def _remote_claude(name, workdir, start_session=None):
    """[(tool, ok, message)]: the folders' servers when folders are saved, else the single one in `workdir`."""
    claude = P.find_exe("claude")
    if not claude:
        return []
    start_session = start_session_saved() if start_session is None else start_session
    folders = folders_saved()
    if folders:
        return _remote_claude_folders(claude, folders, start_session)
    if not claude_trusts(workdir):
        return [("claude", False, _untrusted(workdir))]
    args = claude_rc_args(claude, name, start_session)
    ok, out = _setup_claude(name, claude, workdir, args)
    return [("claude", ok, f"Remote Control server \"{name}\" in {workdir}: {_what_opens(args, start_session)}"
                           if ok else out[:200])]


def _remote_agy(name):
    agy = P.find_exe("agy")
    if not agy:
        return None
    if P.IS_WINDOWS:
        ok, msg = _setup_agy_windows(agy, name)
        return ("antigravity", ok, msg[:200])
    P.run([agy, "remote-control", "stop"], timeout=60)
    code, out = P.run([agy, "remote-control", "start", "--name", name, "--session"], timeout=120)
    return ("antigravity", code == 0, f"daemon \"{name}\" (antigravity.google.com)" if code == 0 else out[:200])


def _remote_codex(workdir):
    codex = P.find_exe("codex")
    if not codex:
        return None
    if P.IS_WINDOWS:
        # `remote-control start` cannot detach here (every process runs in a Job Object without breakaway): a scheduled
        # task runs the app server. One connection per computer: while the ChatGPT app holds it, this one retries.
        code, out = _win_loop(TASK_CODEX, "codex-remote.cmd", workdir,
                              f'call "{_cmd_escape(codex, strip_meta=True)}" app-server --remote-control --listen off',
                              "app-server --remote-control --listen off")
        done = ("remote app server runs hidden from logon; pair once: ChatGPT app > Settings > "
                "Connections > Control this PC, or `codex remote-control pair`")
    else:
        code, out = P.run([codex, "remote-control", "start"], timeout=120)
        done = "daemon started; pair a phone: codex remote-control pair"
    return ("codex", code == 0, done if code == 0 else out[:200])


def setup(name, providers, apply=True, workdir=None, start_session=None):
    """[(tool, ok, message)]. `workdir` must be a folder Claude Code trusts. start_session None: the saved choice."""
    name = _one_line(name).replace("\x00", "").strip()
    workdir = workdir or P.HOME
    if not apply:
        return [(p, True, f"would set up remote access as \"{name}\"") for p in providers]
    save_name(name, workdir, start_session)
    report = []
    if "claude" in providers:
        report += _remote_claude(name, workdir, start_session)
    if "antigravity" in providers:
        report.append(_remote_agy(name))
    if "codex" in providers:
        report.append(_remote_codex(workdir))
    report = [line for line in report if line]
    if P.IS_WINDOWS and any(ok for _, ok, _ in report):
        code, out = _setup_watchdog()
        report.append(("watchdog", code == 0, "checks every 30 min and at logon that everything runs, windowless"
                                              if code == 0 else out[:200]))
    return report


def codex_connection(minutes=30):
    """(ok, detail) from the newest remote-control status in Codex's logs, or None."""
    import sqlite3
    dbs = sorted((P.HOME / ".codex").glob("logs_*.sqlite"), key=lambda p: p.stat().st_mtime)
    if not dbs:
        return None
    try:
        db_uri = f"file:{urllib.parse.quote(dbs[-1].as_posix(), safe='/:')}?mode=ro"
        con = sqlite3.connect(db_uri, uri=True, timeout=2)
        try:
            rows = con.execute("SELECT feedback_log_body FROM logs WHERE ts > ? AND target LIKE '%remote_control%' "
                               "AND (feedback_log_body LIKE '%next_status=%' OR feedback_log_body LIKE '%failed to connect%') "
                               "ORDER BY id DESC LIMIT 20", (int(time.time()) - minutes * 60,)).fetchall()
        finally:
            con.close()
    except sqlite3.Error:
        return None
    states = [s for (body,) in rows for s in re.findall(r"next_status=(\w+)", body)]
    if "Connected" in states[:3]:
        return True, "connected"
    if any("already online" in body for (body,) in rows):
        return True, "another process on this computer holds the connection (e.g. the ChatGPT app) - this one waits"
    if states:
        return False, f"status: {states[0]}"
    return None


def status():
    """Read-only (tool, ok, detail) lines for `doctor`."""
    if not P.IS_WINDOWS:
        services = [_launchd_service(k)[1] if P.IS_MAC else _systemd_service(k)
                    for k in [f["name"] for f in folders_saved()] or [""]]
        return [("claude", s.exists(), str(s) if s.exists() else f"{s.name} not set up") for s in services]
    _, out = _ps('Get-ScheduledTask | ? { $_.TaskName -like "Trirouter*" } | % { $_.TaskName + "=" + $_.State }')
    tasks = {task: state for task, sep, state in (line.partition("=") for line in out.splitlines()) if sep}
    _, out = _ps('Get-CimInstance Win32_Process | ? { $_.CommandLine -match "remote-control|app-server --remote-control" } '
                 '| % { $_.Name + "|" + $_.CommandLine }')
    procs = out.lower()
    lines = _server_status(tasks, procs)
    if TASK_CODEX in tasks:
        lines += _codex_status()
    if P.find_exe("agy") and "antigravity" not in core.disconnected():
        lines.append(_agy_status(procs))
    lines.append(("watchdog", TASK_WATCHDOG in tasks, f"task {TASK_WATCHDOG}: {tasks.get(TASK_WATCHDOG, 'missing')}"))
    return lines


def _server_status(tasks, procs):
    lines = []
    # one "name|command line" per process; agy's own `remote-control serve` must not count as Claude's server
    for tool, task, marker in (("claude", TASK_CLAUDE, r"^claude[^|\n]*\|[^\n]* remote-control(?: |$)"),
                               ("codex", TASK_CODEX, r"app-server --remote-control")):
        if task in tasks:
            server = bool(re.search(marker, procs, re.M))
            lines.append((tool, tasks[task] == "Running" and server,
                          f"task {task}: {tasks[task]}, server {'running' if server else 'NOT running'}"))
    return lines + _folder_status(tasks, procs)


def _folder_status(tasks, procs):
    """One line per saved folder: its task runs and a process command line ends with its server's arguments."""
    lines = []
    for f in folders_saved():
        task, tail = _folder_task(f["name"]), _script_tail(BIN / _folder_script(f["name"])).lower()
        server = bool(tail) and bool(re.search(r"^claude[^|\n]*\|[^\n]*" + re.escape(tail) + r"\s*$", procs, re.M))
        state = tasks.get(task, "missing")
        lines.append(("claude", state == "Running" and server,
                      f"task {task}: {state}, server {'running' if server else 'NOT running'} in {f['workdir']}"))
    return lines


def _codex_status():
    codex = P.find_exe("codex")
    flag = codex and P.run([codex, "app-server", "--remote-control", "--listen", "off", "--help"], timeout=60)[0] == 0
    conn = codex_connection()
    return [("codex", bool(flag), "`app-server --remote-control` supported" if flag else
             "this Codex version no longer accepts `app-server --remote-control` - see docs/remote-access.md"),
            ("codex", conn[0], f"remote connection: {conn[1]}") if conn else
            ("codex", False, "no remote-control activity in the Codex log in the last 30 minutes")]


def _autostart_state(entry):
    if not entry:
        return "not registered"
    return "hidden" if "--headless" in entry else "opens a window"


def _agy_autostart_entry():
    """agy's autostart entry (its HKCU Run value), "" when there is none. A read needs no scheduled task: the private
    HKCU copy of a packaged app only matters for writes that must take effect system-wide (see _run_once)."""
    import winreg  # Windows only
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_SUBKEY) as key:
            return winreg.QueryValueEx(key, AGY_RUN_VALUE)[0]
    except OSError:
        return ""


def _agy_status(procs):
    entry = _agy_autostart_entry()
    serve = "remote-control serve" in procs
    return ("antigravity", bool(entry) and "--headless" in entry and serve,
            f"daemon {'running' if serve else 'NOT running'}, autostart {_autostart_state(entry)}")


def _remove_windows_services(loops, watchdog, every, ours):
    """Unregisters the tasks of `loops` (with `every` also the watchdog's), stops our servers, deletes the scripts."""
    report = []
    for task in [t for _, t, _ in loops] + ([TASK_WATCHDOG, TASK_ONCE] if every else []):
        _unregister(task)
    if ours and loops:
        _ps("; ".join(_stop_loop(s.name, _script_tail(s)) for _, _, s in loops))
        report.append(("/".join(dict.fromkeys(p for p, _, _ in loops)), True, "scheduled tasks removed, servers stopped"))
    for s in [s for _, _, s in loops] + ([watchdog] if every else []):
        s.unlink(missing_ok=True)
    return report


def _remove_claude_service():
    """The launchd agents (macOS) or systemd user services of Claude's Remote Control servers, the folders' too."""
    report = []
    for key in [""] + [f["name"] for f in folders_saved()]:
        service = _launchd_service(key)[1] if P.IS_MAC else _systemd_service(key)
        if service.exists():
            _remove_claude_key(key)
            report.append(("claude", True, f"{'launchd agent' if P.IS_MAC else 'systemd user service'} "
                                           f"{service.name} removed"))
    return report


def _stop_daemons(providers):
    """Stops the Antigravity daemon and, outside Windows (a task runs it there), the Codex one."""
    report = []
    if "antigravity" in providers and (agy := P.find_exe("agy")):
        if P.IS_WINDOWS:
            _run_once(f"& {_psq(agy)} remote-control stop *> $null; {_PS_STOP_AGY}; 'ok'", wait_s=60)
        else:
            P.run([agy, "remote-control", "stop"], timeout=60)
        report.append(("antigravity", True, "daemon stopped"))
    if "codex" in providers and not P.IS_WINDOWS and (codex := P.find_exe("codex")):
        P.run([codex, "remote-control", "stop"], timeout=60)
        report.append(("codex", True, "daemon stopped"))
    return report


def remove(providers=None):
    """Removes what setup() made, for `providers` only (None: all, with the watchdog and the saved name); servers are
    stopped only when trirouter set them up (a remote-control session the user started by hand is left alone)."""
    every = providers is None
    providers = P.PROVIDER_NAMES if every else providers
    loops = [(p, task, BIN / f"{p}-remote.cmd") for p, task in (("claude", TASK_CLAUDE), ("codex", TASK_CODEX))
             if p in providers]
    if "claude" in providers:
        loops += [("claude", _folder_task(f["name"]), BIN / _folder_script(f["name"])) for f in folders_saved()]
    watchdog = BIN / "remote-watchdog.ps1"
    ours = "remote_name" in load_config() or any(s.exists() for s in [watchdog] + [s for _, _, s in loops])
    if P.IS_WINDOWS:
        report = _remove_windows_services(loops, watchdog, every, ours)
    else:
        report = _remove_claude_service() if "claude" in providers else []
    if ours:
        report += _stop_daemons(providers)
    cfg = load_config()
    if every and cfg.pop("remote_name", None) is not None:  # doctor reads it as "remote access is set up"
        secret.write_config(CONFIG, cfg)
    return report

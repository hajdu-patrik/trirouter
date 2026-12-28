#!/usr/bin/env python3
"""Runs the Codex or Antigravity CLI headless, read-only: `ask_cli.py codex|antigravity [--model M] [--effort E]
[--prompt-file FILE]` (the file is deleted once read, else stdin). Exit 2: usage, missing CLI, cloud; 3: timeout; 4: no quota left."""
import argparse
import json
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

TIMEOUT_S = int(os.environ.get("CLI_BRIDGE_TIMEOUT", "600"))
MAX_PROMPT_BYTES = 512 * 1024
OPTION_RE = re.compile(r"[A-Za-z0-9_.:/-]+")  # a model or effort name reaches the CLI as an argument: one plain word
LIMIT_RE = re.compile(r"^.{0,40}(?:error|you've hit|limit reached|exceeded|429).{0,200}$", re.I | re.M)
LIMIT_WORDS_RE = re.compile(r"usage limit|rate limit|quota|too many requests", re.I)
LIMIT_AT_RE = re.compile(r"again at (?:([a-z]{3})[a-z]* (\d{1,2})[a-z]{0,2},? (\d{4}),? )?(\d{1,2})(?::(\d\d))? ?([ap])m", re.I)
LIMIT_IN_RE = re.compile(r"again in ((?:\d+(?:\.\d+)? ?[a-z]+[ ,]*){1,4})", re.I)
CLAUDE_CREDENTIAL_RE = re.compile(r"ANTHROPIC_|CLAUDE_CODE_OAUTH_TOKEN", re.I)  # not for the other vendor's CLI
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()
UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
SHORT_LIMIT_S = 60      # a pause this short is over before the next prompt: the quota is not used up
UNKNOWN_LIMIT_S = 3600  # the message names no time: the router tries the tool again an hour later
if os.name == "nt":
    # shutil.which and cmd.exe try the current folder first: a cloned repo could plant a codex.cmd or node.exe there
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"


def find(exe):
    found = shutil.which(exe)
    if found and not os.path.isabs(found):  # Python before 3.12 still answers with the current folder's
        names = [exe + ext for ext in (".exe", ".cmd", ".bat")] if os.name == "nt" else [exe]
        paths = (os.path.join(folder, name) for folder in os.environ.get("PATH", "").split(os.pathsep)
                 if os.path.isabs(folder) for name in names)
        found = next((p for p in paths if os.access(p, os.X_OK) and os.path.isfile(p)), None)
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA", "")
    fallback = os.path.join(local, "agy", "bin", "agy.exe")  # relative without LOCALAPPDATA: the current project's file
    return fallback if exe == "agy" and os.path.isabs(local) and os.path.isfile(fallback) else None


def plain_word(value):
    if not OPTION_RE.fullmatch(value) or value.startswith("-"):
        raise argparse.ArgumentTypeError(f"not a model or effort name: {value!r}")
    return value


def build(tool, exe, model, effort, prompt):
    if tool == "codex":
        argv = [exe, "exec", "--skip-git-repo-check", "-s", "read-only"]
        if model:
            argv += ["-m", model]
        if effort:
            argv += ["-c", f"model_reasoning_effort={effort}"]
        return argv + ["-"], prompt.encode("utf-8")
    # -p must come last: agy treats the token right after -p as the prompt (verified, agy 1.2.9)
    argv = [exe, "--mode", "plan", "--print-timeout", f"{TIMEOUT_S}s"]
    if model:
        argv += ["--model", model]
    if effort in ("low", "medium", "high"):
        argv += ["--effort", effort]
    return argv + ["-p", prompt], None


def _is_temp_prompt_file(path):
    """True only for a regular (non-symlink) file inside ~/.trirouter/tmp or the OS temp dir."""
    if path.is_symlink():
        return False
    try:
        resolved = path.resolve(strict=True)
    except OSError:
        return False
    for root in (state_dir() / "tmp", Path(tempfile.gettempdir())):
        try:
            if resolved.is_relative_to(root.resolve()):
                return True
        except OSError:
            continue
    return False


def read_prompt(prompt_file):
    """The prompt text: the file's content (removed once read), else stdin. Only a temp file is ever read: it goes to
    another vendor, so an injected path to a private file must fail."""
    if prompt_file:
        prompt_file = Path(prompt_file)
        if not _is_temp_prompt_file(prompt_file):
            raise OSError(f"only files in ~/.trirouter/tmp or the system's temp folder are read, not {prompt_file}")
        resolved = prompt_file.resolve(strict=True)
        st = resolved.stat()
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"prompt path is not a regular file: {prompt_file}")
        if st.st_size > MAX_PROMPT_BYTES:
            raise OSError("prompt exceeds 512 KiB limit")
        with open(resolved, "rb") as f:
            data = f.read(MAX_PROMPT_BYTES + 1)
    else:
        data = sys.stdin.buffer.read(MAX_PROMPT_BYTES + 1)
    if len(data) > MAX_PROMPT_BYTES:
        raise OSError("prompt exceeds 512 KiB limit")
    if prompt_file:
        prompt_file.unlink()
    return data.decode("utf-8-sig", errors="replace").replace("\x00", "").strip()


def state_dir():
    return Path(os.environ.get("TRIROUTER_HOME") or Path.home() / ".trirouter")


def limit_end(text, now):
    """When the quota is back according to a CLI's error output, as a timestamp; None when it is about something else."""
    if not any(LIMIT_WORDS_RE.search(line) for line in LIMIT_RE.findall(text)):
        return None
    if at := LIMIT_AT_RE.search(text):
        month, day, year, hour, minute, half = at.groups()
        date = (int(year), MONTHS.index(month.lower()) + 1, int(day)) if month and month.lower() in MONTHS \
            else time.localtime(now)[:3]
        end = time.mktime((*date, int(hour) % 12 + 12 * (half.lower() == "p"), int(minute or 0), 0, 0, 0, -1))
        return end if end > now or month else end + 24 * 3600
    if wait := LIMIT_IN_RE.search(text):
        seconds = sum(float(n) * UNITS.get("ms" if unit.lower() in ("ms", "msec") else unit[0].lower(), 0)
                      for n, unit in re.findall(r"(\d+(?:\.\d+)?) ?([a-z]+)", wait[1], re.I))
        return now + seconds if seconds > SHORT_LIMIT_S else None
    return now + UNKNOWN_LIMIT_S


def note_limit(tool, end):
    """Tells the router until when to leave the tool out (core.tool_unavailable); None: it answered, so it is back."""
    path = state_dir() / "state" / "cli_limits.json"
    try:
        limits = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        if limits.get(tool) == end:
            return
        limits = {**{name: until for name, until in limits.items() if name != tool}, **({tool: end} if end else {})}
        path.parent.mkdir(parents=True, exist_ok=True)
        fresh = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        fresh.write_text(json.dumps(limits), encoding="utf-8")
        os.replace(fresh, path)
    except (OSError, ValueError, AttributeError):
        pass  # only a hint: the answer matters more


def run_cli(argv, stdin, env):
    """(exit code, stdout, stderr). codex may be a .cmd that starts node: on a timeout or Ctrl+C the whole tree is ended,
    a survivor would keep the pipes open. Its own session (POSIX) misses the caller's SIGTERM / SIGHUP: passed on too."""
    if os.name != "nt":
        for signum in (signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(signum) == signal.SIG_DFL:  # one the caller ignores stays ignored
                signal.signal(signum, lambda num, _frame: sys.exit(128 + num))
    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, env=env, start_new_session=os.name != "nt")
    try:
        out, err = proc.communicate(stdin, timeout=TIMEOUT_S + 30)
    except BaseException:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], stdin=subprocess.DEVNULL, capture_output=True)
        else:
            os.killpg(proc.pid, signal.SIGKILL)  # not reaped yet, so the group still exists
        proc.kill()
        raise
    return proc.returncode, out, err


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("tool", choices=["codex", "antigravity"])
    ap.add_argument("--model", type=plain_word)
    ap.add_argument("--effort", type=plain_word)
    ap.add_argument("--prompt-file", type=Path)
    a = ap.parse_args()
    if os.environ.get("ROUTER_MODE", "").lower() == "cloud" or os.environ.get("CLAUDE_CODE_REMOTE", "").lower() == "true":
        print("cli-bridge: not available in a cloud sandbox (no Codex/Antigravity login).", file=sys.stderr)
        return 2
    exe_name = "codex" if a.tool == "codex" else "agy"
    exe = find(exe_name)
    if not exe:
        print(f"cli-bridge: '{exe_name}' is not installed / not on PATH.", file=sys.stderr)
        return 2
    if exe_name == "agy" and exe.lower().endswith((".cmd", ".bat")):  # the prompt is an argument: cmd.exe would parse it
        print(f"cli-bridge: {exe} is a batch file; the prompt can only be passed safely to agy.exe.", file=sys.stderr)
        return 2
    try:
        prompt = read_prompt(a.prompt_file)
    except OSError as exc:
        print(f"cli-bridge: cannot read the prompt file: {exc}", file=sys.stderr)
        return 2
    if not prompt:
        print("cli-bridge: empty prompt.", file=sys.stderr)
        return 2
    argv, stdin = build(a.tool, exe, a.model, a.effort, prompt)
    env = {name: value for name, value in os.environ.items() if not CLAUDE_CREDENTIAL_RE.match(name)}
    env["TRIROUTER_NESTED"] = "1"  # the CLI's own trirouter hooks must not route this prompt a second time
    try:
        code, out, err = run_cli(argv, stdin, env)
    except subprocess.TimeoutExpired:
        print(f"cli-bridge: {exe_name} timed out ({TIMEOUT_S} s).", file=sys.stderr)
        return 3
    except OSError as exc:  # e.g. a prompt longer than a Windows command line (about 32,000 characters)
        print(f"cli-bridge: cannot start {exe_name}: {exc}", file=sys.stderr)
        return 2
    sys.stdout.buffer.write(out)
    end = limit_end(err[-4000:].decode("utf-8", "replace"), time.time()) if code else None  # stdout is the model's answer
    if end or not code:
        note_limit(a.tool, end)
    if code:
        sys.stderr.buffer.write(err[-4000:])
    if end:
        print(f"\ncli-bridge: no {a.tool} quota left until {time.strftime('%Y-%m-%d %H:%M', time.localtime(end))}.", file=sys.stderr)
        return 4
    return code


if __name__ == "__main__":
    sys.exit(main())

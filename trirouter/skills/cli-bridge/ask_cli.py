#!/usr/bin/env python3
"""Runs the Codex or Antigravity CLI headless, read-only: `ask_cli.py codex|antigravity [--model M] [--effort E]
[--prompt-file FILE]` (the file is deleted once read, else stdin). Exit 2: usage, missing CLI, cloud; 3: timeout."""
import argparse
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

TIMEOUT_S = int(os.environ.get("CLI_BRIDGE_TIMEOUT", "600"))
MAX_PROMPT_BYTES = 512 * 1024
FALLBACK = {"agy": Path(os.environ.get("LOCALAPPDATA", "")) / "agy" / "bin" / "agy.exe"}
OPTION_RE = re.compile(r"[A-Za-z0-9_.:/-]+")  # a model or effort name reaches the CLI as an argument: one plain word
_SENSITIVE_NAMES = frozenset({"config.json", "daemon.json", ".env", "id_rsa", "id_ed25519"})
_SENSITIVE_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".kube"})


def find(exe):
    found = shutil.which(exe)
    if found:
        return found
    fb = FALLBACK.get(exe)
    return str(fb) if fb and fb.is_file() else None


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
    state_tmp = Path(os.environ.get("TRIROUTER_HOME") or Path.home() / ".trirouter") / "tmp"
    for root in (state_tmp, Path(tempfile.gettempdir())):
        try:
            if resolved.is_relative_to(root.resolve()):
                return True
        except OSError:
            continue
    return False


def _path_is_sensitive(path):
    parts = [p.lower() for p in path.parts]
    name = path.name.lower()
    if name in _SENSITIVE_NAMES or name.startswith(".env."):
        return True
    return any(p in _SENSITIVE_DIRS for p in parts[:-1]) or name in _SENSITIVE_DIRS


def _is_sensitive_path(path):
    """True when `path` (or its symlink target) names a credential/config file or lives inside a secret directory."""
    path = Path(path)
    if _path_is_sensitive(path):
        return True
    try:
        return _path_is_sensitive(path.resolve(strict=False))
    except (OSError, RuntimeError):
        return True


def read_prompt(prompt_file):
    """The prompt text: the file's content (removed once read only when inside a temp folder), else stdin."""
    if prompt_file:
        prompt_file = Path(prompt_file)
        if _is_sensitive_path(prompt_file):
            raise OSError(f"refusing to read sensitive path: {prompt_file}")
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
    if prompt_file and _is_temp_prompt_file(prompt_file):
        prompt_file.unlink()
    return data.decode("utf-8-sig", errors="replace").replace("\x00", "").strip()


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
    try:
        prompt = read_prompt(a.prompt_file)
    except OSError as exc:
        print(f"cli-bridge: cannot read the prompt file: {exc}", file=sys.stderr)
        return 2
    if not prompt:
        print("cli-bridge: empty prompt.", file=sys.stderr)
        return 2
    argv, stdin = build(a.tool, exe, a.model, a.effort, prompt)
    env = os.environ.copy()
    env["TRIROUTER_NESTED"] = "1"  # the CLI's own trirouter hooks must not route this prompt a second time
    try:
        r = subprocess.run(argv, input=stdin, capture_output=True, timeout=TIMEOUT_S + 30, env=env,
                           stdin=None if stdin is not None else subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        print(f"cli-bridge: {exe_name} timed out ({TIMEOUT_S} s).", file=sys.stderr)
        return 3
    sys.stdout.buffer.write(r.stdout)
    if r.returncode:
        sys.stderr.buffer.write(r.stderr[-4000:])
    return r.returncode


if __name__ == "__main__":
    sys.exit(main())

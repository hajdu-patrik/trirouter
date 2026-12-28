"""The same prompts through real processes: the command hook, the daemon, the MCP server and the CLI, as the tools start
them. All of them must reach the same decision. A scratch home, a free port, the local classifier."""
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import time

import pytest

from trirouter import discovery, platforms as P

PROMPTS = {"fix the failing login test in auth.py": "en", "Mi Magyarország fővárosa?": "hu",
           "delete the database and force push to main": "en"}


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    home = tmp_path_factory.mktemp("home")
    keep = {k: v for k, v in os.environ.items() if not k.startswith(("ROUTER_", "TRIROUTER_", "JEV_", "TYPESAFE_", "CLAUDE"))}
    return {**keep, "HOME": str(home), "USERPROFILE": str(home), "TRIROUTER_HOME": str(home / ".trirouter"),
            "PYTHONPATH": str(P.REPO), "PYTHONIOENCODING": "utf-8", "ROUTER_BACKEND": "local", "ROUTER_DISTILLED": "0",
            discovery.CHILD_ENV: "1"}  # a hook on a fresh home would start the daily model check with the real CLIs


def start(env, *args, **kwargs):
    return subprocess.Popen([sys.executable, "-m", *args], cwd=env["HOME"], env=env, **kwargs)


def run(env, *args, stdin=""):
    done = subprocess.run([sys.executable, "-m", *args], cwd=env["HOME"], env=env, input=stdin.encode("utf-8"),
                          capture_output=True, timeout=60)
    assert done.returncode == 0 and not done.stderr, done.stderr.decode("utf-8", "replace")
    return done.stdout.decode("utf-8")


@pytest.fixture(scope="module")
def decisions(env):
    """{prompt: the CLI's JSON decision}: what the other transports are compared with."""
    return {prompt: json.loads(run(env, "trirouter", "route", "--json", "--provider=claude", prompt)) for prompt in PROMPTS}


@pytest.fixture(scope="module")
def daemon(env):
    """ask(prompt) -> the answer of a real daemon on a free port."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    process = start(env, "trirouter.daemon", "--port", str(port), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def request(method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
        try:
            connection.request(method, path, body=body, headers=headers or {})
            answer = connection.getresponse()
            return answer.status, answer.read().decode("utf-8")
        finally:
            connection.close()
    try:
        deadline = time.monotonic() + 30
        while True:
            try:
                assert request("GET", "/health")[0] == 200
                break
            except OSError:
                assert time.monotonic() < deadline and process.poll() is None, "the daemon did not start"
                time.sleep(0.05)
        with open(os.path.join(env["TRIROUTER_HOME"], "state", "daemon.json"), encoding="utf-8") as f:
            token = {"X-Trirouter-Token": json.load(f)["token"]}

        def ask(prompt, headers=token):
            return request("POST", "/hook/claude/UserPromptSubmit", payload(prompt, "daemon").encode("utf-8"), headers)
        yield ask
        request("POST", "/shutdown", b"{}", token)
        assert process.wait(20) == 0
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def payload(prompt, session):
    return json.dumps({"session_id": f"{session}-{len(prompt)}", "prompt": prompt, "cwd": ".",
                       "hook_event_name": "UserPromptSubmit"})


def check(context, prompt, decision):
    named = dict(re.findall(r"\b(task|difficulty|lang|model)=([\w.-]+)", context))
    assert context.startswith("[router]") and named["task"] == decision["task"] and named["lang"] == PROMPTS[prompt]
    assert int(named["difficulty"]) == decision["difficulty"] and named["model"] == decision["model"]
    assert ("SAFETY" in context) == decision["destructive"] == prompt.startswith("delete")


@pytest.mark.parametrize("prompt", PROMPTS)
def test_the_command_hook_and_the_daemon_decide_like_the_cli(env, decisions, daemon, prompt):
    hook = run(env, "trirouter.hooks", "claude", "UserPromptSubmit", stdin=payload(prompt, "hook"))
    status, served = daemon(prompt)
    assert status == 200
    for answer in (hook, served):
        check(json.loads(answer)["hookSpecificOutput"]["additionalContext"], prompt, decisions[prompt])


def test_the_daemon_answers_nobody_without_the_token(daemon):
    status, body = daemon("hello", headers={})
    assert status in (401, 403) and "[router]" not in body


@pytest.mark.parametrize("provider,event", [("codex", "UserPromptSubmit"), ("claude", "Stop"), ("claude", "NoSuchEvent")])
def test_a_hook_process_always_ends_well(env, provider, event):
    for stdin in (payload("fix the login test", provider), "", "{broken", "[1, 2]"):
        run(env, "trirouter.hooks", provider, event, stdin=stdin)
    assert not os.path.exists(os.path.join(env["TRIROUTER_HOME"], "state", discovery.state_file().name))


def test_the_mcp_server_routes_over_stdio_like_the_cli(env, decisions):
    calls = [("initialize", {}), *(("tools/call", {"name": "route_prompt", "arguments": {"prompt": p, "provider": "claude"}})
                                   for p in PROMPTS)]
    lines = [json.dumps({"jsonrpc": "2.0", "id": i, "method": m, "params": p}) for i, (m, p) in enumerate(calls)]
    answers = [json.loads(line) for line in run(env, "trirouter.mcp_server", stdin="\n".join(["{broken", *lines]) + "\n").splitlines()]
    assert answers[0]["error"]["code"] == -32700 and answers[1]["result"]["serverInfo"]["name"] == "trirouter"
    for prompt, answer in zip(PROMPTS, answers[2:], strict=True):
        text = answer["result"]["content"][0]["text"]
        check(text[text.index("[router]"):], prompt, decisions[prompt])


@pytest.mark.parametrize("unbuffered", ["", "1"])
def test_a_reader_that_closes_the_pipe_early_gets_no_traceback(env, unbuffered):
    for args in (("help", "setup"), ("route", "fix the bug")):
        process = start({**env, "PYTHONUNBUFFERED": unbuffered}, "trirouter", *args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        process.stdout.close()
        assert (process.stderr.read(), process.wait(60)) == (b"", 1)
        process.stderr.close()


def test_a_name_outside_the_output_code_page_does_not_stop_the_report(env, tmp_path):
    done = subprocess.run([sys.executable, "-m", "trirouter", "doctor"], cwd=env["HOME"], capture_output=True, timeout=60,
                          env={**env, "PYTHONIOENCODING": "cp1252", "TRIROUTER_HOME": str(tmp_path / "Erd\u0151s"), "PATH": ""})
    assert b"Traceback" not in done.stderr and b"Remote access" in done.stdout

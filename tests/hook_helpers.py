"""Runs the hook in this process as a host tool would: a payload on stdin, the answer on stdout."""
import io
import json
import sys

from trirouter import hooks


def feed_stdin(monkeypatch, raw):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw)))


def hook_text(monkeypatch, capsys, provider, event, payload):
    """The hook's stdout for `payload` (raw bytes, or a value sent as JSON); its exit code is always 0."""
    feed_stdin(monkeypatch, payload if isinstance(payload, bytes) else json.dumps(payload).encode("utf-8"))
    assert hooks.main([provider, event]) == 0
    return capsys.readouterr().out.strip()


def hook_json(monkeypatch, capsys, provider, event, payload):
    """The hook's parsed answer, or None when it says nothing."""
    out = hook_text(monkeypatch, capsys, provider, event, payload)
    return json.loads(out) if out else None

"""Hook daemon: serves Claude Code's http hooks from one long-running process (hooks.handle, hot-reloading, JEV
connection kept open). 127.0.0.1 only, token header on every POST, a failing handler answers 200 empty."""
import hmac
import importlib
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import __version__, core, platforms as P, secret
from .hotreload import HotReloader

HOST = "127.0.0.1"  # never another interface: the hooks carry prompts
DEFAULT_PORT = 47621
IDLE_EXIT_S = 7 * 24 * 3600  # Remote Control sessions live for days; SessionStart restarts it anyway
MAX_BODY = 16 * 1024 * 1024  # a pasted log must not cost the safety question
MAX_TRAILERS = 32        # chunked transfer trailer lines: a rogue client must not pin a worker thread forever
MAX_CONCURRENT = 128     # an open session keeps idle connections, each holds a slot; cap active request threads against local slowloris / connection floods
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "[::1]"})
TOKEN_HEADER = "X-Trirouter-Token"
PROVIDERS = P.PROVIDER_NAMES
EVENT_RE = re.compile(r"^[A-Za-z]{1,64}$")
_LOG_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
HEALTH_TIMEOUT_S = 0.2   # the SessionStart hook's check: a local answer takes a few milliseconds
LOG_MAX = 512 * 1024     # daemon.log is cut to its newer half beyond this
RELOAD_WAIT_S = 30.0     # a reload waits this long for the running requests; a stuck one must not freeze the daemon
RELOAD_CHECK_S = 0.5     # avoid stat()ing every package file on back-to-back hook calls


def state_file():
    return core.STATE_DIR / "state" / "daemon.json"


def log_file():
    return core.STATE_DIR / "logs" / "daemon.log"


def read_state():
    return P.read_json(state_file(), {}, kind=dict)


def _write_state(state):
    P.atomic_write(state_file(), json.dumps(state, indent=2) + "\n", mode=0o600)  # holds the token: owner-only


def token(create=True):
    """The shared secret between Claude's settings.json and the daemon: created once, kept across restarts.
    None when there is none yet and `create` is False."""
    state = read_state()
    tok = state.get("token")
    if isinstance(tok, str) and len(tok) >= 32:
        return tok
    if not create:
        return None
    state["token"] = secrets.token_urlsafe(32)
    _write_state(state)
    return state["token"]


def configured_port():
    """config.json daemon.port, else DEFAULT_PORT."""
    try:
        port = int((core.user_config().get("daemon") or {}).get("port") or DEFAULT_PORT)
    except (TypeError, ValueError, AttributeError):
        return DEFAULT_PORT
    return port if 0 < port < 65536 else DEFAULT_PORT


transport = core.hook_transport


def log(message):
    """One line in logs/daemon.log (never a prompt, never the token); bounded, never raises."""
    P.append_line(log_file(), f"{P.timestamp()} {message}", max_bytes=LOG_MAX)


def _safe_log_path(path, status):
    """Bounds and sanitizes a request path for daemon.log; unknown 404 paths collapse to <unknown>."""
    if status == 404:
        return "<unknown>"
    return _LOG_CTRL_RE.sub("", path or "")[:120]


class HookRunner:
    """Runs hooks.handle with the freshest code. A reload waits (up to RELOAD_WAIT_S) until no request is in flight,
    so one request never sees half-purged modules; requests run in parallel otherwise."""

    def __init__(self, keepalive=True):
        self.reloader = HotReloader("trirouter", P.PKG, "hooks", keep=("hotreload", "daemon"),
                                    min_interval_s=RELOAD_CHECK_S)
        self.keepalive = keepalive
        self.cond = threading.Condition()
        self.active = 0

    def _acquire(self):
        with self.cond:
            deadline = None
            while self.reloader.stale():
                if self.active:
                    if deadline is None:
                        deadline = time.monotonic() + RELOAD_WAIT_S
                    remaining = deadline - time.monotonic()
                    if remaining > 0 and self.cond.wait(remaining):
                        continue
                    if self.active:
                        log(f"reloading with {self.active} request(s) still running after {RELOAD_WAIT_S:.0f} s")
                hooks = self.reloader.current()  # raises only when the very first load fails
                if self.reloader.warning:
                    log(self.reloader.warning[:300])
                if self.keepalive:
                    hooks.core.KEEPALIVE = True  # a reload brings a fresh core module with the flag off
                threading.Thread(target=self.warm_model, daemon=True).start()  # a fresh distill has an empty cache
                break
            self.active += 1
            return self.reloader.module

    def _release(self):
        with self.cond:
            self.active -= 1
            self.cond.notify_all()

    def warm(self):
        """Loads the hook modules ahead of the first prompt (about 80 ms otherwise). Never raises."""
        try:
            self._acquire()
            self._release()
        except Exception as exc:  # noqa: BLE001 - the first request retries and answers empty if it fails again
            log(f"loading the hooks failed: {type(exc).__name__}: {str(exc)[:200]}")

    def warm_model(self):
        """Parses the distilled routing model (~0.1 s for 1.4 MB) off the request path; held like a request, so no
        reload purges the modules under it. Never raises."""
        try:
            self._acquire()
            try:
                importlib.import_module(f"{self.reloader.package}.distill").warm()
            finally:
                self._release()
        except Exception as exc:  # noqa: BLE001 - the first prompt then loads the model itself
            log(f"warming the routing model failed: {type(exc).__name__}: {str(exc)[:200]}")

    def run(self, provider, event, raw):
        hooks = self._acquire()
        try:
            return hooks.handle(provider, event, raw) or ""
        finally:
            self._release()


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = not P.IS_WINDOWS  # on Windows SO_REUSEADDR would let a second daemon share the port

    def __init__(self, port, secret, runner=None, idle_s=IDLE_EXIT_S):
        self.token = secret.encode("utf-8")
        self.runner = runner or HookRunner()
        self.idle_s = idle_s
        self.last_request = time.monotonic()
        self._slots = threading.BoundedSemaphore(MAX_CONCURRENT)
        super().__init__((HOST, port), Handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            log(f"refused a connection: {MAX_CONCURRENT} are open")
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()

    def server_bind(self):
        if P.IS_WINDOWS and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # HTTPServer.server_bind would also resolve the host's FQDN, which can take seconds on Windows
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = HOST, self.server_address[1]

    def handle_error(self, request, client_address):
        """socketserver prints a traceback to stderr; a client that drops its keep-alive connection is normal."""
        exc = sys.exc_info()[1]
        if not isinstance(exc, (ConnectionError, TimeoutError)):
            log(f"request error: {type(exc).__name__}: {str(exc)[:200]}")

    def stop_soon(self):
        """shutdown() waits for serve_forever to return: never call it on the serving thread itself."""
        threading.Thread(target=self.shutdown, daemon=True).start()

    def watch_idle(self):
        while True:
            time.sleep(max(0.05, min(60.0, self.idle_s / 4)))
            if time.monotonic() - self.last_request > self.idle_s:
                log(f"idle for {int(self.idle_s)} s: exiting")
                self.shutdown()
                return


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"  # keep-alive: Claude Code reuses the connection
    server_version = "trirouter"
    sys_version = ""
    timeout = 15  # an idle keep-alive connection is dropped after this

    def log_message(self, fmt, *args):  # the default writes every request to stderr
        pass

    def _send(self, status, body=b""):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if self.close_connection:
            self.send_header("Connection", "close")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _reject(self, status):
        self.close_connection = True  # the unread body must never be parsed as the next request
        self._send(status)
        self.wfile.flush()
        try:  # graceful half-close + small drain: avoids a Windows TCP RST hiding the 4xx response from the client
            self.connection.shutdown(socket.SHUT_WR)
            self.connection.settimeout(0.05)
            self.connection.recv(8192)
        except OSError:
            pass
        return status

    def _authorized(self):
        given = (self.headers.get(TOKEN_HEADER) or "").encode("utf-8")
        return hmac.compare_digest(given, self.server.token)

    def _read_chunked(self):
        chunks, total = [], 0
        while True:
            line = self.rfile.readline(1024)
            if not line or not line.endswith(b"\n"):
                raise ValueError("unexpected EOF in chunked size")
            size = int(line.split(b";", 1)[0].strip(), 16)
            if size < 0:
                raise ValueError("negative chunk size")
            if size == 0:
                for _ in range(MAX_TRAILERS):
                    trailer = self.rfile.readline(4096)
                    if not trailer:
                        raise ValueError("unexpected EOF in chunked trailers")
                    if trailer in (b"\r\n", b"\n"):
                        return b"".join(chunks)
                raise ValueError("too many chunked trailers")
            total += size
            if total > MAX_BODY:
                return None
            chunk = self.rfile.read(size)
            if len(chunk) != size:
                raise ValueError("truncated chunk")
            chunks.append(chunk)
            if self.rfile.readline(1024) not in (b"\r\n", b"\n"):
                raise ValueError("missing chunk CRLF")

    def _read_body(self):
        """The request body, or None when it is larger than MAX_BODY."""
        te_all = self.headers.get_all("Transfer-Encoding") or ()
        raw_len = self.headers.get("Content-Length")
        if te_all and raw_len is not None:
            raise ValueError("ambiguous framing")
        if len(te_all) > 1 or len(self.headers.get_all("Content-Length") or ()) > 1:
            raise ValueError("ambiguous framing")
        if te_all:
            if te_all[0].strip().lower() == "chunked":
                return self._read_chunked()
            raise ValueError("unsupported Transfer-Encoding")
        length = int(raw_len) if raw_len is not None else 0
        if length < 0:
            raise ValueError("negative Content-Length")
        if length > MAX_BODY:
            return None
        if not length:
            return b""
        data = self.rfile.read(length)
        if len(data) != length:
            raise ValueError("truncated body")
        return data

    def _loopback_host(self):
        host = (self.headers.get("Host") or "").strip().lower()
        if not host:
            return True
        if host.startswith("["):
            if "]" not in host:
                return False
            name = host.split("]", 1)[0] + "]"
        else:
            name = host.rsplit(":", 1)[0]
        return name in LOOPBACK_HOSTS

    def _has_browser_origin(self):
        return bool((self.headers.get("Origin") or "").strip())

    def do_GET(self):
        if not self._loopback_host() or self._has_browser_origin():
            return self._reject(403)
        if self.path.split("?", 1)[0] != "/health":
            return self._reject(404)
        self.server.last_request = time.monotonic()
        body = json.dumps({"ok": True, "service": "trirouter", "pid": os.getpid(), "port": self.server.server_port,
                           "version": __version__}).encode("utf-8")
        self._send(200, body)

    def do_POST(self):
        t0 = time.perf_counter()
        path = self.path.split("?", 1)[0]
        status = self._post(path)
        log(f"POST {_safe_log_path(path, status)} {status} {int((time.perf_counter() - t0) * 1000)}ms")

    def _post(self, path):
        if not self._loopback_host() or self._has_browser_origin():
            return self._reject(403)
        parts = path.strip("/").split("/")
        is_hook = len(parts) == 3 and parts[0] == "hook" and parts[1] in PROVIDERS and EVENT_RE.match(parts[2])
        if not is_hook and path != "/shutdown":
            return self._reject(404)
        if not self._authorized():
            return self._reject(403)
        self.server.last_request = time.monotonic()
        try:
            raw = self._read_body()
        except (ValueError, OSError):
            return self._reject(400)
        if raw is None:
            return self._reject(413)
        if path == "/shutdown":
            self.close_connection = True
            self._send(200, b'{"ok": true}')
            log("shutdown requested")
            self.server.stop_soon()
            return 200
        try:
            out = self.server.runner.run(parts[1], parts[2], raw)
        except Exception as exc:  # noqa: BLE001 - the host gets an empty answer, never a 500 or a traceback
            log(f"hook {parts[1]}/{parts[2]} failed: {type(exc).__name__}: {str(exc)[:200]}")
            out = ""
        self._send(200, out.encode("utf-8"))
        return 200


def make_server(port, secret=None, runner=None, idle_s=IDLE_EXIT_S):
    """A bound, not yet serving Server (port 0: an ephemeral port, see server.server_port)."""
    return Server(port, secret or token(create=True), runner=runner, idle_s=idle_s)


def serve(port=None, idle_s=IDLE_EXIT_S):
    """Runs the daemon in this process until it is stopped or idle; the exit code."""
    port = port or configured_port()
    try:
        server = make_server(port, idle_s=idle_s)
    except OSError as exc:
        if health(port, 1.0):
            return 0  # another trirouter daemon already serves this port
        log(f"cannot listen on {HOST}:{port}: {exc}")
        return 1
    state = read_state()
    state.update(pid=os.getpid(), port=server.server_port, started=P.timestamp(),
                 version=__version__)
    _write_state(state)
    log(f"started: pid {os.getpid()}, {HOST}:{server.server_port}, version {__version__}")
    for name in ("SIGTERM", "SIGBREAK", "SIGHUP"):
        if hasattr(signal, name):
            try:
                signal.signal(getattr(signal, name), lambda *_: server.stop_soon())
            except (ValueError, OSError):  # not the main thread, or not settable on this OS
                pass
    threading.Thread(target=server.watch_idle, daemon=True).start()
    threading.Thread(target=server.runner.warm, daemon=True).start()
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        state = read_state()
        if state.get("pid") == os.getpid():
            state["pid"] = None
            try:
                _write_state(state)
            except OSError:
                pass
        log(f"stopped: pid {os.getpid()}")
    return 0


def _request(method, port, path, timeout, headers=None):
    """(status, parsed JSON body or None); raises OSError when nothing answers."""
    import http.client
    conn = http.client.HTTPConnection(HOST, port, timeout=timeout)
    try:
        conn.request(method, path, body=b"" if method == "POST" else None, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
    except http.client.HTTPException as exc:
        raise OSError(str(exc)) from exc
    finally:
        conn.close()
    try:
        return resp.status, json.loads(data) if data else None
    except ValueError:
        return resp.status, None


def health(port=None, timeout=HEALTH_TIMEOUT_S):
    """The /health answer of a trirouter daemon on the port, or None."""
    try:
        status, body = _request("GET", port or configured_port(), "/health", timeout)
    except OSError:
        return None
    return body if status == 200 and isinstance(body, dict) and body.get("service") == "trirouter" else None


def daemon_argv(port=None):
    return [P.python_exe_windowless(), "-m", "trirouter.daemon"] + (["--port", str(port)] if port else [])


def start(wait=2.0, check=True):
    """Starts the daemon detached unless it already runs; True once it answers /health (within `wait` s).
    check=False skips the first probe (a second daemon on a taken port exits quietly)."""
    port = configured_port()
    if check and health(port):
        return True
    token(create=True)  # here, not in two racing daemons
    # it serves every session: what marks this one as nested or as the model check's must not reach it
    env = {k: v for k, v in os.environ.items() if k not in ("TRIROUTER_NESTED", "TRIROUTER_DISCOVERY_CHILD")}
    if not P.spawn_detached(daemon_argv(port), env=env, cwd=str(P.REPO)):
        return False
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        time.sleep(0.05)
        if health(port):
            return True
    return False


def stop(wait=3.0):
    """Stops the daemon on the configured port; True when none runs afterwards. Only a process that answered
    /health as trirouter is ever signalled (a stale pid may belong to another program by now)."""
    port = read_state().get("port") or configured_port()
    info = health(port, 0.5)
    if not info:
        return True
    tok = token(create=False) or ""
    try:
        _request("POST", port, "/shutdown", 1.0, {TOKEN_HEADER: tok})
    except OSError:
        pass
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if not health(port):
            return True
        time.sleep(0.1)
    pid = info.get("pid")
    recorded = read_state().get("pid")
    # Only signal a PID we ourselves recorded in state/daemon.json: a spoofed /health must never kill another process.
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 and pid != os.getpid() and pid == recorded:
        try:
            os.kill(pid, signal.SIGTERM)  # Windows: TerminateProcess
        except OSError:
            pass
        time.sleep(0.3)
    return not health(port)


def ensure_running():
    """Cheap check from the SessionStart hook: starts the daemon when it does not answer. Never raises."""
    try:
        # Windows needs about 2 s to refuse a closed loopback port, so a probe of a stopped daemon costs its whole
        # timeout: none when the daemon recorded a clean exit
        if read_state().get("pid") and health(configured_port()):
            return True
        return start(check=False)
    except Exception:  # noqa: BLE001 - called from a hook: never block or crash the host tool
        return False


def status():
    """{"transport", "running", "pid", "port", "latency_ms", "version", "started", "token"} for the CLI and doctor;
    "token" is "ok", "missing" or "mismatch" (Claude's settings.json carries another token than the daemon)."""
    port = configured_port()
    t0 = time.perf_counter()
    info = health(port, 0.5)
    latency = round((time.perf_counter() - t0) * 1000, 1)
    state = read_state()
    return {"transport": transport(), "running": bool(info), "pid": (info or {}).get("pid"), "port": port,
            "latency_ms": latency if info else None, "version": (info or {}).get("version"),
            "started": state.get("started") if info else None, "token": _token_check(state.get("token"))}


def _token_check(tok):
    """Do Claude's http hooks (if any) carry the daemon's token?"""
    try:
        from . import integrations
        sent = integrations.http_hook_tokens(integrations.load(P.PATHS["claude_settings"]))
    except Exception:  # noqa: BLE001 - a read-only report
        return "unknown"
    if not sent:
        return "missing" if transport() == "http" else "ok"
    return "ok" if tok and all(hmac.compare_digest(s.encode(), tok.encode()) for s in sent) else "mismatch"


def _switch(mode, apply, say):
    """Sets hooks.transport, re-registers Claude's hooks for it (dry run unless `apply`; a changed settings.json
    keeps its .bak) and starts or stops the daemon. The number of changes (made or due)."""
    from . import integrations
    cfg = core.user_config()
    changes = 0
    if transport(cfg) != mode:
        changes += 1
        say(("[DO]  " if apply else "[DRY] ") + f"config.json: hooks.transport = {mode}")
        if apply:
            cfg["hooks"] = {**(cfg.get("hooks") if isinstance(cfg.get("hooks"), dict) else {}), "transport": mode}
            secret.write_config(core.STATE_DIR / "config.json", cfg)
    else:
        say(f"[OK]  config.json: hooks.transport is {mode}")
    if mode == "http" and apply:
        token(create=True)
        ok = start()
        say(("[OK]  " if ok else "[!!]  ") + f"hook daemon: {'running' if ok else 'did not start'} on "
            f"{HOST}:{configured_port()}")
    settings = P.PATHS["claude_settings"]
    if integrations.has_router_hooks(settings):  # never adds Claude hooks to a setup that has none
        w = integrations.Writer(apply)
        integrations.claude_codex_hooks(settings, "claude", w, transport=mode)
        changes += w.changes
    else:
        say(f"[!!]  Claude Code has no trirouter hooks yet: run {P.command_hint('setup --yes')}")
    if mode == "command" and apply:
        say("[OK]  hook daemon: stopped" if stop() else "[!!]  hook daemon: still running")
    return changes


def enable(apply=False, say=print):
    """`daemon enable`: Claude's hooks go over http to the daemon (SessionStart stays a command hook)."""
    return _switch("http", apply, say)


def disable(apply=False, say=print):
    """`daemon disable`: back to command hooks; the daemon is stopped."""
    return _switch("command", apply, say)


def main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)
    port = None
    if "--port" in args:
        try:
            port = int(args[args.index("--port") + 1])
        except (IndexError, ValueError):
            print("Usage: python -m trirouter.daemon [--port N]", file=sys.stderr)
            return 2
    return serve(port)


if __name__ == "__main__":
    sys.exit(main())

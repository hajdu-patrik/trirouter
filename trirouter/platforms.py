"""OS abstraction: config locations, directory links, executables, tool detection. Windows uses directory junctions,
which need no admin rights or Developer Mode."""
import errno
import json
import os
import re
import sys
import threading
import time
from pathlib import Path

# shutil and subprocess are imported where they are used: a hook starts for every prompt and rarely needs them

PKG = Path(__file__).resolve().parent
REPO = PKG.parent
HOME = Path.home()
IS_WINDOWS = sys.platform.startswith("win")
IS_MAC = sys.platform == "darwin"
if IS_WINDOWS:
    # cmd.exe, CreateProcess and shutil.which try the current folder first: a cloned repo could plant a codex.cmd there
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
ENABLE_VT_OUTPUT = 0x0004  # Windows console mode flag: interpret ANSI escape sequences


def state_dir():
    """~/.trirouter, or TRIROUTER_HOME (tests point it at a scratch folder)."""
    return Path(os.environ.get("TRIROUTER_HOME") or HOME / ".trirouter")


STATE = state_dir()


def claude_desktop_config():
    if IS_WINDOWS:
        app_data = Path(os.environ.get("APPDATA", HOME / "AppData" / "Roaming"))
    elif IS_MAC:
        app_data = HOME / "Library" / "Application Support"
    else:
        app_data = Path(os.environ.get("XDG_CONFIG_HOME", HOME / ".config"))
    return app_data / "Claude" / "claude_desktop_config.json"


CLAUDE_HOME = HOME / ".claude"
CODEX_HOME = HOME / ".codex"
AGY_CONFIG = HOME / ".gemini" / "config"
KIMI_HOME = Path(os.environ.get("KIMI_CODE_HOME") or HOME / ".kimi-code")
PATHS = {
    "claude_settings": CLAUDE_HOME / "settings.json",
    "claude_skills": CLAUDE_HOME / "skills",
    "claude_agents": CLAUDE_HOME / "agents",
    "codex_hooks": CODEX_HOME / "hooks.json",
    "codex_config": CODEX_HOME / "config.toml",
    "codex_agents": CODEX_HOME / "agents",
    "codex_skills": HOME / ".agents" / "skills",
    "agy_hooks": AGY_CONFIG / "hooks.json",
    "agy_skills_json": AGY_CONFIG / "skills.json",
    "agy_mcp": AGY_CONFIG / "mcp_config.json",
    "agy_agents": AGY_CONFIG / "agents",
    "kimi_config": KIMI_HOME / "config.toml",
    "kimi_mcp": KIMI_HOME / "mcp.json",
}


def claude_agent_files(name, cwd=None):
    """Where Claude Code finds the custom agent `name`, the project's definition first, then the user's."""
    folders = ([Path(cwd) / ".claude" / "agents"] if cwd else []) + [PATHS["claude_agents"]]
    return [folder / f"{name}.md" for folder in folders]


def is_link(p):
    """Symlink or junction. Path.is_junction() needs Python 3.12+."""
    p = Path(p)
    try:
        if p.is_symlink():
            return True
        if hasattr(p, "is_junction"):
            return p.is_junction()
        return IS_WINDOWS and bool(os.lstat(p).st_file_attributes & 0x400)  # FILE_ATTRIBUTE_REPARSE_POINT
    except (OSError, AttributeError):
        return False


_CMD_META_RE = re.compile(r'[&|<>^%"!\r\n\x00]')  # cmd.exe metacharacters that mklink /J through cmd /c would interpret


def link_dir(link, target):
    link, target = Path(link), Path(target)
    if IS_WINDOWS and (_CMD_META_RE.search(str(link)) or _CMD_META_RE.search(str(target))):
        raise OSError(f"refusing unsafe junction path: {link} -> {target}")
    link.parent.mkdir(parents=True, exist_ok=True)
    if IS_WINDOWS:
        import subprocess
        r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], capture_output=True, text=True)
        if r.returncode:
            raise OSError((r.stderr or r.stdout).strip())
    else:
        os.symlink(target, link, target_is_directory=True)


def unlink_dir(link):
    """Removes the link only, never the target's contents."""
    link = Path(link)
    if IS_WINDOWS:
        os.rmdir(link)
    else:
        link.unlink()


def which(name):
    """shutil.which, but never a program in the current folder: Python before 3.12 looks there first on Windows."""
    import shutil
    found = shutil.which(name)
    if not found or os.path.isabs(found):
        return found
    extensions = os.environ.get("PATHEXT", ".EXE;.CMD;.BAT").split(";") if IS_WINDOWS else [""]
    paths = (os.path.join(folder, name + ext) for folder in os.environ.get("PATH", "").split(os.pathsep)
             if os.path.isabs(folder) for ext in extensions)
    return next((p for p in paths if os.path.isfile(p) and os.access(p, os.X_OK)), None)


def find_exe(name):
    """PATH first, then default install locations: a fresh install is often not on PATH yet."""
    found = which(name)
    if found:
        return found
    candidates = []
    if name == "agy":
        candidates = [HOME / ".local" / "bin" / "agy", HOME / ".agy" / "bin" / "agy"]
        if IS_WINDOWS and os.environ.get("LOCALAPPDATA"):
            candidates.insert(0, Path(os.environ["LOCALAPPDATA"]) / "agy" / "bin" / "agy.exe")
    elif name == "skillspector":  # `uv tool install` default bin folder
        candidates = [HOME / ".local" / "bin" / ("skillspector.exe" if IS_WINDOWS else "skillspector")]
    elif name == "claude":
        candidates = [HOME / ".local" / "bin" / ("claude.exe" if IS_WINDOWS else "claude"), CLAUDE_HOME / "local" / "claude"]
    for c in candidates:
        if Path(c).is_file():
            return str(c)
    return None


def short_path(p):
    """Windows 8.3 form, which needs no quotes: Antigravity's `cmd /c` mangles quoted paths."""
    p = str(p)
    if not IS_WINDOWS or " " not in p:
        return p
    try:
        import ctypes
        buf = ctypes.create_unicode_buffer(1024)
        if ctypes.windll.kernel32.GetShortPathNameW(p, buf, 1024):
            return buf.value
    except (OSError, AttributeError):
        pass
    return p


def is_terminal(stream):
    """On Windows isatty() is also True for the NUL device, where waiting for input hangs forever."""
    try:
        if stream is None or not stream.isatty():
            return False
        if not IS_WINDOWS:
            return True
        import ctypes
        import msvcrt
        mode = ctypes.c_ulong()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(stream.fileno()), ctypes.byref(mode)))
    except (OSError, ValueError, AttributeError):
        return False


def enable_ansi(stream):
    """True when the terminal `stream` shows ANSI colors; a Windows console has to be switched to them first."""
    if not IS_WINDOWS:
        return True
    try:
        import ctypes
        import msvcrt
        kernel = ctypes.windll.kernel32
        handle = msvcrt.get_osfhandle(stream.fileno())
        mode = ctypes.c_ulong()
        return bool(kernel.GetConsoleMode(handle, ctypes.byref(mode))
                    and kernel.SetConsoleMode(handle, mode.value | ENABLE_VT_OUTPUT))
    except (OSError, ValueError, AttributeError):
        return False


def python_exe():
    """The base interpreter inside a virtualenv: the venv may be deleted later."""
    exe = sys.executable or ("python" if IS_WINDOWS else "python3")
    if sys.prefix != getattr(sys, "base_prefix", sys.prefix):
        exe = getattr(sys, "_base_executable", exe) or exe
    return exe


def app_running(name):
    if IS_WINDOWS:
        code, out = run(["tasklist", "/FI", f"IMAGENAME eq {name}.exe", "/FO", "CSV", "/NH"])
        return code == 0 and f'"{name.lower()}.exe"' in out.lower()
    return run(["pgrep", "-x", name])[0] == 0


def python_exe_windowless():
    """pythonw.exe on Windows: a host without a console would open a terminal window for python.exe."""
    exe = python_exe()
    if IS_WINDOWS:
        w = Path(exe).with_name("pythonw.exe")
        if Path(exe).name.lower() == "python.exe" and w.is_file():
            return str(w)
    return exe


def shell_arg(p, bash=False):
    """Short path on Windows (see short_path), quoted only for Git Bash and when it would trip over it (O'Brien): a host
    that runs hooks through cmd.exe mangles the quotes. Shell-quoted on POSIX."""
    import shlex
    if IS_WINDOWS:
        path = short_path(p).replace("\\", "/")
        return f'"{path}"' if bash and re.search(r"[ '&();]", path) else path
    return shlex.quote(str(p))


def _utf16_units(text):
    raw = text.encode("utf-16-le", "surrogatepass")
    return [raw[i:i + 2] for i in range(0, len(raw), 2)]


def ps_quote(value):
    """PowerShell single-quoted literal in plain ASCII, everything else as [char]0x....: a smart quote would end the string,
    and Windows PowerShell reads a script without a BOM in the ANSI code page."""
    text = str(value).replace("\x00", "")
    pieces = [p for p in re.split(r"([^\x00-\x7f])", text) if p]
    parts = ["'" + p.replace("'", "''") + "'" if p.isascii() else
             " + ".join(f"[char]0x{int.from_bytes(unit, 'little'):04x}" for unit in _utf16_units(p)) for p in pieces]
    if parts and parts[0].startswith("[char]"):
        parts.insert(0, "''")
    return "(" + " + ".join(parts) + ")" if len(parts) > 1 else "".join(parts) or "''"


def python_cmd(bash=False):
    return shell_arg(python_exe(), bash)


TIMESTAMP = "%Y-%m-%dT%H:%M:%S"  # local time in every log and state file; sorts as text


def timestamp(at=None):
    return time.strftime(TIMESTAMP, time.localtime(at))


def env_number(var, default, cast=float):
    """The environment variable as a number, or `default` when it is unset or not one: a typo in a setting must
    never stop a hook at import."""
    try:
        return cast(os.environ.get(var, default))
    except (TypeError, ValueError):
        return cast(default)


def ensure_dir(path):
    """Creates the folder and its missing parents owner-only (0o700): the state, log and shim folders hold prompts,
    tokens and session data. Existing folders keep their mode."""
    path = Path(path)
    missing = []
    while not path.exists() and path != path.parent:
        missing.append(path)
        path = path.parent
    for folder in reversed(missing):
        folder.mkdir(mode=0o700, exist_ok=True)


def read_json(path, default=None, encoding="utf-8", kind=None):
    """The JSON value in `path`, or `default` when the file is missing, unreadable or not JSON, or (with `kind`, e.g.
    dict) holds another type. Never raises."""
    try:
        data = json.loads(Path(path).read_text(encoding=encoding))
    except (OSError, ValueError):
        return default
    return data if kind is None or isinstance(data, kind) else default


def line_end(path):
    """The line end a rewritten text file keeps; None, this system's own, for a new one or a single line without any."""
    try:
        raw = Path(path).read_bytes()
    except OSError:
        return None
    return "\r\n" if b"\r\n" in raw else "\n" if b"\n" in raw else None


def toml_error(text):
    """Why `text` is not valid TOML, or None (always None on Python 3.10, which has no parser)."""
    try:
        import tomllib
        tomllib.loads(text)
    except ImportError:
        return None
    except ValueError as exc:
        return str(exc)
    return None


def encodable(text):
    """False for a string with half a surrogate pair, which UTF-8 cannot hold."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def read_config(path=None):
    """The user's config.json (the state folder's, or `path`) as a dict: {} when it is missing, broken or not an
    object. A UTF-8 BOM (an editor may add one) is accepted. Never raises."""
    return read_json(path or state_dir() / "config.json", {}, encoding="utf-8-sig", kind=dict)


def _replace_with_retry(tmp, path):
    """os.replace with brief retries on Windows, where concurrent replacements of one target raise PermissionError."""
    for attempt in range(6 if IS_WINDOWS else 1):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if not IS_WINDOWS or attempt == 5:
                raise
            time.sleep(0.005 * (attempt + 1))


def file_identity(path):
    """Which version of which file `path` is, without opening it, or None: a virus scanner makes the first read of a new
    file take ~10 ms."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    return st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns


def atomic_write(path, text, mode=None, newline=None, encoding="utf-8", durable=True):
    """Writes `text` (str or bytes) through a temporary file and os.replace: never half-written; a symlink is written
    through. durable=False skips the fsync (a power cut may lose it). Returns the new file's file_identity()."""
    path = Path(path)
    if path.is_symlink():
        path = Path(os.path.realpath(path))
    ensure_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{os.urandom(4).hex()}.tmp")
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0),
                     0o600 if mode is None else mode)
        raw = isinstance(text, bytes)
        with os.fdopen(fd, "wb" if raw else "w", **({} if raw else {"encoding": encoding, "newline": newline})) as f:
            f.write(text)
            if durable:
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError:
                    pass
        if mode is not None and not IS_WINDOWS:
            os.chmod(tmp, mode)  # os.open's mode is subject to the umask
        elif mode is None:
            _copy_mode(path, tmp)
        identity = file_identity(tmp)  # before the swap: afterwards the name may already be another writer's file
        _replace_with_retry(tmp, path)
        return identity
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_backed_up(path, text, newline=None):
    """atomic_write that keeps the original as <name>.bak the first time an existing file is overwritten."""
    path = Path(path)
    bak = path.with_name(path.name + ".bak")
    if path.exists() and not bak.exists():
        src_mode = (path.stat().st_mode & 0o7777) if not IS_WINDOWS else None
        atomic_write(bak, path.read_bytes(), mode=src_mode)
    atomic_write(path, text, newline=newline)


APPEND_LOCK_WAIT_S = 2.0
# Windows locks a byte range, and another handle cannot even read a locked byte: the lock sits far past the end of
# any log, so a reader (doctor, the tests) never meets it.
_LOCK_OFFSET = 1 << 40
# Held by someone else; any other error means this file system has no locks, and waiting would not change that.
_LOCK_BUSY = (errno.EAGAIN, errno.EWOULDBLOCK, errno.EACCES, errno.EDEADLK)
_NO_LOCKS = (errno.ENOLCK, errno.ENOTSUP, errno.EOPNOTSUPP, errno.ENOSYS)  # some network homes


def lock_file(f, deadline):
    """An exclusive OS lock on the open file (Windows msvcrt.locking on one far byte, POSIX fcntl.flock); True when
    held, or when the file system has no locks: the state is kept, unprotected, rather than lost. Polls without blocking until `deadline`: a hook must never hang on a lock."""
    while True:
        try:
            if IS_WINDOWS:
                import msvcrt
                f.seek(_LOCK_OFFSET)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno not in _LOCK_BUSY or time.monotonic() >= deadline:
                return exc.errno in _NO_LOCKS
            time.sleep(0.005)


def unlock_file(f):
    try:
        if IS_WINDOWS:
            import msvcrt
            f.seek(_LOCK_OFFSET)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
    except OSError:
        pass


# POSIX O_APPEND puts each write at the end atomically. The Windows CRT seeks to the end and then writes: two writers
# without the lock land on the same offset and overwrite each other, so there a line that gets no lock is dropped.
UNLOCKED_APPEND_IS_ATOMIC = not IS_WINDOWS


_APPENDED = {}  # path -> file_identity after this process's last append: such a file ends with a whole line


def append_line(path, text, max_bytes=None):
    """Appends `text` + newline as one write under an exclusive OS lock; `max_bytes` cuts the file to its newer half. A lock
    held past APPEND_LOCK_WAIT_S: written unlocked on POSIX, dropped on Windows (False)."""
    try:
        path = Path(path)
        line = (text.rstrip("\n") + "\n").encode("utf-8", "replace")
        ours = file_identity(path)
        # opened for writing only when nothing has to be read back: a virus scanner makes the other open take ~10 ms
        write_only = ours is not None and ours == _APPENDED.get(str(path)) and not (max_bytes and ours[2] + len(line) > max_bytes)
        ensure_dir(path.parent)
        fd = os.open(path, (os.O_WRONLY if write_only else os.O_RDWR) | os.O_APPEND | os.O_CREAT | getattr(os, "O_BINARY", 0), 0o600)
        with os.fdopen(fd, "wb" if write_only else "r+b", buffering=0) as f:
            locked = lock_file(f, time.monotonic() + APPEND_LOCK_WAIT_S)
            if not (locked or UNLOCKED_APPEND_IS_ATOMIC):
                return False
            try:
                f.write(line if not locked or write_only or _ends_with_newline(f) else b"\n" + line)
                if locked and not write_only and max_bytes and os.fstat(fd).st_size > max_bytes:
                    _keep_newer_half(f, max_bytes)
            finally:
                if locked:
                    unlock_file(f)
        _APPENDED[str(path)] = file_identity(path)
        return True
    except Exception:  # noqa: BLE001 - logging must never break the caller (a hook)
        return False


def _ends_with_newline(f):
    """True for an empty file or a complete last line: a line a crash cut off must not swallow the next one."""
    size = os.fstat(f.fileno()).st_size
    if not size:
        return True
    f.seek(size - 1)
    return f.read(1) == b"\n"


def _keep_newer_half(f, max_bytes):
    f.seek(0)
    tail = f.read()[-max_bytes // 2:]
    f.truncate(0)
    f.write(tail[tail.find(b"\n") + 1:])  # O_APPEND: lands at the new end, offset 0


_UMASK = None
_UMASK_LOCK = threading.Lock()


def _process_umask():
    """Current process umask without racing parallel threads: reads /proc/self/status on Linux, else caches once."""
    try:
        for line in Path("/proc/self/status").read_text(encoding="ascii").splitlines():
            if line.startswith("Umask:"):
                return int(line.split(":", 1)[1].strip(), 8)
    except (OSError, ValueError):
        pass
    global _UMASK
    with _UMASK_LOCK:
        if _UMASK is None:
            _UMASK = os.umask(0o022)
            os.umask(_UMASK)
        return _UMASK


def _copy_mode(path, tmp):
    """A file that is rewritten keeps its permissions; a new one gets the usual 0o666 & ~umask."""
    try:
        if path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o7777)
        elif not IS_WINDOWS:
            os.chmod(tmp, 0o666 & ~_process_umask())
    except OSError:
        pass


# Windows: set by a background process that has no console (spawn_detached), so the console programs it runs
# (codex.cmd, agy.exe, ...) do not each open a visible console window.
NO_WINDOW = False
_CREATE_NO_WINDOW = 0x08000000
_DETACHED_PROCESS, _NEW_GROUP, _BREAKAWAY = 0x00000008, 0x00000200, 0x01000000

WORKERS = max(1, min(8, (os.cpu_count() or 2) // 2))  # CPU-bound processes run side by side (skill scans, test files)

_CHILDREN = set()  # running children started by run() / call(): killed when the command is interrupted
_CHILDREN_LOCK = threading.Lock()


def kill_tree(proc):
    """Ends `proc` and everything it started (codex.cmd -> cmd.exe -> node, ...); never raises."""
    import subprocess
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=20, creationflags=_CREATE_NO_WINDOW)
        else:
            import signal
            try:
                os.killpg(proc.pid, signal.SIGKILL)  # run() starts children in their own session/group
            except (ProcessLookupError, PermissionError):
                pass
        proc.kill()
    except (OSError, subprocess.SubprocessError, ValueError):
        pass


def kill_children():
    """Kills every child started through run() / call() that is still running."""
    with _CHILDREN_LOCK:
        procs = list(_CHILDREN)
    for proc in procs:
        if proc.poll() is None:
            kill_tree(proc)


def _popen(argv, **kw):
    import subprocess
    extra = {"creationflags": _CREATE_NO_WINDOW} if IS_WINDOWS and NO_WINDOW else {}
    if not IS_WINDOWS:
        extra["start_new_session"] = True  # one group per child, so it can be ended as a whole
    proc = subprocess.Popen(argv, **kw, **extra)
    with _CHILDREN_LOCK:
        _CHILDREN.add(proc)
    return proc


def _forget(proc):
    with _CHILDREN_LOCK:
        _CHILDREN.discard(proc)


def run(argv, timeout=30, env=None, cwd=None):
    """(returncode, combined output); never raises except for KeyboardInterrupt, which first ends the child's process
    tree. The wait polls in short sleeps: unlike a lock wait, a sleep is interrupted by Ctrl+C on Windows too."""
    import subprocess
    try:
        proc = _popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True,
                      encoding="utf-8", errors="replace", env=env, cwd=cwd)
    except (OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    box = {}

    def collect():
        try:
            box["out"] = proc.communicate()
        except Exception as exc:  # noqa: BLE001 - reported below
            box["err"] = exc

    reader = threading.Thread(target=collect, daemon=True)
    reader.start()
    deadline = time.monotonic() + timeout if timeout else None
    try:
        while reader.is_alive():
            if deadline is not None and time.monotonic() > deadline:
                kill_tree(proc)
                reader.join(5)
                return None, f"TimeoutExpired: Command '{argv}' timed out after {timeout} seconds"
            time.sleep(0.05)
    except BaseException:
        kill_tree(proc)
        raise
    finally:
        _forget(proc)
    if "err" in box:
        return None, f"{type(box['err']).__name__}: {box['err']}"
    out, err = box["out"]
    return proc.returncode, ((out or "") + (err or "")).strip()


def call(argv):
    """Runs argv with the console's stdin/stdout/stderr and returns its exit code (None when it cannot start). Ctrl+C
    ends the child and its tree."""
    try:
        proc = _popen(argv)
    except (OSError, ValueError):
        return None
    try:
        while proc.poll() is None:
            time.sleep(0.05)
        return proc.returncode
    except BaseException:
        kill_tree(proc)
        raise
    finally:
        _forget(proc)


def spawn_detached(argv, env=None, cwd=None):
    """Starts argv fully detached: no console window, no inherited stdio (a hook's host waits for its pipes to close),
    own process group, on Windows out of the host's job object when allowed. True when started; never raises."""
    import subprocess
    common = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, close_fds=True,
                  env=env, cwd=cwd)
    try:
        if not IS_WINDOWS:
            subprocess.Popen(argv, start_new_session=True, **common)
            return True
        flags = _DETACHED_PROCESS | _NEW_GROUP | _CREATE_NO_WINDOW
        for extra in (_BREAKAWAY, 0):  # breaking away is refused inside a job that forbids it
            try:
                subprocess.Popen(argv, creationflags=flags | extra, **common)
                return True
            except OSError:
                if not extra:
                    raise
    except (OSError, ValueError):
        return False
    return False


PROVIDERS = {
    "claude": {"label": "Claude Code", "exe": "claude",
               "install": "https://code.claude.com/docs/en/quickstart",
               "login": "claude  (then run /login inside it)"},
    "codex": {"label": "OpenAI Codex CLI", "exe": "codex",
              "install": "npm install -g @openai/codex   (or https://developers.openai.com/codex)",
              "login": "codex login"},
    "antigravity": {"label": "Google Antigravity CLI", "exe": "agy",
                    "install": "https://antigravity.google/docs/cli/install/",
                    "login": "agy  (sign in with Google in the browser window that opens)"},
    "kimi": {"label": "Kimi Code CLI", "exe": "kimi",
             "install": "npm install -g @moonshot-ai/kimi-code",
             "login": "kimi login"},
}
PROVIDER_NAMES = tuple(PROVIDERS)


def detect_one(provider, deep=True):
    """{provider, label, installed, version, logged_in}; logged_in is None when unknown."""
    spec = PROVIDERS[provider]
    exe = find_exe(spec["exe"])
    info = {"provider": provider, "label": spec["label"], "installed": bool(exe), "version": None, "logged_in": None}
    if not exe:
        return info
    _, out = run([exe, "--version"], timeout=30)
    info["version"] = (out.splitlines() or [""])[0][:80]
    if provider == "claude":
        _, out = run([exe, "auth", "status"], timeout=30)
        try:
            info["logged_in"] = bool(json.loads(out[out.index("{"):]).get("loggedIn"))
        except (ValueError, AttributeError):
            pass
    elif provider == "codex":
        code, out = run([exe, "login", "status"], timeout=30)
        info["logged_in"] = code == 0 and "logged in" in out.lower() and "not logged in" not in out.lower()
    elif provider == "antigravity" and deep:
        code, out = run([exe, "models"], timeout=120)
        low = out.lower()
        if "not logged in" in low or "sign in" in low:
            info["logged_in"] = False
        elif re.search(r"^\S+\s+\S", out, re.M) and code == 0:
            info["logged_in"] = True
    return info


def detect(deep=True):
    return {p: detect_one(p, deep) for p in PROVIDERS}


def hostname():
    import socket
    return socket.gethostname()


LAUNCHER_PY = "trirouter.py" if IS_WINDOWS else "trirouter"  # the Python launcher integrations.install_launcher writes
LAUNCHER_CMD = "trirouter.cmd"                                 # Windows: runs it with python.exe


def launcher_path():
    """The `trirouter` launcher the installer writes."""
    return STATE / "bin" / (LAUNCHER_CMD if IS_WINDOWS else LAUNCHER_PY)


def command_hint(args=""):
    """How to spell a command in a hint: `trirouter ...` once the launcher exists, else `python install.py ...`."""
    prog = "trirouter" if os.environ.get("TRIROUTER_PROG") == "trirouter" or launcher_path().exists() else "python install.py"
    return f"{prog} {args}".strip()

"""Reloads a package's modules in place when its .py or config .json files change on disk."""
import importlib
import os
import sys
import time
from pathlib import Path


def _disabled():
    return os.environ.get("TRIROUTER_HOTRELOAD", "").strip().lower() in ("0", "off", "false", "no")


class HotReloader:
    """Mtime-scans the package and re-imports `target` fresh after a change; a failed reload keeps the old code."""

    def __init__(self, package, root, target, keep=(), min_interval_s=0.0):
        self.package, self.root, self.target = package, Path(root), target
        self.keep = {f"{package}.{name}" for name in keep}
        self.min_interval_s = min_interval_s
        self.module = None
        self.warning = ""
        self._seen = {}
        self._checked_at = 0.0

    def _signature(self):
        """{file: (mtime, size)} from one folder listing each: this runs on every MCP call. A link counts only when it
        stays inside the package."""
        sig = {}
        for folder, suffix in ((self.root, ".py"), (self.root / "config", ".json")):
            try:
                with os.scandir(folder) as entries:
                    files = [e for e in entries if e.name.endswith(suffix)]
            except OSError:
                continue
            for entry in files:
                try:
                    if entry.is_symlink() and not Path(entry.path).resolve().is_relative_to(self.root.resolve()):
                        continue
                    st = entry.stat()
                except (OSError, RuntimeError):
                    continue
                sig[entry.path] = (st.st_mtime_ns, st.st_size)
        return sig

    def _purge(self):
        prefix = self.package + "."
        stale = {n: m for n, m in sys.modules.items() if (n == self.package or n.startswith(prefix)) and n not in self.keep}
        for name in stale:
            del sys.modules[name]
        return stale

    def stale(self):
        """True when the next current() call would (re)load: nothing loaded yet, or a file changed."""
        if self.module is None:
            return True
        if _disabled():
            return False
        now = time.monotonic()
        if self.min_interval_s and now - self._checked_at < self.min_interval_s:
            return False
        self._checked_at = now
        return self._signature() != self._seen

    def current(self):
        """The target module, reloaded first if a source or config file changed since the last load."""
        if self.module is not None and _disabled():
            return self.module
        sig = self._signature()
        if self.module is not None and sig == self._seen:
            return self.module
        first = self.module is None
        old = None if first else self._purge()
        try:
            module = importlib.import_module(f"{self.package}.{self.target}")
        except Exception as exc:  # noqa: BLE001 - e.g. a syntax error mid-edit; keep serving the old code
            if old is not None:
                self._purge()
                sys.modules.update(old)
            self._seen = sig
            self.warning = f"trirouter reload failed, still on the previous code ({type(exc).__name__}: {exc})"
            if first:
                raise
            return self.module
        self.module, self._seen, self.warning = module, sig, ""
        self._checked_at = time.monotonic()
        return module

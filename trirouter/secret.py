"""Protected storage for the API keys in config.json (named `secret`, not `secrets`: stdlib): a plain string (macOS /
Linux, file mode 0600) or {"dpapi": "<base64>"} on Windows; `reveal` never raises."""
import base64
import json
import os
import re
import sys
from pathlib import Path

from . import platforms as P

KEY_FIELDS = ("openrouter_api_key", "typesafe_api_key")
IS_WINDOWS = P.IS_WINDOWS
DPAPI = "dpapi"

PLAIN, PROTECTED, UNREADABLE, NONE = "plaintext", "protected", "unreadable", "none"

_ASSIGN = r"\b\\?[\"']?\s*(?::=|=>|[=:])\s*\\?"  # after a label, which JSON quotes: `"token": `, `token=`
# Each pattern keeps its `keep` group (a label, "Bearer", the URL user) and masks the `secret` after it: PEM private
# keys, labeled passwords/tokens, bearer/basic auth, URL passwords, and vendor tokens by shape.
_SECRET_RES = (
    re.compile(r"(?P<keep>-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----)(?P<secret>[\s\S]*?(?:-----END [A-Z0-9 ]*PRIVATE KEY-----|$))"),
    re.compile(r"(?P<keep>(?<![A-Za-z0-9])(?:(?:pg|db)?password|(?<=_)pass|passwd|passphrase|pwd|jelsz(?:[o\u00f3]|av)\w{0,8}|api[_-]?key"
               r"|secret[_-]?key|access[_-]?key|(?:auth|api|access|refresh|github)[_-]?token|client[_-]?secret"
               r"|private[_-]?key|(?:webhook|jwt|session)[_-]?secret|x-trirouter-token)" + _ASSIGN +
               r"(?P<quote>[\"'])?)(?P<secret>(?(quote)(?:(?!(?P=quote))[^\n]){4,}|[^\s\"']{4,}))", re.I),
    # a bare "token" or "secret" is an everyday word: only a longer value with a digit in it counts
    re.compile(r"(?P<keep>(?<![A-Za-z0-9])(?:token|secret)" + _ASSIGN + r"[\"']?)"
               r"(?P<secret>(?=[^\s\"']{0,100}\d)[^\s\"']{8,})", re.I),
    re.compile(r"(?P<keep>\b(?:bearer|basic)\s+)(?P<secret>[\w.~+/=-]{8,})", re.I),
    re.compile(r"(?P<keep>://[^\s/:@]*:)(?P<secret>[^\s/@]+)(?=@)"),
    # a JWT, also right after other characters (%3D, \n): the lookahead rejects a block without dots once, not from every eyJ
    re.compile(r"(?P<keep>(?<![\w-])(?=[\w-]+\.[\w-]{10,}\.[\w-]{10})[\w-]*?)(?P<secret>eyJ[\w-]{10,}\.[\w-]{10,}\.[\w-]{10,})"),
    re.compile(r"(?P<keep>)(?P<secret>sk-[A-Za-z0-9_-]{16,}|sk_(?:live|test)_[A-Za-z0-9]{16,}|rk_(?:live|test)_[A-Za-z0-9]{16,}"
               r"|gh[pousr]_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}|xox[a-z]-[\w-]{10,}|xapp-[\w-]{10,}"
               r"|\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bglpat-[A-Za-z0-9_-]{16,}|\bhf_[A-Za-z0-9]{20,}"
               r"|\bsbp_[A-Za-z0-9]{20,}|\bnpm_[A-Za-z0-9]{20,}|\bya29\.[A-Za-z0-9._-]{20,}"
               r"|\b\d/0A[\w-]{20,})"),
)
# Linear-time scan for generic long mixed-alphanumeric tokens (no lookahead backtracking on hyphenated logs).
_LONG_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_+=-])[\w+=-]{32,}(?![A-Za-z0-9_+=-])")


def _redact_long_token(match):
    tok = match.group(0)
    return "[redacted]" if any(c.isdigit() for c in tok) and any(c.isalpha() for c in tok) else tok


def redact(text):
    """Masks the secrets a prompt may carry before the text is logged or sent to JEV."""
    for pattern in _SECRET_RES:
        text = pattern.sub(lambda m: m.group("keep") + "[redacted]", text)
    return _LONG_TOKEN_RE.sub(_redact_long_token, text)


HEAD_MARGIN = 8000  # longer than a private key


def redact_head(text, n):
    """The first n characters of redact(text) without reading a pasted log of megabytes; what is cut off is a whole
    word, so half a secret is never left."""
    if len(text) > n + HEAD_MARGIN:
        text = text[:n + HEAD_MARGIN].rsplit(None, 1)[0]
    return redact(text)[:n]


def _dpapi(encrypt, data):
    """CryptProtectData / CryptUnprotectData for the current user; bytes in, bytes out. Raises OSError."""
    import ctypes
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    kernel32.LocalFree.restype = ctypes.c_void_p
    fn = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    fn.restype = wintypes.BOOL
    fn.argtypes = ([Blob, wintypes.LPCWSTR, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                    ctypes.POINTER(Blob)] if encrypt else
                   [Blob, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, wintypes.DWORD,
                    ctypes.POINTER(Blob)])
    buf = ctypes.create_string_buffer(data, len(data))
    src = Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    out = Blob()
    CRYPTPROTECT_UI_FORBIDDEN = 0x1  # a hook has no one to ask
    ok = (fn(src, "trirouter", None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)) if encrypt else
          fn(src, None, None, None, None, CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(out)))
    if not ok:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def protection_available():
    """True where a key can be encrypted (Windows DPAPI); elsewhere the file mode is the protection."""
    return IS_WINDOWS


def protect(value):
    """The form to store: {"dpapi": ...} on Windows, the string itself elsewhere (and when encryption fails -
    a key that cannot be stored encrypted is still better stored than lost)."""
    if not isinstance(value, str) or not value or not IS_WINDOWS:
        return value
    try:
        return {DPAPI: base64.b64encode(_dpapi(True, value.encode("utf-8"))).decode("ascii")}
    except (OSError, ValueError, ImportError, AttributeError) as exc:
        print(f"[WARN] trirouter: DPAPI encryption failed ({type(exc).__name__}); storing key as plaintext", file=sys.stderr)
        return value


def reveal(stored):
    """The key as a string, or "" when there is none or it cannot be decrypted here. Never raises."""
    try:
        if isinstance(stored, str):
            return stored
        if isinstance(stored, dict) and isinstance(stored.get(DPAPI), str) and IS_WINDOWS:
            return _dpapi(False, base64.b64decode(stored[DPAPI], validate=True)).decode("utf-8")
    except Exception:  # noqa: BLE001 - a foreign or damaged blob is simply no key
        pass
    return ""


def status(stored):
    """NONE (not set), PLAIN, PROTECTED (readable here) or UNREADABLE (set, but not readable on this account)."""
    if not stored:
        return NONE
    if isinstance(stored, str):
        return PLAIN
    return PROTECTED if reveal(stored) else UNREADABLE


def plaintext_fields(cfg):
    """The key fields of a config dict that hold a plain string."""
    return [k for k in KEY_FIELDS if isinstance(cfg, dict) and isinstance(cfg.get(k), str) and cfg[k]]


def write_config(path, cfg):
    """config.json: keys protected where the system can, atomic and owner-only from the start. A file that is not a
    JSON object (whose settings the caller could not read) is first kept as config.json.corrupt."""
    path = Path(path)
    if path.exists() and P.read_json(path, encoding="utf-8-sig", kind=dict) is None:
        keep = path.with_name(path.name + ".corrupt")
        try:
            P.atomic_write(keep, path.read_bytes(), mode=0o600)
            print(f"[!!]  {path} was not valid JSON: its old content is kept in {keep.name}", file=sys.stderr)
        except OSError:
            pass
    P.atomic_write(path, json.dumps(protect_config(cfg), indent=2), mode=0o600)


def protect_config(cfg):
    """A copy of `cfg` with every plaintext key protected (unchanged when nothing can or needs to be)."""
    out = dict(cfg)
    for k in plaintext_fields(cfg):
        out[k] = protect(cfg[k])
    return out


def scrub_config(cfg):
    """A copy of `cfg` without its plaintext keys, for backups. A protected blob may stay: it is useless
    on any other account."""
    return {k: v for k, v in cfg.items() if k not in plaintext_fields(cfg)}


_SDDL_WORLD_TRUSTEES = frozenset({"WD", "AU", "S-1-1-0", "S-1-5-11"})
_SDDL_READ_RIGHTS = frozenset({"FA", "FR", "GA", "GR", "RD", "RC"})
_SDDL_READ_MASK = 0x1 | 0x20000 | 0x10000000 | 0x80000000
_SDDL_DACL_RE = re.compile(r"D:[^:()]*((?:\([^)]*\)\s*)*)")
_SDDL_ACE_RE = re.compile(r"\(([^)]*)\)")


def _sddl_grants_read(rights):
    rights = rights.strip().upper()
    if not rights:
        return False
    if rights.startswith("0X"):
        try:
            return bool(int(rights, 16) & _SDDL_READ_MASK)
        except ValueError:
            return False
    tokens = {rights[i:i + 2] for i in range(0, len(rights) - 1, 2)}
    return bool(tokens & _SDDL_READ_RIGHTS)


def _sddl_is_private(sddl):
    """True when the SDDL DACL grants neither Everyone (WD) nor Authenticated Users (AU) read access."""
    if not isinstance(sddl, str):
        return True
    dacl = _SDDL_DACL_RE.search(sddl)
    if not dacl:
        return True
    for ace in _SDDL_ACE_RE.findall(dacl.group(1)):
        parts = ace.split(";")
        if (len(parts) >= 6 and parts[0].strip().upper() == "A"
                and parts[5].strip().upper() in _SDDL_WORLD_TRUSTEES
                and _sddl_grants_read(parts[2])):
            return False
    return True


def _win_sddl(path):
    """Windows DACL as an SDDL string (language-independent), or None on missing file / API error."""
    if not os.path.exists(path):
        return None
    try:
        import ctypes
        from ctypes import wintypes

        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.LocalFree.argtypes = [ctypes.c_void_p]
        kernel32.LocalFree.restype = ctypes.c_void_p

        advapi32.GetNamedSecurityInfoW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD

        advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
            ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.DWORD),
        ]
        advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL

        SE_FILE_OBJECT = 1
        DACL_SECURITY_INFORMATION = 4
        SDDL_REVISION_1 = 1

        sd = ctypes.c_void_p()
        try:
            if advapi32.GetNamedSecurityInfoW(
                str(path), SE_FILE_OBJECT, DACL_SECURITY_INFORMATION,
                None, None, None, None, ctypes.byref(sd),
            ) != 0 or not sd.value:
                return None
            sddl_ptr = ctypes.c_void_p()
            try:
                if not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                    sd.value, SDDL_REVISION_1, DACL_SECURITY_INFORMATION,
                    ctypes.byref(sddl_ptr), None,
                ) or not sddl_ptr.value:
                    return None
                return ctypes.wstring_at(sddl_ptr.value)
            finally:
                if sddl_ptr.value:
                    kernel32.LocalFree(sddl_ptr.value)
        finally:
            if sd.value:
                kernel32.LocalFree(sd.value)
    except (OSError, AttributeError, ImportError):
        return None


def mode_is_private(path):
    """False when a POSIX file is readable by group/others, or a Windows file grants Everyone/Authenticated Users read."""
    if IS_WINDOWS:
        sddl = _win_sddl(path)
        return True if sddl is None else _sddl_is_private(sddl)
    try:
        return (os.stat(path).st_mode & 0o077) == 0
    except OSError:
        return True


def backups(config_path):
    """trirouter's own copies of config.json (config.json.bak, config.json.<anything>) next to it."""
    config_path = Path(config_path)
    try:
        return sorted(p for p in config_path.parent.glob(config_path.name + ".*") if p.is_file())
    except OSError:
        return []


def backups_with_plaintext(config_path):
    return [p for p in backups(config_path) if plaintext_fields(P.read_config(p))]


def scrub_backups(config_path, apply):
    """[(path, fields)] of the backups that hold a plaintext key; with `apply` the keys are removed from them."""
    found = []
    for p in backups_with_plaintext(config_path):
        cfg = P.read_config(p)
        found.append((p, plaintext_fields(cfg)))
        if apply:
            P.atomic_write(p, json.dumps(scrub_config(cfg), indent=2), mode=0o600)
    return found

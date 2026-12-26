"""Refuse to run the suite when the plugin's database would be your live one, or when the run could write into the live
``~/.hermes`` at all or reach a login of Claude Code, Codex or Qwen (macOS).

Why: stock maps any ``HERMES_HOME`` under ``~/.hermes`` (a profile's scratch dir included) to the ROOT ``~/.hermes`` (hermes_constants.py
``_hermes_root_of``), and the plugin's database is ``<root>/plugin-data/positronick/data.db``. A "temp" home made with ``TMPDIR`` under
``~/.hermes`` therefore IS the live home, and a test that corrupts or fills the database destroys the live one (it did, on 2 Dec 2026).

Every test file imports this module first. It checks (1) the ``HERMES_HOME`` the run starts with, and (2) every directory ``tempfile.mkdtemp``
makes from then on, which is how the tests make their homes: the db path that home would give, resolved with stock's own function, must not be
under the real ``~/.hermes``. On a hit it prints the message and ends the process (``os._exit(2)``): an exception would be caught by
unittest's discovery or by a test's ``setUp`` and turned into one more error, and the run would go on.

The database path says nothing about stock's other writes: its launcher put a new npm into ``~/.hermes/tools`` on 22 Dec 2026 with ``HERMES_HOME``
in scratch. So on macOS the run must be in a sandbox that denies writes there (``scripts/run_stock.sh`` makes it). The check asks the kernel with
``sandbox_check(3)`` whether this process may write to the live root; it tries no write, so it is harmless when the sandbox is missing. It comes
before the database check, because that one imports stock. Where ``sandbox-exec`` does not exist (Linux), only the database check applies.

The same check covers the logins of Claude Code, Codex and Qwen. Stock borrows them and renews them when they have expired, and a renewal spends the
token the tool itself still holds: on 23 Dec 2026 Claude Code was signed out that way, probably by a throwaway stock. So the sandbox must deny reading
as well as writing those files, and starting ``/usr/bin/security``, through which stock reaches the copy in the Keychain.
"""
import ctypes
import importlib.util
import os
import pathlib
import sys
import tempfile

MESSAGE = "refused: the plugin DB would be your live one; set HERMES_HOME and TMPDIR outside ~/.hermes"
SANDBOX_MESSAGE = "refused: this run could write into the live ~/.hermes; use scripts/run_stock.sh <tree> ..."
LOGIN_MESSAGE = "refused: this run could read or renew a login of Claude Code, Codex or Qwen on this machine; use scripts/run_stock.sh <tree> ..."
_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_SECURITY = "/usr/bin/security"
_ROOT = pathlib.Path(__file__).resolve().parent.parent


def live_roots() -> list:
    """``~/.hermes`` by ``$HOME`` and by the account's passwd entry (a run with a changed ``HOME`` still has the real one named)."""
    return [pathlib.Path(os.path.realpath(os.path.join(h, ".hermes"))) for h in _homes()]


def _homes() -> list:
    homes = {os.path.expanduser("~")}
    try:
        import pwd

        homes.add(pwd.getpwuid(os.getuid()).pw_dir)
    except Exception:  # noqa: BLE001 - no pwd: $HOME alone
        pass
    return sorted(homes)


def login_files() -> list:
    """The login files of Claude Code, Codex and Qwen that stock reads and renews: in both homes, and where the environment names a directory."""
    files = [os.path.join(home, name) for home in _homes() for name in (".claude/.credentials.json", ".codex/auth.json", ".qwen/oauth_creds.json")]
    for variable, name in (("CLAUDE_CONFIG_DIR", ".credentials.json"), ("CODEX_HOME", "auth.json")):
        directory = os.environ.get(variable, "").strip()  # like stock: blank is unset, ~ is expanded
        if directory:
            files.append(os.path.join(os.path.expanduser(directory), name))
    return [pathlib.Path(os.path.realpath(file)) for file in files]


def write_denied(path) -> bool:
    """True when this process's sandbox denies writing to the existing ``path``. Asks only. False when the question cannot be answered."""
    return denied(b"file-write*", path)


def denied(operation: bytes, path) -> bool:
    """``write_denied`` for any operation on a path."""
    try:
        ask = ctypes.CDLL(None).sandbox_check
        ask.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]  # the path after these is a variadic argument
        ask.restype = ctypes.c_int
        path_filter, no_report = 1, 0x40000000  # SANDBOX_FILTER_PATH; SANDBOX_CHECK_NO_REPORT keeps the question out of the system log
        return ask(os.getpid(), operation, path_filter | no_report, ctypes.c_char_p(os.fsencode(path))) == 1
    except Exception:  # noqa: BLE001 - no such function: not known to be denied, so the run is refused
        return False


def check_sandbox() -> None:
    """End the process when it could write into a live root, read or write a login file, or start ``security`` (the Keychain holds a copy of Claude
    Code's login). A root or file that does not exist holds nothing live and is not asked about."""
    if not os.path.exists(_SANDBOX_EXEC):
        return
    for root in live_roots():
        if os.path.exists(root) and not write_denied(root):
            _refuse(SANDBOX_MESSAGE, f"nothing denies writes under {root}")
    for file in login_files():
        if os.path.exists(file) and not (denied(b"file-read-data", file) and write_denied(file)):
            _refuse(LOGIN_MESSAGE, f"nothing denies reading or writing {file}")
    if os.path.exists(_SECURITY) and not denied(b"process-exec*", _SECURITY):
        _refuse(LOGIN_MESSAGE, f"nothing denies starting {_SECURITY}")


def _refuse(message: str, why: str) -> None:
    sys.stderr.write(f"{message}\n  ({why})\n")
    sys.stderr.flush()
    os._exit(2)


def _db_path(home):
    """The plugin database path for ``HERMES_HOME=home`` (None: the current env), by the plugin's own ``db_path()``. None when stock is not importable."""
    spec = importlib.util.spec_from_file_location("_guard_ticket_meta", _ROOT / "ticket_meta.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # not registered in sys.modules: the tests load their own copies
    saved = os.environ.get("HERMES_HOME")
    try:
        if home is not None:
            os.environ["HERMES_HOME"] = str(home)
        return module.db_path()
    except ImportError:  # no hermes_constants: nothing in this run can resolve a db path either
        return None
    finally:
        if home is not None:
            if saved is None:
                os.environ.pop("HERMES_HOME", None)
            else:
                os.environ["HERMES_HOME"] = saved


def check(home=None) -> None:
    """End the process when the db path for ``home`` (default: the current ``HERMES_HOME``) is under the real ``~/.hermes``."""
    path = _db_path(home)
    if path is None:
        return
    real = pathlib.Path(os.path.realpath(path))
    if any(real == root or root in real.parents for root in live_roots()):
        sys.stderr.write(f"{MESSAGE}\n  (the db path would be {real})\n")
        sys.stderr.flush()
        os._exit(2)


_real_mkdtemp = tempfile.mkdtemp


def _guarded_mkdtemp(*args, **kwargs):
    directory = _real_mkdtemp(*args, **kwargs)
    check(directory)  # a hit ends the process before the test writes anything into it
    return directory


def install() -> None:
    check_sandbox()
    check()
    if tempfile.mkdtemp is not _guarded_mkdtemp:
        tempfile.mkdtemp = _guarded_mkdtemp


install()

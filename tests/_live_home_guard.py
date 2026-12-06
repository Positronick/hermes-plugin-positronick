"""Refuse to run the suite when the plugin's database would be Nick's live one (t_35e72593).

Why: stock maps any ``HERMES_HOME`` under ``~/.hermes`` (a profile's scratch dir included) to the ROOT ``~/.hermes`` (hermes_constants.py
``_hermes_root_of``), and the plugin's database is ``<root>/plugin-data/positronick/data.db``. A "temp" home made with ``TMPDIR`` under
``~/.hermes`` therefore IS the live home, and a test that corrupts or fills the database destroys the live one (it did, on 2 Dec 2026).

Every test file imports this module first. It checks (1) the ``HERMES_HOME`` the run starts with, and (2) every directory ``tempfile.mkdtemp``
makes from then on, which is how the tests make their homes: the db path that home would give, resolved with stock's own function, must not be
under the real ``~/.hermes``. On a hit it prints the message and ends the process (``os._exit(2)``): an exception would be caught by
unittest's discovery or by a test's ``setUp`` and turned into one more error, and the run would go on.
"""
import importlib.util
import os
import pathlib
import sys
import tempfile

MESSAGE = "refused: the plugin DB would be Nick's live one; set HERMES_HOME and TMPDIR outside ~/.hermes"
_ROOT = pathlib.Path(__file__).resolve().parent.parent


def live_roots() -> list:
    """``~/.hermes`` by ``$HOME`` and by the account's passwd entry (a run with a changed ``HOME`` still has the real one named)."""
    homes = {os.path.expanduser("~")}
    try:
        import pwd

        homes.add(pwd.getpwuid(os.getuid()).pw_dir)
    except Exception:  # noqa: BLE001 - no pwd: $HOME alone
        pass
    return [pathlib.Path(os.path.realpath(os.path.join(h, ".hermes"))) for h in sorted(homes)]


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
    check()
    if tempfile.mkdtemp is not _guarded_mkdtemp:
        tempfile.mkdtemp = _guarded_mkdtemp


install()

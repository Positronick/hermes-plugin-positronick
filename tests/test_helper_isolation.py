"""The dashboard API must use helper files from its own plugin folder, whatever is in sys.modules.

The gateway loads the plugin once per profile; bot profiles may run another version, and their copies register the same shared
helper module names (``positronick_ticket_meta`` ...).  A copy from an older version (here one without the names that 0.8.2 did not have)
loaded first must not be used by this checkout's API: no route may fail because of it or call into it, and every helper the API uses,
including the ones helpers load each other, must come from the API's own folder.  The old module objects in sys.modules must stay
untouched.  The cards and the accounts hold on to their siblings, so they also keep their own when an older copy is loaded after the API.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_helper_isolation.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
FILES = ("ticket_meta.py", "pins.py", "proxy_settings.py", "proxy_runtime.py", "memory_review.py", "delivery_watch.py", "app_chats.py", "plan_mode.py",
         "quota.py", "litellm.py", "usage.py", "needs_you.py", "cards.py", "account_rules.py", "account_state.py", "account_switch.py")
# Names that the helpers of 0.8.2 did not have and this version calls.
NOT_IN_0_8_2 = {"ticket_meta.py": ("profile_name", "run_kind", "validate_scope", "account_ref", "read_rows"), "plan_mode.py": ("session_records",),
                "proxy_settings.py": ("has_stored_settings",)}

CHILD = '''
import importlib.util, json, pathlib, sys, types

ROOT, OLD, (FILES, NOT_IN_0_8_2), ORDER = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2]), json.loads(sys.argv[3]), sys.argv[4]
old, called = {}, []

def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module

def load_old():
    for filename in FILES:  # like an older version's __init__.py: whatever holds the name is replaced
        sys.modules.pop("positronick_" + filename[:-3], None)
    for filename in FILES:
        old[filename] = load("positronick_" + filename[:-3], OLD / filename)
    for filename, names in NOT_IN_0_8_2.items():
        for name in names:
            delattr(old[filename], name)
    for filename, module in old.items():  # a call into an old copy is noted
        for name, value in list(vars(module).items()):
            if isinstance(value, types.FunctionType) and value.__module__ == module.__name__:
                setattr(module, name, lambda *_a, _what=f"{filename}:{name}", **_k: called.append(_what))

if ORDER == "old first":
    load_old()
api = load("positronick_plugin_api_isolation", ROOT / "dashboard" / "plugin_api.py")
if ORDER == "api first":
    load_old()
state = {filename: dict(vars(module)) for filename, module in old.items()}

seen, todo = {}, [("api", api)]  # every helper that can be reached from the API
while todo:
    label, module = todo.pop()
    for name, value in list(vars(module).items()):
        if isinstance(value, types.ModuleType) and pathlib.Path(getattr(value, "__file__", None) or "/").name in FILES:
            known = value in seen.values()
            seen[f"{label}.{name}"] = value
            if not known:
                todo.append((f"{label}.{name}", value))
assert {pathlib.Path(module.__file__).name for module in seen.values()} == set(FILES), sorted(seen)
for label in ("cards.ticket_meta", "cards.plan_mode", "account_rules.ticket_meta", "account_state.ticket_meta", "account_state.account_rules",
              "account_state.quota", "account_switch.ticket_meta", "account_switch.account_rules", "quota.ticket_meta"):
    owner, name = label.split(".")
    seen[label] = getattr(getattr(api, owner), name)  # bound when the module was loaded, not looked up at each call
if ORDER == "old first":
    seen["proxy_runtime's settings"], seen["quota's litellm"] = api.proxy_runtime._load_settings_module(), api.quota._litellm_module()
foreign = {label: module.__file__ for label, module in seen.items() if pathlib.Path(module.__file__).resolve().parent != ROOT}
assert not foreign, f"helpers from another folder: {foreign}"

from fastapi import FastAPI
from fastapi.testclient import TestClient
app = FastAPI()
app.include_router(api.router)
http = TestClient(app, raise_server_exceptions=False)

def ask(method, path, status, body=None):
    response = http.request(method, path, json=body)
    assert response.status_code == status, (method, path, response.status_code, response.text[:300], called)
    return response.json()

if ORDER == "old first":
    ask("GET", "/health", 200)
    ask("GET", "/quota", 200)
    assert ask("GET", "/usage", 503)["error"] == "state_unavailable"  # this home has no state.db; with an old copy it was a 500
    ask("GET", "/needs-you", 200)
    ask("GET", "/pins", 200)
    ask("GET", "/proxy", 200)
    api.quota.reset()
ask("GET", "/cards", 200)
ask("GET", "/cards/default/none", 404)
for name, body in (("choice", {"action": "a", "interaction_id": "press-0001", "revision": 1, "via": "chat"}), ("undelivered", None), ("reply", {"text": "x"}),
                   ("seen", {"revision": 1}), ("read", None)):
    ask("POST", f"/cards/default/none/{name}", 404, body)
ask("GET", "/accounts/rules", 200)
ask("PUT", "/accounts/rules/global", 200, {"tickets": False})
ask("PUT", "/accounts/rules/bot/default", 200, {"notify": True})
rules = ask("GET", "/accounts/state", 200)["rules"]
assert (rules["tickets"], rules["notify"]) == (False, True), rules
undo = http.post("/accounts/undo", json={"provider": "anthropic", "account": "none"})
assert undo.status_code == (404 if api.account_switch.status()["on"] else 503), undo.text
ask("DELETE", "/accounts/rules/bot/default", 200)
api.quota._save_readings("default", "p", {"accounts": [{"id": "a", "state": "ok", "as_of": None, "inherited": False, "windows": [{"id": "week"}]}]}, 1.0)
assert len(api.ticket_meta.read_rows("quota_seen")) == 1, "a reading was not saved"

assert not called, f"the API called into an old copy: {called}"
for filename, module in old.items():
    assert sys.modules["positronick_" + filename[:-3]] is module, f"the old {filename} was replaced"
    assert dict(vars(module)) == state[filename], f"the old {filename} was changed"
print("ISOLATION OK")
'''


class HelperIsolationTest(unittest.TestCase):
    def run_child(self, order):
        home, old = (tempfile.mkdtemp(prefix=f"positronick-isolation-{name}-") for name in ("home", "old"))
        self.addCleanup(shutil.rmtree, home, True)
        self.addCleanup(shutil.rmtree, old, True)
        for filename in FILES:
            shutil.copy2(ROOT / filename, pathlib.Path(old) / filename)
        (pathlib.Path(home) / "config.yaml").write_text("auth:\n  adopt_external_logins: false\n")
        env = {k: v for k, v in os.environ.items() if k not in ("HERMES_PROFILE_NAME", "HERMES_PROFILE", "HERMES_KANBAN_TASK", "HERMES_KANBAN_BOARD")}
        env.update(HERMES_HOME=home, TMPDIR=home, POSITRONICK_PROXY="off")
        child = subprocess.run([sys.executable, "-c", CHILD, str(ROOT), old, json.dumps([FILES, NOT_IN_0_8_2]), order],
                               env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(child.returncode, 0, child.stdout + child.stderr)
        self.assertIn("ISOLATION OK", child.stdout)

    def test_the_api_uses_only_its_own_helpers_when_older_ones_were_loaded_first(self):
        self.run_child("old first")

    def test_the_cards_and_the_accounts_keep_their_own_helpers_when_older_ones_are_loaded_later(self):
        self.run_child("api first")

    def test_the_api_looks_for_another_versions_copy_of_every_helper(self):
        text = (ROOT / "dashboard" / "plugin_api.py").read_text()
        listed = text[text.index("HELPER_FILES = ("):]
        listed = listed[:listed.index(")")]
        self.assertEqual({path.name for path in ROOT.glob("*.py")} - {"__init__.py"}, set(FILES))
        self.assertEqual([name for name in FILES if f'"{name}"' not in listed], [])


if __name__ == "__main__":
    unittest.main()

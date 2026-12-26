"""Two bots in one Hermes process, each with its own copy of the plugin and its own proxy address. Hermes has the four functions once, so one copy's
wrappers serve both bots: when that copy goes, the other bot must not lose its proxy, and the status must say what is really in place.

Each case runs in a process of its own on the real Hermes functions (``ChildTestCase``). No address is ever called: the two loopback ones are invented.

Run: scripts/run_stock.sh <stock tree> -m unittest discover -s tests -p 'test_two_bots_proxy.py' -v
"""

import os as _os, sys as _sys  # noqa: E401
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
import _live_home_guard  # noqa: E402,F401  (first: refuses a run whose plugin DB would be the live one)
import unittest

from test_api_update import BOTS, PROXY, ChildTestCase

TWO = r'''
A, B = "http://127.0.0.1:3456", "http://127.0.0.1:4567"  # the first (default) bot's address, the second's
first, second = two_bots()
settings = run("positronick_proxy_settings", PLUGIN / "proxy_settings.py")

class Limited(Exception):
    status_code = 429

# How many of the four functions this Hermes needs wrapped, asked of its own functions: some builds accept a loopback address, or wait on its 429, themselves.
own_address = stock[0](A) is True
own_wait = stock[3](1, base_url=A, model="m", error=Limited(), default_wait=2.0)[0] > 5
NEEDED = 4 - own_address - own_wait
LAST = 2 if own_wait else 3  # the last of them that is wrapped

def store():
    settings.put_settings("global", {"enabled": True, "base_url": A})
    settings.put_settings("bot:other", {"enabled": True, "base_url": B})

def turn(bot):
    bot.hook("pre_llm_call", session_id="s")

def applied(bot):
    return len(bot.plugin.proxy_runtime.status()["applied"])

def row():
    """What ``GET /proxy/status`` answers for this process."""
    return next(item for item in settings.runtime_status()["processes"] if item["pid"] == os.getpid())

def row_matches():
    """The row names exactly the functions that are wrapped now, and gives a reason for each of the others."""
    names = [f"{module}.{name}" for module, name in TARGETS]
    wrapped = [name for name, now, before in zip(names, functions(), stock) if now is not before]
    reasons = {item["target"]: item["reason"] for item in row()["skipped"]}
    return [item["target"] for item in row()["applied"]] == wrapped and (("-" in reasons and not wrapped) or all(reasons.get(name) for name in names if name not in wrapped))

def split(bot, other, acts):
    """*other* acts while a turn of *bot* is about to wrap the second function: what two turns at the same moment can do, without the timing."""
    patch = bot.plugin.proxy_runtime.PATCHES[1]
    probe = patch.probe
    def between(self, module, original):
        patch.probe = probe
        acts()
        return probe(self, module, original)
    patch.probe = between
    turn(bot)
    owners = [getattr(now, "__globals__", None) for now, before in zip(functions(), stock) if now is not before]
    for one in (bot, other):
        assert any(owner is vars(one.plugin.proxy_runtime) for owner in owners), f"{one.name} wraps nothing, so this test would prove nothing"
'''

THE_WRAPPING_ONE_GOES = r'''
store()
goes, stays, its_address = (first, second, B) if "GOES" == "first" else (second, first, A)
for bot in (stays, goes):
    bot.go_live()
needed = applied(goes)
assert needed == NEEDED and wrapped_once_by(goes), "the last one to load wraps, or this test would prove nothing"
turn(stays)
goes.go_live()  # loaded again with no file changed: it takes the functions, and nothing tells the other copy
assert wrapped_once_by(goes), "the one that goes must be the one that wraps"
if "HOW" == "remove":
    shutil.rmtree(goes.folder)
goes.remove()
found = []
if not wrapped_once_by(stays) or address(stays) != its_address:
    found.append(f"no proxy between the removal and the next turn: {address(stays)!r}")
if len(row()["applied"]) != (0 if functions() == stock else needed):
    found.append(f"before the next turn /proxy/status says {row()}")
turn(stays)
if not wrapped_once_by(stays) or address(stays) != its_address:
    found.append(f"no proxy after the next turn: {address(stays)!r}, the functions are stock: {functions() == stock}, it says applied: {applied(stays)}")
if applied(stays) != needed or len(row()["applied"]) != needed:
    found.append(f"after the next turn it says applied: {applied(stays)}, /proxy/status {len(row()['applied'])}")
assert not found, "\n  ".join(["", *found])
print("CHILD OK")
'''

NEXT_TURN = r'''
store()
first.go_live()
second.go_live()
second.plugin.proxy_runtime._hand_over = lambda *_: None  # an older copy, which gives the functions back to nobody
second.remove()
assert functions() == stock and applied(first) == 0 == len(row()["applied"]), (applied(first), row())
turn(first)
assert wrapped_once_by(first) and address(first) == A and applied(first) == len(row()["applied"]) == NEEDED, (applied(first), row())
for (module, name), before in zip(TARGETS, stock):
    setattr(sys.modules[module], name, before)  # put back without a word to the copy that wrapped them
assert applied(first) == 0, f"nothing is wrapped and it says applied: {applied(first)}"
turn(first)
assert wrapped_once_by(first) and applied(first) == NEEDED
print("CHILD OK")
'''

BOTH_ALIVE = r'''
store()
first.go_live()
second.go_live()
before, needed = functions(), applied(second)
assert needed == NEEDED and before != stock
for number in range(10):
    for bot, its_address in ((first, A), (second, B)):
        turn(bot)
        assert all(now is then for now, then in zip(functions(), before)), f"turn {number} of {bot.name} changed a wrapper"
        assert address(bot) == its_address, (bot.name, address(bot))
        assert applied(bot) == needed == len(row()["applied"]), (bot.name, applied(bot), row())
notes = {bot.name: [item.get("by") for item in bot.plugin.proxy_runtime.status()["applied"]] for bot in (first, second)}
assert notes == {"default": ["another copy of the plugin"] * needed, "other": [None] * needed}, notes
first.remove()  # it wraps nothing: the other one's wrappers stay, and the status goes on saying so
assert all(now is then for now, then in zip(functions(), before)) and len(row()["applied"]) == needed, row()
second.remove()
assert functions() == stock and row()["applied"] == [] and "unloaded" in row()["skipped"][0]["reason"], row()
print("CHILD OK")
'''

SETTINGS = r'''
def both_turn():
    turn(first)
    turn(second)

first.go_live()
second.go_live()
both_turn()
assert functions() == stock and applied(first) == applied(second) == 0
assert "no proxy setting stored" in [item["reason"] for item in second.plugin.proxy_runtime.status()["skipped"]]
second.remove()
assert functions() == stock, "nothing is stored, so there is nothing to give to the other bot"
second.go_live()
store()
both_turn()
assert functions() != stock and (address(first), address(second)) == (A, B)
for scope in ("global", "bot:other"):
    settings.put_settings(scope, {"enabled": False})
time.sleep(2.2)  # each copy reads a setting again after 2 s
both_turn()
loop = lambda: functions()[0](A)
assert not any(bot.as_bot(loop) != own_address or address(bot) for bot in (first, second)), "switched off: the wrappers must pass through"
settings.delete_settings("global")
settings.delete_settings("bot:other")
both_turn()
assert functions() == stock and applied(first) == applied(second) == 0 == len(row()["applied"]), row()
print("CHILD OK")
'''

SOMETHING_ELSE = r'''
import functools
store()
first.go_live()
module, name = sys.modules[TARGETS[LAST][0]], TARGETS[LAST][1]
key = first.plugin.proxy_runtime.PATCHES[LAST].key
others = lambda: [now for at, now in enumerate(functions()) if at != LAST]
ours, kept = functions()[LAST], others()
assert ours is not stock[LAST], "it is not wrapped, so this test would prove nothing"
@functools.wraps(ours)  # carries our mark
def around_ours(*args, **kwargs):
    return ours(*args, **kwargs)
def somebody_elses(attempt):
    return 1.0, None
for theirs in (around_ours, somebody_elses):
    setattr(module, name, theirs)
    for _ in range(3):
        turn(first)
        assert functions()[LAST] is theirs and all(now is then for now, then in zip(others(), kept)), "somebody else's function was touched"
    for said in (first.plugin.proxy_runtime.status(), row()):
        assert key not in [item["patch"] for item in said["applied"]], said
        assert "not in place" in next(item["reason"] for item in said["skipped"] if item["patch"] == key), said
    if theirs is around_ours:  # a function that is stock again is wrapped, and theirs still stays
        setattr(sys.modules[TARGETS[1][0]], TARGETS[1][1], stock[1])
        turn(first)
        kept = others()
        assert kept[1] is not stock[1] and address(first) == A and functions()[LAST] is theirs, "somebody else's function was taken off"
second.go_live()  # and a copy that loads now declines it, as ever
assert functions()[LAST] is somebody_elses
assert "unexpected signature" in [item["reason"] for item in second.plugin.proxy_runtime.status()["skipped"]]
print("CHILD OK")
'''

NO_UNLOAD = r'''
store()
second.go_live()
gone = Bot("default", PLUGIN, HOME)  # a Hermes without ``on_unload``: the wrappers stay in place and do nothing
gone.go_live()
turn(second)
assert wrapped_once_by(gone) and address(second) == B
gone.handle.active = False
assert address(second) == "" and applied(second) == 0, f"they do nothing and it says applied: {applied(second)}"
turn(second)
assert wrapped_once_by(second) and address(second) == B and applied(second) == len(row()["applied"]) == NEEDED, row()
print("CHILD OK")
'''

API_COPY = r'''
second.go_live()
api = run("hermes_dashboard_plugin_positronick", PLUGIN / "dashboard" / "plugin_api.py")  # the first folder's API, with helpers of its own
assert api.proxy_runtime is not second.plugin.proxy_runtime
store()
api.proxy_runtime.sync_with_store()  # what the PUT route does
assert functions()[1].__globals__ is vars(api.proxy_runtime)
turn(second)  # no registration would ever take the API's wrappers off, so the bot takes them over
assert wrapped_once_by(second)
before = functions()
api.proxy_runtime.sync_with_store()
assert all(now is then for now, then in zip(functions(), before)), "the API took the functions back"
second.remove()
assert functions() == stock
settings.delete_settings("global")
settings.delete_settings("bot:other")
second.go_live()
store()
api.proxy_runtime.sync_with_store()
before = functions()
assert before[1].__globals__ is vars(api.proxy_runtime)
second.remove()  # it wraps nothing, and the API's wrappers stay
assert functions() == before and len(row()["applied"]) == len(api.proxy_runtime.status()["applied"]) == NEEDED, row()
print("CHILD OK")
'''

OLDER_COPY_STAYS = r'''
store()
second.go_live()  # the published version
install_new()
first.go_live()
first.go_live()  # and again with no file changed: the older copy had the functions in between, and still believes that it wraps
assert wrapped_once_by(first) and second.plugin.proxy_runtime._state["applied"]
first.remove()
assert wrapped_once_by(second) and address(second) == B, (functions() == stock, address(second))
assert len(row()["applied"]) == applied(second) == NEEDED, row()
print("CHILD OK")
'''

OLDER_COPY_GOES = r'''
store()
second.go_live()
install_new()
first.go_live()
second.go_live()  # the older copy loads last: it wraps, and its settings helper is the one that every copy finds
assert wrapped_once_by(second)
second.remove()
assert functions() == stock
turn(first)
assert functions() != stock and wrapped_once_by(first) and address(first) == A, "the older bot went, and the other one has no proxy"
assert row_matches() and applied(first) == len(row()["applied"]), row()
print("CHILD OK")
'''

SPLIT = r'''
first.go_live()
second.go_live()
store()
split(first, second, lambda: turn(second))
for bot in (first, second, first, second):
    turn(bot)
assert (address(first), address(second)) == (A, B)
goes, stays, its_address = (first, second, B) if "GOES" == "first" else (second, first, A)
goes.remove()
found = []
if not wrapped_once_by(stays) or address(stays) != its_address:
    found.append(f"the staying bot wraps {[now is not before for now, before in zip(functions(), stock)]}, its address is {address(stays)!r}")
if not row_matches():
    found.append(f"/proxy/status says {row()}")
before = functions()
turn(stays)
if functions() != before or not row_matches() or applied(stays) != len(row()["applied"]):
    found.append("its next turn still had something to do")
assert not found, "\n  ".join(["", *found])
print("CHILD OK")
'''

SPLIT_WITH_AN_OLDER_COPY = r'''
second.go_live()  # the published version
install_new()
first.go_live()
store()
split(first, second, second.go_live)  # its plugin loads again: that is when each older version wraps
first.remove()
assert wrapped_once_by(second) and address(second) == B, ([now is not before for now, before in zip(functions(), stock)], address(second))
assert row_matches(), row()
print("CHILD OK")
'''

SPLIT_WITH_AN_API_COPY = r'''
second.go_live()
api = run("hermes_dashboard_plugin_positronick", PLUGIN / "dashboard" / "plugin_api.py")  # the first folder's API, with helpers of its own
store()
turn(second)
setattr(sys.modules[TARGETS[1][0]], TARGETS[1][1], stock[1])
api.proxy_runtime.sync_with_store()  # it wraps the one that is stock and leaves the bot's
kept = functions()[1]
assert kept.__globals__ is vars(api.proxy_runtime) and functions()[2].__globals__ is vars(second.plugin.proxy_runtime)
second.remove()  # and there is no other bot
assert functions() == [stock[0], kept, *stock[2:]]
assert row_matches() and [item.get("by") for item in row()["applied"]] == ["another copy of the plugin"], row()
print("CHILD OK")
'''

THE_OTHER_COPY_RAISES = r'''
store()
first.go_live()
second.go_live()
patch = first.plugin.proxy_runtime.PATCHES[2]
wrap = patch.wrap
def broken(*_):
    raise RuntimeError("cannot wrap")
patch.wrap = broken
second.remove()  # must finish
assert functions()[1].__globals__ is vars(first.plugin.proxy_runtime) and functions()[2:] == stock[2:]
assert row_matches(), row()
patch.wrap = wrap
turn(first)
assert wrapped_once_by(first) and address(first) == A and row_matches(), row()
print("CHILD OK")
'''

UNLOAD = r'''
def left(bot):
    """Whether a wrapper of this bot's copy is in place. It asks functions only: a lazy object may raise."""
    return any(isinstance(now, types.FunctionType) and now.__globals__ is vars(bot.plugin.proxy_runtime) for now in functions())

def unload(bot):
    """Remove the bot's plugin while its delivery watcher runs; what went wrong, by what is in place right after."""
    found = []
    try:
        bot.remove()
    except Exception as exc:
        found.append(f"the unload stopped: {exc!r}")
    if left(bot):
        found.append("wrappers of the removed copy are left")
    if bot.plugin.delivery_watch.watching() or thread.is_alive():
        found.append("its delivery watcher still runs")
    return found
'''

A_LAZY_OBJECT = r'''
class Lazy:  # somebody else's, in the place of one Hermes function
    def __call__(self, *args, **kwargs):
        return stock[AT](*args, **kwargs)
    def __getattr__(self, name):
        raise RuntimeError("not loaded")

store()
first.go_live()
second.go_live()
thread = second.send("b" * 32)
names = [f"{module}.{name}" for module, name in TARGETS]
others = [at for at in range(4) if at != AT and functions()[at] is not stock[at]]
assert len(others) >= 2 and 1 in others, "nothing else was wrapped, so this test would prove nothing"
lazy = Lazy()
setattr(sys.modules[TARGETS[AT][0]], TARGETS[AT][1], lazy)
found = unload(second)
for when in ("after the unload", "after the next turn"):
    now, said = functions(), row()
    if now[AT] is not lazy or not all(getattr(now[at], "__globals__", None) is vars(first.plugin.proxy_runtime) for at in others) or address(first) != A:
        found.append(f"{when} the staying bot does not have the others, its address is {address(first)!r}")
    if [item["target"] for item in said["applied"]] != [names[at] for at in others] or not any(item["target"] == names[AT] and item["reason"] for item in said["skipped"]):
        found.append(f"{when} /proxy/status says {said}")
    turn(first)
thread = first.send("a" * 32)
found += unload(first)  # the last bot goes too, and the object is still there
if any(now is not before for at, (now, before) in enumerate(zip(functions(), stock)) if at != AT) or row()["applied"] or "unloaded" not in row()["skipped"][0]["reason"]:
    found.append(f"after the last bot went /proxy/status says {row()}")
assert not found, "\n  ".join(["", *found])
print("CHILD OK")
'''

UNLOADED_IN_ITS_OWN_TURN = r'''
if BOTH:
    first.go_live()
second.go_live()
thread, found = second.send("b" * 32), []
key = second.plugin.proxy_runtime.PATCHES[AT].key

def check(when):
    if left(second):
        found.append(f"{when} wrappers of the removed copy are in place")
    if BOTH and not (wrapped_once_by(first) and address(first) == A and row_matches()):
        found.append(f"{when} the staying bot's address is {address(first)!r}, /proxy/status says {row()}")
    if not BOTH and (functions() != stock or row()["applied"] or "unloaded" not in " ".join(item["reason"] for item in row()["skipped"])):
        found.append(f"{when} stock: {functions() == stock}, /proxy/status says {row()}")

class Originals(dict):
    """The unload comes when ``apply()`` has noted the original of one function, and not yet that it applied the patch."""
    ran = False
    def __setitem__(self, patch, value):
        super().__setitem__(patch, value)
        if patch == key and not self.ran:
            self.ran = True
            found.extend(unload(second))
            check("right after the unload")

store()
originals = second.plugin.proxy_runtime._state["originals"] = Originals()
turn(second)
assert originals.ran, "nothing was unloaded, so this test would prove nothing"
check("after the interrupted turn")
assert not found, "\n  ".join(["", *found])
second.go_live()  # and a new registration wraps as ever
assert wrapped_once_by(second) and address(second) == B and row_matches(), row()
print("CHILD OK")
'''


OWN_ADDRESS = r'''
from agent import secret_scope
from hermes_cli.env_loader import load_hermes_dotenv
from tui_gateway.launch_profile_policy import launch_body, owner_secret_scope

CATALOG = "https://api.anthropic.com"
KEYS = {"default": "sk-ant-api03-invented-default", "other": "sk-ant-api03-invented-other"}
os.environ.pop("ANTHROPIC_BASE_URL", None)

def write(bot, address=None):
    (bot.home / "config.yaml").write_text(json.dumps({"auth": {"adopt_external_logins": False}, "model": {"provider": "anthropic", "default": "claude-sonnet-5"}}))
    (bot.home / ".env").write_text(f"ANTHROPIC_API_KEY={KEYS[bot.name]}\n" + (f"ANTHROPIC_BASE_URL={address}\n" if address else ""))

def start(several=True):
    """Hermes's own start: the default bot's .env goes into the process environment."""
    load_hermes_dotenv(hermes_home=str(HOME))
    secret_scope.set_multiplex_active(several)

def urls(bot):
    """Where the bot's key goes: with a new client, and with a session that remembered Anthropic's own address."""
    new = functions()[1]({"provider": "anthropic"}) or CATALOG
    return [str(functions()[2](KEYS[bot.name], url).base_url).rstrip("/") for url in (new, CATALOG)]

def goes_to(bot, scoped=True):
    def work():
        if scoped:
            secret_scope.set_secret_scope(owner_secret_scope(bot.home), profile_home=str(bot.home))
        return urls(bot)
    return bot.as_bot(work)

def live():
    for bot in (first, second):
        bot.go_live()
        turn(bot)
    assert functions()[1] is not stock[1] and functions()[2] is not stock[2], "not wrapped, so this test would prove nothing"
'''

NOT_THE_OTHER_BOTS_ADDRESS = OWN_ADDRESS + r'''
write(first, A)
write(second)
start()
assert os.environ["ANTHROPIC_BASE_URL"] == A, "the default bot's address is not in the process, so this test would prove nothing"
settings.put_settings("bot:default", {"enabled": True})
if SECOND_ON:
    settings.put_settings("bot:other", {"enabled": True})
live()
said = {"second": goes_to(second), "default": goes_to(first), "second again": goes_to(second)}
assert said == {"second": [CATALOG] * 2, "default": [A] * 2, "second again": [CATALOG] * 2}, said
print("CHILD OK")
'''

EACH_ITS_OWN = OWN_ADDRESS + r'''
write(first, A)
write(second, B)
start()
settings.put_settings("bot:default", {"enabled": True})
live()
assert (goes_to(first), goes_to(second)) == ([A] * 2, [B] * 2), (goes_to(first), goes_to(second))
print("CHILD OK")
'''

ONE_BOT_ENVIRONMENT = OWN_ADDRESS + r'''
write(first)
os.environ["ANTHROPIC_BASE_URL"] = A  # a shell or a service file: no .env has it
start(several=False)
settings.put_settings("bot:default", {"enabled": True})
first.go_live()
assert goes_to(first, scoped=False) == [A] * 2, goes_to(first, scoped=False)
assert goes_to(first) == [A] * 2, goes_to(first)
print("CHILD OK")
'''

FIRST_TURN = OWN_ADDRESS + r'''
write(first, A)
write(second)
start(several=False)
settings.put_settings("bot:default", {"enabled": True})
live()
def first_message():
    """It comes in while Hermes serves only the default bot, and the second bot comes up during it."""
    with launch_body():
        before = urls(first)
        secret_scope.set_multiplex_active(True)
        return before, urls(first)
before, after = first.as_bot(first_message)
assert (before, after) == ([A] * 2, [A] * 2), (before, after)
assert (goes_to(first), goes_to(second)) == ([A] * 2, [CATALOG] * 2)
print("CHILD OK")
'''

NOBODY_KNOWS_WHO = OWN_ADDRESS + r'''
write(first, A)
write(second)
start()
settings.put_settings("bot:default", {"enabled": True})
live()
def refused():
    try:
        secret_scope.get_secret_str("ANTHROPIC_BASE_URL")
    except secret_scope.UnscopedSecretError:
        return True
assert first.as_bot(refused), "Hermes answers here, so this test would prove nothing"
assert (goes_to(first, scoped=False), goes_to(second, scoped=False)) == ([CATALOG] * 2, [CATALOG] * 2), (goes_to(first, scoped=False), goes_to(second, scoped=False))
print("CHILD OK")
'''


class TwoBotsProxyTest(ChildTestCase):
    def two(self, script, version=None):
        self.child(BOTS + PROXY + TWO + script, "both halves", version)

    def test_the_other_bot_keeps_its_proxy_when_the_wrapping_one_goes(self):
        for how in ("remove", "disable"):
            for goes in ("second", "first"):
                with self.subTest(how=how, goes=goes):
                    self.two(THE_WRAPPING_ONE_GOES.replace("GOES", goes).replace("HOW", how))

    def test_a_turn_wraps_again_when_the_functions_are_stock(self):
        self.two(NEXT_TURN)

    def test_two_live_bots_do_not_take_turns_wrapping(self):
        self.two(BOTH_ALIVE)

    def test_without_a_stored_setting_stock_and_switched_off_passes_through(self):
        self.two(SETTINGS)

    def test_somebody_elses_function_is_left_alone_and_the_status_says_so(self):
        self.two(SOMETHING_ELSE)

    def test_the_wrappers_of_a_bot_that_went_without_unloading_are_replaced(self):
        self.two(NO_UNLOAD)

    def test_a_bot_takes_over_from_an_api_copy_that_no_registration_ends(self):
        self.two(API_COPY)

    def test_an_older_copy_gets_the_functions_back_too(self):
        for version in ("0.9.0", "0.11.1"):
            with self.subTest(version):
                self.two(OLDER_COPY_STAYS, version)

    def test_a_turn_wraps_again_after_an_older_copy_went(self):
        for version in ("0.9.0", "0.11.1"):
            with self.subTest(version):
                self.two(OLDER_COPY_GOES, version)

    def test_when_each_bot_wraps_some_of_the_functions_the_one_that_stays_gets_all(self):
        for goes in ("second", "first"):
            with self.subTest(goes=goes):
                self.two(SPLIT.replace("GOES", goes))

    def test_when_an_older_copy_wraps_some_of_the_functions_it_gets_all(self):
        for version in ("0.9.0", "0.11.1"):
            with self.subTest(version):
                self.two(SPLIT_WITH_AN_OLDER_COPY, version)

    def test_what_an_api_copy_still_wraps_is_in_the_status_when_the_last_bot_goes(self):
        self.two(SPLIT_WITH_AN_API_COPY)

    def test_the_unload_finishes_and_the_status_is_right_when_the_other_copy_raises(self):
        self.two(THE_OTHER_COPY_RAISES)

    def test_the_unload_finishes_when_somebody_elses_object_raises(self):
        for at in (3, 0):
            with self.subTest(at=at):
                self.two(UNLOAD + A_LAZY_OBJECT.replace("AT]", f"{at}]").replace("!= AT", f"!= {at}"))

    def test_the_unload_finishes_in_the_middle_of_the_bots_own_turn(self):
        for at in ("LAST", "1"):  # the last function, and one with more to come
            for both in (False, True):
                with self.subTest(at=at, both=both):
                    self.two(UNLOAD + UNLOADED_IN_ITS_OWN_TURN.replace("[AT]", f"[{at}]").replace("BOTH", str(both)))

    def test_a_bot_without_an_address_never_uses_the_default_bots(self):
        for second_on in (False, True):
            with self.subTest(second_on=second_on):
                self.two(NOT_THE_OTHER_BOTS_ADDRESS.replace("SECOND_ON", str(second_on)))

    def test_each_bot_uses_the_address_in_its_own_env_file(self):
        self.two(EACH_ITS_OWN)

    def test_one_bot_uses_an_address_that_only_the_process_environment_has(self):
        self.two(ONE_BOT_ENVIRONMENT)

    def test_the_default_bot_has_its_address_from_its_first_turn(self):
        self.two(FIRST_TURN)

    def test_no_address_from_the_environment_when_hermes_cannot_tell_which_bot_asks(self):
        self.two(NOBODY_KNOWS_WHO)


if __name__ == "__main__":
    unittest.main()

"""Proxy runtime (v0.4): let Hermes reach the Anthropic API through a LOOPBACK proxy (e.g. TeamClaude on 127.0.0.1:3456).

Why this is needed. Stock Hermes decides a native-Anthropic base URL in plain functions of ``hermes_cli.runtime_provider`` that silently
drop a ``127.0.0.1`` URL and fall back to ``https://api.anthropic.com``; a chat session that once resolved the catalog host keeps it;
and a 429 from a local proxy is retried after the default 2 s. None of that is behind a plugin hook (a plugin can register tools, hooks
and middleware, none of which sees or changes the base URL a client is built with), so this module wraps four small functions.

How it stays safe across Hermes updates (every rule is tested):
  * ONLY WHEN A SETTING IS STORED. The wrappers are installed only while ``proxy_settings`` has at least one stored row
    (global or bot). With no stored setting the four Hermes functions are the stock originals and stay untouched. A setting
    saved later is picked up by ``sync_with_store()`` (the dashboard's PUT route, and the plugin's next ``pre_llm_call`` in
    every other process); deleting the last setting puts the originals back.
  * PROBE BEFORE WRAP. Each patch first checks that its target exists with the expected shape AND that stock behaviour is what we mean
    to change. A Hermes that already honours loopback (a fix upstream, or a locally patched build) is left alone: "already supported".
  * FAIL CLOSED. A target that is missing, has another signature, or answers unexpectedly is NOT wrapped: Hermes keeps its stock
    behaviour, a WARNING is logged, and the reason is recorded (``status()``, and the plugin's ``GET /proxy/status``). The same holds at
    call time: settings that cannot be read (or that say ``enabled: false``) mean stock behaviour, never a guess.
  * NO FORKING OF LOGIC. A wrapper calls the original and only adds a case; if our own code raises, the original answer is used. The one
    exception is building a redirected client: that error reaches Hermes, because retrying against api.anthropic.com would leak the key.
  * REVERSIBLE and OFF-SWITCHABLE: ``revert()`` restores every original; the settings' ``enabled: false`` (per bot or global) and the
    ``POSITRONICK_PROXY=off`` environment variable turn the behaviour off at call time. A liveness probe (``set_alive``) makes every
    wrapper pass through once Hermes has disposed the plugin's registrations.
  * LOOPBACK ONLY. The only URLs ever honoured or injected are ``127.0.0.1`` (the literal address; ``localhost`` and ``[::1]`` are
    refused because they can resolve to another listener). The route is never taken from a remote value, so a credential cannot be sent
    to a different host by this module.

NOT here, on purpose: presenting Hermes as another client (user agent, ``x-app``, a system-prompt prefix). That exists to pass a vendor's
check that subscription credentials are used from the vendor's own client; this plugin does not build client impersonation.
"""
from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import urlsplit

logger = logging.getLogger("positronick.proxy")

PLUGIN_DIR = Path(__file__).resolve().parent
CATALOG_HOST = "api.anthropic.com"
LOOPBACK_HOSTS = frozenset({"127.0.0.1"})
ENV_OFF = "POSITRONICK_PROXY"
_MARK = "_positronick_proxy_original"
_BY_ANOTHER = "another copy of the plugin"

_state: Dict[str, Any] = {
    "applied": [], "skipped": [], "originals": {}, "hermes": None, "at": None, "done": False,
    "fail_closed": [], "alive": [], "released": False,
    "targets": {},  # patch key -> (module, attribute, stock function), for each function that was looked at
    "said": [],  # the patches the last status row or apply() called applied
}
_warned: set = set()


# -- helpers ----------------------------------------------------------------------------------------------------------
def host_of(url: Any) -> str:
    """Lower-case host of *url* ('' when it has none or cannot be parsed)."""
    try:
        return (urlsplit(str(url or "").strip()).hostname or "").lower()
    except ValueError:
        return ""


def is_loopback_url(url: Any) -> bool:
    """True only for http(s) URLs whose host is the literal 127.0.0.1 (never localhost, ::1, 0.0.0.0 or a LAN address)."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and (parts.hostname or "").lower() in LOOPBACK_HOSTS


def is_catalog_url(url: Any) -> bool:
    """The native Anthropic host, or nothing at all (a client built without an explicit URL)."""
    text = str(url or "").strip()
    return not text or host_of(text) == CATALOG_HOST


def own_env_url(runtime: Any) -> str:
    """The loopback ``ANTHROPIC_BASE_URL`` of the bot that asks ('' when it has none).

    Hermes's own reader decides, also when it says "none": the process environment holds the default bot's ``.env``, so reading it here would send
    another bot's key to the default bot's proxy. Hermes reads that environment itself where it is right (one bot). When it refuses, because it can't
    tell which bot asks, or the read fails, there is no address. The process environment itself is read only on a Hermes without that reader.
    """
    try:
        reader = getattr(runtime, "get_secret_str", None)
        if not callable(reader):
            try:
                reader = getattr(importlib.import_module("agent.secret_scope"), "get_secret_str", None)
            except ModuleNotFoundError as exc:
                if exc.name not in ("agent", "agent.secret_scope"):  # it is there and does not load: that is a failed read
                    return ""
        value = str((reader if callable(reader) else os.environ.get)("ANTHROPIC_BASE_URL", "") or "").strip().rstrip("/")
    except Exception:  # noqa: BLE001 - never a guess
        return ""
    return value if is_loopback_url(value) else ""


def _off_by_env() -> bool:
    return os.environ.get(ENV_OFF, "").strip().lower() in {"off", "0", "false", "no"}


def _warn_once(key: str, message: str, *args: Any) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(message, *args)


def _note_fail_closed(reason: str) -> None:
    """Record why the proxy is off (once per distinct reason), warn once, and leave the reason in this process's row. Never raises."""
    reasons = _state["fail_closed"]
    if reason in reasons:
        return
    reasons.append(reason)
    logger.warning("positronick proxy: %s; proxy is OFF, Hermes keeps its stock behaviour", reason)
    try:
        now = status()
        skipped = now["skipped"] + [{"patch": "all", "target": "-", "reason": reason}]
        _load_settings_module().record_runtime(os.getpid(), role(), _state["hermes"], now["applied"], skipped)
    except Exception:  # noqa: BLE001 - recording is a convenience; Hermes must keep working
        pass


def _probe_answers(probe: Callable[[], Any]) -> bool:
    try:
        return bool(probe())
    except Exception:  # noqa: BLE001 - an unreadable probe counts as dead
        return False


def set_alive(probe: Optional[Callable[[], Any]]) -> None:
    """Add a liveness probe, or clear them all with ``None``. Hermes sets the plugin's tool handle inactive when it disposes the plugin.

    One probe per registration: a gateway can load the plugin for several profile scopes, and the wrappers stay on while ANY of them is
    alive. A probe that already answers dead is dropped here, so reloads do not pile them up.
    """
    _state["released"] = False
    if probe is None:
        _state["alive"] = []
        return
    _state["alive"] = [known for known in _state["alive"] if _probe_answers(known)] + [probe]


def is_alive() -> bool:
    """True when no probe was ever installed, or when at least one still answers alive (a raising probe counts as dead).

    After the LAST registration was released it stays False until the next ``set_alive``: an empty list must not read as "never installed",
    or a wrapper reference held outside a module attribute would redirect again.
    """
    return _lives(globals())


# Hermes has the four functions once per process, but each bot may have its own copy of the plugin, and so of this module. A copy is known
# here by its module namespace, which a wrapper carries as ``__globals__``. Copies back to 0.6.0 have the same ``_state`` keys that are read here.
def _lives(copy: Dict[str, Any]) -> bool:
    """Whether the wrappers of *copy* do anything: ``is_alive`` for any copy."""
    state = copy.get("_state") or {}
    probes = state.get("alive") or []
    return not state.get("released") and (not probes or any(_probe_answers(probe) for probe in probes))


def _serves_a_bot(copy: Dict[str, Any]) -> bool:
    """Whether a live registration stands behind *copy*. A dashboard API with helpers of its own has none: nothing ever takes its wrappers off."""
    return bool((copy.get("_state") or {}).get("alive")) and _lives(copy)


def _is_a_copy(namespace: Any) -> bool:
    return isinstance(namespace, dict) and namespace.get("_MARK") == _MARK and "_state" in namespace


def _wrapped_by(function: Any) -> Optional[Dict[str, Any]]:
    """The copy whose wrapper *function* is, or None for a function that is no wrapper of this plugin. The mark alone does not tell:
    ``functools.wraps`` copies it onto somebody else's function around ours. Never raises, whatever stands in the function's place."""
    try:
        copy = getattr(function, "__globals__", None)
        return copy if getattr(function, _MARK, None) is not None and _is_a_copy(copy) else None
    except Exception:  # noqa: BLE001 - somebody else's lazy object
        return None


def _leave_to(copy: Dict[str, Any]) -> bool:
    """Whether a turn leaves the wrappers of *copy* in place: another copy that serves a bot, or any live one while this copy serves none.
    They read the settings of the bot that calls, so they serve this copy's bot too."""
    return copy is not globals() and (_serves_a_bot(copy) or (_lives(copy) and not _serves_a_bot(globals())))


def _applied_by_others() -> List[Dict[str, Any]]:
    """The patches that other live copies apply now. It looks at the functions only: ``revert()`` empties what this copy knew of them."""
    found = []
    for cls in PATCHES:
        copy = _wrapped_by(getattr(sys.modules.get(cls.module_name), cls.attr, None))
        if copy is not None and copy is not globals() and _lives(copy):
            found.append({"patch": cls.key, "target": f"{cls.module_name}.{cls.attr}", "by": _BY_ANOTHER})
    return found


def _hand_over(wrapped: bool) -> None:
    """This copy is unloaded: let the copy of another bot wrap all the functions now, not at that bot's next turn. ``wrapped``: this copy
    had wrappers in place. If it had none, what another live copy wraps stays as it is; if it had some, the other copy may have the rest,
    and one copy gets them all. Only while a setting is stored: copies before 0.11.0 wrap without asking. Never raises."""
    try:
        if _off_by_env() or not _has_stored_settings() or (not wrapped and _applied_by_others()):
            return
        for name, plugin in list(sys.modules.items()):
            held = vars(plugin).get("proxy_runtime") if name.startswith("hermes_plugins.") and hasattr(plugin, "__dict__") else None
            copy = getattr(held, "__dict__", None)
            if not _is_a_copy(copy) or copy is globals() or not _serves_a_bot(copy):
                continue
            try:
                copy["revert"]()  # an old copy still believes that it wraps, and would do nothing
                if copy["apply_and_record"]()["applied"]:
                    return
            except Exception:  # noqa: BLE001 - try the next copy
                continue
    except Exception:  # noqa: BLE001 - the unload must finish; the other bot's next turn wraps
        pass


def release(probe: Callable[[], Any]) -> None:
    """A registration was unloaded: forget its probe and, when no other registration is alive, put every original back and let another
    bot's copy wrap them."""
    if probe not in _state["alive"]:
        return
    _state["alive"] = [known for known in _state["alive"] if known is not probe]
    if not any(_probe_answers(known) for known in _state["alive"]):
        _state["released"] = True
        _take_off()


def _take_off() -> None:
    """This copy is unloaded: its wrappers go, whatever else fails. Never raises."""
    wrapped, declined = True, []
    try:
        wrapped = any(getattr(module, attr, None) is wrapper for module, attr, _original, wrapper in list(_state["originals"].values()))
        declined = status()["skipped"]
    except Exception:  # noqa: BLE001 - a turn of this bot can be in the middle of apply(), in another thread
        pass
    revert()
    _hand_over(wrapped)
    _record_unloaded(declined)


def _record_unloaded(declined: List[Dict[str, Any]]) -> None:
    """Leave this process's row saying what is applied now that this copy's wrappers are off, so GET /proxy/status does not show a stale
    "applied" after ``plugins disable``/``remove``. It goes by the functions, not by what the hand-over reported: a copy can fail halfway,
    and a dashboard API's copy can keep some. A row that already names the same patches stands. ``declined``: what no copy
    applied before, and why. Never raises."""
    try:
        store = _load_settings_module()
        applied = _applied_by_others()
        names = {item["patch"] for item in applied}
        if applied:
            row = next((item for item in store.runtime_status()["processes"] if item["pid"] == os.getpid()), None)
            if row is not None and {item["patch"] for item in row["applied"]} == names:
                return
            reason = "a copy of the plugin was unloaded in this process (disabled or removed), and no other copy applies this patch"
            known = {item["patch"]: item for item in declined}
            skipped = [
                known.get(cls.key) or {"patch": cls.key, "target": f"{cls.module_name}.{cls.attr}", "reason": reason}
                for cls in PATCHES if cls.key not in names
            ]
        else:
            reason = "plugin unloaded in this process (disabled or removed): its patches are off; restart Hermes to apply the plugin again"
            skipped = [{"patch": "all", "target": "-", "reason": reason}]
        store.record_runtime(os.getpid(), role(), _state["hermes"], applied, skipped)
    except Exception:  # noqa: BLE001 - recording is a convenience; the unload must finish
        pass


def current_profile() -> str:
    """The profile this thread runs as: Hermes binds the profile's home for a session's thread, and a profile home is
    ``<root>/profiles/<name>`` (the root home is the default profile)."""
    try:
        from hermes_constants import get_hermes_home  # lazy: no Hermes import at module load

        home = Path(get_hermes_home())
        return home.name if home.parent.name == "profiles" else "default"
    except Exception:  # noqa: BLE001 - a name is nice to have
        return "default"


def _sibling_module_name(filename: str) -> str:
    """Sibling module name under this module's prefix (``positronick_<stem>``, or the API's folder-private prefix when it loaded private copies)."""
    own = Path(__file__).stem
    prefix = __name__[:-len(own)] if __name__.endswith(own) else "positronick_"
    return prefix + Path(filename).stem


def _load_settings_module():
    name = _sibling_module_name("proxy_settings.py")
    if name in sys.modules:
        return sys.modules[name]
    path = PLUGIN_DIR / "proxy_settings.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _has_stored_settings() -> bool:
    """True when a proxy setting (global or bot) is stored. Read-only, never raises; missing helper or unreadable store answers False
    (no wrappers on a guess: with no readable stored setting the Hermes functions stay the stock originals).

    The helper can be another bot's: the copy that loaded last holds the name. Before 0.10.0 it had no ``has_stored_settings``, but its
    note on the store says the same."""
    try:
        module = _load_settings_module()
        check = getattr(module, "has_stored_settings", None)
        if callable(check):
            return bool(check())
        note = module._store_note()
        return bool(note["global_row"] or note["bot_rows"])
    except Exception:  # noqa: BLE001
        return False


def default_settings(profile: Optional[str] = None) -> Dict[str, Any]:
    """The effective proxy settings for *profile* (see proxy_settings.effective); never raises.

    Fail closed: if the settings module cannot be loaded or ``effective()`` raises, the answer is ``enabled: False`` plus an ``error``.
    """
    try:
        answer = dict(_load_settings_module().effective(profile))
        return answer
    except Exception as exc:  # noqa: BLE001 - settings are a convenience; Hermes must keep working
        return {"enabled": False, "base_url": None, "backoff_seconds": 30, "prefer_over_remembered": True,
                "source": {}, "error": str(exc) or type(exc).__name__}


def _rebind_everywhere(original: Callable, replacement: Callable, name: str) -> int:
    """Point every module attribute *name* that holds *original* at *replacement* (a ``from x import name`` copy made earlier would
    otherwise keep calling the stock function). Modules imported later get the replacement from their source module.

    Reads each module's ``__dict__`` directly: ``getattr`` on a lazy module would run its ``__getattr__`` (an import, a warning)."""
    count = 0
    for module in list(sys.modules.values()):
        namespace = getattr(module, "__dict__", None)
        if not isinstance(namespace, dict):
            continue
        if namespace.get(name) is not original:
            continue
        try:
            namespace[name] = replacement
            count += 1
        except Exception:  # noqa: BLE001 - exotic module objects
            try:
                setattr(module, name, replacement)
                count += 1
            except Exception:  # noqa: BLE001
                continue
    return count


class _Fake429(Exception):
    status_code = 429


def _provider_name(model_cfg: Any) -> str:
    """The provider of a model config block, normalized through ``providers.get_provider_profile`` when that is available."""
    if not isinstance(model_cfg, dict):
        return ""
    provider = str(model_cfg.get("provider") or "").strip().lower()
    if not provider:
        return ""
    try:
        from providers import get_provider_profile  # lazy: no Hermes import at module load

        profile = get_provider_profile(provider)
        if profile is not None:
            provider = str(getattr(profile, "name", provider)).strip().lower()
    except Exception:  # noqa: BLE001 - an absent providers module leaves the name as written
        pass
    return provider


def _allows_provider(model_cfg: Any, eff: Dict[str, Any]) -> bool:
    """Whether the plugin's own proxy URL may be used for *model_cfg*: Anthropic (or no/auto provider), or a bot that switched it on."""
    provider = _provider_name(model_cfg)
    if not provider or provider in ("auto", "anthropic"):
        return True
    source = eff.get("source") if isinstance(eff.get("source"), dict) else {}
    return bool(eff.get("enabled")) and source.get("enabled") == "bot"


# -- the four patches -------------------------------------------------------------------------------------------------
class _Patch:
    """One wrapped function: where it lives, how to tell it needs wrapping, how to wrap it."""

    key = ""
    module_name = ""
    attr = ""

    def __init__(
        self,
        settings: Callable[[Optional[str]], Dict[str, Any]],
        profile: Callable[[], str],
        config: Callable[[], Any],
        runtime: Any = None,
    ):
        self.settings = settings
        self.profile = profile
        self.config = config  # the active profile's ``model`` config block
        self.runtime = runtime  # hermes_cli.runtime_provider, for its secret reader (the profile's .env)

    def eff(self) -> Dict[str, Any]:
        return self.settings(self.profile())

    def settings_now(self) -> Optional[Dict[str, Any]]:
        """The effective settings, read ONCE per wrapper call, or None when every wrapper must behave exactly as stock.

        None covers: the environment kill switch, a plugin Hermes no longer considers alive (R7), settings that cannot be read
        (recorded as a fail-closed reason), and the settings saying ``enabled: false``.
        """
        if _off_by_env():
            return None
        if not is_alive():
            return None
        try:
            answer = self.eff()
        except Exception as exc:  # noqa: BLE001 - unreadable settings are a switch that fails OFF
            _note_fail_closed(f"settings unreadable: {exc}")
            return None
        if not isinstance(answer, dict):
            _note_fail_closed(f"settings unreadable: unexpected answer {type(answer).__name__}")
            return None
        error = answer.get("error")
        if error:  # "could not read the settings", whatever else the answer claims (effective() never says enabled beside an error)
            _note_fail_closed(f"settings unreadable: {error}")
            return None
        if not answer.get("enabled", True):
            return None
        return answer

    def configured_route(self, eff: Optional[Dict[str, Any]] = None) -> str:
        """The loopback route a native-Anthropic client should use ('' when there is none).

        Reads the settings once (callers that already hold them pass *eff*). '' when the proxy is off, when remembered routes are not
        preferred, or when the bot's provider does not qualify.
        """
        eff = self.settings_now() if eff is None else eff
        if not isinstance(eff, dict) or not eff.get("enabled", True) or not eff.get("prefer_over_remembered", True):
            return ""
        model_cfg = self.config()
        model_cfg = model_cfg if isinstance(model_cfg, dict) else {}
        explicit = eff.get("base_url")
        if explicit and is_loopback_url(explicit) and _allows_provider(model_cfg, eff):
            return str(explicit).rstrip("/")
        if _provider_name(model_cfg) != "anthropic":
            return ""
        configured = str(model_cfg.get("base_url") or "").strip().rstrip("/")
        if is_loopback_url(configured):
            return configured
        return own_env_url(self.runtime)

    def probe(self, module: Any, original: Callable) -> Optional[str]:
        """None when the target is in the shape and state we expect; else why not."""
        raise NotImplementedError

    def wrap(self, module: Any, original: Callable) -> Callable:
        raise NotImplementedError


class _HonorLoopbackUrl(_Patch):
    """``_anthropic_base_url_override_ok(url)``: stock accepts only Anthropic/Claude/Azure hosts and ``/anthropic`` proxies, so a
    ``model.base_url`` of ``http://127.0.0.1:3456`` is ignored and the call goes to api.anthropic.com. Accept a loopback URL."""

    key = "honor_loopback_url"
    module_name = "hermes_cli.runtime_provider"
    attr = "_anthropic_base_url_override_ok"

    def probe(self, module, original):
        try:
            if len(inspect.signature(original).parameters) != 1:
                return "unexpected signature"
            if original("http://127.0.0.1:3456") is True:
                return "already supported by this Hermes"
        except Exception as exc:  # noqa: BLE001
            return f"probe failed: {exc}"
        return None

    def wrap(self, module, original):
        patch = self

        def _anthropic_base_url_override_ok(base_url):
            if original(base_url):
                return True
            try:
                # Check the URL first: a non-loopback URL needs no settings read (and a probe of another patch calls this with "").
                return bool(is_loopback_url(base_url) and patch.settings_now() is not None)
            except Exception:  # noqa: BLE001
                return False

        return _anthropic_base_url_override_ok


class _ConfiguredRoute(_Patch):
    """``_anthropic_cfg_base_url(model_cfg)``: the base URL a native-Anthropic runtime uses. Stock reads ``model.base_url`` only. This
    adds the plugin's explicit proxy URL (first, and only for a bot whose provider is Anthropic unless the bot itself switched it on)
    and the bot's own ``ANTHROPIC_BASE_URL`` (last, ``own_env_url``), both loopback only."""

    key = "configured_route"
    module_name = "hermes_cli.runtime_provider"
    attr = "_anthropic_cfg_base_url"

    def probe(self, module, original):
        try:
            if len(inspect.signature(original).parameters) != 1:
                return "unexpected signature"
            if not isinstance(original({}), str):
                return "unexpected answer"
        except Exception as exc:  # noqa: BLE001
            return f"probe failed: {exc}"
        return None

    def wrap(self, module, original):
        patch = self

        def _anthropic_cfg_base_url(model_cfg):
            # Our own code is guarded; the original is called outside the guard so its errors are Hermes's own.
            eff = None
            try:
                eff = patch.settings_now()
                if eff is not None:
                    explicit = eff.get("base_url")
                    if explicit and is_loopback_url(explicit) and _allows_provider(model_cfg, eff):
                        return str(explicit).rstrip("/")
            except Exception:  # noqa: BLE001
                eff = None
            found = original(model_cfg)
            if found or eff is None:
                return found
            try:
                return own_env_url(module) or found
            except Exception:  # noqa: BLE001
                return found

        return _anthropic_cfg_base_url


class _PreferConfiguredRoute(_Patch):
    """``build_anthropic_client(api_key, base_url, ...)``: the one place every Anthropic client (the main agent, auxiliary tasks, a
    rebuilt client) is made. A session that remembered ``https://api.anthropic.com`` (a legacy adoption, a persisted gateway runtime) used
    to beat the configured proxy and sent proxy keys to Anthropic (401). When the call names the catalog host (or no host) and the bot has
    a loopback route, the client is built for that route instead. Any other URL is left exactly as given."""

    key = "prefer_configured_route"
    module_name = "agent.anthropic_adapter"
    attr = "build_anthropic_client"

    def probe(self, module, original):
        try:
            params = list(inspect.signature(original).parameters)
        except (TypeError, ValueError) as exc:
            return f"probe failed: {exc}"
        if len(params) < 2 or params[0] != "api_key" or params[1] != "base_url":
            return "unexpected signature"
        return None

    def wrap(self, module, original):
        patch = self
        signature = inspect.signature(original)

        def build_anthropic_client(*args, **kwargs):
            # Choose the route inside the try (a failure there falls back to the caller's own arguments) but build the client OUTSIDE
            # it: an error from the redirected client must reach Hermes, never be retried against api.anthropic.com.
            bound = None
            route = ""
            try:
                bound = signature.bind(*args, **kwargs)
                if is_catalog_url(bound.arguments.get("base_url")):
                    eff = patch.settings_now()
                    if eff is not None:
                        route = patch.configured_route(eff)
            except Exception as exc:  # noqa: BLE001 - never break client construction
                logger.warning("positronick proxy: could not choose a route (%s); using Hermes's own", type(exc).__name__)
                bound, route = None, ""
            if bound is not None and route:
                bound.arguments["base_url"] = route
                return original(*bound.args, **bound.kwargs)
            return original(*args, **kwargs)

        return build_anthropic_client


class _LoopbackBackoff(_Patch):
    """``adaptive_rate_limit_backoff(attempt, *, base_url, model, error, default_wait)``: a loopback proxy that answers 429 needs one
    longer pause (so it can hop to another account) rather than three retries inside ~12 s. Adds that wait for a loopback 429 only."""

    key = "loopback_backoff"
    module_name = "agent.retry_utils"
    attr = "adaptive_rate_limit_backoff"

    def probe(self, module, original):
        try:
            if "base_url" not in inspect.signature(original).parameters:
                return "unexpected signature"
            wait, label = original(1, base_url="http://127.0.0.1:3456", model="m", error=_Fake429(), default_wait=2.0)
            if float(wait) > 5.0 or label:
                return "already handled by this Hermes"
        except Exception as exc:  # noqa: BLE001
            return f"probe failed: {exc}"
        return None

    def wrap(self, module, original):
        patch = self

        def _is_proxied_call(base_url, eff) -> bool:
            # A redirected session's agent still reports api.anthropic.com, so a bot with a configured route treats the catalog host as
            # one more way of reaching the proxy.
            if is_loopback_url(base_url):
                return True
            # An empty or missing URL is not the catalog host (is_catalog_url would say so): another provider's call that lost its URL
            # keeps Hermes's own wait.
            return host_of(base_url) == CATALOG_HOST and bool(patch.configured_route(eff))

        def adaptive_rate_limit_backoff(attempt, *args, **kwargs):
            result = original(attempt, *args, **kwargs)
            try:
                base_url = kwargs.get("base_url")
                error = kwargs.get("error")
                if (
                    isinstance(result, tuple)
                    and result[1] is None
                    and (getattr(error, "status_code", None) == 429 or type(error).__name__ == "RateLimitError")
                ):
                    eff = patch.settings_now()
                    if eff is not None and _is_proxied_call(base_url, eff):
                        seconds = eff.get("backoff_seconds")
                        seconds = 30 if seconds is None else int(seconds)
                        if seconds > 0:
                            return max(float(kwargs.get("default_wait") or result[0] or 0.0), float(seconds)), "loopback_rate_limit"
            except Exception:  # noqa: BLE001
                pass
            return result

        return adaptive_rate_limit_backoff


PATCHES = (_HonorLoopbackUrl, _ConfiguredRoute, _PreferConfiguredRoute, _LoopbackBackoff)


# -- apply / revert / status ------------------------------------------------------------------------------------------
def _hermes_version() -> str:
    try:
        from importlib.metadata import version

        found = version("hermes-agent")
        if found not in ("", "0.0.0"):
            return found
    except Exception:  # noqa: BLE001
        pass
    try:
        from hermes_cli.version_info import get_version_info

        return str(get_version_info().base_version)
    except Exception:  # noqa: BLE001
        return "unknown"


def _real_model_config() -> Any:
    from hermes_cli.config import load_config  # lazy: only when a client is built

    return load_config().get("model")


def apply(
    *,
    resolve: Optional[Callable[[str], Any]] = None,
    settings: Optional[Callable[[Optional[str]], Dict[str, Any]]] = None,
    profile: Optional[Callable[[], str]] = None,
    config: Optional[Callable[[], Any]] = None,
    force: bool = False,
    ready: Optional[Callable[[], None]] = None,
    stored: Optional[Callable[[], bool]] = None,
    take_over: bool = True,
) -> Dict[str, Any]:
    """Probe each target and wrap those that need it, but only when a proxy setting is stored. Never raises.

    ``stored`` answers whether a proxy setting is stored (the default, when no settings callable is injected, is
    ``proxy_settings.has_stored_settings()``); with no stored setting nothing is wrapped and the Hermes functions are left as
    the stock originals. Idempotent per process (``force`` re-runs, for tests). A skipped "no proxy setting stored" leaves
    ``done`` False, so a later ``sync_with_store()`` (or ``apply()`` again) installs the wrappers once a setting is saved.

    ``ready`` runs before anything is wrapped (the default, when no settings callable is injected, is
    ``proxy_settings.ensure_ready()``); if it raises, nothing is wrapped and the reason is recorded.

    ``take_over``: a copy that loads replaces the wrappers of any other copy (a hot update must run the new code). ``sync_with_store()``
    passes False: what another live copy wraps stays (``_leave_to``).
    """
    if _state["done"] and not force:
        return status()
    revert()
    _state.update(applied=[], skipped=[], hermes=_hermes_version(), at=int(time.time()), done=True)
    if _off_by_env():
        _state["skipped"].append({"patch": "all", "target": "-", "reason": f"switched off by {ENV_OFF}"})
        return status()
    stored_check = stored
    if stored_check is None:
        stored_check = (lambda: True) if settings is not None else _has_stored_settings
    try:
        is_stored = bool(stored_check())
    except Exception:  # noqa: BLE001 - unknown: no wrappers, Hermes stays stock
        is_stored = False
    if not is_stored:
        _state["skipped"].append({"patch": "all", "target": "-", "reason": "no proxy setting stored"})
        _state["done"] = False  # a setting saved later installs the wrappers on the next sync
        return status()
    if ready is None and settings is None:
        ready = lambda: _load_settings_module().ensure_ready()  # noqa: E731 - the real default
    if ready is not None:
        try:
            ready()
        except Exception as exc:  # noqa: BLE001 - an unusable settings store means nothing may be wrapped
            reason = f"settings storage not ready: {exc}"
            _state["skipped"].append({"patch": "all", "target": "-", "reason": reason})
            logger.warning("positronick proxy: settings storage not ready (%s); Hermes keeps its stock behaviour", exc)
            _note_fail_closed(reason)
            _state["done"] = False  # not applied: the next register() (a hot update retry) may try again
            return status()
    resolve = resolve or importlib.import_module
    try:
        runtime = resolve("hermes_cli.runtime_provider")
    except Exception:  # noqa: BLE001
        runtime = None
    for cls in PATCHES:
        patch = cls(settings or default_settings, profile or current_profile, config or _real_model_config, runtime)
        entry = {"patch": patch.key, "target": f"{patch.module_name}.{patch.attr}"}
        try:
            module = resolve(patch.module_name)
            original = getattr(module, patch.attr, None)
            if not callable(original):
                raise AttributeError("not found")
            previous = getattr(original, _MARK, None)
        except Exception as exc:  # noqa: BLE001 - a Hermes without this target, or an object there that raises when it is looked at
            _state["skipped"].append({**entry, "reason": f"target missing: {exc}"})
            _warn_once(patch.key, "positronick proxy: %s NOT applied (target missing: %s); Hermes keeps its stock behaviour", patch.key, exc)
            continue
        _state["targets"][patch.key] = (module, patch.attr, original if previous is None else previous)
        if previous is not None:
            holder = _wrapped_by(original)
            if not take_over and (holder is None or _leave_to(holder)):  # None: somebody else's function around a wrapper
                continue
            # Another copy's wrapper (another bot's, or one left behind by a hot update): put its original back and wrap that, so the two
            # copies do not stack.
            setattr(module, patch.attr, previous)
            _rebind_everywhere(original, previous, patch.attr)
            original = previous
        reason = patch.probe(module, original)
        if reason:
            _state["skipped"].append({**entry, "reason": reason})
            if not reason.startswith("already"):
                _warn_once(patch.key, "positronick proxy: %s NOT applied (%s); Hermes keeps its stock behaviour", patch.key, reason)
            continue
        wrapper = patch.wrap(module, original)
        setattr(wrapper, _MARK, original)
        setattr(module, patch.attr, wrapper)
        rebound = _rebind_everywhere(original, wrapper, patch.attr)
        _state["originals"][patch.key] = (module, patch.attr, original, wrapper)
        _state["applied"].append({**entry, "rebound_modules": rebound})
    result = status()
    _state["said"] = _patches(result)
    return result


def revert() -> None:
    """Put every original back (and every ``from x import name`` copy that was rebound). Keeps the liveness probe."""
    for key, (module, attr, original, wrapper) in list(_state["originals"].items()):
        try:
            if getattr(module, attr, None) is wrapper:
                setattr(module, attr, original)
            _rebind_everywhere(wrapper, original, attr)
        except Exception:  # noqa: BLE001
            pass
    _state["originals"].clear()
    _state["targets"] = {}
    _state.update(applied=[], skipped=[], done=False, fail_closed=[])


def _patches(result: Dict[str, Any]) -> List[str]:
    return [item["patch"] for item in result["applied"]]


def _is_ours(key: str, function: Any) -> bool:
    return key in _state["originals"] and _state["originals"][key][3] is function


def _must_wrap_again() -> bool:
    """After an ``apply()``: whether a function this copy would wrap is stock again, or has the wrapper of a copy it need not leave alone.
    A function somebody else put there is neither. Cheap: it only looks at the four attributes."""
    declined = {item["patch"] for item in _state["skipped"]}
    for key, (module, attr, stock) in list(_state["targets"].items()):
        function = getattr(module, attr, None)
        if _is_ours(key, function):
            continue
        copy = _wrapped_by(function)
        if (function is stock and key not in declined) if copy is None else not _leave_to(copy):
            return True
    return False


def _in_place() -> tuple:
    """(applied, skipped) by what the functions are now. ``by`` marks a patch that another bot's copy of the plugin applies for this one."""
    ours = {item["patch"]: item for item in _state["applied"]}
    skipped = {item["patch"]: item for item in _state["skipped"]}
    applied = []
    for key, (module, attr, _stock) in list(_state["targets"].items()):
        function = getattr(module, attr, None)
        copy = _wrapped_by(function)
        target = next(f"{cls.module_name}.{cls.attr}" for cls in PATCHES if cls.key == key)
        if _is_ours(key, function):
            applied.append(ours[key])
        elif copy is not None and copy is not globals() and _lives(copy):
            applied.append({"patch": key, "target": target, "by": _BY_ANOTHER})
            skipped.pop(key, None)
        elif key not in skipped:
            skipped[key] = {"patch": key, "target": target, "reason": "not in place any more: something else replaced or wrapped this function"}
    return applied, list(skipped.values())


def status() -> Dict[str, Any]:
    """What is in place in this process now: which patches are applied, which are not and why, and whether the proxy is alive."""
    applied, skipped = _in_place()
    return {
        "hermes": _state["hermes"],
        "at": _state["at"],
        "applied": [dict(item) for item in applied],
        "skipped": [dict(item) for item in skipped],
        "off_by_env": _off_by_env(),
        "alive": is_alive(),
        "fail_closed": list(_state["fail_closed"]),
    }


def role() -> str:
    argv = " ".join(sys.argv).lower()
    for word in ("gateway", "dashboard", "kanban"):
        if word in argv:
            return word
    return "cli"


def _record(result: Dict[str, Any]) -> None:
    """Leave *result* as this process's row for ``GET /proxy/status``. Never raises."""
    try:
        _state["said"] = _patches(result)
        known = {item.get("reason") for item in result["skipped"]}
        skipped = list(result["skipped"]) + [
            {"patch": "all", "target": "-", "reason": reason} for reason in result.get("fail_closed", []) if reason not in known
        ]
        _load_settings_module().record_runtime(os.getpid(), role(), result["hermes"], result["applied"], skipped)
    except Exception:  # noqa: BLE001 - recording is a convenience
        pass


def apply_and_record(alive: Optional[Callable[[], Any]] = None, **apply_kwargs: Any) -> Dict[str, Any]:
    """Plugin entry point: install the liveness probe, apply, log one line, and leave a row for ``GET /proxy/status``. Never raises."""
    try:
        if alive is not None:
            set_alive(alive)
        result = apply(**apply_kwargs)
        logger.info(
            "positronick proxy: applied=%s skipped=%s",
            [item["patch"] for item in result["applied"]], [f"{item['patch']} ({item['reason']})" for item in result["skipped"]],
        )
        if not result["applied"] or not all("by" in item for item in result["applied"]):  # else the row of the copy that wraps stands
            _record(result)
        if _state["released"]:  # unloaded meanwhile, in another thread: what was wrapped after that goes too, and so does the row above
            _take_off()
            return status()
        return result
    except Exception as exc:  # noqa: BLE001
        logger.warning("positronick proxy: runtime not applied (%s); Hermes keeps its stock behaviour", exc)
        return {"applied": [], "skipped": [{"patch": "all", "reason": str(exc)}], "hermes": None, "at": None, "off_by_env": False}


def sync_with_store(**apply_kwargs: Any) -> Dict[str, Any]:
    """Install the wrappers when a proxy setting is stored and put the originals back when none is. Never raises.

    Called by the dashboard after a proxy setting is saved or deleted, and by ``pre_llm_call`` in every other Hermes process so
    a setting stored later (or deleted) takes effect without a restart. It goes by the functions as they are, not by what this copy did
    before: another bot's copy may have replaced its wrappers, and gone. Cheap when there is nothing to do: one read-only check of the
    store and a look at the four functions. ``apply_kwargs`` are for tests (resolve, settings, stored, ...); production calls it bare.
    """
    try:
        if _off_by_env():
            return status()
        stored = bool(apply_kwargs.get("stored")()) if callable(apply_kwargs.get("stored")) else _has_stored_settings()
        if stored:
            if not _state["done"] or not _state["targets"] or _must_wrap_again():  # no targets: none could be imported yet
                return apply_and_record(**{**apply_kwargs, "force": True, "take_over": False})
            result = status()
            if _patches(result) != _state["said"]:
                _record(result)
            return result
        wrapped = any(_is_ours(key, getattr(module, attr, None)) for key, (module, attr, _stock) in list(_state["targets"].items()))
        if _state["targets"]:
            revert()
        if wrapped:
            try:
                reason = "no proxy setting stored"
                _load_settings_module().record_runtime(
                    os.getpid(), role(), _state["hermes"], [], [{"patch": "all", "target": "-", "reason": reason}]
                )
            except Exception:  # noqa: BLE001 - recording is a convenience
                pass
        return status()
    except Exception:  # noqa: BLE001 - a hook must never break a turn
        return status()


# Marks which copy of this file is loaded, so ``__init__`` can tell a stale module from the current file (a hot update in a running
# gateway keeps helper modules under their own sys.modules names).
_positronick_fingerprint = (os.stat(__file__).st_mtime_ns, os.stat(__file__).st_size)


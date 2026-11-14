"""Proxy runtime (v0.4): let Hermes reach the Anthropic API through a LOOPBACK proxy (e.g. TeamClaude on 127.0.0.1:3456).

Why this is needed. Stock Hermes decides a native-Anthropic base URL in plain functions of ``hermes_cli.runtime_provider`` that silently
drop a ``127.0.0.1`` URL and fall back to ``https://api.anthropic.com``; a chat session that once resolved the catalog host keeps it;
and a 429 from a local proxy is retried after the default 2 s. None of that is behind a plugin hook (a plugin can register tools, hooks
and middleware, none of which sees or changes the base URL a client is built with), so this module wraps four small functions.

How it stays safe across Hermes updates (every rule is tested):
  * PROBE BEFORE WRAP. Each patch first checks that its target exists with the expected shape AND that stock behaviour is what we mean
    to change. A Hermes that already honours loopback (a fix upstream, or a locally patched build) is left alone: "already supported".
  * FAIL CLOSED. A target that is missing, has another signature, or answers unexpectedly is NOT wrapped: Hermes keeps its stock
    behaviour, a WARNING is logged, and the reason is recorded (``status()``, and the plugin's ``GET /proxy/status``).
  * NO FORKING OF LOGIC. A wrapper calls the original and only adds a case; if our own code raises, the original answer is used.
  * REVERSIBLE and OFF-SWITCHABLE: ``revert()`` restores every original; the settings' ``enabled: false`` (per bot or global) and the
    ``POSITRONICK_PROXY=off`` environment variable turn the behaviour off at call time.
  * LOOPBACK ONLY. The only URLs ever honoured or injected are ``127.0.0.1``, ``localhost`` and ``[::1]``. The route is never taken from a
    remote value, so a credential cannot be sent to a different host by this module.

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
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
ENV_OFF = "POSITRONICK_PROXY"
_MARK = "_positronick_proxy_original"

_state: Dict[str, Any] = {"applied": [], "skipped": [], "originals": {}, "hermes": None, "at": None, "done": False}
_warned: set = set()


# -- helpers ----------------------------------------------------------------------------------------------------------
def host_of(url: Any) -> str:
    """Lower-case host of *url* ('' when it has none or cannot be parsed)."""
    try:
        return (urlsplit(str(url or "").strip()).hostname or "").lower()
    except ValueError:
        return ""


def is_loopback_url(url: Any) -> bool:
    """True only for http(s) URLs whose host is 127.0.0.1, localhost or ::1 (never 0.0.0.0, never a LAN address)."""
    try:
        parts = urlsplit(str(url or "").strip())
    except ValueError:
        return False
    return parts.scheme in ("http", "https") and (parts.hostname or "").lower() in LOOPBACK_HOSTS


def is_catalog_url(url: Any) -> bool:
    """The native Anthropic host, or nothing at all (a client built without an explicit URL)."""
    text = str(url or "").strip()
    return not text or host_of(text) == CATALOG_HOST


def _off_by_env() -> bool:
    return os.environ.get(ENV_OFF, "").strip().lower() in {"off", "0", "false", "no"}


def _warn_once(key: str, message: str, *args: Any) -> None:
    if key not in _warned:
        _warned.add(key)
        logger.warning(message, *args)


def current_profile() -> str:
    """The profile this thread runs as: Hermes binds the profile's home for a session's thread, and a profile home is
    ``<root>/profiles/<name>`` (the root home is the default profile)."""
    try:
        from hermes_constants import get_hermes_home  # lazy: no Hermes import at module load

        home = Path(get_hermes_home())
        return home.name if home.parent.name == "profiles" else "default"
    except Exception:  # noqa: BLE001 - a name is nice to have
        return "default"


def _load_settings_module():
    name = "positronick_proxy_settings"
    if name in sys.modules:
        return sys.modules[name]
    path = PLUGIN_DIR / "proxy_settings.py"
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def default_settings(profile: Optional[str] = None) -> Dict[str, Any]:
    """The effective proxy settings for *profile* (see proxy_settings.effective); never raises."""
    try:
        return dict(_load_settings_module().effective(profile))
    except Exception:  # noqa: BLE001 - settings are a convenience; Hermes must keep working
        return {"enabled": True, "base_url": None, "backoff_seconds": 30, "prefer_over_remembered": True}


def _rebind_everywhere(original: Callable, replacement: Callable, name: str) -> int:
    """Point every module attribute *name* that holds *original* at *replacement* (a ``from x import name`` copy made earlier would
    otherwise keep calling the stock function). Modules imported later get the replacement from their source module."""
    count = 0
    for module in list(sys.modules.values()):
        if module is None:
            continue
        try:
            if getattr(module, name, None) is original:
                setattr(module, name, replacement)
                count += 1
        except Exception:  # noqa: BLE001 - exotic lazy modules
            continue
    return count


class _Fake429(Exception):
    status_code = 429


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

    def active(self) -> bool:
        return not _off_by_env() and bool(self.eff().get("enabled", True))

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
                return bool(patch.active() and is_loopback_url(base_url))
            except Exception:  # noqa: BLE001
                return False

        return _anthropic_base_url_override_ok


class _ConfiguredRoute(_Patch):
    """``_anthropic_cfg_base_url(model_cfg)``: the base URL a native-Anthropic runtime uses. Stock reads ``model.base_url`` only. This
    adds the plugin's explicit proxy URL (first) and ``ANTHROPIC_BASE_URL`` (last), both loopback only."""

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

    def _env_url(self, module) -> str:
        getter = getattr(module, "get_secret_str", None)
        value = ""
        if callable(getter):
            try:
                value = str(getter("ANTHROPIC_BASE_URL", "") or "")
            except Exception:  # noqa: BLE001
                value = ""
        value = (value or os.environ.get("ANTHROPIC_BASE_URL", "")).strip().rstrip("/")
        return value if is_loopback_url(value) else ""

    def wrap(self, module, original):
        patch = self

        def _anthropic_cfg_base_url(model_cfg):
            try:
                if patch.active():
                    explicit = patch.eff().get("base_url")
                    if explicit and is_loopback_url(explicit):
                        return str(explicit).rstrip("/")
            except Exception:  # noqa: BLE001
                pass
            found = original(model_cfg)
            if found:
                return found
            try:
                if patch.active():
                    return patch._env_url(module)
            except Exception:  # noqa: BLE001
                pass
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

    def configured_route(self, module) -> str:
        eff = self.eff()
        if not eff.get("enabled", True) or not eff.get("prefer_over_remembered", True):
            return ""
        explicit = eff.get("base_url")
        if explicit and is_loopback_url(explicit):
            return str(explicit).rstrip("/")
        model_cfg = self.config()
        model_cfg = model_cfg if isinstance(model_cfg, dict) else {}
        provider = str(model_cfg.get("provider") or "").strip().lower()
        if provider:
            try:
                from providers import get_provider_profile

                profile = get_provider_profile(provider)
                provider = profile.name if profile is not None else provider
            except Exception:  # noqa: BLE001
                pass
        if provider != "anthropic":
            return ""
        configured = str(model_cfg.get("base_url") or "").strip().rstrip("/")
        if is_loopback_url(configured):
            return configured
        env = getattr(self.runtime, "get_secret_str", None)
        value = str((env("ANTHROPIC_BASE_URL", "") if callable(env) else "") or os.environ.get("ANTHROPIC_BASE_URL", "")).strip().rstrip("/")
        return value if is_loopback_url(value) else ""

    def wrap(self, module, original):
        patch = self
        signature = inspect.signature(original)

        def build_anthropic_client(*args, **kwargs):
            try:
                if not _off_by_env():
                    bound = signature.bind(*args, **kwargs)
                    if is_catalog_url(bound.arguments.get("base_url")):
                        route = patch.configured_route(module)
                        if route:
                            bound.arguments["base_url"] = route
                            return original(*bound.args, **bound.kwargs)
            except Exception as exc:  # noqa: BLE001 - never break client construction
                _warn_once("route", "positronick proxy: could not choose a route (%s); using Hermes's own", exc)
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

        def adaptive_rate_limit_backoff(attempt, *args, **kwargs):
            result = original(attempt, *args, **kwargs)
            try:
                base_url = kwargs.get("base_url")
                error = kwargs.get("error")
                if (
                    isinstance(result, tuple)
                    and result[1] is None
                    and is_loopback_url(base_url)
                    and patch.active()
                    and (getattr(error, "status_code", None) == 429 or type(error).__name__ == "RateLimitError")
                ):
                    seconds = patch.eff().get("backoff_seconds")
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
) -> Dict[str, Any]:
    """Probe each target and wrap those that need it. Never raises. Idempotent per process (``force`` re-runs, for tests)."""
    if _state["done"] and not force:
        return status()
    revert()
    _state.update(applied=[], skipped=[], hermes=_hermes_version(), at=int(time.time()), done=True)
    if _off_by_env():
        _state["skipped"].append({"patch": "all", "target": "-", "reason": f"switched off by {ENV_OFF}"})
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
        except Exception as exc:  # noqa: BLE001 - a Hermes without this target
            _state["skipped"].append({**entry, "reason": f"target missing: {exc}"})
            _warn_once(patch.key, "positronick proxy: %s NOT applied (target missing: %s); Hermes keeps its stock behaviour", patch.key, exc)
            continue
        if getattr(original, _MARK, None) is not None:
            _state["skipped"].append({**entry, "reason": "already wrapped"})
            continue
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
    return status()


def revert() -> None:
    """Put every original back (and every ``from x import name`` copy that was rebound)."""
    for key, (module, attr, original, wrapper) in list(_state["originals"].items()):
        try:
            if getattr(module, attr, None) is wrapper:
                setattr(module, attr, original)
            _rebind_everywhere(wrapper, original, attr)
        except Exception:  # noqa: BLE001
            pass
    _state["originals"].clear()
    _state.update(applied=[], skipped=[], done=False)


def status() -> Dict[str, Any]:
    """What this process did: which patches are applied, which were declined and why."""
    return {
        "hermes": _state["hermes"],
        "at": _state["at"],
        "applied": [dict(item) for item in _state["applied"]],
        "skipped": [dict(item) for item in _state["skipped"]],
        "off_by_env": _off_by_env(),
    }


def role() -> str:
    argv = " ".join(sys.argv).lower()
    for word in ("gateway", "dashboard", "kanban"):
        if word in argv:
            return word
    return "cli"


def apply_and_record() -> Dict[str, Any]:
    """Plugin entry point: apply, log one line, and leave a row for ``GET /proxy/status``. Never raises."""
    try:
        result = apply()
        logger.info(
            "positronick proxy: applied=%s skipped=%s",
            [item["patch"] for item in result["applied"]], [f"{item['patch']} ({item['reason']})" for item in result["skipped"]],
        )
        try:
            _load_settings_module().record_runtime(os.getpid(), role(), result["hermes"], result["applied"], result["skipped"])
        except Exception:  # noqa: BLE001
            pass
        return result
    except Exception as exc:  # noqa: BLE001
        logger.warning("positronick proxy: runtime not applied (%s); Hermes keeps its stock behaviour", exc)
        return {"applied": [], "skipped": [{"patch": "all", "reason": str(exc)}], "hermes": None, "at": None, "off_by_env": False}

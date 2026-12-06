"""Shared test-isolation helpers (t_6be67385: the suite must pass in any module order).

``prime_helpers(plugin)``: a test that saves ``sys.modules`` entries in ``setUp`` and puts them back in ``tearDown`` pops every helper that was
not loaded when it started. ``__init__.py`` loads six of the eight helpers; ``positronick_proxy_settings`` and ``positronick_memory_review`` come
only from ``dashboard/plugin_api.py`` or another test. ``plugin_api`` is loaded once and cached, and keeps the objects it first found, so a pop
leaves a later file patching a ``sys.modules`` copy that the routes no longer use (a 200 where the test expects the 503 it forced; or a
``KeyError`` for the helper in the hot-load tests that run first). Loading all eight before the save makes the restore a no-op for them.
"""


def prime_helpers(plugin) -> None:
    """Load every helper of the loaded ``plugin`` module (``plugin.HELPER_MODULES``) under its canonical name, reusing current copies."""
    for name, filename in plugin.HELPER_MODULES:
        plugin._load_helper(name, filename)


def snapshot_runtime(runtime):
    """Return a function that puts ``positronick_proxy_runtime`` back as it is now: the functions the hot-load tests replace on the module
    (``apply_and_record``, ``revert``) and its ``_state`` (their fake registrations leave liveness probes and ``released`` behind, so a later
    ``proxy_runtime`` test sees a runtime that reads as released, or reverts with a lambda). Shared by every file: it is one module object.

    It also clears the liveness probes at once: any earlier ``plugin.register()`` in the process (a ``test_delivery_watch`` test with a context that
    has no tool handle leaves a probe that always answers alive) would keep ``release()`` from ever reverting, and the tests that count
    registrations need a clean slate. What was there is put back in ``restore``."""
    attrs = {name: runtime.__dict__[name] for name in ("apply_and_record", "revert") if name in runtime.__dict__}
    state = {key: (list(value) if isinstance(value, list) else dict(value) if isinstance(value, dict) else value) for key, value in runtime._state.items()}

    runtime.set_alive(None)
    runtime._state["released"] = False

    def restore():
        for name, value in attrs.items():
            setattr(runtime, name, value)
        runtime._state.clear()
        runtime._state.update({key: (list(value) if isinstance(value, list) else dict(value) if isinstance(value, dict) else value)
                              for key, value in state.items()})
    return restore

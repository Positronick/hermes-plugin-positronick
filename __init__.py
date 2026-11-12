"""Positronick Agent companion plugin (spike v0.1).

The agent half is deliberately empty: v0.1 adds no hooks, tools, slash commands or CLI commands. Everything it does lives in
`dashboard/plugin_api.py`, which Hermes mounts at /api/plugins/positronick/ once the plugin is enabled.
"""


def register(ctx) -> None:  # noqa: ARG001 - the documented entry point; nothing to register yet
    return None

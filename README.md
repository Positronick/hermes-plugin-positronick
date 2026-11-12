# hermes-plugin-positronick (spike v0.1)

Positronick Agent's companion plugin for Hermes. **v0.1 adds one thing:** a read-only, cached view of positronick.com's public
marketplace catalog, so the phone and web app can show Official / Verified seals (the desktop app reads it through its own shell).

## What it adds to a Hermes home
- `<HERMES_HOME>/plugins/positronick/` (files only: `plugin.yaml`, `__init__.py`, `dashboard/…`).
- `positronick` in `plugins.enabled` of the config of the profile it was enabled for (Hermes does this, `--enable`).
- Three GET routes under `/api/plugins/positronick/` (behind Hermes's normal dashboard auth): `/health`, `/catalog/listings`, `/catalog/skill-index`.
- Nothing else: no hooks, tools, slash commands, CLI commands, dashboard tab, database or data folder.

## What it does, exactly
- Fetches `https://positronick.com/api/listings` and `/.well-known/skills/index.json` (fixed paths, no caller-supplied URL/path/query),
  GET only, anonymous (no cookies, no credentials, `trust_env=False`), no redirects, 8 s timeout, size cap, 5-minute cache,
  last good copy (up to 24 h) served as `stale` when positronick.com is down.
- Never reads your config, `.env`, sessions or any other plugin's data. Runs in-process like every Hermes plugin (not sandboxed).

## Install / undo (dev home shown; use the real one only with explicit OK)
```sh
export HERMES_HOME=$HOME/hermes-dev-data
hermes plugins install <git-url-or-owner/repo> --ref <40-hex commit> --enable     # install
hermes plugins remove positronick                                                  # undo
```

## Tests
```sh
HERMES_HOME=$(mktemp -d) <hermes python> -m unittest discover -s tests -v
```

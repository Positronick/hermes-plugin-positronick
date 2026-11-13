# hermes-plugin-positronick (v0.2)

Positronick Agent's companion plugin for Hermes.

- **v0.1** added a read-only, cached view of positronick.com's public marketplace catalog, so the phone and web app can
  show Official / Verified seals (the desktop app reads it through its own shell).
- **v0.2** adds **ticket meta**: plugin-owned size / due date / milestone for a kanban ticket, two bot tools, four REST
  routes and one short system-prompt section. The catalog routes are unchanged.

## What it adds to a Hermes home
- `<HERMES_HOME>/plugins/positronick/` (files only: `plugin.yaml`, `__init__.py`, `ticket_meta.py`, `dashboard/…`).
- `<ROOT home>/plugin-data/positronick/data.db` — the ticket-meta sqlite database (WAL). **This is the one folder to
  delete by hand** to drop every stored value. It lives at the Hermes *root* home, not inside the active profile, so a
  tool running in profile `scout` and the dashboard read the same file. `hermes plugins remove positronick` deletes the
  code, not this data.
- `positronick` in `plugins.enabled` of the config of the profile it was enabled for (Hermes does this, `--enable`).
- REST routes under `/api/plugins/positronick/` (behind Hermes's normal dashboard auth):
  `/health`, `/catalog/listings`, `/catalog/skill-index`, `/ticket-meta`, `/ticket-meta/export`,
  `/ticket-meta/{board}/{task_id}`, `/ticket-meta/prune`.
- Two agent tools in toolset `positronick` (`ticket_meta_get`, `ticket_meta_set`) and one system-prompt section. No
  hooks, slash commands, CLI commands or dashboard tab.

## Ticket meta (v0.2)
### What it stores
For one `(board, task_id)` row: `size` (`S`/`M`/`L`/`XL`), `due` (`YYYY-MM-DD`, 2000–2100), `milestone` (boolean),
plus `updated_at` (unix ms) and `updated_by`.

Each field is **tri-state**:
| Stored | Meaning |
| --- | --- |
| SQL `NULL` | no plugin value — the plugin has nothing to say about this field |
| `""` (size, due) or `false` (milestone) | explicitly none |
| a value | set |

Clearing a field from a tool means passing `""` (size, due) or `false` (milestone); from REST, JSON `null` returns the
column to “no plugin value”. A row whose fields are all `NULL` is kept with its last `updated_at`/`updated_by`; on read
it is indistinguishable from “never set”.

### REST
- `GET /ticket-meta?board=<slug>[&ids=a,b]` → `{"items": {task_id: {size, due, milestone, updated_at, updated_by}}}`
  (`milestone` is `true`/`false`/`null`; `ids` is capped at 500).
- `PUT /ticket-meta/{board}/{task_id}` with `{size?, due?, milestone?, if_updated_at?}` → `{"ok": true, "item": {...}}`.
  Only keys sent change. `if_updated_at` is an optimistic-concurrency check: a mismatch, or a non-null value for a row
  that does not exist, returns `409 {"ok": false, "error": ..., "current": ...}`. `updated_by` is `"app"`.
- `GET /ticket-meta/export[?board=<slug>]` → `{"items": [{board, task_id, size, due, milestone, updated_at, updated_by}, ...]}`.
- `POST /ticket-meta/prune` with `{board, live_ids, dry_run? (default true), allow_empty?}` → rows of that board whose
  `task_id` is not in `live_ids` are reported as `would_delete`, or deleted (`deleted`) when `dry_run` is `false`. An
  empty `live_ids` is refused unless `allow_empty: true` is also sent.

### Bot tools
`ticket_meta_get(task_id?, board?)` and `ticket_meta_set(task_id?, board?, size?, due?, milestone?)`. `task_id`/`board`
default to `HERMES_KANBAN_TASK`/`HERMES_KANBAN_BOARD` (then `default`). `ticket_meta_set` records `updated_by` from
`HERMES_PROFILE_NAME`, else `HERMES_PROFILE`, else the profile named by the session's own Hermes home
(`<root>/profiles/<name>`; the plain root home is `"default"`). Setting a ticket other than `HERMES_KANBAN_TASK` first
verifies it exists via `kanban_show` and refuses otherwise.

### Limits
- Hermes Desktop, the Hermes CLI and `hermes kanban` export do **not** show these fields: they are plugin-owned, visible
  through the two tools and the four routes only.
- Only profiles with the plugin installed see the tools (and only sessions started after enabling it see the prompt
  section).
- There is no delete hook, so a deleted kanban ticket leaves an orphan row. `POST /ticket-meta/prune` is manual; nothing
  prunes automatically.
- Validation is shared: unknown fields are rejected, so a typo never silently stores nothing.

## What v0.1's catalog proxy does, exactly
- Fetches `https://positronick.com/api/listings` and `/.well-known/skills/index.json` (fixed paths, no caller-supplied URL/path/query),
  GET only, anonymous (no cookies, no credentials, `trust_env=False`), no redirects, 8 s timeout, size cap, 5-minute cache,
  last good copy (up to 24 h) served as `stale` when positronick.com is down.
- Never reads your config, `.env`, sessions or any other plugin's data. Runs in-process like every Hermes plugin (not sandboxed).

## Install / undo (dev home shown; use the real one only with explicit OK)
```sh
export HERMES_HOME=$HOME/hermes-dev-data
hermes plugins install <git-url-or-owner/repo> --ref <40-hex commit> --enable     # install
hermes plugins remove positronick                                                  # undo (ticket meta data stays)
```

## Tests
```sh
HERMES_HOME=$(mktemp -d) <hermes python> -m unittest discover -s tests -v
```
All tests run against a temp `HERMES_HOME`; none read or write a real Hermes home.

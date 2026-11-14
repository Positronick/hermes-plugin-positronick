# hermes-plugin-positronick (v0.4)

Positronick Agent's companion plugin for Hermes.

- **v0.1** added a read-only, cached view of positronick.com's public marketplace catalog, so the phone and web app can
  show Official / Verified seals (the desktop app reads it through its own shell).
- **v0.2** adds **ticket meta**: plugin-owned size / due date / milestone for a kanban ticket, two bot tools, four REST
  routes and one short system-prompt section. The catalog routes are unchanged.
- **v0.3** adds **pins**: plugin-owned chat pins (a message pinned in a chat, or saved for later) with tombstones and a
  monotonic change number, one read-only bot tool and REST routes. Ticket meta and the catalog are unchanged.
- **v0.4** adds the **proxy** setting: whether a bot's Anthropic API calls go through a loopback proxy (such as
  TeamClaude on `127.0.0.1:3456`). Storage, validation and REST routes live here; `proxy_runtime.py` applies it inside
  Hermes processes. The setting only ever accepts a loopback URL, and the plugin does no client impersonation.

## What it adds to a Hermes home
- `<HERMES_HOME>/plugins/positronick/` (files only: `plugin.yaml`, `__init__.py`, `ticket_meta.py`, `pins.py`,
  `proxy_settings.py`, `proxy_runtime.py`, `dashboard/…`).
- `<ROOT home>/plugin-data/positronick/data.db` — the plugin sqlite database (WAL) holding ticket meta, pins and proxy
  settings. **This is the one folder to delete by hand** to drop every stored value. It lives at the Hermes *root* home,
  not inside the active profile, so a tool running in profile `scout` and the dashboard read the same file. `hermes
  plugins remove positronick` deletes the code, not this data.
- `positronick` in `plugins.enabled` of the config of the profile it was enabled for (Hermes does this, `--enable`).
- REST routes under `/api/plugins/positronick/` (behind Hermes's normal dashboard auth):
  `/health`, `/catalog/listings`, `/catalog/skill-index`, `/ticket-meta`, `/ticket-meta/export`,
  `/ticket-meta/{board}/{task_id}`, `/ticket-meta/prune`, `/pins`, `/pins/export`, `/pins/{pin_id}`,
  `/pin-keep/{chat}`, `/proxy`, `/proxy/global`, `/proxy/effective`, `/proxy/status`, `/proxy/bot/{name}`.
- Three agent tools in toolset `positronick` (`ticket_meta_get`, `ticket_meta_set`, `pins_list`) and one system-prompt
  section. No hooks, slash commands, CLI commands or dashboard tab.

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

## Pins (v0.3)
A pin is one message pinned in a chat (`scope: "chat"`) or saved for later (`scope: "saved"`). Each row stores the
client-made 26-character id, `scope`, `bot` (profile), `chat` (session id), `message_uid`, an optional `row_id` hint,
`role` (`user`/`assistant`), the message `snapshot` (at most 4000 characters; longer is rejected, never truncated), a
`snippet` (at most 300), an optional `msg_at` (unix ms), an optional `note` (at most 1000), `created_at`, `updated_at`,
`deleted_at`, `seq` and `updated_by`.

- **Compare-and-set:** `updated_at` always moves forward (previous + 1 when the clock gives the same millisecond), so it
  is the token to pass as `if_updated_at`. A blind overwrite of an existing id is refused; a stale token is a `409` with
  the current row.
- **Tombstones:** deleting sets `deleted_at` instead of removing the row. A deleted id is never revived; the client makes
  a new id. Deleting twice is idempotent (no `seq` bump).
- **Change feed:** every insert/update/delete takes `MAX(seq) + 1` in the same transaction. `GET /pins?since=N` returns
  every change after `N` in order, tombstones included, so a client can remove pins it no longer sees.
- **One live pin per message:** a unique index on `(scope, chat, message_uid)` where `deleted_at IS NULL` makes two
  devices pinning the same message converge on one pin; a second `PUT` with a different id is a `409` whose `current` is
  the existing pin.
- **Keep flag:** `pin_keep` records whether Hermes' session "pinned" flag was set by us (`set_by_us`), so the app can
  clear it later.

### REST
- `GET /pins?chat=&since=&bot=` → `{"pins": [...], "seq": N}`. Without `since`, live pins only; with `since`, every
  change after that seq (tombstones included). `bot` filters by profile.
- `GET /pins/export` → `{"pins": [all rows incl. tombstones], "keep": [...], "seq": N}`.
- `PUT /pins/{pin_id}` with the fields plus optional `if_updated_at` → `{"ok": true, "pin": {...}}`; `409` with
  `current` on a stale token or a duplicate live message; `400` on bad input. `updated_by` is `"app"`.
- `DELETE /pins/{pin_id}[?if_updated_at=]` → `{"ok": true, "pin": {...}}`; `404` for an unknown id, `409` when the
  optional token is stale.
- `PUT /pin-keep/{chat}` with `{"set_by_us": bool}` → `{"ok": true}`; `GET /pin-keep/{chat}` → `{"set_by_us": bool|null}`.

### Bot tool
`pins_list(chat?, bot?)` returns up to 50 live pins, newest first, as `{id, scope, bot, chat, role, snippet, note,
msg_at}` — the message body is not included.

## Proxy (v0.4)
A **proxy** setting decides how a bot's Anthropic API calls are routed: through a local proxy such as TeamClaude on
`127.0.0.1:3456`, or directly to Anthropic. Storage, validation and the routes live in `proxy_settings.py`; the
behaviour is applied inside Hermes processes by `proxy_runtime.py`.

- **Precedence:** built-in default < `global` < `bot:<profile>`. A field left `NULL` (cleared with JSON `null`) means
  “inherit”, so a bot with no override follows `global`, and `global` with no override follows the default
  (`enabled: true`, `base_url: null`, `backoff_seconds: 30`, `prefer_over_remembered: true`).
- **Loopback only:** `base_url` accepts `http`/`https` and exactly `127.0.0.1`, `localhost` or `[::1]`, with an optional
  port and path (a trailing slash is stripped). Nothing else is stored, so the setting can never point Hermes's
  Anthropic key at a non-loopback host. There is no client impersonation: the plugin does not change the user agent,
  `x-app` header or system prompt.
- **Reads on the hot path:** `effective(profile)` caches the two rows (global and bot) per process for 2 seconds and
  never raises; on any error it returns the defaults with `"source"` all `"default"` and a short `"error"`.
- **Compare-and-set:** `updated_at` always moves forward, so pass it as `if_updated_at`; a stale token is a `409` with
  the current row.

### How it is applied (and why it cannot hurt a Hermes update)
Hermes has no plugin hook that reaches the Anthropic base URL, so `proxy_runtime.py` wraps four functions when the plugin
registers (once per Hermes process; gateway, dashboard and CLI each do it):

| What | Hermes function | Effect |
|---|---|---|
| Accept a loopback URL | `hermes_cli.runtime_provider._anthropic_base_url_override_ok` | `127.0.0.1`, `localhost`, `[::1]` (http/https) are no longer ignored. Nothing else is added. |
| Where the URL comes from | `hermes_cli.runtime_provider._anthropic_cfg_base_url` | The plugin's own `base_url` setting, then the config's `model.base_url`, then a loopback `ANTHROPIC_BASE_URL`. |
| Loopback beats a remembered route | `agent.anthropic_adapter.build_anthropic_client` | A client about to be built for `api.anthropic.com` (a session remembered it, or a legacy session was adopted) is built for the configured loopback URL instead. |
| Short wait on a loopback 429 | `agent.retry_utils.adaptive_rate_limit_backoff` | A rate-limit answer from a loopback URL waits `backoff_seconds` (default 30) instead of retrying at once. |

- **Probe before wrap.** Each target must exist, have the expected signature and still show the stock behaviour. A Hermes
  that already honours loopback (or already waits on a loopback 429) is left alone: "already supported".
- **Fail closed.** If a target moved or changed, that patch is skipped, one warning is logged and the reason is recorded;
  Hermes behaves exactly as stock. A bug inside a wrapper falls back to the original function.
- **See it.** `GET /proxy/status` lists, per Hermes process, which patches were applied and which skipped and why.
- **Switch off.** `POSITRONICK_PROXY=off` in the environment (no patch at all), or `enabled: false` in the settings
  (the wrappers pass through to stock at call time).
- **Not covered.** The client is rewritten when it is built; `agent.base_url` as shown by pricing/model metadata may still
  name `api.anthropic.com` for a remembered route. Model listing and `doctor` connectivity checks are untouched. A proxy
  that requires a particular client identity is not served: the plugin never changes the user agent, `x-app` or the system prompt.

### REST
- `GET /proxy` → `{"global": row|null, "bots": {name: row}, "defaults": {...}}`.
- `PUT /proxy/global` with `{enabled?, base_url?, backoff_seconds?, prefer_over_remembered?, if_updated_at?}` →
  `{"ok": true, "settings": {...}}`; `409 {"ok": false, "error", "current"}` on a stale token; `400` on bad input.
- `PUT /proxy/bot/{name}` / `DELETE /proxy/bot/{name}` → the same update for one profile, or `{"ok": true, "deleted": bool}`.
- `GET /proxy/effective?bot=<name>` → `{"effective": {…, "source": {field: "default"|"global"|"bot"}}}`.
- `GET /proxy/status` → what each Hermes process did with the runtime patches (`pid`, `role`, `hermes`, `started_at`,
  `applied`, `skipped`, `alive`).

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

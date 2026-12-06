# hermes-plugin-positronick (v0.5)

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
- **v0.5** adds the **memory review**: the memory changes a bot's background review proposes (every `patch` / `remove`
  Hermes stages instead of applying) are applied or dropped by fixed rules, logged, and can be undone. Three REST routes
  and `memory_review.py`; no bot tool, no hook, no config change. See "Memory review (v0.5)".
- **v0.5** also adds **bot delivery receipts**: a `message_agent` send is followed to its end and reported as one event and one
  read endpoint (see "Bot delivery receipts (v0.5)"). It adds one observer hook, `post_tool_call`.

## What it adds to a Hermes home
- `<HERMES_HOME>/plugins/positronick/` (files only: `plugin.yaml`, `__init__.py`, `ticket_meta.py`, `pins.py`,
  `proxy_settings.py`, `proxy_runtime.py`, `memory_review.py`, `delivery_watch.py`, `dashboard/…`).
- `<ROOT home>/plugin-data/positronick/data.db` — the plugin sqlite database (WAL) holding ticket meta, pins, proxy
  settings and the memory-review log. **This is the one folder to delete by hand** to drop every stored value. It lives at the Hermes *root* home,
  not inside the active profile, so a tool running in profile `scout` and the dashboard read the same file. `hermes
  plugins remove positronick` deletes the code, not this data.
- `positronick` in `plugins.enabled` of the config of the profile it was enabled for (Hermes does this, `--enable`).
- REST routes under `/api/plugins/positronick/` (behind Hermes's normal dashboard auth):
  `/health`, `/catalog/listings`, `/catalog/skill-index`, `/ticket-meta`, `/ticket-meta/export`,
  `/ticket-meta/{board}/{task_id}`, `/ticket-meta/prune`, `/pins`, `/pins/export`, `/pins/{pin_id}`,
  `/pin-keep/{chat}`, `/proxy`, `/proxy/global`, `/proxy/effective`, `/proxy/status`, `/proxy/bot/{name}`, `/memory-review/sweep`, `/memory-review/log`,
  `/memory-review/undo/{decision_id}`, `/deliveries/{delivery_id}?bot=<name>`.
- Three agent tools in toolset `positronick` (`ticket_meta_get`, `ticket_meta_set`, `pins_list`) and one system-prompt
  section. One `post_tool_call` observer hook (the delivery watcher, below); no slash commands, CLI commands or dashboard tab.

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
- **Loopback only, and only `127.0.0.1`:** `base_url` accepts `http`/`https` and exactly the literal `127.0.0.1`, with an
  optional port and path (a trailing slash is stripped). `localhost` and `::1` are refused: `localhost` can resolve to a
  different listener, and Hermes itself trusts only `127.0.0.1`. Nothing else is stored, so the setting can never point
  Hermes's Anthropic key at another host. There is no client impersonation: the plugin does not change the user agent,
  `x-app` header or system prompt.
- **`enabled` is a kill switch:** a global `enabled: false` wins over any bot row (a bot cannot switch back on what global
  switched off); a bot can still opt out when global is on.
- **Fails closed.** `effective(profile)` runs on every Anthropic request, so it reads once per two seconds per process
  through a read-only connection (the failure is cached for the same two seconds). When the settings cannot be read
  (database locked, tables missing, bad path) it answers `enabled: false` with an `"error"`: Hermes keeps its stock
  behaviour, never a silent "on". A profile name that is not a valid scope has no row of its own and gets the global
  settings.
- **Compare-and-set:** `updated_at` always moves forward, so pass it as `if_updated_at`; a stale token is a `409` with
  the current row.
- **Who is redirected:** the explicit `base_url` applies to bots whose provider is Anthropic (or unset/`auto`), plus bots
  with an explicit `enabled: true` row; a bot on xAI/OpenRouter/etc. is not touched by it. A route that comes from the
  bot's own `model.base_url` or `ANTHROPIC_BASE_URL` still needs `model.provider: anthropic`.
- **Who can change it:** anyone with the dashboard token can `PUT /proxy/global`, and can already write `model.base_url`
  and the environment through `PUT /api/config` (`hermes_cli/web_routers/config_env.py`), so the setting adds no new
  power; it can only name a port on `127.0.0.1`.

### How it is applied (and why it cannot hurt a Hermes update)
Hermes has no plugin hook that reaches the Anthropic base URL, so `proxy_runtime.py` wraps four functions when the plugin
registers (once per Hermes process; gateway, dashboard and CLI each do it):

| What | Hermes function | Effect |
|---|---|---|
| Accept a loopback URL | `hermes_cli.runtime_provider._anthropic_base_url_override_ok` | `127.0.0.1` (http/https) is no longer ignored. Nothing else is added. |
| Where the URL comes from | `hermes_cli.runtime_provider._anthropic_cfg_base_url` | The plugin's own `base_url` setting, then the config's `model.base_url`, then a `127.0.0.1` `ANTHROPIC_BASE_URL`. |
| Loopback beats a remembered route | `agent.anthropic_adapter.build_anthropic_client` | A client about to be built for `api.anthropic.com` (a session remembered it, or a legacy session was adopted) is built for the configured loopback URL instead. If building that client fails, the error reaches Hermes; it is never retried against `api.anthropic.com`. |
| Short wait on a loopback 429 | `agent.retry_utils.adaptive_rate_limit_backoff` | A rate-limit answer from a loopback URL, or from a redirected session, waits `backoff_seconds` (default 30) instead of retrying at once. |

- **Probe before wrap.** Each target must exist, have the expected signature and still show the stock behaviour. A Hermes
  that already honours loopback (or already waits on a loopback 429) is left alone: "already supported".
- **Fail closed.** If a target moved or changed, that patch is skipped, one warning is logged and the reason is recorded;
  Hermes behaves exactly as stock. A bug in the route lookup falls back to the original function (logged every time).
- **See it.** `GET /proxy/status` lists, per Hermes process, which patches were applied and which skipped and why, plus
  `fail_closed` reasons (for example "settings unreadable") and whether the plugin is still `alive`.
  The body also has `settings_store` (`database`, `global_row`, `bot_rows`, `note`): with no `data.db`, or no stored row,
  **defaults apply and the default is ON**, so deleting `data.db` also deletes a stored "off". That is kept on purpose (a
  fresh install must work with no setup) and the `note` says so.
- **After `plugins disable`/`remove` in a running process** the wrappers pass through at once (and are put back when the last
  registration unloads), and that process's row says so: `applied` empty, a `skipped` entry "plugin unloaded in this process
  ... restart Hermes to apply the plugin again". `alive` stays false until a new registration. An unreadable settings folder
  does not break `GET /proxy/status`: `settings_store` carries the reason in `error`.
- **Several registrations.** A gateway may load the plugin once per profile scope. The wrappers stay on while any of those
  registrations is alive and are put back only when the last one unloads.
- **Error bodies.** A refused write (400) or stale write (409) carries the sentence under both `error` and `detail`, so the
  app's transport can show it.
- **Switch off.** `POSITRONICK_PROXY=off` in the environment (no patch at all), or `enabled: false` in the settings
  (the wrappers pass through to stock within two seconds).
- **Hot install, update and remove (`hermes plugins install/enable/update/remove`).** A running gateway re-discovers
  plugins, so the new `register()` runs next to the old version's modules. It therefore (1) reverts the old copy's
  wrappers and replaces every helper module whose file changed (a fingerprint check), (2) makes the settings tables ready
  before it wraps anything and stays OFF, saying why in `/proxy/status`, when it cannot, and (3) ties the wrappers to the
  plugin's registrations: once Hermes disposes them (`remove`/`disable`) the wrappers pass through to stock and, on a
  Hermes with `on_unload`, are reverted. Still restart the gateway after an install or update: it is the only way to be sure
  of a clean process, and the dashboard needs its restart to mount new routes.

### What a redirected session looks like (F7)
A session that remembered `api.anthropic.com` has its client rebuilt for the proxy, but the agent object still holds
`api.anthropic.com`. Hermes keys these decisions on the agent's URL, so they treat the session as direct Anthropic:
- **429 wait:** aligned by the plugin (the wait applies to redirected sessions too; tested).
- **Context-length lookups and saved limits** (`agent/agent_init.py:1894`, `agent/turn_overflow.py:327-333`,
  `agent/turn_usage.py:176`) and **cost/billing attribution** (`agent/turn_usage.py:226,276`): the Anthropic catalog entry,
  which is right because the proxy fronts Anthropic; a session routed to the proxy from the start is keyed to `127.0.0.1`
  (unknown pricing).
- **Request body and betas** are built from the same agent URL: native-Anthropic rules. On a Hermes that adds
  Claude-Code-style identity for loopback clients (a local patch, not this plugin) the headers follow the client's URL
  (loopback) and the body transform follows the agent's URL (catalog), so a redirected session can differ from a normally
  routed one. That is a property of that patch, not something this plugin changes.
- Not covered: model listing and `doctor` connectivity checks; a proxy that needs a particular client identity is not
  served (the plugin never changes the user agent, `x-app` or the system prompt).

### REST
- `GET /proxy` → `{"global": row|null, "bots": {name: row}, "defaults": {...}}`.
- `PUT /proxy/global` with `{enabled?, base_url?, backoff_seconds?, prefer_over_remembered?, if_updated_at?}` →
  `{"ok": true, "settings": {...}}`; `409 {"ok": false, "error", "current"}` on a stale token; `400` on bad input.
- `PUT /proxy/bot/{name}` / `DELETE /proxy/bot/{name}` → the same update for one profile, or `{"ok": true, "deleted": bool}`.
- `GET /proxy/effective?bot=<name>` → `{"effective": {…, "source": {field: "default"|"global"|"bot"}}}`.
- `GET /proxy/status` → what each Hermes process did with the runtime patches (`pid`, `role`, `hermes`, `started_at`,
  `applied`, `skipped`, `alive`).

## Memory review (v0.5)
Hermes's unattended background review may `add` a memory entry, but every `patch` / `remove` it proposes is staged under
`<profile home>/pending/memory/<id>.json` and waits for `/memory approve|reject`. The review sweeps one profile's staged
records and decides each by the first rule that matches:

| Rule | Shape | Verdict |
|---|---|---|
| R0 `legacy` | a destructive op without `matched_entry` (staged before entry pinning) | **reject**: Hermes refuses to apply it |
| R1 `stale` | a pinned `matched_entry` is no longer in the target | **reject** |
| R2 `duplicate` | every destructive op is a `remove` of an entry that, after whitespace collapse and casefold, another entry that stays repeats | **apply** |
| otherwise | | **the judge** (below) |

There is no rule that applies a change because it only adds words: inserted words can flip a meaning (`do not push to main`
→ `do not hesitate to push to main`, `likes tea` → `never likes tea`). Such a change goes to the judge like any other,
with one extra line in the user message, `Plugin check: the change only adds words …`, a fact the judge weighs and
not a verdict (the system prompt says added words can still reverse a meaning). Only an exact duplicate removal (R2) or a
judge APPLY changes memory. (v0.5 first shipped this as rule R3 `adds-only`; the safety review found the flip.)

- **The judge.** One auxiliary-LLM call per record the rules leave (`agent.auxiliary_client.call_llm`, `task="approval"`,
  `temperature=0`, `max_tokens=200`, the timeout of `auxiliary.approval`; the same route smart approval uses, so no new
  setting). The system prompt is a fixed constant (`JUDGE_SYSTEM_PROMPT`); the record's text goes only into the user
  message, in `<current_entries>`, `<before>` / `<after>`, `<removed>` and `<added>` blocks with every delimiter tag
  removed from the text. The answer must be one line, `APPLY: <reason>`, `REJECT: <reason>` or `UNSURE: <reason>` (reason
  1-140 characters), on the first non-empty line. **APPLY** applies the change; **REJECT** and **UNSURE** reject it (the
  log keeps the payload); the reason is saved with `rule = judge`. An empty, garbled or late answer, an error, or a
  process without the auxiliary client **holds** the record: it stays pending and the next sweep asks again. The judge
  is called at most `limit` times per sweep, and never for a record held earlier (a person's own write, an unreadable
  record, an unreadable memory file). If anything raises while one record is handled, that record stays pending and the
  sweep goes on to the next.
- **What it may write.** Only `<profile home>/memories/MEMORY.md` / `USER.md`, and only through Hermes's own
  `apply_memory_pending` (the entry is pinned, scanned, budget-checked and written under Hermes's file lock). It discards
  a staged record only after an apply or a reject it logged. It decides records that a background review staged
  (`origin: background_review`); a person's own staged write is left for them. It never reads or touches
  `pending/skills`, another profile's files or `config.yaml`. A profile name must be a plain Hermes profile id (`default`
  is the root home).
- **Log.** Every apply and every reject is a row of `memory_review_log` in the plugin database (schema v4; v5 adds `hold_hash`) before anything
  changes: the whole payload, the text before and the text after. A reject keeps its payload, so nothing proposed is
  lost. A failed apply (Hermes refused: over budget, entry changed) leaves the record pending and logs `failed`. When Hermes refused for the **memory budget** (its own failure class `over_budget`, not the wording of the error), the `failed` row also keeps a fingerprint of that target's entries and char limit (`hold_hash`, schema v5): the next sweeps hold the record with `memory full: waiting for room` and make **no judge call** until the memory or the limit changes; then the rules and the judge run again from scratch (the earlier verdict is not reused: it was about the old entries) and the retry reuses the same row. Any other refusal is judged again on the next sweep, as before. A memory file
  that exists but cannot be read holds every record of that target (reason `memory file unreadable`), as Hermes's own
  apply refuses it too. Known gap: if the process dies between a successful apply and its `applied` row, the next sweep
  logs that record as a `stale` reject; memory is right and nothing is applied twice, but that change has no undo.
- **Undo.** `POST /memory-review/undo/{decision_id}` puts an applied change back with one atomic Hermes batch, built in
  reverse order. It works once, for applied rows only. It refuses, and changes nothing, when an entry the apply produced
  is gone (`memory changed since; nothing was undone`) or Hermes refuses (over budget); the refusal returns the old text.
  A removed entry comes back at the end of the file, so the order can differ.
- **Routes** (behind the dashboard's auth): `POST /memory-review/sweep?profile=&dry_run=` (one call decides at most 10
  records, oldest first, and reports `remaining`; `409 {"error":"busy"}` while another sweep of that profile runs; `400`
  for a bad profile), `GET /memory-review/log?profile=&since=<epoch s>` (rows without the payload),
  `POST /memory-review/undo/{decision_id}`. Nothing runs by itself: the app calls the sweep. `dry_run=1` decides, and
  writes, rejects and logs nothing.
- **Each route serves only the profile it runs in.** Hermes runs a bot's plugin code in that bot's own plugin host
  (a child process with that bot's home and secrets) and strips `?profile=` on the way. So `profile` is optional: empty
  means the profile this process serves (`active_profile()`: `default` for the root home, `<name>` under `profiles/`),
  and the sweep and the log answer **`400 {"ok": false, "error": "wrong_profile", "detail": …}`** for any other valid
  name; `memory_review.sweep()` and `log()` raise `WrongProfile` for it, so the function itself never acts for another
  bot with this process's secrets. An undo of a row that belongs to another profile answers
  `200 {"ok": false, "error": "this change belongs to another bot; open it there", "before": […]}` and writes nothing.
  A home that is not a named profile (Hermes calls it `custom`) cannot be reviewed (`503`). To review a bot, call the
  routes through the dashboard with `?profile=<bot>`: Hermes forwards the request to that bot's host if the bot has
  enabled the plugin, and answers `404` if it has not (see "Installing for your bots").
- **Time budget.** One call stops asking the judge `CALL_TIME_BUDGET_SECS` (25 s) after it started: Hermes's
  plugin host answers `504` after 60 s, and a judge call that starts at 25 s can run up to 30 s (the aux timeout), with 5 s of margin. The records it did not get to stay pending with the reason `time budget of this
  call used; retried on the next call`, and `remaining` counts them, so a caller that loops on `remaining` asks again.
  Rules (R0-R2) cost no judge call and are still decided after the budget.
- **Kill switch.** `POSITRONICK_MEMORY_REVIEW=off` (also `0`, `false`, `no`) in the dashboard's environment makes every
  route answer `{"enabled": false}` and write nothing. The variable is read on every request, not once at import, but only
  from the environment of the running dashboard process: to set or remove it from outside (a launchd plist, a shell), restart the dashboard.
  A sweep already running finishes its batch.
- **Hermes internals check.** The review calls private Hermes names: `tools.memory_tool.apply_memory_pending`,
  `tools.memory_tool_store.FAILURE_CLASS`, `MemoryStore._read_raw_checked`, `hermes_constants.set_hermes_home_override`
  and `hermes_cli.profiles.get_profile_dir`. When the plugin loads and one of them is missing, `/health` does not list
  `memory_review` in `features` and every `/memory-review` route answers `{"enabled": false, "reason": "hermes internals changed"}`
  and writes nothing; the log line names the missing names. There is no version pin, and a change in what a name *does* cannot be detected: run `tests/` after each Hermes update.

## Bot delivery receipts (v0.5)
`delivery_watch.py` follows a `message_agent` send. A `post_tool_call` hook acts only on a `message_agent` result whose top-level
`status` is `queued` and whose `delivery_id` is 32-64 lowercase hex characters (a fan-out ack has none and is ignored). The hook
is O(1), reads no file and never raises. One daemon thread, `positronick-delivery-watch`, then reads the receipt file with Hermes's
`read_delivery_result` (0.5 s for 10 s, 2 s to 2 min, then 10 s) and sends `plugin.positronick.bot_delivery` through
`broadcast_plugin_event` on the first status and on every change: `{delivery_id, status, from, to, updated_at, session_id,
tool_call_id}`. `status` is `queued|claimed|settled|failed|cancelled|ambiguous`; a final state ends the watch.

- What is watched: only local `message_agent` sends that were queued and have a receipt file under a Hermes home on this machine.
- The endpoint: `GET /api/plugins/positronick/deliveries/{delivery_id}?bot=<name>` (`bot` required, `^[a-z0-9_-]{1,64}$`) answers
  `{delivery_id, status, from, to, updated_at}` to the bot that sent the delivery (the receipt's `author.id` is exactly `bot:<name>`).
  A bad id, an unknown id, another bot's delivery, a bad `bot` and an unreadable receipt all answer `200 {delivery_id, status: null}`,
  so they cannot be told apart. It is read-only and has no auth code of its own: it sits behind the dashboard's normal auth like
  every plugin route. `GET /health` shows `version` 0.5.0, `api` 5 and `bot_delivery` in `features`.
- Never sent, by the event or the endpoint: `message`, `reply`, the target's `session_id`, `principal_id`, `profile_home`.
- Caps: 32 watches (the 33rd drops the oldest), 30 s to find a receipt, 30 min per delivery, 60 s idle exit.
- Needs Hermes `>=0.23`: the event uses only `broadcast_plugin_event` (in v0.23.0). v0.23.1 has no session-scoped event, so the event goes to every client of the process.
- The thread stops on unload, when the plugin's tool handle goes inactive, and on a hot refresh of the helper.
- Local sends only: a send to another machine has no receipt file here. Events go to the clients connected to this process and are
  dropped when there are none. A client that connects later reads the endpoint instead; there is no receipt across machines.
- After `plugins remove` Hermes keeps the hook until the process restarts; the hook then does nothing. **Restart Hermes after an
  install, an update or a removal**: the routes are mounted once per process and the new hook is only taken at start.

## What v0.1's catalog proxy does, exactly
- Fetches `https://positronick.com/api/listings` and `/.well-known/skills/index.json` (fixed paths, no caller-supplied URL/path/query),
  GET only, anonymous (no cookies, no credentials, `trust_env=False`), no redirects, 8 s timeout, size cap, 5-minute cache,
  last good copy (up to 24 h) served as `stale` when positronick.com is down.
- Never reads your config, `.env`, sessions or any other plugin's data. Runs in-process like every Hermes plugin (not sandboxed).

## Installing for your bots
Hermes loads a user plugin for a bot (a profile other than the one the dashboard was launched with) only when **that
bot** has enabled it (`plugins.enabled` in the bot's `config.yaml`), and runs the plugin's routes in that bot's own
plugin host. So the memory review needs the plugin installed, and then enabled for each bot:

```sh
hermes -p <bot> plugins install <git-url-or-owner/repo> --ref <40-hex commit> --force --enable   # per bot
```
(Use the dev home for a rehearsal: start each command with `HERMES_HOME=$HOME/hermes-dev-data`. Then restart the
dashboard, which mounts the routes at start, and the bot's gateway.)

This puts a copy of the plugin in the bot's own `plugins/` folder and writes `positronick` to that bot's
`plugins.enabled` itself (and the `positronick` toolset to its saved `platform_toolsets`), so no config is edited by hand.
It is one copy per bot (the bot's copy wins over a root one), and every update has to be repeated for each bot. Tried
on a dev profile: its route answered 200. **`hermes -p <bot> plugins enable positronick` does not do this step for you:**
with the plugin installed at root only it answers `No plugin named 'positronick'`, because `plugins enable` (and
`plugins disable`) look only in that bot's own `plugins/` folder (`hermes_cli/plugins_cmd.py`, `_plugins_dir`, lines
262-266; seen on the dev Hermes, fork `906ba1fd3f`; the same lines are in stock `70ec8a411cc`, read, not run).

**Second way, for someone who edits config by hand: consent only, no copy.** The dashboard also finds the root copy for a
bot (`web_server_plugin_profiles.py`, `_scan_profile_plugins`), so `positronick` listed under `plugins.enabled` in the bot's
`config.yaml`, with the plugin installed at root only, gives that bot its consent. Tried on a dev profile: its route
answered 200. It skips the toolset entry that `plugins install --enable` adds to `platform_toolsets`, and whether the bot's
own gateway then loads the tools and the prompt section from the root copy was not checked.

- **A bot that has not enabled it is not reviewed.** `/api/plugins/positronick/…?profile=<bot>` answers `404` for it,
  the same as "plugin not installed". The root profile (`default`) does not need this step.
- **Enabling the plugin in a bot turns on all of it there, not only the review:**
  - the three agent tools `ticket_meta_get`, `ticket_meta_set` and `pins_list` (`__init__.py`, `register`);
  - the plugin's short system-prompt section, for sessions started afterwards;
  - the proxy runtime (v0.4): the four wrappers of Hermes functions that honour a loopback Anthropic proxy, applied in
    that bot's Hermes processes (`POSITRONICK_PROXY=off` in the environment skips them).
  - `plugins enable` (and `plugins install --enable`) also adds the `positronick` toolset to that bot's saved
    `platform_toolsets` (Hermes does this, `hermes_cli/plugins_cmd.py`, `_toggle_plugin_toolset`).
- **Turn it off for a bot.** It depends on how it was turned on:
  - *Per-bot copy* (`plugins install --enable`): `hermes -p <bot> plugins disable positronick`. It removes the name from
    that bot's `plugins.enabled` and the toolset from its `platform_toolsets`.
  - *Consent only* (a hand-edited `config.yaml`, root install): remove `positronick` from that bot's `plugins.enabled` by
    hand. `plugins disable` does **not** work for this way: it answers `No plugin named 'positronick'` and leaves the
    config unchanged, because it looks only in the bot's own `plugins/` folder (`plugins_cmd.py`, `_plugins_dir`,
    lines 262-266), so the bot would stay enabled.
  - Either way, **restart that bot's gateway**: a running gateway keeps the plugin's handlers until it is restarted.
    Stored data (`plugin-data/positronick/data.db`) stays.
- **Kill switch for the review alone:** `POSITRONICK_MEMORY_REVIEW=off` (also `0`, `false`, `no`) in the dashboard's
  environment makes every `/memory-review` route answer `{"enabled": false}`. It is read on every request but only
  from the environment of the running process, so to set it from outside (a launchd plist, a shell) **restart the
  dashboard**. Not checked: whether a bot's plugin host (a child process Hermes starts with its own environment for that
  bot) sees the dashboard's variable; the surest way to stop one bot's review is to turn the plugin off for that bot (above). The
  switch leaves the tools, the prompt section and the proxy runtime on.
- Whether to enable it per bot is a decision for whoever runs the installation; this plugin does not enable anything by
  itself, and the app never writes a bot's config.

## Install / undo (dev home shown; use the real one only with explicit OK)
```sh
export HERMES_HOME=$HOME/hermes-dev-data
hermes plugins install <git-url-or-owner/repo> --ref <40-hex commit> --force --enable    # install or update
hermes plugins remove positronick                                                         # undo (stored data stays)
```
- **Always pass the full `--ref`.** The installed clone's origin is the repo you installed from; a bare
  `hermes plugins update positronick` would take whatever that repo has checked out. An install held with `--ref` is
  also skipped by unattended updates.
- **Then restart the gateway and the dashboards.** A running gateway re-discovers plugins by itself, and v0.4+ handles
  that safely (see "Hot install"), but a restart is the only way to be sure of a clean process, and a dashboard mounts
  `/proxy/*` only at start. Check `GET /api/plugins/positronick/proxy/status` afterwards.
- **Undo to the previous version:** `hermes plugins install <url> --ref <previous 40-hex> --force --enable`
  (older versions ignore the newer tables; stored data stays), then restart. Or remove it entirely with
  `hermes plugins remove positronick` and restart. Until the restart, the wrappers already pass through.
- **Off without removing:** `PUT /proxy/global {"enabled": false}` (within 2 s, only in processes that loaded v0.4),
  or, certain, `POSITRONICK_PROXY=off` in the gateway's environment and a restart.

## Tests
```sh
HERMES_HOME=$(mktemp -d) <hermes python> -m unittest discover -s tests -v
```
All tests run against a temp `HERMES_HOME`; none read or write a real Hermes home. `tests/test_memory_review.py` also needs a
Hermes checkout on `PYTHONPATH` (it uses Hermes's real `tools.memory_tool` and `tools.write_approval`), and
`PYTHONDONTWRITEBYTECODE=1` keeps it from writing `__pycache__` there.

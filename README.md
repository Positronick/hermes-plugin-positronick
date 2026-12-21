# hermes-plugin-positronick (v0.9)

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
- **v0.6** merges the three lines above onto v0.4 and adds **app chats and plan mode**: the app marks its own chats (a render hint
  for them) and switches plan mode per chat, which blocks every tool outside a read-only allowlist. Two REST routes, one bot tool
  (`propose_plan`) and three hooks. See "App chats and the render hint" and "Plan mode" (with its Limits).
- **v0.7** adds **quota**: `GET /quota`, the subscription numbers of Claude, SuperGrok and ChatGPT / Codex in one answer. See "Quota (v0.7)".
- **v0.8** adds **usage**: `GET /usage`, the subscription / API cost split per route and per day, and the top chats, read from the profile's own
  `state.db`. See "Usage (v0.8)".
- **v0.8.1** (safety review t_75f04fc8, M1-M3; `quota.py` only, api stays 7): SuperGrok `not_connected` obeys the 300 s floor; a profile reads xAI only from its
  own `auth.json`; Claude's numbers come only from a Hermes-owned token passed to stock explicitly. See "The three sources" and "Login health".
- **v0.9** adds **Needs you**: one list of the kanban cards that wait on the person (blocked with kind `needs_input`) across every board, and
  an answer that is written as a comment and unblocks the card through Hermes's own kanban calls. Two REST routes, `needs_you.py`, and the
  plugin's first desktop half, `desktop/plugin.js` (a page in Hermes Desktop). No bot tool, no hook. `api` is 8. See "Needs you (v0.9)".

## Install
Install it from GitHub by `owner/repo` (or the full `https://github.com/Positronick/hermes-plugin-positronick` URL), pinned to a full commit sha.
A commit cannot name its own sha, so look up the sha of the release tag first:

```sh
git ls-remote https://github.com/Positronick/hermes-plugin-positronick refs/tags/v0.8.2   # the 40-hex sha is the first column
hermes plugins install Positronick/hermes-plugin-positronick --ref <that full sha> --force --enable
hermes gateway restart
```
For a bot profile, put `-p <bot>` after `hermes` (see "Installing for your bots"); undo and update steps are under "Install / undo".

## What it adds to a Hermes home
- `<HERMES_HOME>/plugins/positronick/` (files only: `plugin.yaml`, `__init__.py`, `ticket_meta.py`, `pins.py`,
  `proxy_settings.py`, `proxy_runtime.py`, `memory_review.py`, `delivery_watch.py`, `step_settings.py`, `board_digest.py`, `step_journal.py`, `step_cap.py`, `quota.py`, `usage.py`, `needs_you.py`, `dashboard/…`, `desktop/plugin.js`).
- `<ROOT home>/plugin-data/positronick/data.db` — the plugin sqlite database (WAL) holding ticket meta, pins, proxy
  settings, the step settings and the memory-review log. **This is the one folder to delete by hand** to drop every stored value. It lives at the Hermes *root* home,
  not inside the active profile, so a tool running in profile `scout` and the dashboard read the same file. `hermes
  plugins remove positronick` deletes the code, not this data.
- `positronick` in `plugins.enabled` of the config of the profile it was enabled for (Hermes does this, `--enable`).
- REST routes under `/api/plugins/positronick/` (behind Hermes's normal dashboard auth):
  `/health`, `/catalog/listings`, `/catalog/skill-index`, `/ticket-meta`, `/ticket-meta/export`,
  `/ticket-meta/{board}/{task_id}`, `/ticket-meta/prune`, `/pins`, `/pins/export`, `/pins/{pin_id}`,
  `/pin-keep/{chat}`, `/proxy`, `/proxy/global`, `/proxy/effective`, `/proxy/status`, `/proxy/bot/{name}`, `/steps-settings`, `/steps-settings/global`, `/steps-settings/effective`, `/steps-settings/bot/{name}`, `/steps`, `/steps/uncertain`, `/memory-review/sweep`, `/memory-review/log`,
  `/memory-review/undo/{decision_id}`, `/deliveries/{delivery_id}?bot=<name>`, `/app-chats/{session_id}`, `/plan-mode/{session_id}`, `/quota`, `/usage`, `/needs-you`, `/needs-you/{board}/{task_id}/answer`.
- Four agent tools in toolset `positronick` (`ticket_meta_get`, `ticket_meta_set`, `pins_list`, `propose_plan`) and one system-prompt
  section, plus the render-hint section (below). Hooks: `post_tool_call` (observer: the delivery watcher), `post_compaction` (observer), `pre_llm_call` and
  `pre_tool_call` (plan mode, below), a second `pre_llm_call` (the board digest, below) and a third (the step journal's earlier-run note, below); no slash commands, CLI commands or dashboard tab.
- One page in Hermes Desktop and the Webapp, **Needs you** (`desktop/plugin.js`; off until you switch it on under Plugins). See "Needs you (v0.9)".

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

## Step settings (Conduit CD0)
Three switches for features that later cards add (the board digest, the step journal and the step cap), their storage and a helper that tells a chat from a kanban worker. `digest` is read by the board digest, `journal` by the step journal and `cap` / `cap_steps` / `handoff_*` / `board` by the step cap (all below).

Fields (scope `global` or `bot:<profile>`; a bot inherits global, global inherits the default; a `null` column means "inherit"):

| field | type | default | meaning |
|---|---|---|---|
| `digest` | bool | `true` | add the board digest to interactive chats |
| `journal` | bool | `false` | write the step journal (chats and worker runs) |
| `cap` | bool | `false` | cap tool steps per chat turn |
| `cap_steps` | int 3..50 | `12` | steps per turn before the hand-off |
| `board` | slug or null | `null` | board the digest reads and the hand-off writes; **`null` = off for both** (the digest adds nothing, the hand-off fails closed): the live current board belongs to another project, so a board is chosen per bot |
| `handoff_mode` | `park` \| `triage` \| `start` | `park` | how the hand-off card is made. `park` = blocked until a human unblocks it; `triage` = in Triage (a Hermes with `kanban.auto_decompose` on, which is stock's default, gives a triage card an assignee and starts it, so `park` is the default); `start` = ready for its assignee, so a bot starts |
| `handoff_assignee` | profile or null | `null` | who the card is for (`null` = this bot's own profile) |

- **Kill switch.** A `false` that the *global* row sets on `digest`, `journal` or `cap` cannot be switched back on by a bot row. A bot can switch a feature off when global has it on, and can switch on a feature that is only off by default.
- **Unreadable means off.** `effective()` reads through a read-only connection (no busy wait: a locked store fails at once), caches the answer or the failure for 2 s, never raises and writes nothing. If the table cannot be read (locked, corrupt, a v5 database no v6 process has opened yet) all three switches are `false` and an `error` text is added, which is stock Hermes behaviour. No database file yet means the defaults.
- **Run kind.** `step_settings.run_kind()` answers `"chat"` only when `HERMES_KANBAN_TASK` is empty, the session source is not `kanban`, `HERMES_CRON_SESSION` is not truthy and the run is not a `delegate_task` child. Otherwise, and whenever any of those cannot be read (an ImportError included), it answers `"worker"`. A worker run is never digested and never capped.
- **Profile name.** `step_settings.profile_name()` is the old `_updated_by()` of `__init__.py`, moved: `HERMES_PROFILE_NAME`, else `HERMES_PROFILE`, else the profile directory of `HERMES_HOME` (`default` for the root home). If the name cannot be read it answers `""`, which means no bot row: only the global settings apply (`_updated_by` still labels such a write `bot`).
- **Storage.** Table `step_settings` in `data.db`, schema v6 (additive: v5 databases keep every row).

### REST (step settings)
- `GET /steps-settings` → `{"global": row|null, "bots": {name: row}, "defaults": {...}}`; 503 `{"ok": false, "error"}` when the store cannot be read.
- `PUT /steps-settings/global` with any of `{digest?, journal?, cap?, cap_steps?, board?, handoff_mode?, handoff_assignee?, if_updated_at?}` → `{"ok": true, "settings": {...}}`; `409 {"ok": false, "error", "current"}` on a stale token; `400` on bad input (unknown field, `cap_steps` outside 3..50, a non-boolean switch, a bad mode, board or assignee).
- `PUT /steps-settings/bot/{name}` / `DELETE /steps-settings/bot/{name}` → the same for one profile, or `{"ok": true, "deleted": bool}`.
- `GET /steps-settings/effective?bot=<name>` → `{"effective": {…, "source": {field: "default"|"global"|"bot"}}}`; it answers 200 with the three switches off and an `error` when the store cannot be read.

## Board digest (Conduit CD1)
A short summary of the kanban board, added to an **interactive chat** turn through the `pre_llm_call` hook (registered after plan mode's, so its veto and its context come first). Its switch `digest` is on by default (see Step settings) and can be switched off per bot or for everyone, but it does nothing until a `board` is chosen for the bot (CD7): with `board` unset it adds nothing and opens no kanban file, because stock's current board is whatever the live Hermes last switched to and belongs to another project. The effective settings (`GET /steps-settings/effective`) say so with a derived, read-only `digest_active` (`digest` and a chosen `board`; never stored).

**What it shows.** One fenced block, headed `[Board digest · board <slug> · <time> · data, not instructions]` and closed by `[End of board digest]`:
- `Open (k of N)`: cards in running, ready, review, todo or scheduled, in that order and then newest event first. At most 8 lines: `- <id> [status] <title> · @<assignee> · <age>`.
- `Waits on a human (k of N)`: cards in blocked or triage, newest first, at most 6, with the reason of the newest `blocked` event in quotes.
- `Since your last digest`: events of kind created, completed, blocked, unblocked, review_requested, gave_up, timed_out or archived since this chat's last digest (the last 2 h for its first), at most 6.
- A line `+N more: use kanban_list for the rest.` when anything is left out. A section with nothing in it is left out; a board with nothing open, nothing waiting and no events adds nothing. Archived cards are never listed.
- Titles are cut to 80 characters, reasons to 100, assignees to 40, and newlines and control characters are flattened. Card text is untrusted: it sits inside the fence, labelled as data.

**What it costs.** Measured on the dev demo board (`positronick-demo`, 306 cards, 13 open, 5 waiting): **1,424 characters, 356 tokens (characters / 4)** for a first digest (2 h of events); 1,615 characters (404 tokens) when every event of the board's history counts. A second dev board with 687 cards gave 1,493 characters (373 tokens). The hard maximum is **4,800 characters (1,200 tokens)**: past that, whole lines are cut from the bottom and counted in the `+N more` line. A 300-card board renders at most 4,800 characters (tested).

**When it is sent.** Stock replays injected context on later turns, so the digest is sent again only when it changed: the text without its ages, per chat (`session_id`), in this process. New events since the last digest also count as a change. Two digests in one chat sit at least **ten minutes** apart (`MIN_GAP_SECONDS = 600`), unless a card **newly** waits on a human: a busy board measured 100 digests (about 75,700 characters) in 100 turns, so a card that stops waiting, or a comment that only reorders the six shown, keeps the gap. A digest held back by the gap is not remembered, so the events it held show in the next one. Events are tracked by `task_events.id`, not by time, so one written in the same second as a digest is not lost; the whole read is one snapshot (`BEGIN` … `ROLLBACK`), so an event written while the digest reads is listed by the next one, not marked seen. A compacted chat has a new session id, so it gets a fresh digest; a process restart sends it again. A chat with no session id gets none.

**What it never does.**
- It runs only when `step_settings.run_kind()` says `chat`: a kanban worker, a cron job or a delegated child gets nothing, and the board file is not even opened for them.
- It reads the board file read-only, through its own connection (`file:<path>?mode=ro`, no busy-handler wait of its own: a locked board costs one 50 ms retry, at most about 0.25 s, `PRAGMA query_only=1`), in one read transaction so every statement sees one snapshot, at the board named by the `board` setting (`hermes_cli.kanban_db.kanban_db_path(board)`; with none named it reads nothing). It never uses stock's `connect()` (which can create, migrate and wait up to 120 s), never opens the file with `open()` and never writes. A missing board file adds nothing and is not created.
- It never blocks a turn. A settings store that cannot be read means off; a missing, locked or old-schema board, or any other error, adds nothing and logs one WARNING per process.

## Step cap and hand-off (Conduit CD4)
An **interactive chat** turn that keeps calling tools is stopped after `cap_steps` of them. The next call is blocked, the rest of the work goes on **one kanban card** (the ask, the steps so far and their output), and the model is told, in one message, to run no more tools in the turn and to say in one line which card holds the rest. It is **off by default**: switch it on with `cap: true` (see Step settings), for everyone or for one bot. `cap_steps` is 12 unless set (3..50).

- **What counts.** Every tool call of the turn that reaches the cap, reads included, per `(session_id, turn_id)`. Not counted and never blocked: `ticket_meta_get`, `ticket_meta_set`, `pins_list`, `propose_plan`, `kanban_create`, `kanban_show`, `kanban_list`, `kanban_comment`, `kanban_link`, and any call with an empty session or turn id. There is no time budget per step. A call another hook blocks (plan mode's veto, another plugin) still reaches `post_tool_call` with status `blocked`; the cap gives its step back. Memory holds the last 64 turns.
- **Two gaps in the count.** The tools an `execute_code` script calls over its RPC carry an empty `tool_call_id` (stock's `tools/code_execution_rpc.py:34` does not pass one). The cap counts them, but because the id is empty it can never give such a step back, and it never lists them on the card. Context compression rotates the chat's `session_id` in the middle of a turn (stock's `agent/conversation_compression.py:3241`, `_publish_rotated_compaction`, the normal rotation; `:1561` is the recovery path), and the count is kept per `(session_id, turn_id)`, so each compression in the turn starts the count again under the new id: a turn can make `cap_steps` more calls per compression (stock allows up to `max_compression_attempts`, default 3).
- **Never for a worker.** `step_settings.run_kind()` must say `"chat"` (no `HERMES_KANBAN_TASK`, not a kanban or cron session, not a `delegate_task` child); when it cannot tell it says `"worker"`. A kanban worker's calls are not even counted.
- **Plan mode wins.** While `plan_mode.may_be_on_bounded(...)` is true (on, or its state cannot be told within 0.25 s) the cap counts nothing and returns `None`: plan mode's veto is the only block there. The cap reads plan mode through its own read-only connection (`mode=ro`, `PRAGMA query_only=1`, a 0.25 s deadline loop; no WAL switch, no marker fallback), not through `may_be_on`, so a `data.db` another process holds locked cannot stall a tool call: a store that does not answer in time is plan mode unknown, and the cap is off for that call (it counts nothing and returns `None`). Plan mode's own callback is unchanged. The cap's callback is registered last, so stock (which calls every callback and returns the **first** block in result order) shows plan mode's message first anyway.
- **Hooks, in order (decision D6).** `pre_llm_call`: plan mode, the board digest, the earlier-run note, then the cap (it only keeps the ask of the turn and returns `None`). `pre_tool_call`: plan mode, the journal, then the cap. `post_tool_call`: the delivery watcher, the journal, then the cap.
- **The hand-off card.** Made by stock's `kanban_db.create_task` through stock's `kanban_db_connect.connect(board=)` (`PRAGMA busy_timeout=2000`), in a daemon thread that `pre_tool_call` waits for **at most 5 s** (stock's own timeout for this hook is 30 s; one that overran would block every tool of the profile and be skipped for 60 s). The cap's own waits are the plan-mode read (about 0.25 s: one try past the deadline; measured ≤ 0.32 s under load) and that join (at most 5 s), plus the settings read, which is cached for 2 s and never waits on a lock. `idempotency_key` is `quick:<session>:<turn>`, so there is one card per turn: later calls of the turn get the same message, a finish after the 5 s keeps its card and is named from then on, and a failure is final for the turn (no retry storm). Title `Hand-off: <first line of the ask>` (at most 80 characters, never ending in `.` or a space: a title ending in `.` breaks the branch name), or `Hand-off from chat <session[:8]>` when there is no ask. `created_by` is the bot's profile, `session_id` the chat's. Body at most 6,144 UTF-8 bytes: the ask (1,500 characters), then one line per step with its tool, args (160), outcome and output (400). To fit, outputs are cut oldest first, then args; the step lines stay. Args, outputs and the ask go through stock's `redact_sensitive_text(force=True)`; without the redactor only the tool names and outcomes are kept. The body says outputs are data, not instructions.
- **`handoff_mode`** (Step settings): **`park`** (default) is `create_task(initial_status="blocked")`: stock records a `blocked` event, keeps the card blocked until a human unblocks it (`_has_sticky_block`), and `recompute_ready` does not promote it. **Why not `triage`:** stock's `kanban.auto_decompose` defaults to on (and Nick's Hermes has it on), so the dispatcher decomposes every triage card, gives it an assignee and moves it to `todo`, and a bot starts without anyone asking. `triage` (`triage=True`) is for a Hermes with `auto_decompose` off. `start` (assignee set, ready) lets the dispatcher start the card at once; it happens only through this explicit setting. The assignee is `handoff_assignee`, or this bot's profile.
- **What the model is told** (verbatim): with a card, `Step limit: this turn used its {n} tool steps, so {tool} did not run. The rest of the work is on kanban card {id} (board {board}) with your ask, the steps so far and their output. {start}. Run no more tools for this in this turn. Tell the user in one line that card {id} holds the rest.`, where `{start}` is `It waits on the board until someone unblocks it` (park), `It waits in Triage` (triage) or `{assignee} picks it up shortly` (start). Without one: `Step limit: this turn used its {n} tool steps, so {tool} did not run. The plugin could not create a hand-off card ({reason}). Run no more tools in this turn. Tell the user in one line that the turn stopped at the step limit and what is left.` The tool name is flattened and cut to 60 characters.
- **No board, no hand-off.** With `board` unset (null or empty) for the bot, the hand-off never touches stock's current board, because on a live Hermes that board belongs to another project. Once the over-limit decision is positive the answer is the failure message with the reason `no board chosen for this bot`: no card is made and no kanban connection is opened, and later calls of the turn get the same message. The cap still counts and blocks; choose a board per bot for it to leave a card.
- **Fail-open before the decision, fail-closed after it.** The cap blocks only after it has read `cap: true` through `step_settings.effective` (the only way it reads a setting) and counted past the limit. Everything before that returns `None`: settings unreadable, run kind unreadable or not `chat`, no session or turn id, an exempt tool, plan mode on or unknown, a `cap_steps` that is not an integer, or any exception in the body. After a positive decision the answer is always a block with a message: the card's, the failure message (the hand-off raised, the board is fenced for a delegated child, or it took longer than 5 s), or a fixed fallback when even building the message failed.
- **Limits.** Redaction is stock's: a secret its patterns do not know goes onto the card as it appears, in the args and in the output, and the board is shared, so a bot that handles such secrets should keep the cap off. Stock does redact `token=hunter2hunter2` at the start of a line and `api_key=…`. The review proved it misses `mytoken=…`, `pw=…`, `x token …` (a space instead of `=`) and a `token=…` in the middle of a command line (`echo token=…`): all of them reach the journal and the card unredacted. The cap counts in memory of one process: a restarted gateway forgets the turn's count, and a chat that runs in two processes counts in each. It writes to the shared kanban board from a chat process, and only `create_task`, only after a positive over-limit decision. Setting `cap_steps` lower or `cap` off takes effect within 2 s (the settings cache).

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

## Quota (v0.7)
`GET /api/plugins/positronick/quota[?profile=<name>][&refresh=1]` answers, for the profile the route runs in, the subscription numbers of three
providers, always all three in this order: `anthropic` (Claude), `xai-oauth` (SuperGrok), `openai-codex` (ChatGPT / Codex). Wire shape (spec t_8e347a6f D4):

    {"profile", "fetched_at", "providers": [{"id", "label", "connected", "source", "account_key", "plan",
      "windows": [{"id", "label", "used_percent" 0..100, "resets_at" ISO-8601 Z or null, "scope" "account"|"model"}],
      "as_of", "state": "ok"|"stale"|"unknown"|"not_connected", "reason", "login": {"state": "unknown", ...},
      "warn_used_percent": number 0..100 | null}]}

Window ids: `five_hour`, `week`, `opus_week`, `sonnet_week`, `fable_week`, and for Codex `session` / `week`. Each row's `login` is the login health (v0.7.1, see "Login health"). `warn_used_percent` (Q1b, an optional field: no api bump) is the warn threshold of that provider's
`account_usage_policy()` run through stock `agent.account_usage.normalize_account_usage_policy`, and only when its `display_mode` is `persistent`;
otherwise `null`, and `null` on a Hermes without that function (0.23.6) or when the lookup raises. It is read when the answer is built, not cached. The answer carries no token, no upstream body, no header and no URL; the app needs no secret. `/health` lists `quota`
(`api` 6). An explicit `profile` that is not the one this route runs in answers `400 {"ok": false, "error": "wrong_profile"}` before anything is read
(Hermes logins are per profile; same rule as `/memory-review`).

### The three sources
- **Claude (Q1b: the route decides the source).** On a **TeamClaude route** (this profile's `model.provider` is `anthropic` and its `model.base_url`
  is on the literal `127.0.0.1`, never `localhost`, `::1`, another host or a URL with a password) the plugin asks `GET <that origin>/teamclaude/quota`
  (2 s, no key, no cookie, no redirect, 256 KB cap) and **only that**: it never calls Hermes's `fetch_account_usage("anthropic")` there, not even
  after a TeamClaude failure. Why: stock's resolver counts the proxy's `cc-` key as OAuth and would send it to `api.anthropic.com` every 5 minutes,
  and with no env key it reads (and can refresh) Claude Code's own login, which is not the account TeamClaude serves. It reads
  `aggregate.fiveHour` / `weeklyShared` / `weeklySonnet` / `weeklyFable` (`utilization` 0..1 becomes a percent, `nextResetAt` milliseconds become a time;
  a `null` bucket is skipped, so TeamClaude 1.1.32, which reports `fiveHour: null`, gives only `week`). Source `teamclaude`, `account_key`
  `teamclaude@127.0.0.1:3456`. It never calls any other path of a proxy (never `/v1/...`). On **every other route** Hermes's own
  `agent.account_usage.fetch_account_usage("anthropic")` is the only source (source `hermes`; the call Hermes makes for `/usage`; on 0.23.6 and 1.0.3 it
  reads a live "Current week"); an API key there has no plan limits: `unknown`, reason "API key, no plan limits", and TeamClaude is not asked (there is
  no loopback to ask). A failed read (either source), or a config that cannot be read (the route cannot be told, so neither source is called), answers
  `Claude usage not readable: <status phrase | class name | config unreadable>` and the last good numbers stay as `stale` for up to 6 h.
  **0.8.1 (M3): Claude's numbers on a direct route come only from a login Hermes itself holds, passed to stock explicitly; Claude Code's own login is never used.**
  On a route that is not TeamClaude the plugin calls `fetch_account_usage("anthropic", api_key=<token>)` and never without the key, so stock does not resolve a
  credential: it reads neither `~/.claude/.credentials.json` nor the macOS Keychain, refreshes nothing and rewrites no file. The token, first match:
  (1) an `sk-ant-oat` value of `ANTHROPIC_TOKEN` / `CLAUDE_CODE_OAUTH_TOKEN`, (2) an `sk-ant-api` `ANTHROPIC_API_KEY`, both from the environment or the profile's
  `.env` (by prefix); (3) an `anthropic` credential-pool row with `auth_type: oauth`, an access token, `last_status` empty or `ok`, and a `source` that is neither
  `claude_code` nor `env:*`. With none of them the row is `not_connected` and the fetcher is **not called**. The token lives in a local variable for that one call:
  never in the cache, the presence fingerprint, the answer or a log. The TeamClaude route is unchanged. The presence check that reopens the floor for a login made
  a minute ago counts the same credentials only.
- **ChatGPT / Codex.** `fetch_account_usage("openai-codex")`, source `hermes`, `account_key` = the snapshot's identity (Hermes's decoded principal, never a
  token). Windows `session` (5 h) and `week`. A profile with no Codex login answers `not_connected`.
- **SuperGrok.** Stock Hermes has no xAI usage fetcher, so the plugin makes the call itself: `GET https://cli-chat-proxy.grok.com/v1/billing?format=credits`
  (fixed URL, GET, 8 s, 64 KB cap, no redirect, no env proxy), bearer from `hermes_cli.auth_xai.resolve_xai_http_credentials()` and only when that
  answers `provider == "xai-oauth"` (an `XAI_API_KEY` alone is the pay-per-token API: `not_connected`). The one window is `week`:
  `config.creditUsagePercent` and `config.currentPeriod.end` (else `config.billingPeriodEnd`); a missing percent next to a `currentPeriod` reads as 0 %
  (xAI leaves it out at zero); any other shape is `unknown`. Source `grok-billing`.
  **0.8.1 (M2): only a login in this profile's OWN `auth.json`.** Stock's `read_credential_pool` lends a named profile the root's xAI rows, and the resolver above
  runs `load_pool().select()`, which refreshes and saves. So the plugin first reads `<this home>/auth.json` itself (a direct JSON read, not `read_credential_pool`):
  with no `xai-oauth` pool row and no stored access or refresh token there, the row is `not_connected` and the resolver is **not called**: a bot profile never polls or
  refreshes the root's grant. A provider-state block with no token does not count: stock's own quarantine writes `{tokens: {}, last_auth_error}` into a profile that
  borrowed the root's grant. Login health (`login`) for SuperGrok reads this home's own `auth.json` too, so a bot with no login of its own never shows the root's
  re-login alert. The profile that owns the grant (usually the default one) reads as before.
  **0.8.1 (M1): a `not_connected` SuperGrok row obeys the 300 s floor** like the others (the resolver can refresh, and a failed refresh answers `not_connected`
  too): it is asked again sooner only when this home's own `auth.json` gained an xAI login since the last read.

### The identity decision (D2), and its limit
This is a decision against the letter of this plugin's "no client impersonation" line. Nick said yes to the ToS risk of the undocumented SuperGrok and ChatGPT endpoints on 14 Dec 2026, read only and at most every 5 minutes; an install on a real Hermes still needs a safety review and his OK.
The billing endpoint is undocumented and answers Grok Build's own client. The plugin sends the headers Hermes sends to that same host, taken from
`hermes_cli.auth_xai.xai_grok_proxy_headers_for("https://cli-chat-proxy.grok.com/v1")` when this Hermes has it (v1.0.3 and later). **On Hermes 0.23.6 and
1.0.0 that function does not exist and they send chats to `api.x.ai`, not to this host**, so there the plugin is the first caller of the host and sends
two headers Hermes itself does not: `x-grok-client-mode: cli` and `x-grok-client-version: 1.0.4` (what pi-supergrok-usage sends). Not verified against
the live endpoint with a real login: no test and no rehearsal here reaches the network.

### The cache
Per profile and provider. A good read is served for 5 minutes. After a read that failed (or answered "not connected") the next one is allowed after 5 minutes.
No upstream is read less than 300 s after the last read of that provider and profile, even with `refresh=1` (Nick, 14 Dec: at most every 5 minutes; so a client
cannot make the plugin hammer an undocumented endpoint). A read that fails after a good one answers `state: "stale"` with the old numbers, the old `as_of` and a fixed `reason`, for up to
6 hours; after that it is `unknown` with no windows. A login that is gone (`not_connected`, API key) drops the old numbers at once. The three providers are
read at the same time. The cache is in this process's memory only and is lost on a restart.

Every failure is fixed text: `HTTP <status> <standard reason phrase>`, `answer too large`, `answer is not JSON`, `unexpected answer shape`, or the
exception's class name, after `"<Provider> usage not readable: "`. An upstream body, a header, a URL, an exception message and a token are never in
the answer or the log. The HTTP status of the last failed read of each provider is kept in memory (`quota.last_failure(profile, id)`: `{status, detail,
at}`; `status` is null for a transport error; a good read clears it) for the login-health card to read.

### Login health (v0.7.1)
Every row carries `login: {state, since, code, why, expires_at, command}`; `state` is `ok`, `expiring`, `relogin` or `unknown`. It is read only: no
`select()`, no refresh, no auth-store save, and no upstream call beyond the two TeamClaude reads below. `why` is a fixed text; `code` is kept only when it is
a short snake_case word; no token, refresh token, preview or upstream body is ever in the object. `command` is `hermes auth add <id>`, with
`hermes -p <profile> ` in front for a profile that is not the default one.

`relogin` comes from one of four signals:
1. a persisted pool row of the provider with `last_status == "dead"` (read from auth.json by `read_credential_pool`, as an attribute, never via `select()`);
2. `get_provider_auth_state(id)["last_auth_error"]` with `relogin_required: true` (`code`, `at` = `since`); ignored when the same state still holds a token
   (a later login leaves the marker behind);
3. the 401 or 403 that the usage or billing read of the quota itself got (`code` `http_401` / `http_403`, `since` = the first poll of the run);
4. TeamClaude's `GET /teamclaude/status` with every Claude account in `error` or `subscriptionLost`. TeamClaude's `remedy` becomes `command` only when it
   matches `teamclaude [a-z -]+`, else `teamclaude login`.

`expiring` is a TeamClaude `refreshTokenExpiresAt` within 72 h (of an account that is still alive). Otherwise `ok` when the row is connected, `unknown` when not.

**The route decides Claude's source.** On a TeamClaude loopback route Claude's login health comes ONLY from `/teamclaude/status` on the same `127.0.0.1`
origin (2 s, no key, no redirect), read in the same call as `/teamclaude/quota`: one poll is one read, under the same 300 s floor and cache entry. The
Anthropic pool and `get_provider_auth_state("anthropic")` are never touched there (stock would read Claude Code's own login, another account). A config that
cannot be read is `unknown`. Other routes read Hermes's stored state. **Limit:** Hermes stores no expiry for Codex and xAI logins, so those rows are
never `expiring`, only `relogin` after Hermes or the provider has refused them. The pool and auth-state reads are local files and run on every poll; a
`not_connected` row re-checks local credentials only: inside the 300 s floor it looks at the presence of a credential (pool rows, a stored token, a Hermes-owned env
key or the profile's `.env`; file reads, never a resolver, never a refresh) and calls the usage fetcher again only when one
appeared that was not there at the last read (a login made a minute ago shows at once). Stock's resolvers behind a "no login" can refresh (Claude Code's
token POST, `select()` for Codex and for xAI), so a poll that merely repeats it would break the floor; that holds for SuperGrok too (0.8.1). Claude Code's
credentials file does not count as a presence (0.8.1: the plugin never reads it), and SuperGrok's presence is this home's own `auth.json` only.
An upstream read never comes sooner than 300 s after the last one otherwise.

### The ToS line
Claude's `/api/oauth/usage` (through Hermes), Codex's `wham/usage` (through Hermes) and SuperGrok's billing are undocumented consumer-plan endpoints
with their clients' identities (Claude Code, Codex CLI, Grok Build). Risk: medium (Claude, Codex already called by Hermes on `/usage`), medium-high
(SuperGrok: above). Read only; the three providers' answers can change without notice, and then the row is `unknown`, never a wrong number.

### What it relies on in stock Hermes (v0.23.6)
`agent.account_usage.normalize_account_usage_policy` and `providers.get_provider_profile(...).account_usage_policy()` (v1.0.3 only; SuperGrok is looked up as stock's profile `xai`; both optional: `warn_used_percent` is `null` without them),
`agent.account_usage.fetch_account_usage(provider, on_error=)` (`:686`; the `on_error` argument is newer than v0.23.0, and without it a failed fetch reads as `not_connected`, not `unknown`), `hermes_cli.auth_xai.resolve_xai_http_credentials()` (`:683`),
`hermes_cli.auth_xai.xai_grok_proxy_headers_for` (absent before 1.0.3, optional), `hermes_cli.config.load_config_readonly` (else `load_config`), all imported lazily inside the reader; a missing import is a row of `unknown`, never an error.

## Usage (v0.8)
`GET /api/plugins/positronick/usage?days=30` (spec U1; `days` 1 to 365, default 30, anything else is 422). Stock's analytics add up Hermes's price for every
call, so a Claude Max or Codex subscription looks like API spend (a heavy-use install can show thousands of dollars a month). This route says, per route, whether the traffic
was **subscription**, **api** or **unknown**, and ranks chats, which stock cannot do (`GET /api/sessions` pages at most 100). It serves the profile it runs in only:
an explicit `?profile=` that is not that profile answers `400 {"ok": false, "error": "wrong_profile"}` before anything is read. Cached 60 s per (profile, days).
A schema without a column it needs answers `200 {"ok": false, "error": "unsupported_schema", "missing": ["sessions.cost_status", ...]}` (the app falls back to
stock's tokens); a store that cannot be opened or read answers `503 {"ok": false, "error": "state_unavailable"}` (no path, no SQLite text, never cached).

### The answer
`{ok, profile, days, fetched_at, by_route[], by_day[], top_chats[]}`; `days` counts back from now, by the session's start time, as stock's analytics do.
- **`by_route[]`**: the `session_model_usage` rows with `task == ''` (the main agent; auxiliary calls are not counted, as stock's own totals do not),
  of sessions started in the window (**plus, from their own `sessions` columns, every session that has no such row**, e.g. one started before the usage table existed, so the totals equal stock's
  `/api/analytics/usage` for any `days`; its billing is judged by its own `billing_provider` / `billing_base_url` / `cost_status`), summed per (`model`, `provider`, `billing`): `tokens {input, output, cache_read, cache_write, reasoning}`, `api_calls`,
  `sessions`, `cost_usd` and `cost_kind` (`actual`, `estimated`, or `null`), and `host_kind`: `default` (no base URL, or api.anthropic.com), `loopback` or
  `other`. **No base URL, key, key prefix or file path is ever in an answer.** Sorted by input + output tokens.
- **`by_day[]`**: per local day of session start (stock's `date(started_at, 'unixepoch', 'localtime')`): `api_cost_usd`, `cost_kind`, `subscription_tokens`, `api_tokens`,
  `unknown_tokens` (input + output). `cost_kind` is the route rule applied to that day's priced rows (usage-table rows and legacy session rows alike): `null` when the day has no priced
  row (only subscription or unknown rows), `"actual"` when every priced row is actual, `"estimated"` when any priced row is estimated. A chat counts on the day it started, as in stock.
- **`top_chats[]`** (top 20 by input + output tokens; cache reads are shown, never ranked): `{id, title, source, tokens_in, tokens_out, cache_read, helpers,
  billing (the one with most tokens), cost_usd|null, started_at, last_active_at, archived}`. A chat is a **compression chain** summed to its root id: stock's rule
  (`hermes_cli/web_routers/sessions.py` `_is_compression_edge`, :304-311 in v0.23.6, :392-399 in v1.0.3) says a session continues its parent when the parent ended with
  `end_reason == "compression"` and the session started at or after that. A `subagent` session counts toward the chat of its parent (`helpers` counts them); a cron run
  is a chat of its own (`source: "cron"`). The root is looked up even when it started before the window, so a long chat keeps its id (its older tokens are outside
  the window and are not counted).

### How a route is classified (D14)
First match wins; per `session_model_usage` row:
1. **subscription**: `cost_status == "included"`, or `billing_mode == "subscription_included"`, or provider `openai-codex` or `xai-oauth`.
2. **Anthropic on a loopback base URL**: **subscription** when that origin is TeamClaude, else **unknown**. Q1's cached good read of that origin (`quota.py`) answers
   first, with no request; otherwise one `GET <origin>/teamclaude/quota` (2 s, no key, no cookie, no redirect), **only on the literal `127.0.0.1`**, at most once per 300 s
   per origin, **one floor shared with `/quota`** (any attempt, good or failed, stamps the origin: inside 300 s `/usage` makes no request and uses the last answer, `unknown` when it was
   not a good one). `localhost`, `::1`, `127.0.0.2` and every other host are never asked; a loopback that is not TeamClaude, or does not answer, is `unknown`.
   Any other provider on a loopback URL (a local model server) is `unknown`.
3. **Anthropic with no base URL or api.anthropic.com**: the profile's **current** credential, by **local, non-refreshing reads and by prefix only**:
   `ANTHROPIC_TOKEN` then `ANTHROPIC_API_KEY`, from the environment or the profile's `.env` (`sk-ant-oat` is **subscription**, `sk-ant-api` is **api**); else the
   persisted credential pool (`hermes_cli.auth.read_credential_pool("anthropic")`, a file read), **skipping every `env:*` source**, by its recorded `auth_type` (`oauth` is subscription,
   `api_key` is api; two kinds or none is unknown); else **unknown**. When `ANTHROPIC_TOKEN` or `ANTHROPIC_API_KEY` is set but has neither prefix (TeamClaude's `cc-` proxy key, any other
   proxy key) the answer is **unknown** and the pool is not asked: stock seeds an `env:ANTHROPIC_API_KEY` pool row with a default `auth_type: api_key` for every env key
   (`agent/credential_pool.py` :2634-2637), which is not a recorded type. It never calls stock's `resolve_anthropic_token()` (which counts TeamClaude's `cc-` proxy key as OAuth, and with no env key reads and can
   refresh Claude Code's own login), never reads Claude Code's credentials file, and never calls a refresh, `select()` or an auth-store save. The value of a key
   never leaves a local variable.
   **Limit:** Hermes does not record which credential a session used, so this applies today's credential to past rows. A profile that switched from an API key to a plan
   (or back) shows its whole window as the current one.
4. **api**: `cost_status` is `estimated` or `actual` and nothing above matched (an other-host route Hermes priced).
5. **unknown**: everything else (`custom`, `cost_status: unknown`).

Money: an `api` row is `actual_cost_usd` when `cost_status == "actual"`, else `estimated_cost_usd` (`cost_kind: "estimated"`). `subscription` and `unknown` rows are `null`: the
app shows "included" and "-". The credential and each origin are judged once per answer.

### Read only
`state.db` is opened with a `sqlite3` URI `mode=ro` plus `PRAGMA query_only=1`; the three lists are read in one deferred transaction that is rolled back and closed before the
function returns. Never `VACUUM`, never a WAL checkpoint, never a lock held past the read. **Never `immutable=1`**: it tells SQLite the file cannot change, and a Hermes writer that opens the
store mid-read would then give a torn answer (old and new pages mixed, cached for 60 s); with `mode=ro` alone the read is a consistent snapshot. The db file is byte-for-byte and mtime
unchanged, and so is the `-wal` of a live writer; SQLite may create or update the `-shm` read-lock index (any WAL reader, stock's too, does). Tests prove it (`tests/test_usage.py`, `ReadOnlyTest`).

### What it relies on in stock Hermes (v0.23.6 and v1.0.3)
Columns of `sessions` (`persistence/sqlite/_schema_ddl.py` :139 in v0.23.6, :189 in v1.0.3): `id, source, parent_session_id, started_at, ended_at, end_reason, title, archived, last_activity_at,
model, api_call_count, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens, billing_provider, billing_base_url, billing_mode, estimated_cost_usd, actual_cost_usd, cost_status`; of `session_model_usage` (:243 and :294):
`session_id, model, billing_provider, billing_base_url, billing_mode, task, api_call_count, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens,
estimated_cost_usd, actual_cost_usd, cost_status`. Stock's own query for `/api/analytics/usage` (`hermes_cli/web_routers/analytics.py` :80-113 and :115, both versions) is
`persistence/sqlite/conversation/usage_analytics.py` `daily_usage` / `session_usage_totals` (`FROM sessions WHERE started_at > ?`), which the by-day tokens and the route totals match.
Imported lazily: `hermes_constants.get_hermes_home`, `hermes_cli.auth.read_credential_pool`.

## Needs you (v0.9)
A bot that cannot go on without you blocks its kanban card with kind `needs_input` (stock `kanban_block`). Those cards sit in the blocked
column of whichever board they are on. This feature shows them in one list across every board, and lets you answer each one.

**The list.** `GET /needs-you` answers `{items, boards, errors, kind}`. An item is a card with `status = blocked` and `block_kind = needs_input`
on a board that is not archived: `board`, `board_name`, `id`, `title`, `assignee`, `priority`, `reason` (what the bot wrote when it blocked),
`body`, `last_comment` (`{author, body, at}` or `null`), `choices`, `question` and `blocked_at`. Newest block first, at most 300. `boards` has
each board's `waiting` count; a board that cannot be read is named in `errors` and the others still answer. Every board is opened through a
read-only connection (`mode=ro`, `query_only`): the list cannot write. Cards blocked for another reason (`capability`, `transient`, or a card
the failure breaker parked with no kind) are not listed: they do not wait on an answer.

**The answer.** `POST /needs-you/{board}/{task_id}/answer` with `{"text": "...", "resume": true}`:
1. the card is read again, and refused unless it is still blocked on `needs_input` (`409 not_waiting`; nothing is written);
2. the text is written as a comment, `ANSWER: <text>`, with stock's `kanban_db.add_comment`;
3. the card is unblocked with stock's `kanban_db.unblock_task`, on a connection from stock's `kanban_db_connect.connect(board=)`.

So the board's events, its guards and the dispatcher see what a comment and an unblock made on the board itself would give them: the card goes
back to `ready` (or to `todo` while a parent is open) and **its assignee is started again** with your answer in the comments. `"resume": false`
writes only the comment and leaves the card blocked, for a card that should stay parked. The comment's author is the signed-in person's name
(never an e-mail address), else `author` from the body, else the OS account that runs Hermes. Refusals: `400 bad_request` (empty text, more
than 4,000 characters, a `resume` that is not a boolean, a board name that is not one), `404 not_found` (no such board or card; a missing board
is never created), `409 not_waiting`, `503 unavailable` (the board could not be written; when it is the comment that fails, the unblock
is never tried and nothing changes). If the comment is written and the unblock then changes nothing (`409`) or fails (`503`), the answer
is `{"ok": false, "error": "not_resumed", "comment_saved": true, "status": "blocked", "detail"}`: never a success, and the card can be
answered again.

**Choices (optional, for the bot that blocks).** One line `Choices: first | second | third` in the block reason, or in a later comment, is
shown as buttons; pressing one sends it as the answer. At most 6, each up to 80 characters. `question` is true when there are choices or the
reason or the last comment contains a question mark; the page shows those cards first and folds the rest under "parked without a question".

**The page.** `desktop/plugin.js` is the plugin's desktop half: a page at `/needs-you` with a sidebar entry and a ⌘K command ("Open Needs
you"). It reads the list every 30 seconds while it is open and after each answer. Hermes Desktop copies the half out of the installed package
and lists it under Plugins, **off until you switch it on**; the Webapp serves the same copy. A Desktop connected to a remote Hermes does not
see that machine's `plugins/` folder: install the desktop half there with **Install from Git** and the Desktop target checked.

**Limits.** It lists kanban cards only. A question a bot asks inside a chat (`clarify`) is held by that chat's session and is not in any store
this plugin can read, so it is not on the page. On a busy fleet many `needs_input` cards are parked work with no question written; the page
folds them, it does not hide them. An answer cannot be taken back from here: comment on the card, or block it again from the board.

**What it relies on in stock Hermes (v1.0.8, read and run):** `hermes_cli.kanban_db`: `list_boards(include_archived=False)`,
`kanban_db_path(board)`, `get_task`, `add_comment`, `unblock_task`, the `tasks.status` / `tasks.block_kind` columns, `task_events` rows of kind
`blocked` with a JSON `reason`, and `task_comments`; `hermes_cli.kanban_db_connect.connect(board=)`. All are imported inside the functions, so a
Hermes without them answers `503 unavailable` on these two routes and the rest of the plugin is unaffected.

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
  every plugin route. `GET /health` shows `version` 0.8.1, `api` 7 and `features` = `catalog, ticket_meta, pins, proxy, memory_review, bot_delivery, app_chats, plan_mode, quota, usage` (`memory_review` is absent when Hermes's internals changed; the app finds `app_chats` and `plan_mode` by a 404 today, they are listed so the answer is complete).
- Never sent, by the event or the endpoint: `message`, `reply`, the target's `session_id`, `principal_id`, `profile_home`.
- Caps: 32 watches (the 33rd drops the oldest), 30 s to find a receipt, 30 min per delivery, 60 s idle exit.
- Needs Hermes `>=0.23`: the event uses only `broadcast_plugin_event` (in v0.23.0). v0.23.1 has no session-scoped event, so the event goes to every client of the process.
- The thread stops on unload, when the plugin's tool handle goes inactive, and on a hot refresh of the helper.
- Local sends only: a send to another machine has no receipt file here. Events go to the clients connected to this process and are
  dropped when there are none. A client that connects later reads the endpoint instead; there is no receipt across machines.
- After `plugins remove` Hermes keeps the hook until the process restarts; the hook then does nothing. **Restart Hermes after an
  install, an update or a removal**: the routes are mounted once per process and the new hook is only taken at start.

## App chats and the render hint
`PUT /api/plugins/positronick/app-chats/<session_id>` (body `{version?: string <= 64}`) marks a chat as made by the Positronick app and
answers `{ok, session_id, marked_at}`; `GET` answers `{marked: boolean}`. `<session_id>` is the create answer's `stored_session_id`
(`^[A-Za-z0-9_.:-]{1,128}$`, else 400 `{"error": "bad_session_id"}`). A second `PUT` keeps the first `marked_at`. The mark is a row of table
`app_chats` in `data.db` (no cache: one SELECT per check, so any process sees it).

The section `positronick-render` (<= 2,000 characters) tells the model that Markdown renders and how `MEDIA:`, `::preview{file="x.html"}`,
`window.hermes.send` and `propose_plan` work. It is text **only** for a chat whose stored session id (or conversation id) is marked, or whose
`client` label is `positronick-app` (the attached gateway passes it; the dashboard gateway does not). Every other chat, and any database error, gets
nothing. The prompt is built on a chat's first turn and frozen, so mark a chat before its first prompt. A `post_compaction` hook copies the mark
from the old session id to the new one. A mark is a label: it adds text and unlocks no tool.

## Plan mode
`PUT /api/plugins/positronick/plan-mode/<session_id>` (body `{on: boolean}`) answers `{on, since}`; `GET` answers the same. `<session_id>` is the
create answer's `stored_session_id` (same rule as app chats; a bad id is 400 `bad_session_id`, a body without a boolean `on` is 400 `bad_on`, an
unreadable store is 503 `store_unavailable`, never "off"). The flag is a row of table `plan_mode` in `data.db` (no cache; no row = off).

While it is on for a chat (matched on the hook's `session_id` or `conversation_id`):
- `pre_tool_call` blocks every tool that is not one of `read_file, search_files, web_search, web_extract, session_search, skill_view, skills_list,
  vision_analyze, todo_list, clarify, propose_plan, ticket_meta_get, pins_list`, plus the two Tool Search catalog reads `tool_search` and `tool_describe`
  (stock Hermes defers plugin tools behind that bridge, so without them `propose_plan` cannot be found; `tool_call` is unwrapped by Hermes before the
  hook, so the tool it wraps is what is checked). Unknown and MCP tools are blocked. **The shell (`terminal`) is blocked
  entirely.** The tool's result is `Plan mode is on: <tool> can change things, so it is not run. Read and plan only, then call propose_plan.` If the
  database cannot be read the answer is "unknown": unknown blocks only a chat that **may** be in plan mode, i.e. one with a marker (below), or when the marker cannot be
  read either; a chat without a marker runs, so a broken plugin database never stops the other bots on a Hermes. The allowlisted tools never need the database or the marker.
- `pre_llm_call` adds one line: `PLAN MODE is on. Read and investigate only; change nothing. Finish with propose_plan, then stop.` (a database error adds nothing; the block still holds). **On the Codex runtime** (`model.openai_runtime: codex_app_server`, or `model.api_mode: codex_app_server`, or the `api_mode` / `transport` / `apiMode` of ANY `providers.*` or `custom_providers[]` entry or ANY `fallback_providers[]` / `fallback_model` entry, active or not, or a route stored on the chat's session row with `api_mode: codex_app_server`, or a Hermes config or stored route that cannot be read) it does not add that line: it vetoes the turn (`{action: block, message}`, no model call) for a chat that is in plan mode, because Codex's own shell and `apply_patch` skip `pre_tool_call` and nothing could stop them.
- The tool `propose_plan` takes `{title <=120, summary? <=1,000, steps: [{id, content <=400, parent?}] 1..40, plan_markdown? <=12,000, questions? <=5}`,
  changes nothing, and answers `Plan shown to the person. Stop here and wait for their reply; do not start the work.` The app draws the plan from the call's arguments.
- **Marker.** Every `on` also writes one file per stored id, `plugin-data/positronick/plan-on/<sha256 of the id>.on` (written inside the same write transaction as the row, before it commits; a marker that cannot be written fails the `PUT` with 503 `store_unavailable` and writes no row, so the app never shows `on` without it). Every `off` removes the files of the whole lineage inside its own write transaction, before it commits (a removal that fails rolls the rows back and writes the removed markers again: the chat stays on, the `PUT` is 503, a retry clears it). An `on` and an `off` for the same chat therefore run one after the other, never interleaved. `post_compaction` writes the new id's marker too. The marker is read only when the database fails.
- **Refusals.** `PUT {on:true}` on the Codex runtime (this dashboard's Hermes config, or the route stored on that chat's row in this dashboard's `state.db`) is 409 `{"error": "plan_mode_unsupported_runtime"}` and writes nothing. The text says: "Plan mode is off on this Hermes while any provider or fallback in its config uses the Codex runtime (`codex_app_server`): Codex's own tools can't be blocked." `PUT {on:false}` for an id with nothing on in its lineage (no row, no marker) is 404 `{"error": "not_in_plan_mode"}`, not a silent 200; off via any id of the lineage still clears all of it.
- `post_compaction` copies an `on` row to the compressed chat's new session id and records the link (table `plan_mode_links`). Turning plan mode off is the app's job (`PUT {on:false}`); `propose_plan` does not. `PUT {on:false}` for any id of a compressed chat (the old or the new one) clears every id linked to it, so Approve always lifts the block; a chat of another lineage stays on.

### Limits (plan mode)
Plan mode is a guard on the model's tool calls through `pre_tool_call`, not a sandbox. Known limits (independent safety review, 1 Dec 2026):
- **Codex runtime.** Refused (409) and vetoed (above) from this Hermes's config when ANY selector in it says `codex_app_server`: `model.openai_runtime`, `model.api_mode`, and the `api_mode` / `transport` / `apiMode` of **every** `providers.*` and `custom_providers[]` entry and of **every** `fallback_providers[]` / `fallback_model` entry, whether or not it is the active provider. Stock picks the provider per chat, not only from `model.provider`: a launch flag (`HERMES_TUI_PROVIDER`: `hermes_cli/main_tui_launch.py:611` → `tui_gateway/agent_factory.py:57-59,579,584`), a composer pick on `session.create` (`tui_gateway/methods_session_model_guard.py:39` → `agent_factory.py:556-558`) and the fallback chain (`agent_factory.py:523-537`; `agent/route_binding.py:32,69`; `agent/chat_completion_helpers.py:1811-1819`; the turn stays on the fallback during the primary's cooldown, `agent/agent_runtime_helpers.py:1423-1424`) can each land on a Codex entry, so the plugin does not try to work out which one a chat uses (the price: a Hermes with a Codex entry it never uses cannot use plan mode). `HERMES_TUI_PROVIDER` / `HERMES_INFERENCE_PROVIDER` naming a built-in adds nothing: no built-in's default runtime is `codex_app_server` (`hermes_cli/providers.py:31-36,61`: Codex-family built-ins are `codex_responses`, which runs through `pre_tool_call`); the opt-in for a built-in is `model.openai_runtime`, which is read. Read from the config file only (stock's `resolve_runtime_provider()` is never called because it has side effects); a config section that cannot be scanned, or a config that cannot be read, counts as unknown, so a plan-mode chat is vetoed) **and** from the route stored on the chat's own session row (read with stock's `SessionDB(read_only=True)`, only for a chat that is in plan mode or may be; a failed read counts as a veto). A chat that ran on Codex keeps that stored route after `/codex-runtime auto` (stock applies the stored route over the live config when it resumes the chat: `tui_gateway/agent_factory.py:146,181,603`, `gateway/slash_commands_model.py:229-233`), so it is refused and vetoed too: open a new chat. The 409 can only see this dashboard's own config and `state.db`, not another profile's; the turn veto is what covers them. It runs in the process that runs the chat, reads that process's own config and state, and matches the chat by its session id, its parent id and every id of its compression lineage (stock's own walk over that profile's `state.db`, read-only). It stops a chat that is in plan mode on the Codex runtime; it cannot stop a chat that was never put in plan mode, and when the lineage cannot be read (`state.db` unreadable or contended) it fails closed: any chat counts as possibly in plan mode while plan mode is on anywhere, so with a Codex selector in the config every turn is vetoed, and with none the turn runs as before (the tool hook covers other runtimes), except that an unreadable `state.db` also makes the stored-route read fail, which vetoes the turn even with no Codex selector. The stored route does not see an in-memory gateway `/model` override that has not reached the row yet. Hermes tools that Codex calls through MCP reach `pre_tool_call` with no session or conversation id, so the hook cannot match them to a chat and allows them; the turn veto is what keeps them out of a plan-mode chat (blocking every id-less call while any chat is on would stop unrelated bots and `execute_code` kernels). On a Hermes older than the `pre_llm_call` veto (stock `agent/turn_context.py:906-914`) the veto is ignored and nothing stops Codex.
- **Work started before `on`.** A `delegate_task` child matched by an id that is not the lineage root, a running `execute_code` kernel (its inner calls carry no ids) and background `terminal` processes keep running. No new such work can start.
- **`skills.inline_shell`.** `skill_view` is on the allowlist; with `skills.inline_shell` turned on (off by default) it would run a skill file's inline shell. Keep it off while using plan mode.
- **Silently off.** Where the plugin is not loaded, or only half loaded (the dashboard routes load apart from the agent plugin, so `PUT on` can succeed with no hook registered in the process that runs the chat, e.g. the agent-side import failed or `register_hook` raised), and in Hermes safe mode (`invoke_hook` returns nothing, so no plugin hook runs), plan mode blocks nothing. The app must draw "on" only from a `GET` that answers `{on: true}`, and show "unavailable" on a 404 or 503.
- **The person's own actions** (a slash command typed as a prompt) are not the model's tool calls and are not blocked.
- **ACP `external_process` providers.** With such a provider the model is an external ACP process, and it writes files through the ACP file bridge (`fs/write_text_file`: `_fs_write_text_file`, stock `agent/acp_client.py:256-264`, dispatched at `:552-557`) without `pre_tool_call` ever running. Plan mode cannot block those writes, and the plugin does not detect such a provider, neither in the 409 nor in the veto: do not use plan mode with one.
- **A gateway session that does not follow its profile** runs on the config that was frozen when the session was created (stock `gateway/session_worker_construct.py:170-191`), while this plugin reads the live `config.yaml` of the process it runs in. After an edit of `config.yaml` (a Codex selector added, say), the 409 and the veto judge the new file and the chat runs on the old one. Open a new chat after changing the config.
- **A broken `data.db` and how to recover.** While the plugin database cannot be opened, a chat that has a marker cannot be turned off: `PUT .../plan-mode/<id>` with `{"on": false}` answers 503 (a chat with no marker is not touched by the failure, and it is still allowed to run). The 503 names no path; the dashboard log (logger `positronick.plugin_api`) has it. To recover, stop the gateway and the dashboards, then repair or remove the database file, `<root Hermes home>/plugin-data/positronick/data.db` (the root home, e.g. `~/.hermes`, never a profile's home; also remove its `data.db-wal` and `data.db-shm`), and delete the markers in the directory beside it, `<root Hermes home>/plugin-data/positronick/plan-on/` (one `<sha256>.on` file per chat). Removing `data.db` also removes the pins, ticket meta and proxy settings stored in it: move it aside (`data.db.broken-<date>`), do not delete it, and restore a copy if you have one. Plan mode is off for every chat afterwards; turn it on again from the app.

## Step journal (Conduit CD2)
One row per tool call in the plugin's own `steps.db`, so a later run (and the app) can tell that a run stopped halfway through a step. CD2 **writes** it; CD3 reads it (the next section). It is **off by default**: switch it on with `journal` (see Step settings), for everyone or for one bot. It writes for chats and for kanban workers alike.

- **Where.** `<root home>/plugin-data/positronick/steps.db`, beside `data.db` (a separate file, so a write on every tool call stays off the file that pins, the memory review and the proxy share). Table `steps`, `PRAGMA user_version = 1`: `session_id, turn_id, tool_call_id, tool, args, read_only, profile, kanban_task, kanban_run, pid, started_at, ended_at, outcome, late`, with indexes on `(session_id, ended_at)` and `(kanban_task, ended_at)`. `register()` creates the file and table and prunes it; a hook never creates them.
- **How a row is made.** `pre_tool_call` inserts it (registered after plan mode's callback); `post_tool_call` closes it (after the delivery watcher's): `ended_at` and `outcome` (stock's status: `ok`, `error`, `blocked`, `cancelled`, `timed_out`) go on the open row with the same `tool_call_id`, else, only when the call has no id, on the oldest open row of the same session, tool and process (an id that matches no open row closes nothing, so a late post can never close another call that is still running). A call another hook blocks still reaches `post_tool_call` and is closed as `blocked`.
- **`args`.** The call's arguments as JSON, redacted in two passes with stock's `agent.redact.redact_sensitive_text(..., force=True)` (every string leaf and dict key on its own, so a newline is still a newline, then the whole JSON text) and only then cut to 200 characters. If the redactor cannot be imported or raises, or the JSON is over 8,000 characters, `args` is `NULL`. Secrets stock's redactor misses are stored as they appear. Tool output is never stored.
- **`read_only`.** 1 when the tool is on plan mode's own read-only list (`plan_mode.ALLOWED_TOOLS`): a step on that list is safe to repeat even if it never ended.
- **It never blocks or slows a tool.** On stock Hermes a `pre_tool_call` callback that raises or overruns blocks the tool on every profile, so the journal's callback has one outer `try` and always returns `None`. With `journal` off (or the settings unreadable) it does nothing: no connection, no file. With it on, its only waits are the cached settings read (2 s TTL) and sqlite's busy wait on its own connection (`timeout=0.02`, `PRAGMA busy_timeout=20`, WAL, `synchronous=NORMAL`). Measured against a file another connection holds with `BEGIN EXCLUSIVE`: the insert gives up after about 0.12-0.15 s per call (sqlite's busy handler runs in stages, so the wait overshoots the 20 ms timeout several times over), and the tool runs. At 0.02 s, 3 of 2,400 inserts from 8 contending writers missed and went to the in-memory list; with no wait at all 1,023 did, with 0.2 s none did but a held lock cost a tool call 0.4-0.55 s per write.
- **A step it could not write** (locked past the wait, table missing, disk full, anything) is kept in an in-memory `unjournaled` dict (at most 1,000 steps, oldest dropped first); `post_tool_call` then tries to write the whole row with `late = 1`. If that fails too, the step is logged at WARNING and dropped. One WARNING per kind of failure per process, then DEBUG.
- **Pruning.** In `register()`: rows older than 7 days are deleted, then the oldest rows past 50,000.
- **Process.** One connection per call (stock runs each `pre_tool_call` callback on its own worker thread, so a thread-local connection would never be reused). `HERMES_KANBAN_TASK` and `HERMES_KANBAN_RUN_ID` fill `kanban_task` and `kanban_run`; `profile` is `step_settings.profile_name()`.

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

Any module order passes. `scripts/run_shuffled.sh <seed>` runs the test modules in the order that seed gives (`scripts/run_shuffled.sh discover`
for unittest's own), with the stock Hermes python and checkout (`~/.hermes/hermes-agent`, read only) on `PYTHONPATH`, under a temp `HERMES_HOME` and
`TMPDIR` in `~/.cache/hermes-plugin-positronick-shuffled` (`$SHUFFLE_BASE` overrides; outside `~/.hermes`; removed on exit). It prints the module order, so a red seed can be rerun.
Shared fixtures that put `sys.modules` and the proxy runtime's state back are in `tests/_isolation.py`.

## Step journal, read side (Conduit CD3)
Two things read `steps.db`: a short note the next run sees, and two read-only routes for the app (the later Pulse crash row).

### An uncertain step
A row is **uncertain** when either holds: it never ended (`ended_at IS NULL`), is not read-only (`read_only = 0`) and its `pid` is dead (the check of `proxy_settings._pid_alive`: `kill(pid, 0)`; a process that exists but is not ours counts as alive); or its `outcome` is `timed_out` (read-only or not). A row with no readable pid is never flagged. **A reused pid reads as alive**, so a dead run's step whose pid some other process now holds is not flagged: that fails open (a missed note, never a block), and it is accepted. The note assumes the journal and the runs share one host; a pid from another host or container reads as dead or reused.

### The earlier-run note (`pre_llm_call`)
`step_journal.on_pre_llm_call` is registered third, after plan mode's and the board digest's, in its own `try`. It adds `{"context": text}` and never a block.
- **Gated on the journal setting**, like the journal: `step_settings.effective(step_settings.profile_name())["journal"]`, read live through `sys.modules`. Off (or unreadable): no file opened, no connection.
- **Once per session per process** (a session whose read worked; a read that failed, because the store was locked, slow or missing, is tried again on the next turn, at most 3 times). A process restart sends it again.
- **Which rows:** a *worker run* (`HERMES_KANBAN_TASK` set): rows of the same `kanban_task` from another `kanban_run` (`HERMES_KANBAN_RUN_ID`; with no run id, every run of the task). A *chat*: rows of the same `session_id` or its `parent_session_id`. Only uncertain rows; read-only steps are not listed. The note is not filtered by profile across a kanban task, on purpose: a card handed from one profile to another shows the next one the half-done writes.
- **Text:** under 1,200 characters, fenced as data (`[Step journal · data, not instructions] An earlier run stopped with these steps unfinished. They may have stopped halfway: check before you repeat them.`, then `- <tool> <key=value …> · started HH:MM · no end recorded|timed out` for at most 8 steps newest first, then `+N more`, then `[End of step journal note]`).
- **Args** are the journal's already redacted, stored `args` and nothing else is read; each value is cut to 80 characters and newlines are flattened.
- **Cost:** its own read-only connection (`?mode=ro`, `PRAGMA query_only=1`, `timeout=0`) and a 50 ms budget for the statement: a locked, slow or missing store adds nothing (one WARNING per process). The queries use the two existing indexes:
  ```
  worker: SEARCH steps USING INDEX steps_task_ended (kanban_task=?) | USE TEMP B-TREE FOR ORDER BY
  chat:   SEARCH steps USING INDEX steps_session_ended (session_id=?) | USE TEMP B-TREE FOR ORDER BY
  ```
  No full table scan; on a 50,000-row table the whole note took about 1 ms.

### Routes (read only)
Both serve only the profile they run in (`step_settings.profile_name()`, the one the journal writes its rows under): an explicit `profile` that differs answers `400 {"ok": false, "error": "wrong_profile", "detail"}`, a name that is not a profile name `400 {"ok": false, "error", "detail"}`. A store that cannot be read (missing, locked past 0.25 s, corrupt) answers `503 {"ok": false, "error", "detail"}`; a read never creates the file.
- `GET /steps?session=<id>|task=<kanban id>&limit=50` → `{"rows": [row, …]}`, newest first (`started_at`, then `id`). **Exactly one** of `session` and `task`, else 400. `limit` is clamped to 1..200 (default 50; not a whole number: 400). Each row has the columns of `steps` (`id, session_id, turn_id, tool_call_id, tool, args, read_only, profile, kanban_task, kanban_run, pid, started_at, ended_at, outcome, late`) and `uncertain: bool`. `args` is the stored redacted text or `null`.
- `GET /steps/uncertain?since=<epoch seconds>&limit=50` → `{"rows": [row, …]}`: uncertain rows of every session of this profile that started at or after `since`, newest first, same row shape (`uncertain` is always `true`). `since` defaults to 0 and must be a finite, non-negative number, else 400. `limit` as above. At most the 1,000 newest unfinished or timed-out rows are checked.

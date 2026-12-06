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
  `/pin-keep/{chat}`, `/proxy`, `/proxy/global`, `/proxy/effective`, `/proxy/status`, `/proxy/bot/{name}`, `/app-chats/{session_id}`, `/plan-mode/{session_id}`.
- Four agent tools in toolset `positronick` (`ticket_meta_get`, `ticket_meta_set`, `pins_list`, `propose_plan`) and one system-prompt
  section, plus the render-hint section (below). Hooks: `post_compaction` (observer), `pre_llm_call` and `pre_tool_call` (plan mode, below); no slash commands, CLI commands or dashboard tab.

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
- **Codex runtime.** Refused (409) and vetoed (above) from this Hermes's config when ANY selector in it says `codex_app_server`: `model.openai_runtime`, `model.api_mode`, and the `api_mode` / `transport` / `apiMode` of **every** `providers.*` and `custom_providers[]` entry and of **every** `fallback_providers[]` / `fallback_model` entry, whether or not it is the active provider. Stock picks the provider per chat, not only from `model.provider`: a launch flag (`HERMES_TUI_PROVIDER`: `hermes_cli/main_tui_launch.py:611` → `tui_gateway/agent_factory.py:57-59,579,584`), a composer pick on `session.create` (`tui_gateway/methods_session_model_guard.py:39` → `agent_factory.py:556-558`) and the fallback chain (`agent_factory.py:523-537`; `agent/route_binding.py:32,69`; `agent/chat_completion_helpers.py:1811-1819`; the turn stays on the fallback during the primary's cooldown, `agent/agent_runtime_helpers.py:1423-1424`) can each land on a Codex entry, so the plugin does not try to work out which one a chat uses (the price: a Hermes with a Codex entry it never uses cannot use plan mode). `HERMES_TUI_PROVIDER` / `HERMES_INFERENCE_PROVIDER` naming a built-in adds nothing: no built-in's default runtime is `codex_app_server` (`hermes_cli/providers.py:31-36,61`: Codex-family built-ins are `codex_responses`, which runs through `pre_tool_call`); the opt-in for a built-in is `model.openai_runtime`, which is read. Read from the config file only (stock's `resolve_runtime_provider()` is never called because it has side effects); a config section that cannot be scanned, or a config that cannot be read, counts as unknown, so a plan-mode chat is vetoed) **and** from the route stored on the chat's own session row (read with stock's `SessionDB(read_only=True)`, only for a chat that is in plan mode or may be; a failed read counts as a veto). A chat that ran on Codex keeps that stored route after `/codex-runtime auto` (stock applies the stored route over the live config when it resumes the chat: `tui_gateway/agent_factory.py:146,181,603`, `gateway/slash_commands_model.py:229-233`), so it is refused and vetoed too: open a new chat. The 409 can only see this dashboard's own config and `state.db`, not another profile's; the turn veto is what covers them. It runs in the process that runs the chat, reads that process's own config and state, and matches the chat by its session id, its parent id and every id of its compression lineage (stock's own walk over that profile's `state.db`, read-only). It stops a chat that is in plan mode on the Codex runtime; it cannot stop a chat that was never put in plan mode, and when the lineage cannot be read it judges the turn on the ids it was given (the session id, the parent id, and the conversation id when a Hermes sends one). The stored route does not see an in-memory gateway `/model` override that has not reached the row yet. Hermes tools that Codex calls through MCP reach `pre_tool_call` with no session or conversation id, so the hook cannot match them to a chat and allows them; the turn veto is what keeps them out of a plan-mode chat (blocking every id-less call while any chat is on would stop unrelated bots and `execute_code` kernels). On a Hermes older than the `pre_llm_call` veto (stock `agent/turn_context.py:906-914`) the veto is ignored and nothing stops Codex.
- **Work started before `on`.** A `delegate_task` child matched by an id that is not the lineage root, a running `execute_code` kernel (its inner calls carry no ids) and background `terminal` processes keep running. No new such work can start.
- **`skills.inline_shell`.** `skill_view` is on the allowlist; with `skills.inline_shell` turned on (off by default) it would run a skill file's inline shell. Keep it off while using plan mode.
- **Silently off.** Where the plugin is not loaded, or only half loaded (the dashboard routes load apart from the agent plugin, so `PUT on` can succeed with no hook registered in the process that runs the chat, e.g. the agent-side import failed or `register_hook` raised), and in Hermes safe mode (`invoke_hook` returns nothing, so no plugin hook runs), plan mode blocks nothing. The app must draw "on" only from a `GET` that answers `{on: true}`, and show "unavailable" on a 404 or 503.
- **The person's own actions** (a slash command typed as a prompt) are not the model's tool calls and are not blocked.
- **ACP `external_process` providers.** With such a provider the model is an external ACP process, and it writes files through the ACP file bridge (`fs/write_text_file`: `_fs_write_text_file`, stock `agent/acp_client.py:256-264`, dispatched at `:552-557`) without `pre_tool_call` ever running. Plan mode cannot block those writes, and the plugin does not detect such a provider, neither in the 409 nor in the veto: do not use plan mode with one.
- **A gateway session that does not follow its profile** runs on the config that was frozen when the session was created (stock `gateway/session_worker_construct.py:170-191`), while this plugin reads the live `config.yaml` of the process it runs in. After an edit of `config.yaml` (a Codex selector added, say), the 409 and the veto judge the new file and the chat runs on the old one. Open a new chat after changing the config.
- **A broken `data.db` and how to recover.** While the plugin database cannot be opened, a chat that has a marker cannot be turned off: `PUT .../plan-mode/<id>` with `{"on": false}` answers 503 (a chat with no marker is not touched by the failure, and it is still allowed to run). The 503 names no path; the dashboard log (logger `positronick.plugin_api`) has it. To recover, stop the gateway and the dashboards, then repair or remove the database file, `<root Hermes home>/plugin-data/positronick/data.db` (the root home, e.g. `~/.hermes`, never a profile's home; also remove its `data.db-wal` and `data.db-shm`), and delete the markers in the directory beside it, `<root Hermes home>/plugin-data/positronick/plan-on/` (one `<sha256>.on` file per chat). Removing `data.db` also removes the pins, ticket meta and proxy settings stored in it: move it aside (`data.db.broken-<date>`), do not delete it, and restore a copy if you have one. Plan mode is off for every chat afterwards; turn it on again from the app.

## What v0.1's catalog proxy does, exactly
- Fetches `https://positronick.com/api/listings` and `/.well-known/skills/index.json` (fixed paths, no caller-supplied URL/path/query),
  GET only, anonymous (no cookies, no credentials, `trust_env=False`), no redirects, 8 s timeout, size cap, 5-minute cache,
  last good copy (up to 24 h) served as `stale` when positronick.com is down.
- Never reads your config, `.env`, sessions or any other plugin's data. Runs in-process like every Hermes plugin (not sandboxed).

## Install / undo (dev home shown; use the real one only with explicit OK)
```sh
export HERMES_HOME=$HOME/hermes-dev-data
hermes plugins install <git-url-or-owner/repo> --ref <40-hex commit> --force --enable    # install or update
hermes plugins remove positronick                                                         # undo (stored data stays)
```
- **Always pass the full `--ref`.** The installed clone's origin is the repo you installed from; a bare
  `hermes plugins update positronick` would take whatever that repo has checked out. An install held with `--ref` is
  also skipped by unattended updates.
- **Then restart the gateway and the dashboards.** A running gateway re-discovers plugins by itself, and v0.4 handles
  that safely (see "Hot install"), but a restart is the only way to be sure of a clean process, and a dashboard mounts
  `/proxy/*` only at start. Check `GET /api/plugins/positronick/proxy/status` afterwards.
- **Undo to the previous version:** `hermes plugins install <url> --ref <previous 40-hex> --force --enable`
  (v0.3's migration ignores the v0.4 tables; stored data stays), then restart. Or remove it entirely with
  `hermes plugins remove positronick` and restart. Until the restart, the wrappers already pass through.
- **Off without removing:** `PUT /proxy/global {"enabled": false}` (within 2 s, only in processes that loaded v0.4),
  or, certain, `POSITRONICK_PROXY=off` in the gateway's environment and a restart.

## Tests
```sh
HERMES_HOME=$(mktemp -d) <hermes python> -m unittest discover -s tests -v
```
All tests run against a temp `HERMES_HOME`; none read or write a real Hermes home.

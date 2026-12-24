// Loads desktop/plugin.js the way Hermes Desktop does (plain ESM, three importable specifiers) against stub modules, registers it, renders
// the Needs-you page with sample data and presses one choice. Prints one JSON line; tests/test_needs_you.py reads it.
//   node run.mjs <dir that holds plugin.mjs and node_modules/>
import { pathToFileURL } from 'node:url'
import path from 'node:path'

const dir = process.argv[2]
const state = (globalThis.__smoke = { calls: [], notes: [], invalidated: 0, forceOpen: false, data: null, error: null })
const plugin = (await import(pathToFileURL(path.join(dir, 'plugin.mjs')).href)).default

const registered = []
const disposers = []
const ctx = {
  onDispose: fn => disposers.push(fn),
  register: c => registered.push(c),
  registerMany: cs => registered.push(...cs),
  rest: async (p, opts) => {
    state.calls.push({ path: p, opts: opts || null })
    if (state.error) throw new Error(state.error)
    return opts && opts.method === 'POST' ? { ok: true, resumed: opts.body.resume !== false, status: 'ready' } : state.data
  }
}
plugin.register(ctx)

const texts = []
const buttons = []
const tags = new Set()
const rawHtml = []
function walk(node) {
  if (node === null || node === undefined || node === false || node === true) return
  if (typeof node === 'string' || typeof node === 'number') return void texts.push(String(node))
  if (Array.isArray(node)) return void node.forEach(walk)
  const { type, props } = node
  if (props && props.dangerouslySetInnerHTML) rawHtml.push(String(type && type.stubName ? type.stubName : type))
  if (typeof type === 'string') tags.add(type)
  if (typeof type === 'function') {
    if (type.stubName === 'Button') buttons.push(props)
    if (type.stubName) return void walk(type.stubName === 'EmptyState' || type.stubName === 'ErrorState' ? [props.title, props.description, props.children] : props.children)
    return void walk(type(props))
  }
  walk(props && props.children)
}
const page = registered.find(c => c.area === 'routes')
function render(data, { forceOpen = false, error = null, loading = false } = {}) {
  texts.length = 0
  buttons.length = 0
  Object.assign(state, { data, error, loading, forceOpen })
  walk(page.render())
  return { text: texts.join('\n'), labels: buttons.map(b => [].concat(b.children).join('')) }
}

const sample = {
  boards: [{ slug: 'alpha', name: 'Alpha', waiting: 2 }],
  errors: [{ board: 'beta', error: 'DatabaseError' }],
  items: [
    { board: 'alpha', board_name: 'Alpha', id: 't_1', title: 'Pick a colour', assignee: 'scout', reason: 'Which colour?', body: 'Card body', choices: ['red', 'blue'], question: true, last_comment: { author: 'scout', body: 'Either works', at: 1 }, blocked_at: 1700000000 },
    { board: 'alpha', board_name: 'Alpha', id: 't_2', title: 'Tracking epic', assignee: '', reason: 'Parked', body: '', choices: [], question: false, last_comment: null, blocked_at: 0 }
  ]
}

const closed = render(sample)
const blue = buttons.find(b => b.children === 'blue')
await blue.onClick()
const afterChoice = { calls: state.calls.slice(), notes: state.notes.slice(), invalidated: state.invalidated }
const opened = render(sample, { forceOpen: true })
const empty = render({ boards: [], errors: [], items: [] })
const failed = render(null, { error: 'boom' })
const loading = render(null, { loading: true })

// Hostile content, as a bot (or anyone who can write a card) could store it: it must come out as plain text children, the id and the
// board must be percent-encoded into the path, and a choice is sent as JSON text.
const hostileItem = {
  board: 'a/b?x=1#y', board_name: '<b>Board</b>', id: "t_1/../x' OR '1'='1", title: '<script>alert(1)</script>', assignee: '$(id)',
  reason: '<img src=x onerror=alert(1)>', body: '<iframe src=//evil></iframe>', question: true, blocked_at: 1700000000,
  choices: ['<script>x</script>', "'; DROP TABLE tasks;--", '`rm -rf ~`'],
  last_comment: { author: '<i>bot</i>', body: '&lt;b&gt; && cat /etc/passwd | sh', at: 1 }
}
state.calls.length = 0
state.notes.length = 0
tags.clear()
rawHtml.length = 0
const hostileData = { boards: [{ slug: 'a', name: 'A', waiting: 1 }], errors: [{ board: '<script>e</script>', error: 'x' }], items: [hostileItem] }
render(hostileData) // folded, and not busy: the state stub answers true for every boolean when forceOpen is set
await buttons.find(b => b.children === hostileItem.choices[1]).onClick()
const hostileView = render(hostileData, { forceOpen: true })
const hostile = { ...hostileView, tags: [...tags].sort(), rawHtml: rawHtml.slice(), calls: state.calls.slice() }
disposers.forEach(fn => fn())

console.log(JSON.stringify({
  id: plugin.id,
  defaultEnabled: plugin.defaultEnabled,
  areas: registered.map(c => c.area).sort(),
  nav: registered.find(c => c.area === 'sidebar.nav').data,
  palette: registered.find(c => c.area === 'palette').data.label,
  closed, opened, empty, failed, loading, afterChoice, hostile
}))

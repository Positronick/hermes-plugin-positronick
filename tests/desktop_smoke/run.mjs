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
function walk(node) {
  if (node === null || node === undefined || node === false || node === true) return
  if (typeof node === 'string' || typeof node === 'number') return void texts.push(String(node))
  if (Array.isArray(node)) return void node.forEach(walk)
  const { type, props } = node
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
disposers.forEach(fn => fn())

console.log(JSON.stringify({
  id: plugin.id,
  defaultEnabled: plugin.defaultEnabled,
  areas: registered.map(c => c.area).sort(),
  nav: registered.find(c => c.area === 'sidebar.nav').data,
  palette: registered.find(c => c.area === 'palette').data.label,
  closed, opened, empty, failed, loading, afterChoice
}))

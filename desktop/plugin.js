/**
 * Positronick's half for Hermes Desktop: the "Needs you" page.
 *
 * One list of the kanban cards that wait on you (blocked with kind needs_input) across every board of the Hermes this window is connected
 * to, and a way to answer each: pick one of the choices the bot offered, or type. The answer is written as a comment and the card is
 * unblocked by the plugin's Python half (GET /needs-you, POST /needs-you/<board>/<card>/answer), which uses Hermes' own kanban calls.
 *
 * Plain ESM, loaded uncompiled: jsx() calls, not JSX syntax. Only @hermes/plugin-sdk, react and react/jsx-runtime resolve.
 */

import {
  Badge,
  Button,
  EmptyState,
  ErrorState,
  host,
  PALETTE_AREA,
  queryClient,
  relativeTime,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  Textarea,
  useQuery,
  useValue
} from '@hermes/plugin-sdk'
import { useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'positronick'
const PATH = '/needs-you'
const POLL_MS = 30000

// ctx.rest of the loaded plugin (namespace-scoped to /api/plugins/positronick); null while the plugin is off.
let rest = null

const listKey = (connection, profile) => [ID, 'needs-you', connection || 'local', profile || '']

function load() {
  if (!rest) {
    return Promise.reject(new Error('The Positronick plugin is off.'))
  }

  return rest('/needs-you')
}

function sendAnswer(item, text, resume) {
  const board = encodeURIComponent(item.board)
  const card = encodeURIComponent(item.id)

  return rest(`/needs-you/${board}/${card}/answer`, { method: 'POST', body: { text, resume } })
}

function errorText(error) {
  const message = error && error.message ? String(error.message) : String(error || '')

  return message || 'The request failed.'
}

function Card({ item, onAnswered }) {
  const [text, setText] = useState('')
  const [busy, setBusy] = useState(false)
  const [open, setOpen] = useState(false)

  const submit = async (value, resume) => {
    const answer = String(value || '').trim()

    if (!answer || busy) {
      return
    }

    setBusy(true)

    try {
      const result = await sendAnswer(item, answer, resume)

      host.notify({
        kind: 'success',
        message: result.resumed ? `Answered ${item.id}: the card is back with its bot.` : `Answer saved on ${item.id}; the card stays parked.`
      })
      setText('')
      onAnswered()
    } catch (error) {
      host.notify({ kind: 'error', message: `${item.id}: ${errorText(error)}` })
    } finally {
      setBusy(false)
    }
  }

  const meta = [item.assignee ? `@${item.assignee}` : 'no assignee', item.id]

  if (item.blocked_at) {
    meta.push(`blocked ${relativeTime(item.blocked_at * 1000)}`)
  }

  return jsxs('div', {
    className: 'flex flex-col gap-2 rounded-md border border-(--ui-stroke-secondary) p-3',
    'data-needs-you-card': item.id,
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center gap-2',
        children: [
          jsx(Badge, { children: item.board_name || item.board }),
          jsx('div', { className: 'min-w-0 flex-1 text-sm font-medium text-(--ui-text-primary)', children: item.title })
        ]
      }),
      jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: meta.join(' · ') }),
      item.reason
        ? jsx('div', { className: 'whitespace-pre-wrap text-sm text-(--ui-text-primary)', children: item.reason })
        : jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'The bot gave no reason.' }),
      item.last_comment && item.last_comment.body
        ? jsxs('div', {
            className: 'whitespace-pre-wrap border-l-2 border-(--ui-stroke-secondary) pl-2 text-xs text-(--ui-text-secondary)',
            children: [jsx('span', { className: 'font-medium', children: `${item.last_comment.author || 'comment'}: ` }), item.last_comment.body]
          })
        : null,
      item.body
        ? jsxs('div', {
            children: [
              jsx(Button, {
                onClick: () => setOpen(!open),
                size: 'sm',
                type: 'button',
                variant: 'ghost',
                children: open ? 'Hide the card text' : 'Show the card text'
              }),
              open
                ? jsx('div', { className: 'mt-1 whitespace-pre-wrap text-xs text-(--ui-text-secondary)', children: item.body })
                : null
            ]
          })
        : null,
      item.choices && item.choices.length
        ? jsx('div', {
            className: 'flex flex-wrap gap-2',
            children: item.choices.map(choice =>
              jsx(
                Button,
                { disabled: busy, onClick: () => submit(choice, true), type: 'button', variant: 'outline', children: choice },
                choice
              )
            )
          })
        : null,
      jsx(Textarea, {
        'aria-label': `Answer for ${item.id}`,
        disabled: busy,
        onChange: event => setText(event.target.value),
        placeholder: 'Your answer, in your own words',
        rows: 2,
        value: text
      }),
      jsxs('div', {
        className: 'flex flex-wrap gap-2',
        children: [
          jsx(Button, {
            disabled: busy || !text.trim(),
            onClick: () => submit(text, true),
            type: 'button',
            children: 'Answer and resume the card'
          }),
          jsx(Button, {
            disabled: busy || !text.trim(),
            onClick: () => submit(text, false),
            type: 'button',
            variant: 'ghost',
            children: 'Save the answer, keep it parked'
          })
        ]
      })
    ]
  })
}

function Section({ title, hint, items, onAnswered }) {
  if (!items.length) {
    return null
  }

  return jsxs('div', {
    className: 'flex flex-col gap-2',
    children: [
      jsxs('div', {
        children: [
          jsx('div', { className: 'text-sm font-medium text-(--ui-text-primary)', children: `${title} (${items.length})` }),
          hint ? jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: hint }) : null
        ]
      }),
      ...items.map(item => jsx(Card, { item, onAnswered }, `${item.board}/${item.id}`))
    ]
  })
}

function NeedsYouPage() {
  const connection = useValue(host.state.connectionId)
  const profile = useValue(host.state.profile)
  const key = listKey(connection, profile)
  const [showParked, setShowParked] = useState(false)
  const query = useQuery({ queryFn: load, queryKey: key, refetchInterval: POLL_MS })
  const refresh = () => queryClient.invalidateQueries({ queryKey: key })

  if (query.isLoading) {
    return jsx('div', { className: 'p-4 text-sm text-(--ui-text-tertiary)', children: 'Reading the boards…' })
  }

  if (query.isError || !query.data) {
    return jsx(ErrorState, {
      description: errorText(query.error),
      title: 'The Needs-you list could not be read',
      children: jsx(Button, { onClick: refresh, type: 'button', variant: 'outline', children: 'Try again' })
    })
  }

  const items = query.data.items || []
  const errors = query.data.errors || []
  const asking = items.filter(item => item.question)
  const parked = items.filter(item => !item.question)

  return jsxs('div', {
    className: 'flex h-full flex-col gap-4 overflow-y-auto p-4',
    children: [
      jsxs('div', {
        className: 'flex flex-wrap items-center gap-3',
        children: [
          jsxs('div', {
            className: 'min-w-0 flex-1',
            children: [
              jsx('div', { className: 'text-base font-medium text-(--ui-text-primary)', children: 'Needs you' }),
              jsx('div', {
                className: 'text-xs text-(--ui-text-tertiary)',
                children: `${items.length} card${items.length === 1 ? '' : 's'} blocked on you across ${(query.data.boards || []).length} boards`
              })
            ]
          }),
          jsx(Button, { onClick: refresh, type: 'button', variant: 'outline', children: 'Refresh' })
        ]
      }),
      errors.length
        ? jsx('div', {
            className: 'text-xs text-(--ui-text-secondary)',
            children: `Could not read: ${errors.map(entry => entry.board).join(', ')}`
          })
        : null,
      items.length === 0
        ? jsx(EmptyState, { description: 'No card is blocked on you.', title: 'Nothing needs you' })
        : null,
      jsx(Section, { items: asking, onAnswered: refresh, title: 'Asking you' }),
      parked.length
        ? jsx(Button, {
            onClick: () => setShowParked(!showParked),
            type: 'button',
            variant: 'ghost',
            children: showParked ? `Hide the ${parked.length} parked without a question` : `Show ${parked.length} parked without a question`
          })
        : null,
      showParked
        ? jsx(Section, {
            hint: 'Blocked on you, but the bot wrote no question and offered no choices.',
            items: parked,
            onAnswered: refresh,
            title: 'Parked'
          })
        : null
    ]
  })
}

export default {
  id: 'positronick', // must match the folder Hermes copies this half into
  name: 'Positronick',
  defaultEnabled: false,
  register(ctx) {
    rest = ctx.rest
    ctx.onDispose(() => {
      rest = null
    })
    ctx.registerMany([
      { id: 'needs-you', area: ROUTES_AREA, data: { path: PATH }, render: () => jsx(NeedsYouPage, {}) },
      { id: 'needs-you-nav', area: SIDEBAR_NAV_AREA, order: 45, data: { codicon: 'bell-dot', label: 'Needs you', path: PATH } },
      {
        id: 'needs-you-open',
        area: PALETTE_AREA,
        data: {
          id: 'positronick.needsYou',
          keywords: ['needs', 'you', 'blocked', 'decisions', 'kanban', 'answer'],
          label: 'Open Needs you',
          run: () => host.navigate(PATH)
        }
      }
    ])
  }
}

/**
 * agent-limits — a status-bar chip with the limit windows of every subscription account (5 hours · week)
 * and a page with the details and the agent harness epics. Data: this plugin's backend, /api/plugins/agent-limits.
 * Plain ESM, loaded uncompiled: UI is jsx() calls.
 */
import {
  Button, ROUTES_AREA, SIDEBAR_NAV_AREA, STATUSBAR_AREAS, StatusDot, TRANSCRIPT_DIRECTIVE_AREA, Tip, cn, haptic, host,
  useQuery
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'agent-limits'
const PATH = '/agent-limits'
let rest = null   // ctx.rest, set in register()

function useStatus() {
  return useQuery({
    queryKey: [ID, 'status'],
    queryFn: () => rest('/status'),
    refetchInterval: 60_000,
    // the first answer may still be refreshing in the backend: ask again soon
    refetchOnWindowFocus: true
  })
}

const pct = value => (value === null || value === undefined ? '?' : `${value}`)
const when = iso => (iso ? new Date(iso).toLocaleString(undefined, { weekday: 'short', hour: '2-digit', minute: '2-digit' }) : '–')
const ago = s => (s === null || s === undefined ? 'never' : s < 90 ? `${s}s ago` : `${Math.round(s / 60)} min ago`)

function Chip() {
  const { data, isError } = useStatus()
  const pools = data?.pools ?? []
  const waiting = data?.waiting_owner ?? 0
  const tip = isError
    ? 'agent-limits: backend unreachable (is the plugin enabled on the gateway?)'
    : (data?.error ? `${data.error}\n` : '') +
      pools.map(p => `${p.pool}: 5h ${pct(p.five_hour)}%, week ${pct(p.week)}% — ${p.open ? 'open' : p.reason}`).join('\n') +
      (waiting ? `\n${waiting} epic(s) wait for your answer` : '') + `\nupdated ${ago(data?.age_s)}`
  return jsx(Tip, {
    label: tip || 'agent-limits: loading',
    children: jsxs('button', {
      type: 'button',
      className: cn(
        'inline-flex h-full items-center gap-2 px-1.5 text-[0.6875rem] tabular-nums transition-colors',
        'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground'
      ),
      onClick: () => { haptic('tap'); host.navigate(PATH) },
      children: [
        // never an empty chip: loading and failures say so
        !data && !isError && jsx('span', { children: 'limits…' }),
        (isError || (data?.error && !pools.length)) &&
          jsxs('span', { className: 'inline-flex items-center gap-1', children: [jsx(StatusDot, { tone: 'muted' }), 'limits ⚠'] }),
        ...pools.map(p => jsxs('span', {
          className: 'inline-flex items-center gap-1',
          children: [jsx(StatusDot, { tone: p.tone }), `${p.label} ${pct(p.five_hour)}·${pct(p.week)}`]
        }, p.pool)),
        waiting ? jsx('span', { className: 'text-(--ui-accent)', children: `❓${waiting}` }) : null
      ]
    })
  })
}

function Cell({ children, className }) {
  return jsx('td', { className: cn('px-2 py-1 align-top', className), children })
}

function PoolsTable({ pools }) {
  return jsxs('table', {
    className: 'w-full text-sm tabular-nums',
    children: [
      jsx('thead', {
        children: jsx('tr', {
          className: 'text-left text-(--ui-text-tertiary)',
          children: ['account', '5 h', 'resets', 'week', 'resets', 'state'].map(h => jsx('th', { className: 'px-2 py-1 font-normal', children: h }, h))
        })
      }),
      jsx('tbody', {
        children: pools.map(p => jsxs('tr', {
          className: 'border-t border-(--ui-stroke-secondary)',
          children: [
            jsx(Cell, { children: jsxs('span', { className: 'inline-flex items-center gap-1.5', children: [jsx(StatusDot, { tone: p.tone }), p.pool] }) }),
            jsx(Cell, { children: `${pct(p.five_hour)}%` }),
            jsx(Cell, { className: 'text-(--ui-text-tertiary)', children: when(p.five_hour_resets) }),
            jsx(Cell, { children: `${pct(p.week)}%` }),
            jsx(Cell, { className: 'text-(--ui-text-tertiary)', children: when(p.week_resets) }),
            jsx(Cell, { className: 'text-(--ui-text-secondary)', children: p.open ? 'open' : p.reason })
          ]
        }, p.pool))
      })
    ]
  })
}

function Epic({ epic }) {
  return jsxs('div', {
    className: 'flex flex-col gap-1 rounded-md border border-(--ui-stroke-secondary) p-2 text-sm',
    children: [
      jsxs('div', {
        className: 'flex items-baseline gap-2',
        children: [
          jsx('span', { className: 'font-medium', children: epic.id }),
          jsx('span', { className: 'text-(--ui-text-tertiary)', children: epic.phase }),
          jsx('span', { className: 'truncate text-(--ui-text-secondary)', children: epic.title })
        ]
      }),
      epic.step && jsx('div', {
        className: 'text-(--ui-text-secondary)',
        children: `▶ now: ${epic.step}` + (epic.step_since
          ? ` · for ${Math.max(0, Math.round((Date.now() - Date.parse(epic.step_since)) / 60000))} min` : '')
      }),
      epic.phase === 'READY' && jsx('div', {
        className: 'text-(--ui-accent)',
        children: `✅ ready to deliver: reply "deliver ${epic.id}" or run harness epic deliver ${epic.id}`
      }),
      epic.question && jsx('div', {
        className: 'text-(--ui-accent)',
        children: `❓ ${epic.question_from}: ${epic.question}  —  reply "${epic.id} <answer>" in Telegram or the chat`
      }),
      epic.budget && jsx('div', { className: 'text-(--ui-text-tertiary)', children: `⏸ ${epic.budget}` }),
      jsx('div', {
        className: 'text-(--ui-text-tertiary)',
        children: epic.tasks.map(t => `${t.id} ${t.status}${t.id === epic.current ? ' ◂' : ''}`).join(' · ')
      })
    ]
  })
}

function Page() {
  const { data, isError, error, refetch } = useStatus()
  const refresh = async () => { haptic('tap'); await rest('/refresh', { method: 'POST' }); refetch() }
  return jsxs('div', {
    className: 'flex h-full flex-col gap-4 overflow-auto p-4',
    children: [
      jsxs('div', {
        className: 'flex items-center gap-3',
        children: [
          jsx('div', { className: 'text-base font-medium', children: 'Agent limits' }),
          jsx('div', {
            className: 'text-xs text-(--ui-text-tertiary)',
            children: data ? `updated ${ago(data.age_s)}${data.refreshing ? ' · refreshing…' : ''}` : ''
          }),
          jsx(Button, { size: 'sm', variant: 'outline', onClick: refresh, children: 'Refresh' })
        ]
      }),
      isError && jsx('div', { className: 'text-sm text-(--ui-text-secondary)', children: `Backend unreachable: ${error?.message ?? error}` }),
      data?.error && jsx('div', { className: 'text-sm text-(--ui-text-secondary)', children: data.error }),
      data && jsx(PoolsTable, { pools: data.pools }),
      data && jsx('div', {
        className: 'text-xs text-(--ui-text-tertiary)',
        children: 'Yellow from 70% of 5 h or 85% of the week; red: closed for the harness (85% of 5 h, 95% or ahead of an even pace of the week, or off the subscription).'
      }),
      jsx('div', { className: 'text-base font-medium', children: 'Epics' }),
      data && (data.epics.length
        ? jsx('div', { className: 'flex flex-col gap-2', children: data.epics.map(e => jsx(Epic, { epic: e }, e.id)) })
        : jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'No open epics.' }))
    ]
  })
}

// ---- the live card in a chat: ::epic{id="EC-2"}, or ::epic{id="all"} for every open epic

const PHASE = { RUN: 'RUN', WAITING_OWNER: 'WAITING', WAITING_BUDGET: 'NO BUDGET', PAUSED: 'PAUSED', READY: 'READY',
  STOPPED: 'STOPPED', DONE: 'DONE' }
const MARK = { accepted: '✓', queued: '·', working: '▸', submitted: '▸', waiting_answer: '?' }
const minutes = iso => Math.max(0, Math.round((Date.now() - Date.parse(iso)) / 60000))

function useEpics() {
  return useQuery({ queryKey: [ID, 'status'], queryFn: () => rest('/status'), refetchInterval: 20_000 })
}

function Limits({ pools }) {
  return jsxs('div', {
    className: 'flex flex-wrap gap-3 border-t border-(--ui-stroke-secondary) pt-1.5 text-[0.6875rem] tabular-nums text-(--ui-text-tertiary)',
    children: [
      ...pools.map(p => jsxs('span', {
        className: 'inline-flex items-center gap-1',
        children: [jsx(StatusDot, { tone: p.tone }), `${p.pool.replace('claude-', '')} ${pct(p.five_hour)} · ${pct(p.week)}`]
      }, p.pool)),
      jsx('span', { children: '5h · week, %' })
    ]
  })
}

function EpicCard({ epic, pools, sessionId }) {
  const answer = text => {
    haptic('tap')
    if (!host.composer.submit(sessionId ?? null, `${epic.id} ${text}`)) {
      host.notify({ kind: 'warning', message: 'Open that chat to answer' })
    }
  }
  return jsxs('div', {
    className: 'my-1 flex max-w-xl flex-col gap-1.5 rounded-md border border-(--ui-stroke-secondary) p-2.5 text-sm',
    children: [
      jsxs('div', {
        className: 'flex items-baseline gap-2',
        children: [
          jsx('span', { className: 'font-semibold', children: epic.id }),
          jsx('span', { className: 'rounded border border-(--ui-stroke-secondary) px-1.5 text-[0.6875rem] text-(--ui-text-tertiary)', children: PHASE[epic.phase] ?? epic.phase }),
          jsx('span', { className: 'truncate text-(--ui-text-tertiary)', children: epic.title })
        ]
      }),
      epic.step && jsxs('div', {
        className: 'flex items-center gap-1.5',
        children: [jsx(StatusDot, { tone: 'good', className: 'animate-pulse' }),
          `now: ${epic.step}` + (epic.step_since ? ` · ${minutes(epic.step_since)} min` : '')]
      }),
      epic.phase === 'READY' && jsx('div', { className: 'text-(--ui-accent)', children: `✅ final audit passed · ${epic.tasks.length} of ${epic.tasks.length} tasks accepted · ready to deliver` }),
      epic.phase === 'WAITING_BUDGET' && jsx('div', { className: 'text-(--ui-text-secondary)', children: `⏸ ${epic.budget}` }),
      epic.tasks.length > 0 && jsx('div', {
        className: 'flex flex-col gap-0.5',
        children: epic.tasks.map(t => jsxs('div', {
          className: 'flex items-baseline gap-2',
          children: [
            jsx('span', { className: 'w-3.5 text-center', children: t.id === epic.current && t.status !== 'accepted' ? '▸' : MARK[t.status] ?? '·' }),
            jsx('span', { className: 'w-12 tabular-nums', children: t.id }),
            jsx('span', { className: cn('truncate', t.id === epic.current ? '' : 'text-(--ui-text-tertiary)'), children: t.title })
          ]
        }, t.id))
      }),
      epic.last && !epic.question && jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: `last: ${epic.last}` }),
      epic.question && jsxs('div', {
        className: 'flex flex-col gap-1 border-l-2 border-(--ui-accent) pl-2',
        children: [
          jsx('div', { className: 'whitespace-pre-wrap', children: `❓ ${epic.question_from}: ${epic.question}` }),
          (epic.options?.length > 0) && jsx('div', {
            className: 'flex flex-wrap gap-1.5',
            children: epic.options.map(o => jsx(Button, {
              size: 'xs', variant: o === epic.recommendation ? 'default' : 'outline', onClick: () => answer(o), children: o
            }, o))
          }),
          jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: `reply here or in Telegram: "${epic.id} <answer>"` })
        ]
      }),
      jsx(Limits, { pools })
    ]
  })
}

function EpicDirective({ attrs, sessionId }) {
  const { data, isError } = useEpics()
  if (isError) return jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'agent-limits: backend unreachable' })
  if (!data) return jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'loading the epic…' })
  const id = typeof attrs?.id === 'string' && /^[A-Z][A-Z0-9]*-\d+$/.test(attrs.id) ? attrs.id : null
  const epics = id ? data.epics.filter(e => e.id === id) : attrs?.id === 'all' ? data.epics : []
  if (!epics.length) {
    return jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: id ? `${id}: no open epic with this id` : attrs?.id === 'all' ? 'No open epics.' : `::epic needs id="<EPIC>" or id="all"` })
  }
  return jsx('div', { className: 'flex flex-col gap-2', children: epics.map(e => jsx(EpicCard, { epic: e, pools: data.pools, sessionId }, e.id)) })
}

export default {
  id: ID,
  name: 'Agent limits',
  register(ctx) {
    rest = ctx.rest
    ctx.register({
      id: 'epic-card',
      area: TRANSCRIPT_DIRECTIVE_AREA,
      data: { name: 'epic', render: ({ attrs, sessionId }) => jsx(EpicDirective, { attrs, sessionId }) }
    })
    ctx.registerMany([
      { id: 'chip', area: STATUSBAR_AREAS.right, order: 40, render: () => jsx(Chip, {}) },
      { id: 'page', area: ROUTES_AREA, data: { path: PATH }, render: () => jsx(Page, {}) },
      { id: 'nav', area: SIDEBAR_NAV_AREA, data: { path: PATH, label: 'Agent limits', codicon: 'pulse' } }
    ])
  }
}

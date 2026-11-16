/**
 * agent-limits — a status-bar chip with the limit windows of every subscription account (5 hours · week)
 * and a page with the details. Data: this plugin's backend, /api/plugins/agent-limits. The harness's epics are
 * the separate plugin agent-harness.
 * Plain ESM, loaded uncompiled: UI is jsx() calls.
 */
import {
  Button, ROUTES_AREA, SIDEBAR_NAV_AREA, STATUSBAR_AREAS, StatusDot, Tip, cn, haptic, host,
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
  const tip = isError
    ? 'agent-limits: backend unreachable (is the plugin enabled on the gateway?)'
    : (data?.error ? `${data.error}\n` : '') +
      pools.map(p => `${p.pool}: 5h ${pct(p.five_hour)}%, week ${pct(p.week)}% — ${p.open ? 'open' : p.reason}`).join('\n') +
      `\nupdated ${ago(data?.age_s)}`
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
        }, p.pool))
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
      })
    ]
  })
}

export default {
  id: ID,
  name: 'Agent limits',
  register(ctx) {
    rest = ctx.rest
    ctx.registerMany([
      { id: 'chip', area: STATUSBAR_AREAS.right, order: 40, render: () => jsx(Chip, {}) },
      { id: 'page', area: ROUTES_AREA, data: { path: PATH }, render: () => jsx(Page, {}) },
      { id: 'nav', area: SIDEBAR_NAV_AREA, data: { path: PATH, label: 'Agent limits', codicon: 'pulse' } }
    ])
  }
}

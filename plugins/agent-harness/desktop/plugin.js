/**
 * agent-harness - the agent harness epics in the desktop app: a status-bar chip (open epics, questions to the
 * owner), a page, and a live card the assistant puts in a chat with a line ::epic{id="EC-2"} (or id="all").
 * Data: this plugin's backend, /api/plugins/agent-harness. Limits of the accounts are a separate plugin.
 * Plain ESM, loaded uncompiled: UI is jsx() calls.
 */
import {
  Button, ROUTES_AREA, SIDEBAR_NAV_AREA, STATUSBAR_AREAS, SegmentedControl, StatusDot, Switch,
  TRANSCRIPT_DIRECTIVE_AREA, Tip, cn, haptic, host, useQuery, useQueryClient
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useEffect, useState } from 'react'

const ID = 'agent-harness'
const PATH = '/agent-harness'
let rest = null   // ctx.rest, set in register()
let os = null     // ctx.os: a native notification while the owner is away from Hermes

function useInbox(every = 15_000) {
  return useQuery({ queryKey: [ID, 'inbox'], queryFn: () => rest('/inbox'), refetchInterval: every, refetchOnWindowFocus: true })
}

function useMode(every = 20_000) {
  return useQuery({ queryKey: [ID, 'mode'], queryFn: () => rest('/mode'), refetchInterval: every })
}

// the owner's messages from the harness: a toast for each new one (native too when he is away), once per message
const shown = new Set()
let primed = false
const TOAST = { question: 'warning', warning: 'warning', error: 'error', info: 'info' }
function announce(items) {
  const unread = items.filter(i => !i.read)
  if (!primed) { unread.forEach(i => shown.add(i.id)); primed = true; return }   // no burst of old ones on start
  for (const item of unread.filter(i => !shown.has(i.id)).reverse()) {
    shown.add(item.id)
    host.notify({ kind: TOAST[item.kind] ?? 'info', message: item.text })
    if (item.kind !== 'info') os?.notify({ title: 'Agent harness', body: item.text, activate: PATH })
  }
}

function useEpics(every = 20_000) {
  return useQuery({ queryKey: [ID, 'epics'], queryFn: () => rest('/epics'), refetchInterval: every, refetchOnWindowFocus: true })
}

const ago = s => (s === null || s === undefined ? 'never' : s < 90 ? `${s}s ago` : `${Math.round(s / 60)} min ago`)

function Chip() {
  const { data, isError } = useEpics(30_000)
  const box = useInbox()
  useEffect(() => { if (box.data?.items) announce(box.data.items) }, [box.data])
  const unread = (box.data?.items ?? []).filter(i => !i.read).length
  const epics = data?.epics ?? []
  const waiting = data?.waiting_owner ?? 0
  const ready = epics.filter(e => e.phase === 'READY').length
  const tip = isError
    ? 'agent-harness: backend unreachable (is the plugin enabled on the gateway?)'
    : (data?.error ? `${data.error}\n` : '') +
      (epics.length ? epics.map(e => `${e.id} ${e.phase}${e.step ? ` - ${e.step}` : ''}`).join('\n') : 'no open epics') +
      `\nupdated ${ago(data?.age_s)}`
  return jsx(Tip, {
    label: tip,
    children: jsxs('button', {
      type: 'button',
      className: cn('inline-flex h-full items-center gap-1.5 px-1.5 text-[0.6875rem] tabular-nums transition-colors',
        'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground'),
      onClick: () => { haptic('tap'); host.navigate(PATH) },
      children: [
        // never an empty chip: loading and failures say so
        !data && !isError && jsx('span', { children: 'harness…' }),
        (isError || (data?.error && !epics.length)) && jsx('span', { children: 'harness ⚠' }),
        data && jsx('span', { children: `harness ${epics.length}` }),
        waiting ? jsx('span', { className: 'text-(--ui-accent)', children: `❓${waiting}` }) : null,
        unread ? jsx('span', { className: 'text-(--ui-accent)', children: `🔔${unread}` }) : null,
        ready ? jsx('span', { className: 'text-(--ui-accent)', children: `✅${ready}` }) : null
      ]
    })
  })
}

const PHASE = { RUN: 'RUN', WAITING_OWNER: 'WAITING', WAITING_BUDGET: 'NO BUDGET', PAUSED: 'PAUSED', READY: 'READY',
  STOPPED: 'STOPPED', DONE: 'PR OPEN' }
const MARK = { accepted: '✓', queued: '·', working: '▸', submitted: '▸', waiting_answer: '?' }
const minutes = iso => Math.max(0, Math.round((Date.now() - Date.parse(iso)) / 60000))

function EpicCard({ epic, sessionId }) {
  const [busy, setBusy] = useState(false)
  const answer = async text => {
    haptic('tap')
    if (epic.kind === 'kanban') {
      // «ок <PR>» on our own PR: the button does it, no chat turn
      setBusy(true)
      try {
        // publishing outlasts the desktop's 30 s request limit: start it, then poll its state
        let r = await rest(`/publish/${epic.id}`, { method: 'POST' })
        host.notify({ kind: 'info', message: `${text}: publishing…` })
        while (r.state === 'running') {
          await new Promise(resolve => setTimeout(resolve, 3000))
          r = await rest(`/publish/${epic.id}`)
        }
        const ok = r.ok && r.state === 'done'
        host.notify({ kind: ok ? 'success' : 'error', message: ok ? `${text}: sent` : `${text} failed: ${r.output}` })
      } catch (e) {
        host.notify({ kind: 'error', message: `${text} failed: ${e?.message ?? e}` })
      } finally { setBusy(false) }
      return
    }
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
      (epic.pr || epic.board) && jsxs('div', {
        className: 'flex gap-3 text-xs text-(--ui-text-tertiary)',
        children: [
          epic.pr && jsx('a', { href: epic.pr, target: '_blank', rel: 'noreferrer', className: 'underline', children: `PR #${epic.pr.split('/').pop()}` }),
          epic.board && jsx('span', { children: `board ${epic.board}` })
        ]
      }),
      epic.step && jsxs('div', {
        className: 'flex items-center gap-1.5',
        children: [jsx(StatusDot, { tone: 'good', className: 'animate-pulse' }),
          `now: ${epic.step}` + (epic.step_since ? ` · ${minutes(epic.step_since)} min` : '')]
      }),
      epic.phase === 'READY' && jsx('div', { className: 'text-(--ui-accent)', children: `✅ final audit passed · ${epic.tasks.length} of ${epic.tasks.length} tasks accepted · ready to deliver` }),
      epic.phase === 'WAITING_BUDGET' && jsx('div', { className: 'text-(--ui-text-secondary)', children: `⏸ ${epic.budget}` }),
      epic.tasks.length > 0 && (() => {
        const list = jsx('div', {
          className: 'flex flex-col gap-0.5',
          children: epic.tasks.map(t => jsxs('div', {
            className: 'flex items-baseline gap-2',
            children: [
              jsx('span', { className: 'w-3.5 text-center', children: t.id === epic.current && t.status !== 'accepted' ? '▸' : MARK[t.status] ?? '·' }),
              jsx('span', { className: 'w-12 tabular-nums', children: t.id }),
              jsx('span', { className: cn('truncate', t.id === epic.current ? '' : 'text-(--ui-text-tertiary)'), children: t.title })
            ]
          }, t.id))
        })
        // a Kanban run that waits for people (PR open, paused): the step history is folded away
        return epic.kind === 'kanban' && (epic.phase === 'DONE' || epic.phase === 'PAUSED')
          ? jsxs('details', { className: 'text-xs text-(--ui-text-tertiary)',
              children: [jsx('summary', { className: 'cursor-pointer', children: `history, ${epic.tasks.length} steps` }), list] })
          : list
      })(),
      epic.last && !epic.question && jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: `last: ${epic.last}` }),
      epic.question && jsxs('div', {
        className: 'flex flex-col gap-1 border-l-2 border-(--ui-accent) pl-2',
        children: [
          jsx('div', { className: 'whitespace-pre-wrap', children: `❓ ${epic.question_from}: ${epic.question}` }),
          (epic.options?.length > 0) && jsx('div', {
            className: 'flex flex-wrap gap-1.5',
            children: epic.options.map(o => jsx(Button, {
              size: 'xs', variant: o === epic.recommendation ? 'default' : 'outline', disabled: busy, onClick: () => answer(o), children: busy ? 'sending…' : o
            }, o))
          }),
          jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: epic.kind === 'kanban' ? 'the button pushes, replies in the threads and asks the reviewers again' : `reply here or in Telegram: "${epic.id} <answer>"` })
        ]
      }),
    ]
  })
}

const KIND_LABEL = [{ id: 'nonstop', label: 'Без остановок' }, { id: 'window', label: 'По окну' }, { id: 'pause', label: 'Пауза' }]

function Range({ label, value, min, max, step, onChange }) {
  return jsxs('label', {
    className: 'flex items-center gap-3 text-sm',
    children: [
      jsx('span', { className: 'w-56 text-(--ui-text-secondary)', children: label }),
      jsx('input', { type: 'range', min, max, step, value, className: 'w-48 accent-(--ui-accent)',
        onChange: e => onChange(Number(e.currentTarget.value)) })
    ]
  })
}

function ModePanel() {
  const client = useQueryClient()
  const { data } = useMode()
  const [draft, setDraft] = useState(null)
  const [saving, setSaving] = useState(false)
  useEffect(() => {
    if (data?.ok && !draft) {
      const m = data.mode ?? {}
      setDraft({ kind: m.kind ?? 'nonstop', max_active: m.max_active ?? 2, start: m.start ?? '14:00',
        end: m.end ?? '19:00', every_min: m.every_min ?? 90, today: !!m.until })
    }
  }, [data])
  const set = patch => setDraft(d => ({ ...d, ...patch }))
  const apply = async () => {
    haptic('tap')
    setSaving(true)
    try {
      const r = await rest('/mode', { method: 'POST', body: draft })
      host.notify({ kind: r.ok ? 'success' : 'error', message: r.ok ? `Режим: ${r.line}` : `Режим не сменён: ${r.error}` })
      client.invalidateQueries({ queryKey: [ID, 'mode'] })
    } finally { setSaving(false) }
  }
  return jsxs('div', {
    className: 'flex max-w-xl flex-col gap-2.5 rounded-md border border-(--ui-stroke-secondary) p-3',
    children: [
      jsxs('div', { className: 'flex items-baseline gap-2', children: [
        jsx('span', { className: 'text-sm font-medium', children: 'Режим работы' }),
        jsx('span', { className: 'text-xs text-(--ui-text-tertiary)', children: data?.ok ? `сейчас: ${data.line}` : data?.error ?? '…' })
      ] }),
      draft && jsx(SegmentedControl, { options: KIND_LABEL, value: draft.kind, onChange: kind => set({ kind }) }),
      draft?.kind === 'window' && jsxs('div', { className: 'flex flex-col gap-2', children: [
        jsxs('div', { className: 'flex items-center gap-2 text-sm', children: [
          jsx('span', { className: 'w-56 text-(--ui-text-secondary)', children: 'Окно' }),
          jsx('input', { type: 'time', value: draft.start, onChange: e => set({ start: e.currentTarget.value }),
            className: 'rounded border border-(--ui-stroke-secondary) bg-transparent px-1.5' }),
          '–',
          jsx('input', { type: 'time', value: draft.end, onChange: e => set({ end: e.currentTarget.value }),
            className: 'rounded border border-(--ui-stroke-secondary) bg-transparent px-1.5' })
        ] }),
        jsx(Range, { label: `Новая карточка раз в ${draft.every_min} мин`, value: draft.every_min, min: 30, max: 240,
          step: 15, onChange: every_min => set({ every_min }) })
      ] }),
      draft && draft.kind !== 'pause' && jsx(Range, { label: `Карточек одновременно: ${draft.max_active}`,
        value: draft.max_active, min: 1, max: 4, step: 1, onChange: max_active => set({ max_active }) }),
      draft && jsxs('label', { className: 'flex items-center gap-2 text-sm', children: [
        jsx(Switch, { checked: draft.today, onCheckedChange: today => set({ today }) }),
        jsx('span', { children: 'Только сегодня, после полуночи вернуть прежний' })
      ] }),
      draft && jsxs('div', { className: 'flex items-center gap-3', children: [
        jsx(Button, { size: 'sm', disabled: saving, onClick: apply, children: saving ? 'Сохраняю…' : 'Применить' }),
        jsx('span', { className: 'text-xs text-(--ui-text-tertiary)', children: 'начатые карточки доделываются в любом режиме' })
      ] })
    ]
  })
}

function InboxPanel() {
  const client = useQueryClient()
  const { data } = useInbox()
  const items = (data?.items ?? []).slice(0, 30)
  const unread = items.filter(i => !i.read)
  const read = async ids => {
    haptic('tap')
    await rest('/inbox/read', { method: 'POST', body: { ids } })
    client.invalidateQueries({ queryKey: [ID, 'inbox'] })
  }
  return jsxs('div', {
    className: 'flex max-w-xl flex-col gap-1.5',
    children: [
      jsxs('div', { className: 'flex items-center gap-3', children: [
        jsx('span', { className: 'text-sm font-medium', children: `Уведомления${unread.length ? ` · ${unread.length} новых` : ''}` }),
        unread.length > 0 && jsx(Button, { size: 'xs', variant: 'outline', onClick: () => read('all'), children: 'Прочитать все' })
      ] }),
      !items.length && jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'Пока ничего.' }),
      ...items.map(i => jsxs('div', {
        className: cn('flex items-start gap-2 rounded border border-(--ui-stroke-secondary) p-2 text-sm', i.read && 'opacity-60'),
        children: [
          jsx('span', { className: 'w-28 shrink-0 text-xs tabular-nums text-(--ui-text-tertiary)', children: i.at.slice(5, 16).replace('T', ' ') }),
          jsx('span', { className: cn('flex-1 whitespace-pre-wrap', !i.read && 'font-medium'), children: i.text }),
          !i.read && jsx(Button, { size: 'xs', variant: 'ghost', onClick: () => read([i.id]), children: '✓' })
        ]
      }, i.id))
    ]
  })
}

function Page() {
  const { data, isError, error, refetch } = useEpics()
  const refresh = async () => { haptic('tap'); await rest('/refresh', { method: 'POST' }); refetch() }
  return jsxs('div', {
    className: 'flex h-full flex-col gap-4 overflow-auto p-4',
    children: [
      jsxs('div', {
        className: 'flex items-center gap-3',
        children: [
          jsx('div', { className: 'text-base font-medium', children: 'Agent harness' }),
          jsx('div', { className: 'text-xs text-(--ui-text-tertiary)', children: data ? `updated ${ago(data.age_s)}` : '' }),
          jsx(Button, { size: 'sm', variant: 'outline', onClick: refresh, children: 'Refresh' })
        ]
      }),
      jsx(ModePanel, {}),
      jsx(InboxPanel, {}),
      isError && jsx('div', { className: 'text-sm text-(--ui-text-secondary)', children: `Backend unreachable: ${error?.message ?? error}` }),
      data?.error && jsx('div', { className: 'text-sm text-(--ui-text-secondary)', children: data.error }),
      data && (data.epics.length
        ? jsx('div', { className: 'flex flex-col gap-2', children: data.epics.map(e => jsx(EpicCard, { epic: e, sessionId: null }, e.id)) })
        : jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'Nothing running.' }))
    ]
  })
}

function EpicDirective({ attrs, sessionId }) {
  const { data, isError, refetch } = useEpics(10_000)
  const id = typeof attrs?.id === 'string' && /^[A-Za-z][A-Za-z0-9]*-[A-Za-z]*\d+$/.test(attrs.id) ? attrs.id : null
  const epics = data ? (id ? data.epics.filter(e => e.id === id) : attrs?.id === 'all' ? data.epics : []) : []
  const missing = !!data && !!id && !epics.length
  // an epic created a moment ago is not in the cache yet: ask the backend to read it now, once
  const [asked, setAsked] = useState(false)
  useEffect(() => {
    if (missing && !asked) { setAsked(true); rest('/refresh', { method: 'POST' }).then(() => refetch()).catch(() => {}) }
  }, [missing, asked])
  if (isError) return jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'agent-harness: backend unreachable' })
  if (!data) return jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'loading the epic…' })
  if (!epics.length) {
    return jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: id ? (asked ? `${id}: no open epic with this id` : `${id}: looking…`) : attrs?.id === 'all' ? 'Nothing running.' : `::epic needs id="<EPIC>" or id="all"` })
  }
  return jsx('div', { className: 'flex flex-col gap-2', children: epics.map(e => jsx(EpicCard, { epic: e, sessionId }, e.id)) })
}

export default {
  id: ID,
  name: 'Agent harness',
  register(ctx) {
    rest = ctx.rest
    os = ctx.os ?? null
    ctx.register({
      id: 'epic-card',
      area: TRANSCRIPT_DIRECTIVE_AREA,
      data: { name: 'epic', render: ({ attrs, sessionId }) => jsx(EpicDirective, { attrs, sessionId }) }
    })
    ctx.registerMany([
      { id: 'chip', area: STATUSBAR_AREAS.right, order: 41, render: () => jsx(Chip, {}) },
      { id: 'page', area: ROUTES_AREA, data: { path: PATH }, render: () => jsx(Page, {}) },
      { id: 'nav', area: SIDEBAR_NAV_AREA, data: { path: PATH, label: 'Agent harness', codicon: 'list-tree' } }
    ])
  }
}

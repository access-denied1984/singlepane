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

function useMode(every = 20_000) {
  return useQuery({ queryKey: [ID, 'mode'], queryFn: () => rest('/mode'), refetchInterval: every })
}

function useQueue() {
  return useQuery({ queryKey: [ID, 'queue'], queryFn: () => rest('/queue'), refetchInterval: 120_000 })
}

function useEpics(every = 20_000) {
  return useQuery({ queryKey: [ID, 'epics'], queryFn: () => rest('/epics'), refetchInterval: every, refetchOnWindowFocus: true })
}

// the work mode in the status bar: what may start now; a click opens the mode panel
function Chip() {
  const { data, isError } = useMode(30_000)
  const kind = data?.effective?.kind
  const icon = kind === 'pause' ? '⏸' : kind === 'window' ? '🕑' : '▶'
  return jsx(Tip, {
    label: isError ? 'agent-harness: backend unreachable (is the plugin enabled on the gateway?)'
      : data?.ok ? `Режим: ${data.line}` : data?.error ?? 'harness…',
    children: jsxs('button', {
      type: 'button',
      className: cn('inline-flex h-full items-center gap-1.5 px-1.5 text-[0.6875rem] tabular-nums transition-colors',
        'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground'),
      onClick: () => { haptic('tap'); host.navigate(PATH) },
      children: [
        !data && !isError && jsx('span', { children: 'harness…' }),
        (isError || (data && !data.ok)) && jsx('span', { children: 'harness ⚠' }),
        data?.ok && jsx('span', { children: `${icon} ${data.active}/${data.effective.max_active}` })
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
  const paused = data?.effective?.kind === 'pause'
  // Start / Stop: whether new cards are taken from the queue at all; started cards always finish
  const toggle = async () => {
    haptic('tap')
    const form = paused ? { ...draft, kind: draft.kind === 'pause' ? 'nonstop' : draft.kind, today: false }
      : { ...draft, kind: 'pause', today: false }
    setSaving(true)
    try {
      const r = await rest('/mode', { method: 'POST', body: form })
      host.notify({ kind: r.ok ? 'success' : 'error', message: r.ok ? (paused ? 'Карточки снова берутся из очереди' : 'Новые карточки не берутся; начатые доделываются') : `Не вышло: ${r.error}` })
      setDraft(null)
      client.invalidateQueries({ queryKey: [ID, 'mode'] })
    } finally { setSaving(false) }
  }
  return jsxs('div', {
    className: 'flex max-w-xl flex-col gap-2.5 rounded-md border border-(--ui-stroke-secondary) p-3',
    children: [
      draft && jsxs('div', { className: 'flex items-center gap-3', children: [
        jsx(Button, { size: 'sm', variant: paused ? 'default' : 'outline', disabled: saving, onClick: toggle,
          children: paused ? '▶ Старт' : '⏸ Стоп' }),
        jsx('span', { className: 'text-sm', children: paused ? 'Остановлено: новые карточки не берутся' : 'Идёт: карточки берутся из очереди' })
      ] }),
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

function QueuePanel() {
  const { data, isFetching } = useQueue()
  const items = data?.queue ?? []
  return jsxs('div', {
    className: 'flex max-w-xl flex-col gap-1 rounded-md border border-(--ui-stroke-secondary) p-3 text-sm',
    children: [
      jsx('span', { className: 'font-medium', children: 'Очередь: что возьмётся следующим' }),
      !data && jsx('span', { className: 'text-(--ui-text-tertiary)', children: 'читаю трекер…' }),
      data && !data.ok && jsx('span', { className: 'text-(--ui-text-tertiary)', children: `не прочитана: ${data.error}` }),
      data?.ok && !items.length && jsx('span', { className: 'text-(--ui-text-tertiary)', children: 'Готовых карточек нет: остальные ждут свои зависимости.' }),
      ...items.map((c, i) => jsxs('div', { className: 'flex gap-2', children: [
        jsx('span', { className: 'w-28 shrink-0 tabular-nums', children: `${i + 1}. ${c.ref}` }),
        jsx('span', { className: 'flex-1', children: c.title ?? '' }),
        c.on_prs?.length ? jsx('span', { className: 'text-xs text-(--ui-text-tertiary)', children: `поверх PR ${c.on_prs.map(n => '#' + n).join(', ')}` }) : null
      ] }, c.ref)),
      data?.ok && jsx('span', { className: 'text-xs text-(--ui-text-tertiary)', children: isFetching ? 'обновляю…' : `можно начать сейчас: ${data.may_start}` })
    ]
  })
}

// the mode panel and the queue: cards are on the Kanban board, the owner's questions on the corkboard
function Page() {
  return jsxs('div', {
    className: 'flex h-full flex-col gap-4 overflow-auto p-4',
    children: [
      jsx('div', { className: 'text-base font-medium', children: 'Agent harness' }),
      jsx(ModePanel, {}),
      jsx(QueuePanel, {}),
      jsx('div', { className: 'max-w-xl text-xs text-(--ui-text-tertiary)',
        children: 'Карточки и их ход — на доске Kanban. Вопросы к тебе — в панели Corkboard.' })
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

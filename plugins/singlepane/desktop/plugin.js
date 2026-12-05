/**
 * singlepane - the agent harness in one desktop tab: status-bar chips (the work mode, the limit windows of every
 * subscription account), one page (limits, buttons, queue, capacity, settings) and a live card the assistant puts in
 * a chat with a line ::epic{id="EC-2"} (or id="all").
 * Data: this plugin's backend, /api/plugins/singlepane.
 * Plain ESM, loaded uncompiled: UI is jsx() calls.
 */
import {
  Button, ROUTES_AREA, SIDEBAR_NAV_AREA, STATUSBAR_AREAS, SegmentedControl, StatusDot, Switch,
  TRANSCRIPT_DIRECTIVE_AREA, Tip, cn, haptic, host, useQuery, useQueryClient
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'
import { useEffect, useState } from 'react'

const ID = 'singlepane'
const PATH = '/singlepane'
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
function ModeChip() {
  const { data, isError } = useMode(30_000)
  const kind = data?.effective?.kind
  const icon = kind === 'pause' ? '⏸' : kind === 'window' ? '🕑' : '▶'
  return jsx(Tip, {
    label: isError ? 'singlepane: backend unreachable (is the plugin enabled on the gateway?)'
      : data?.ok ? `${KIND_TEXT[kind] ?? kind} · ${inWork(data.active, data.effective.max_active)}` : data?.error ?? 'harness…',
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

const KIND_LABEL = [{ id: 'nonstop', label: 'Nonstop' }, { id: 'window', label: 'Window' }, { id: 'pause', label: 'Pause' }]
const KIND_TEXT = { nonstop: 'nonstop', window: 'window', pause: 'paused: no new cards' }
const inWork = (n, max) => `${n} of ${max} card${max === 1 ? '' : 's'} in work`
const muted = 'text-xs text-(--ui-text-tertiary)'

function useControls() {
  return useQuery({ queryKey: [ID, 'controls'], queryFn: () => rest('/controls'), refetchInterval: 60_000 })
}

function usePicker(project, what, enabled) {
  return useQuery({ queryKey: [ID, 'picker', project, what], queryFn: () => rest(`/tracker/${project}/${what}`),
    enabled: !!project && enabled, staleTime: 300_000 })
}

async function saveControls(client, change, done) {
  const r = await rest('/controls', { method: 'POST', body: change })
  if (!r.ok) host.notify({ kind: 'error', message: `Not saved: ${r.error}` })
  else if (done) host.notify({ kind: 'success', message: done })
  client.invalidateQueries({ queryKey: [ID, 'controls'] })
  client.invalidateQueries({ queryKey: [ID, 'queue'] })
  return r
}

function Range({ label, value, min, max, step, onChange, suffix = '' }) {
  return jsxs('label', {
    className: 'flex items-center gap-3 text-sm',
    children: [
      jsx('span', { className: 'w-48 text-(--ui-text-secondary)', children: label }),
      jsx('input', { type: 'range', min, max, step, value, className: 'w-48 accent-(--ui-accent)',
        onChange: e => onChange(Number(e.currentTarget.value)) }),
      jsx('span', { className: 'w-16 tabular-nums font-medium', children: `${value}${suffix}` })
    ]
  })
}

// always on top: the three buttons and one line of what happens now
function Header() {
  const client = useQueryClient()
  const { data: mode } = useMode()
  const { data: queue } = useQueue()
  const [busy, setBusy] = useState(null)
  const press = async (button, label) => {
    haptic('tap')
    setBusy(button)
    try {
      const r = await rest(`/switch/${button}`, { method: 'POST' })
      host.notify({ kind: r.ok ? 'success' : 'error', message: r.ok ? label : `${label} failed: ${r.error}` })
    } finally {
      setBusy(null)
      for (const key of ['mode', 'queue', 'controls']) client.invalidateQueries({ queryKey: [ID, key] })
    }
  }
  const kind = mode?.effective?.kind
  const next = (queue?.queue ?? []).map(c => c.ref).slice(0, 2).join(', ')
  const line = mode?.ok
    ? [KIND_TEXT[kind] ?? kind, inWork(mode.active, mode.effective.max_active), next && `next: ${next}`]
        .filter(Boolean).join(' · ')
    : mode?.error ?? '…'
  return jsxs('div', {
    className: 'flex flex-wrap items-center gap-2 rounded-md border border-(--ui-stroke-secondary) p-2.5',
    children: [
      jsx(Button, { size: 'sm', variant: kind === 'pause' ? 'default' : 'outline', disabled: !!busy,
        onClick: () => press('start', 'Started: cards are taken from the queue'), children: busy === 'start' ? '…' : '▶ Start' }),
      jsx(Button, { size: 'sm', variant: 'outline', disabled: !!busy || kind === 'pause',
        onClick: () => press('stop', 'Stopped: no new cards; started ones finish'), children: busy === 'stop' ? '…' : '⏸ Stop' }),
      jsx('span', { className: 'ml-auto text-xs text-(--ui-text-secondary)', children: line }),
      ...(queue?.problems ?? []).map(p => jsx('div', {
        key: p.name,
        className: cn('w-full text-xs', p.blocking ? 'text-(--ui-text-danger,#e5484d)' : 'text-(--ui-text-warning,#f5a524)'),
        children: `${p.blocking ? '⛔ no new cards — ' : '⚠ '}${p.name}: ${p.detail}`
      }))
    ]
  })
}

function Tabs({ tabs, value, onChange }) {
  return jsx('div', {
    className: 'flex gap-1 border-b border-(--ui-stroke-secondary)',
    children: tabs.map(t => jsxs('button', {
      type: 'button',
      className: cn('-mb-px border-b-2 px-3 py-1.5 text-sm', t.id === value
        ? 'border-(--ui-accent) text-foreground' : 'border-transparent text-(--ui-text-tertiary) hover:text-foreground'),
      onClick: () => { haptic('tap'); onChange(t.id) },
      children: [t.label, t.badge ? jsx('span', { className: 'ml-1.5 rounded-full bg-(--ui-accent) px-1.5 text-[0.625rem] text-white', children: t.badge }) : null]
    }, t.id))
  })
}

function entryKey(e) { return e.kind === 'epic' ? `epic:${e.project}:${e.name}` : `card:${e.project}:${e.number}` }

function AddEpic({ project, queued, onAdd, onClose }) {
  const { data, isFetching } = usePicker(project, 'epics', true)
  const items = (data?.items ?? []).filter(e => !queued.has(`epic:${project}:${e.name}`))
  return jsxs('div', {
    className: 'flex max-h-64 flex-col gap-0.5 overflow-auto rounded-md border border-(--ui-stroke-secondary) p-1.5',
    children: [
      jsxs('div', { className: 'flex items-center gap-2 px-1', children: [
        jsx('span', { className: 'text-xs font-medium', children: 'Add an epic' }),
        jsx('span', { className: muted, children: isFetching ? 'reading the tracker…' : data && !data.ok ? data.error : '' }),
        jsx(Button, { size: 'xs', variant: 'ghost', className: 'ml-auto', onClick: onClose, children: 'Close' })
      ] }),
      ...items.map(e => jsxs('button', {
        type: 'button', className: 'flex gap-2 rounded px-1.5 py-1 text-left text-sm hover:bg-(--chrome-action-hover)',
        onClick: () => onAdd({ kind: 'epic', project, name: e.name }),
        children: [jsx('span', { className: 'w-10 shrink-0 tabular-nums text-(--ui-text-tertiary)', children: `#${e.name}` }),
          jsx('span', { className: 'flex-1 truncate', children: e.title ?? '' }),
          e.total != null && jsx('span', { className: muted, children: `${e.completed ?? 0}/${e.total} done` })]
      }, e.name))
    ]
  })
}

function AddCard({ project, queued, onAdd, onClose }) {
  const { data, isFetching } = usePicker(project, 'cards', true)
  const [text, setText] = useState('')
  const q = text.trim().toLowerCase()
  const items = (data?.items ?? []).filter(c => !queued.has(`card:${project}:${c.number}`)
    && (!q || String(c.number).includes(q) || c.title.toLowerCase().includes(q))).slice(0, 40)
  return jsxs('div', {
    className: 'flex max-h-72 flex-col gap-0.5 overflow-auto rounded-md border border-(--ui-stroke-secondary) p-1.5',
    children: [
      jsxs('div', { className: 'flex items-center gap-2 px-1', children: [
        jsx('input', { autoFocus: true, value: text, placeholder: 'Search by number or title',
          onChange: e => setText(e.currentTarget.value),
          className: 'flex-1 rounded border border-(--ui-stroke-secondary) bg-transparent px-2 py-0.5 text-sm' }),
        jsx('span', { className: muted, children: isFetching ? 'reading…' : data && !data.ok ? data.error : '' }),
        jsx(Button, { size: 'xs', variant: 'ghost', onClick: onClose, children: 'Close' })
      ] }),
      ...items.map(c => jsxs('button', {
        type: 'button', className: 'flex gap-2 rounded px-1.5 py-1 text-left text-sm hover:bg-(--chrome-action-hover)',
        onClick: () => onAdd({ kind: 'card', project, number: c.number }),
        children: [jsx('span', { className: 'w-16 tabular-nums', children: c.number }),
          jsx('span', { className: 'flex-1 truncate', children: c.title }), jsx('span', { className: muted, children: c.status })]
      }, c.number))
    ]
  })
}

function QueueTab() {
  const client = useQueryClient()
  const { data } = useControls()
  const { data: next } = useQueue()
  const { data: cards } = usePicker(data?.projects?.[0], 'cards', !!data?.ok)
  const { data: epics } = usePicker(data?.projects?.[0], 'epics', !!data?.ok)
  const [list, setList] = useState(null)
  const [adding, setAdding] = useState(null)
  const [drag, setDrag] = useState(null)
  const [over, setOver] = useState(null)
  const [project, setProject] = useState(null)
  const [refreshing, setRefreshing] = useState(false)
  useEffect(() => { if (data?.ok) { setList(data.queue); setProject(p => p ?? data.projects?.[0]) } }, [data])
  if (!data) return jsx('div', { className: muted, children: 'loading…' })
  if (!data.ok) return jsx('div', { className: muted, children: data.error })
  const items = list ?? []
  const queued = new Set(items.map(entryKey))
  // a card's title by its own project: the tick reads every queued card; the picker of the first project is the fallback
  const titles = Object.fromEntries([...(cards?.items ?? []).map(c => [`${data?.projects?.[0]}#${c.number}`, c.title]),
    ...(next?.titles ?? []).map(c => [`${c.project}#${c.number}`, c.title])])
  const epicTitles = Object.fromEntries((epics?.items ?? []).map(x => [x.name, x.title]))
  const save = async next_ => { setList(next_); await saveControls(client, { queue: next_ }) }
  const move = (from, to) => {
    if (to < 0 || to >= items.length || from === to) return
    const copy = [...items]; const [it] = copy.splice(from, 1); copy.splice(to, 0, it); save(copy)
  }
  const add = entry => { haptic('tap'); setAdding(null); save([...items, entry]) }
  // the lists are cached for 5 minutes (here and on the backend): read the tracker now
  const refresh = async () => {
    haptic('tap')
    setRefreshing(true)
    try {
      await Promise.all(['cards', 'epics'].map(async what => {
        const fresh = await rest(`/tracker/${project ?? data.projects?.[0]}/${what}?fresh=true`)
        client.setQueryData([ID, 'picker', project ?? data.projects?.[0], what], fresh)
      }))
    } catch (error) {
      host.notify({ kind: 'error', message: `Refresh failed: ${error?.message ?? error}` })
    } finally {
      setRefreshing(false)
      client.invalidateQueries({ queryKey: [ID, 'queue'] })
      client.invalidateQueries({ queryKey: [ID, 'controls'] })
    }
  }
  return jsxs('div', {
    className: 'flex flex-col gap-2',
    children: [
      jsxs('div', { className: 'flex items-center gap-2', children: [
        jsx(Button, { size: 'sm', variant: 'outline', onClick: () => setAdding(adding === 'epic' ? null : 'epic'), children: '+ Epic' }),
        jsx(Button, { size: 'sm', variant: 'outline', onClick: () => setAdding(adding === 'card' ? null : 'card'), children: '+ Card' }),
        (data.projects?.length ?? 0) > 1 && jsx('select', { value: project ?? '', onChange: e => setProject(e.currentTarget.value),
          className: 'rounded border border-(--ui-stroke-secondary) bg-transparent px-1 text-sm',
          children: data.projects.map(p => jsx('option', { value: p, children: p }, p)) }),
        jsx('span', { className: muted, children: 'drag ⋮⋮ or use ↑↓ to reorder · lists come from the tracker' }),
        jsx(Button, { size: 'sm', variant: 'outline', className: 'ml-auto', disabled: refreshing,
          title: 'Read the cards and epics from the tracker now', onClick: refresh, children: refreshing ? '…' : '↻ Refresh' })
      ] }),
      adding === 'epic' && jsx(AddEpic, { project, queued, onAdd: add, onClose: () => setAdding(null) }),
      adding === 'card' && jsx(AddCard, { project, queued, onAdd: add, onClose: () => setAdding(null) }),
      !items.length && jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'The queue is empty: add an epic or a card.' }),
      ...items.map((e, i) => jsxs('div', {
        draggable: true,
        onDragStart: ev => { setDrag(i); ev.dataTransfer.effectAllowed = 'move'; ev.dataTransfer.setData('text/plain', String(i)) },
        onDragOver: ev => { ev.preventDefault(); if (over !== i) setOver(i) },
        onDragLeave: () => setOver(o => (o === i ? null : o)),
        onDrop: ev => { ev.preventDefault(); const from = drag ?? Number(ev.dataTransfer.getData('text/plain')); setDrag(null); setOver(null); move(from, i) },
        onDragEnd: () => { setDrag(null); setOver(null) },
        className: cn('flex items-center gap-2 rounded-md border px-2 py-1.5 text-sm',
          over === i && drag !== i ? 'border-(--ui-accent)' : 'border-(--ui-stroke-secondary)', drag === i && 'opacity-50'),
        children: [
          jsx('span', { className: 'cursor-grab select-none text-(--ui-text-tertiary)', title: 'drag to reorder', children: '⋮⋮' }),
          jsx('span', { className: 'w-14 shrink-0 rounded border border-(--ui-stroke-secondary) px-1 text-center text-[0.6875rem] text-(--ui-text-tertiary)', children: e.kind }),
          e.kind === 'epic'
            ? jsxs('span', { className: 'flex flex-1 gap-2 truncate', children: [
                jsx('span', { className: 'font-medium tabular-nums', children: `#${e.name}` }),
                jsx('span', { className: 'truncate', children: epicTitles[e.name] ?? '' })] })
            : jsxs('span', { className: 'flex flex-1 gap-2 truncate', children: [
                jsx('span', { className: 'font-medium tabular-nums', children: `#${e.number}` }),
                jsx('span', { className: 'truncate', children: titles[`${e.project}#${e.number}`] ?? '' })] }),
          jsx(Button, { size: 'xs', variant: 'ghost', disabled: i === 0, onClick: () => move(i, i - 1), children: '↑' }),
          jsx(Button, { size: 'xs', variant: 'ghost', disabled: i === items.length - 1, onClick: () => move(i, i + 1), children: '↓' }),
          jsx(Button, { size: 'xs', variant: 'ghost', onClick: () => save(items.filter((_, j) => j !== i)), children: '✕' })
        ]
      }, entryKey(e))),
      jsx('div', { className: 'pt-1 text-xs text-(--ui-text-secondary)', children: !next ? 'Next to start: reading…'
        : !next.ok ? `Next to start: not read (${next.error})`
        : next.queue.length ? `Next to start: ${next.queue.map(c => `${c.ref}${c.on_prs?.length ? ` (on #${c.on_prs.join(', #')})` : ''}`).join(' · ')}`
        : 'Next to start: nothing is ready, the rest waits for its dependencies.' }),
      jsx(SkipList, { project: project ?? data.projects?.[0], titles })
    ]
  })
}

// ---- settings, one tab per topic: a setting lives in exactly one place, beside what it affects ----
function Row({ title, hint, children }) {
  return jsxs('div', {
    className: 'flex items-center gap-3 border-b border-(--ui-stroke-secondary) py-2 text-sm last:border-0',
    children: [
      jsxs('span', { className: 'flex flex-1 flex-col', children: [jsx('span', { children: title }), hint && jsx('span', { className: muted, children: hint })] }),
      children
    ]
  })
}

function Section({ title, children }) {
  return jsxs('div', { className: 'flex flex-col', children: [
    jsx('div', { className: 'pt-3 pb-1 text-xs font-medium uppercase text-(--ui-text-tertiary)', children: title }), ...children] })
}

// whose controls the tabs show: '' is the defaults, a name is that project (its effective values, its own marked)
function ProjectPicker({ project, onChange }) {
  const { data } = useControls()
  if (!data?.ok) return null
  return jsx('select', { 'aria-label': 'Project', value: project, onChange: e => onChange(e.currentTarget.value),
    children: [jsx('option', { value: '', children: 'All projects (default)' }),
      ...data.projects.map(p => jsx('option', { value: p, children: p }, p))] })
}

function useSettings(project = '') {
  const client = useQueryClient()
  const { data } = useControls()
  const save = (change, done) => { haptic('tap'); return saveControls(client, project ? { project, ...change } : change, done) }
  const shown = project ? data?.effective?.[project] : data
  const owns = field => {
    const [group, name] = field.split('.')
    const own = data?.per_project?.[project]
    return !!project && (name === undefined ? own?.[group] !== undefined : own?.[group]?.[name] !== undefined)
  }
  // a project's own value carries a mark and a button that sends `reset`; the defaults have neither
  const mark = (fields, done) => project && fields.some(owns) && jsxs('span', { className: 'flex items-center gap-1', children: [
    jsx('span', { className: muted, children: 'own value' }),
    jsx(Button, { size: 'xs', variant: 'ghost', onClick: () => save({ reset: fields.filter(owns) }, done), children: 'reset' })] })
  const job = (id, title, hint) => jsx(Row, { title, hint, children: jsxs('span', { className: 'flex items-center gap-2', children: [
    mark([`jobs.${id}`], `${title}: default restored`),
    jsx(Switch, { checked: !!shown.jobs[id], onCheckedChange: v => save({ jobs: { [id]: v } }, `${title}: ${v ? 'on' : 'off'}`) })] }) }, id)
  const ask = (id, title, hint) => jsx(Row, { title, hint, children: jsxs('span', { className: 'flex items-center gap-2', children: [
    mark([`approvals.${id}`], `${title}: default restored`),
    jsx(SegmentedControl, { options: [{ id: 'ask', label: 'Ask me' }, { id: 'auto', label: 'Do it' }], value: shown.approvals[id],
      onChange: v => save({ approvals: { [id]: v } }, `${title}: ${v === 'ask' ? 'ask me' : 'do it'}`) })] }) }, id)
  return { data, shown, save, job, ask, mark, owns }
}

function OurPrsTab({ project = '' }) {
  const { data, shown, save, job, ask, mark } = useSettings(project)
  if (!data?.ok || !shown) return jsx('div', { className: muted, children: data?.error ?? 'loading…' })
  const policy = shown.policy ?? { priority: ['pr_fixes', 'cards'], on_comment: 'ask' }
  return jsxs('div', { className: 'flex flex-col', children: [
    jsx(Section, { title: 'Review comments on our PRs', children: [
      job('pr_fixes', 'Handle new review comments by myself', 'a worker checks each comment, fixes or answers it; nothing goes to GitHub before the decision below'),
      jsx(Row, { title: 'What happens with the result',
        hint: 'Ask me: you get what the reviewer wrote, the agent\'s verdict and why, and decide. Do it: pushed and answered at once.',
        children: jsxs('span', { className: 'flex items-center gap-2', children: [
          mark(['policy.on_comment', 'approvals.publish_fixes'], 'Review comments: default restored'),
          jsx(SegmentedControl, { options: [{ id: 'ask', label: 'Ask me' }, { id: 'fix', label: 'Do it' }], value: policy.on_comment,
            onChange: v => save({ policy: { on_comment: v }, approvals: { publish_fixes: v === 'fix' ? 'auto' : 'ask' } },
              `Review comments: ${v === 'fix' ? 'do it' : 'ask me'}`) })] }) }, 'on_comment')
    ] }),
    jsx(Section, { title: 'Stacks and merge', children: [
      job('stack_sync', 'Keep PR stacks up to date', 'the base is merged into our PRs; conflicts go to a worker'),
      ask('merge', 'Merge a PR')
    ] })
  ] })
}

function ColleaguesTab({ project = '' }) {
  const { data, shown, job, ask } = useSettings(project)
  if (!data?.ok || !shown) return jsx('div', { className: muted, children: data?.error ?? 'loading…' })
  return jsxs('div', { className: 'flex flex-col', children: [
    jsx(Section, { title: "Colleagues' PRs", children: [
      job('review_colleagues', "Review colleagues' PRs", 'where I am a reviewer; the agent writes drafts only'),
      ask('post_review', "Post a review on a colleague's PR")
    ] }),
    jsx(Section, { title: 'What colleagues write to me', children: [
      job('comments_to_me', 'Comments to me', 'GitHub and tracker → Corkboard')
    ] })
  ] })
}

function SafetyTab({ project = '' }) {
  const { data, shown, ask } = useSettings(project)
  if (!data?.ok || !shown) return jsx('div', { className: muted, children: data?.error ?? 'loading…' })
  return jsxs('div', { className: 'flex flex-col', children: [
    jsx('div', { className: 'pb-1 ' + muted, children: 'Ask me: a Yes/No question in Corkboard, the action waits. Do it: done at once, you get one line.' }),
    jsx(Section, { title: 'Without asking', children: [
      ask('open_pr', 'Open a PR for a finished card'),
      ask('tracker_move', 'Move a card in the tracker')
    ] })
  ] })
}

// the limit and the mode are the Mode panel; the order of work is beside them
function CapacityTab({ project = '' }) {
  const { data, save } = useSettings(project)
  const policy = (project ? data?.effective?.[project]?.policy : data?.policy) ?? { priority: ['pr_fixes', 'cards'] }
  const fixesFirst = policy.priority[0] === 'pr_fixes'
  const limit = project ? data?.effective?.[project]?.max_active : null
  return jsxs('div', { className: 'flex flex-col', children: [
    !project && jsx(ModeTab, {}),
    project && data?.ok && jsx(Row, { title: 'Cards at once', children:
      jsx('select', { 'aria-label': 'Cards at once', value: limit == null ? '' : String(limit),
        onChange: e => save(e.currentTarget.value ? { max_active: Number(e.currentTarget.value) }
          : { reset: ['max_active'] }, 'Project capacity saved'),
        children: [jsx('option', { value: '', children: 'Machine limit' }),
          ...Array.from({ length: data.max_active_limit }, (_, i) => jsx('option', { value: String(i + 1), children: String(i + 1) }, i))] }) }),
    data?.ok && jsx(Section, { title: 'Order of work', children: [
      jsx(Row, { title: 'What takes a free slot first',
        hint: 'Fixes of our PRs and new cards share the machine limit.',
        children: jsx(SegmentedControl, { options: [{ id: 'fixes', label: 'Fixes first' }, { id: 'cards', label: 'Cards first' }],
          value: fixesFirst ? 'fixes' : 'cards',
          onChange: v => save({ policy: { priority: v === 'fixes' ? ['pr_fixes', 'cards'] : ['cards', 'pr_fixes'] } },
            `Order: ${v === 'fixes' ? 'fixes first' : 'cards first'}`) }) }, 'priority'),
      project && jsx(Button, { size: 'sm', variant: 'ghost', onClick: () => save({ reset: ['policy.priority'] }, 'Default order restored'),
        children: 'Use default order' })
    ] })
  ] })
}

// cards the harness never takes from an epic (another team's area): shown at the foot of the queue
function SkipList({ project, titles }) {
  const { data, save } = useSettings()
  const [text, setText] = useState('')
  if (!data?.ok) return null
  const skip = data.skip ?? []
  const write = list => save({ skip: list }, 'Skip list saved')
  const add = () => {
    const number = Number(text.replace(/\D/g, ''))
    if (!number || skip.some(x => x.project === project && x.number === number)) return
    setText(''); write([...skip, { project, number }])
  }
  return jsx(Section, { title: 'Never taken by the harness (frontend and other teams)', children: [
    ...skip.map(x => jsx(Row, { title: `#${x.number}  ${titles[x.number] ?? ''}`, children:
      jsx(Button, { size: 'xs', variant: 'ghost', onClick: () => write(skip.filter(y => y !== x)), children: '✕' }) }, `${x.project}:${x.number}`)),
    jsxs('div', { className: 'flex items-center gap-2 pt-1', children: [
      jsx('input', { value: text, placeholder: 'card number', onChange: e => setText(e.currentTarget.value),
        onKeyDown: e => { if (e.key === 'Enter') add() },
        className: 'w-32 rounded border border-(--ui-stroke-secondary) bg-transparent px-1 text-sm' }),
      jsx(Button, { size: 'sm', variant: 'outline', onClick: add, children: 'Add' })
    ] })
  ] })
}

function ModeTab() {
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
      host.notify({ kind: r.ok ? 'success' : 'error', message: r.ok ? 'Mode saved' : `Mode not saved: ${r.error}` })
      client.invalidateQueries({ queryKey: [ID, 'mode'] })
    } finally { setSaving(false) }
  }
  if (!draft) return jsx('div', { className: muted, children: data?.error ?? 'loading…' })
  return jsxs('div', {
    className: 'flex flex-col gap-3',
    children: [
      jsxs('div', { className: 'flex items-center gap-3 text-sm', children: [
        jsx('span', { className: 'w-48 text-(--ui-text-secondary)', children: 'When to take new cards' }),
        jsx(SegmentedControl, { options: KIND_LABEL, value: draft.kind, onChange: kind => set({ kind }) })] }),
      draft.kind === 'window' && jsxs('div', { className: 'flex items-center gap-3 text-sm', children: [
        jsx('span', { className: 'w-48 text-(--ui-text-secondary)', children: 'Window' }),
        jsx('input', { type: 'time', value: draft.start, onChange: e => set({ start: e.currentTarget.value }),
          className: 'rounded border border-(--ui-stroke-secondary) bg-transparent px-1.5' }),
        '–',
        jsx('input', { type: 'time', value: draft.end, onChange: e => set({ end: e.currentTarget.value }),
          className: 'rounded border border-(--ui-stroke-secondary) bg-transparent px-1.5' })] }),
      draft.kind === 'window' && jsx(Range, { label: 'A new card every', value: draft.every_min, min: 30, max: 240, step: 15,
        suffix: ' min', onChange: every_min => set({ every_min }) }),
      draft.kind !== 'pause' && jsx(Range, { label: 'Cards at once', value: draft.max_active, min: 1, max: 4, step: 1,
        onChange: max_active => set({ max_active }) }),
      jsxs('label', { className: 'flex items-center gap-3 text-sm', children: [
        jsx(Switch, { checked: draft.today, onCheckedChange: today => set({ today }) }),
        jsx('span', { children: 'Today only (back to the mode before after midnight)' })] }),
      jsxs('div', { className: 'flex items-center gap-3', children: [
        jsx(Button, { size: 'sm', disabled: saving, onClick: apply, children: saving ? 'Saving…' : 'Apply' }),
        jsx('span', { className: muted, children: 'started cards always finish' })] })
    ]
  })
}

// the read-only history of a card or a colleague PR: one page at a time, details on demand, every gap named.
// All text is rendered as text (never as markup); a link is made only from an http(s) address.
const KIND_NAMES = { task: 'Task', review: 'Colleague review' }
const safeUrl = u => typeof u === 'string' && /^https?:\/\/[^\s]+$/.test(u) ? u : null

function historyPath(kind, project, reference, after, question) {
  const q = [after && `after=${encodeURIComponent(after)}`, question && `question=${encodeURIComponent(question)}`].filter(Boolean)
  return `/history/${kind}/${encodeURIComponent(project)}/${encodeURIComponent(reference)}${q.length ? '?' + q.join('&') : ''}`
}

const eventSummary = e => {
  const d = e.details ?? {}
  return [d.title, d.state, d.outcome ?? d.status, d.profile, d.round && `round ${d.round}`, d.exit !== undefined && d.exit !== null && `exit ${d.exit}`]
    .filter(x => x !== undefined && x !== null && x !== false && x !== '').join(' · ')
}

const flat = (value) => typeof value === 'object' && value !== null ? JSON.stringify(value) : String(value)

function sessionText(session) {
  if (!session) return null
  if (session.status !== 'known') return `session ${session.status}`
  return session.profile ? `session ${session.id} · profile ${session.profile}` : `session ${session.id} · profile not recorded`
}

// The route of a profile: the gateway this plugin is served from and the profile, taken from the Desktop's own agent
// roster. A profile that roster does not list (or marks unreachable) on this gateway is refused; it is never looked up
// by name on another connection.
async function profileRoute(profile) {
  if (typeof host.agents !== 'function') return { error: 'This Desktop does not list its profiles.' }
  const connectionId = (typeof host.activeConnectionId === 'function' && host.activeConnectionId()) || 'local'
  const roster = await host.agents()
  const agent = (roster?.agents ?? []).find(a => a.connectionId === connectionId && a.profile === profile && a.reachable !== false)
  if (!agent) return { error: `Profile ${profile} is not available on this gateway.` }
  return { route: { connectionId, mode: agent.connectionKind === 'local' ? 'local' : 'remote', profile: agent.profile,
    targetProfile: agent.targetProfile || agent.profile } }
}

async function sessionRoute(session) {
  if (typeof host.openSession !== 'function' || typeof host.agents !== 'function') return { error: 'This Desktop cannot open a stored session.' }
  return profileRoute(session.profile)
}

let openGeneration = 0   // the newest click owns the report; an older open that ends later says nothing

function HistoryEvent({ event, open, focused, notice, onToggle, onOpen }) {
  const url = safeUrl(event.details?.url)
  const rows = Object.entries(event.details ?? {}).filter(([, v]) => v !== null && v !== undefined)
  const openable = event.session?.status === 'known' && !!event.session.id && !!event.session.profile
  return jsxs('li', { 'aria-current': focused ? 'true' : undefined,
    className: cn('flex flex-col gap-1 border-b border-(--ui-stroke-secondary) py-2 text-sm last:border-0', focused && 'bg-(--ui-accent-subtle)'),
    children: [
      jsxs('div', { className: 'flex items-center gap-2', children: [
        jsx('span', { className: muted + ' w-40 shrink-0', children: event.at ?? 'no time recorded' }),
        jsx('span', { className: 'font-medium', children: event.kind }),
        jsx('span', { className: 'flex-1 truncate ' + muted, children: eventSummary(event) }),
        openable && jsx(Button, { size: 'sm', variant: 'outline', onClick: () => onOpen(event), children: 'Open session' }),
        jsx(Button, { size: 'sm', variant: 'ghost', 'aria-expanded': open, onClick: onToggle, children: open ? 'Hide details' : 'Details' })] }),
      notice && jsx('div', { className: muted, role: 'status', children: notice }),
      open && jsxs('div', { className: 'flex flex-col gap-1 pl-2', children: [
        ...rows.map(([k, v]) => jsx('div', { className: muted, children: `${k}: ${flat(v)}` }, k)),
        sessionText(event.session) && jsx('div', { className: muted, children: sessionText(event.session) }, 'session'),
        jsx('div', { className: muted, children: `evidence: ${flat(event.evidence ?? {})}` }, 'evidence'),
        url && jsx('a', { href: url, target: '_blank', rel: 'noreferrer noopener', className: 'text-xs text-(--ui-accent)', children: url }, 'url')] })
    ] })
}

function HistoryView({ kind, project, reference, question }) {
  const client = useQueryClient()
  const first = useQuery({ queryKey: [ID, 'history', kind, project, reference, question ?? ''],
    queryFn: () => rest(historyPath(kind, project, reference, null, question)) })
  const [more, setMore] = useState([])
  const [open, setOpen] = useState({})
  const [problem, setProblem] = useState(null)
  const [notice, setNotice] = useState(null)
  const data = first.data
  if (first.isError) return jsx('div', { className: muted, children: 'History could not be read.' })
  if (!data) return jsx('div', { className: muted, children: 'loading…' })
  if (!data.ok) return jsx('div', { className: muted, children: `No history: ${data.error}${data.detail ? ` (${data.detail})` : ''}` })
  const pages = [data, ...more]
  const last = pages[pages.length - 1]
  const events = pages.flatMap(p => p.events)
  const focus = new Set(data.focus?.events ?? [])
  const load = async () => {
    const r = await rest(historyPath(kind, project, reference, last.next, question))
    if (r.ok) { setProblem(null); setMore(m => [...m, r]) }
    else if (r.error === 'stale_cursor') setProblem('The history changed while you were reading it. Reload to see it from the start.')
    else setProblem(`Could not load more: ${r.error}`)
  }
  // explicit click only: open the stored dialogue itself; a refusal or failure is shown on its step and opens nothing else
  const openSession = async event => {
    const mine = ++openGeneration
    const say = text => { if (mine === openGeneration) setNotice({ id: event.id, text }) }
    say(null)
    try {
      const found = await sessionRoute(event.session)
      if (found.error) return say(found.error)
      await host.openSession(event.session.id, { route: found.route, awaitHydration: true, forceResume: true, expectHistory: true })
    } catch (error) {
      say(`Could not open the session: ${error?.message ?? error}`)
    }
  }
  const reload = () => { setMore([]); setProblem(null); setNotice(null); client.invalidateQueries({ queryKey: [ID, 'history'] }) }
  return jsxs('div', { className: 'flex flex-col gap-2', children: [
    jsx('div', { className: 'text-sm', children: `${KIND_NAMES[kind]} ${project} #${reference}: ${data.total} event${data.total === 1 ? '' : 's'}${data.complete ? '' : ', some data is missing'}` }),
    ...(data.incomplete ?? []).map((m, i) => jsx('div', { className: muted, children: `Missing: ${m.source} (${m.reason})` }, `m${i}`)),
    data.focus && jsx('div', { className: muted, children: `Showing from question ${data.focus.question}` }),
    jsx(DiscussButton, { kind, project, reference }),
    events.length === 0 && jsx('div', { className: muted, children: 'No events recorded.' }),
    jsx('ul', { className: 'flex flex-col', children: events.map(e => jsx(HistoryEvent, { event: e, open: !!open[e.id], focused: focus.has(e.id),
      notice: notice?.id === e.id ? notice.text : null, onOpen: openSession,
      onToggle: () => setOpen(o => ({ ...o, [e.id]: !o[e.id] })) }, e.id)) }),
    problem && jsxs('div', { className: 'flex items-center gap-2 text-sm', children: [jsx('span', { children: problem }),
      jsx(Button, { size: 'sm', variant: 'outline', onClick: reload, children: 'Reload' })] }),
    last.next && jsx(Button, { size: 'sm', variant: 'outline', onClick: load, children: 'Load more' })
  ] })
}

// start a discussion: an explicit click opens a fresh chat draft on the profile the harness names for the subject (the
// project's, else the machine's) and puts a short starter in it; the owner reads it and sends it himself. Nothing is
// sent, no history is copied, no existing chat is touched, and the chat that is open is never the fallback: a profile
// this gateway does not serve opens nothing. The starter is placed only when it reads back from the fresh draft,
// otherwise it is shown to copy.
let discussing = false   // one request at a time: a rapid double click makes one draft

async function startDiscussion(kind, project, reference, say) {
  if (discussing) return
  discussing = true
  try {
    say(null)
    let draft
    try { draft = await rest(`/discussion/${kind}/${encodeURIComponent(project)}/${encodeURIComponent(reference)}`) }
    catch (error) { return say({ text: `Could not read the discussion draft: ${error?.message ?? error}` }) }
    if (!draft?.ok) return say({ text: `No discussion: ${draft?.error}${draft?.detail ? ` (${draft.detail})` : ''}` })
    if (typeof draft.profile !== 'string' || typeof draft.starter !== 'string') return say({ text: 'No discussion: the draft is incomplete.' })
    const found = await profileRoute(draft.profile)
    if (found.error) return say({ text: found.error })
    if (typeof host.newChat !== 'function') return say({ text: 'This Desktop cannot start a new chat on a profile.' })
    host.newChat(found.route)
    let placed = false
    try {
      const composer = host.composer
      if (typeof composer?.setDraft === 'function' && typeof composer?.getDraft === 'function') {
        placed = (await composer.setDraft('new', draft.starter)) === true && (await composer.getDraft('new')) === draft.starter
      }
    } catch { placed = false }
    say(placed
      ? { text: `Draft opened on profile ${draft.profile}. Nothing is sent: read it and send it yourself.` }
      : { text: `Draft opened on profile ${draft.profile}, but the starter could not be placed in it. Nothing is sent; copy it:`, starter: draft.starter })
  } catch (error) {
    say({ text: `Could not start the discussion: ${error?.message ?? error}` })
  } finally {
    discussing = false
  }
}

function DiscussButton({ kind, project, reference }) {
  const [notice, setNotice] = useState(null)
  const copy = async () => {
    try { await navigator.clipboard.writeText(notice.starter) }
    catch (error) { setNotice({ ...notice, copied: `Could not copy: ${error?.message ?? error}` }); return }
    setNotice({ ...notice, copied: 'Copied.' })
  }
  return jsxs('div', { className: 'flex flex-col gap-1', children: [
    jsx(Button, { size: 'sm', variant: 'outline', onClick: () => startDiscussion(kind, project, reference, setNotice),
      children: 'Discuss with the orchestrator' }),
    notice && jsx('div', { className: muted, role: 'status', children: notice.text }),
    notice?.starter && jsx('code', { className: 'whitespace-pre-wrap text-sm', children: notice.starter }),
    notice?.starter && jsx(Button, { size: 'sm', variant: 'ghost', onClick: copy, children: 'Copy starter' }),
    notice?.copied && jsx('div', { className: muted, role: 'status', children: notice.copied })] })
}

// choose a subject; the history of a finished task or review stays here
function HistoryTab({ initial = {} }) {
  const { data } = useControls()
  const [kind, setKind] = useState(initial.kind ?? 'task')
  const [project, setProject] = useState(initial.project ?? '')
  const [reference, setReference] = useState(initial.reference ?? '')
  const [question, setQuestion] = useState(initial.question ?? '')
  const [subject, setSubject] = useState(initial.project && initial.reference ? initial : null)
  const valid = /^[0-9]+$/.test(reference) && !!project
  return jsxs('div', { className: 'flex flex-col gap-3', children: [
    jsxs('div', { className: 'flex flex-wrap items-center gap-2', children: [
      jsx(SegmentedControl, { options: [{ id: 'task', label: 'Task' }, { id: 'review', label: 'Colleague review' }], value: kind, onChange: setKind }),
      jsx('select', { 'aria-label': 'Project', value: project, onChange: e => setProject(e.currentTarget.value),
        children: [jsx('option', { value: '', children: 'Project' }), ...(data?.projects ?? []).map(p => jsx('option', { value: p, children: p }, p))] }),
      jsx('input', { value: reference, placeholder: kind === 'task' ? 'card number' : 'PR number', onChange: e => setReference(e.currentTarget.value),
        className: 'w-32 rounded border border-(--ui-stroke-secondary) bg-transparent px-1.5' }),
      jsx('input', { value: question, placeholder: 'question id (optional)', onChange: e => setQuestion(e.currentTarget.value),
        className: 'w-64 rounded border border-(--ui-stroke-secondary) bg-transparent px-1.5' }),
      jsx(Button, { size: 'sm', disabled: !valid, onClick: () => setSubject({ kind, project, reference, question: question || undefined }), children: 'Show history' })] }),
    subject ? jsx(HistoryView, { ...subject }, `${subject.kind}:${subject.project}:${subject.reference}:${subject.question ?? ''}`)
      : jsx('div', { className: muted, children: 'Pick a task or a colleague PR review. Viewing sends nothing and changes nothing.' })
  ] })
}

// the limit windows, one header and six tabs: cards and their progress are on the Kanban board, questions to the owner on Corkboard
// the engine's own page (the one the Mini App and `engine open` show), embedded; the address carries the token
function EnginePage() {
  const { data, isError, error } = useQuery({ queryKey: [ID, 'page'], queryFn: () => rest('/page'), staleTime: 60_000 })
  if (isError) return jsx('div', { className: 'text-sm text-(--ui-text-secondary)', children: `Backend unreachable: ${error?.message ?? error}` })
  if (!data) return jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'loading…' })
  if (!data.url) return jsx('div', { className: 'text-sm text-(--ui-text-secondary)', children: data.error ?? 'singlepane is offline' })
  return jsx('iframe', { src: data.url, title: 'singlepane', className: 'h-full min-h-[40rem] w-full rounded-md border border-(--ui-stroke-secondary)' })
}

// the tab "old" holds the earlier page; removed in part 7
function Page() {
  const [top, setTop] = useState('page')
  return jsxs('div', {
    className: 'flex h-full flex-col gap-3 p-4',
    children: [
      jsx(Tabs, { tabs: [{ id: 'page', label: 'Singlepane' }, { id: 'old', label: 'old' }], value: top, onChange: setTop }),
      top === 'page' ? jsx(EnginePage, {}) : jsx(OldPage, {})
    ]
  })
}

function OldPage() {
  const [tab, setTab] = useState('queue')
  const [project, setProject] = useState('')
  const tabs = [{ id: 'queue', label: 'Queue' }, { id: 'capacity', label: 'Capacity' }, { id: 'prs', label: 'Our PRs' },
    { id: 'colleagues', label: 'Colleagues' }, { id: 'safety', label: 'Safety' }, { id: 'history', label: 'History' }]
  return jsxs('div', {
    className: 'flex h-full max-w-3xl flex-col gap-3 overflow-auto p-4',
    children: [
      jsx('div', { className: 'text-base font-medium', children: 'Singlepane' }),
      jsx(LimitsPanel, {}),
      jsx(Header, {}),
      jsx(Tabs, { tabs, value: tab, onChange: setTab }),
      tab !== 'queue' && tab !== 'history' && jsx(ProjectPicker, { project, onChange: setProject }),
      tab === 'queue' && jsx(QueueTab, {}),
      tab === 'capacity' && jsx(CapacityTab, { project }),
      tab === 'prs' && jsx(OurPrsTab, { project }),
      tab === 'colleagues' && jsx(ColleaguesTab, { project }),
      tab === 'safety' && jsx(SafetyTab, { project }),
      tab === 'history' && jsx(HistoryTab, {}),
      jsx('div', { className: 'pt-2 ' + muted, children: 'Cards and their progress: the Kanban board. Questions to you: Corkboard.' })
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
  if (isError) return jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'singlepane: backend unreachable' })
  if (!data) return jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'loading the epic…' })
  if (!epics.length) {
    return jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: id ? (asked ? `${id}: no open epic with this id` : `${id}: looking…`) : attrs?.id === 'all' ? 'Nothing running.' : `::epic needs id="<EPIC>" or id="all"` })
  }
  return jsx('div', { className: 'flex flex-col gap-2', children: epics.map(e => jsx(EpicCard, { epic: e, sessionId }, e.id)) })
}


// ---- limit windows ----
function useLimits() {
  return useQuery({
    queryKey: [ID, 'limits'],
    queryFn: () => rest('/limits'),
    refetchInterval: 60_000,
    // the first answer may still be refreshing in the backend: ask again soon
    refetchOnWindowFocus: true
  })
}

const pct = value => (value === null || value === undefined ? '?' : `${value}`)
const when = iso => (iso ? new Date(iso).toLocaleString(undefined, { weekday: 'short', hour: '2-digit', minute: '2-digit' }) : '–')
const poolState = p => (p.open ? (p.reason === 'ok' ? 'open' : `open ${p.reason}`) : p.reason)
const ago = s => (s === null || s === undefined ? 'never' : s < 90 ? `${s}s ago` : `${Math.round(s / 60)} min ago`)

function LimitsChip() {
  const { data, isError } = useLimits()
  const pools = data?.pools ?? []
  const tip = isError
    ? 'singlepane: backend unreachable (is the plugin enabled on the gateway?)'
    : (data?.error ? `${data.error}\n` : '') +
      pools.map(p => `${p.pool}: 5h ${pct(p.five_hour)}%, week ${pct(p.week)}% — ${poolState(p)}`).join('\n') +
      `\nupdated ${ago(data?.age_s)}`
  return jsx(Tip, {
    label: tip || 'singlepane: loading limits',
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
            jsx(Cell, { className: 'text-(--ui-text-secondary)', children: poolState(p) })
          ]
        }, p.pool))
      })
    ]
  })
}

function LimitsPanel() {
  const { data, isError, error, refetch } = useLimits()
  const refresh = async () => { haptic('tap'); await rest('/limits/refresh', { method: 'POST' }); refetch() }
  return jsxs('div', {
    className: 'flex flex-col gap-3 rounded-md border border-(--ui-stroke-secondary) p-2.5',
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
  name: 'Singlepane',
  register(ctx) {
    rest = ctx.rest
    ctx.register({
      id: 'epic-card',
      area: TRANSCRIPT_DIRECTIVE_AREA,
      data: { name: 'epic', render: ({ attrs, sessionId }) => jsx(EpicDirective, { attrs, sessionId }) }
    })
    ctx.registerMany([
      { id: 'limits-chip', area: STATUSBAR_AREAS.right, order: 40, render: () => jsx(LimitsChip, {}) },
      { id: 'chip', area: STATUSBAR_AREAS.right, order: 41, render: () => jsx(ModeChip, {}) },
      { id: 'page', area: ROUTES_AREA, data: { path: PATH }, render: () => jsx(Page, {}) },
      { id: 'nav', area: SIDEBAR_NAV_AREA, data: { path: PATH, label: 'Singlepane', codicon: 'list-tree' } }
    ])
  }
}

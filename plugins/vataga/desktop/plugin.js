/**
 * vataga - the engine's own page in one desktop tab (the page the Mini App and `vataga engine open` show), embedded.
 * Data: this plugin's backend, /api/plugins/vataga/page.
 * Plain ESM, loaded uncompiled: UI is jsx() calls.
 */
import { ROUTES_AREA, SIDEBAR_NAV_AREA, useQuery } from '@hermes/plugin-sdk'
import { jsx } from 'react/jsx-runtime'

const ID = 'vataga'
const PATH = '/vataga'
let rest = null   // ctx.rest, set in register()

// the address carries the token
function EnginePage() {
  const { data, isError, error } = useQuery({ queryKey: [ID, 'page'], queryFn: () => rest('/page'), staleTime: 60_000 })
  if (isError) return jsx('div', { className: 'text-sm text-(--ui-text-secondary)', children: `Backend unreachable: ${error?.message ?? error}` })
  if (!data) return jsx('div', { className: 'text-sm text-(--ui-text-tertiary)', children: 'loading…' })
  if (!data.url) return jsx('div', { className: 'text-sm text-(--ui-text-secondary)', children: data.error ?? 'vataga is offline' })
  return jsx('iframe', { src: data.url, title: 'vataga', className: 'h-full min-h-[40rem] w-full rounded-md border border-(--ui-stroke-secondary)' })
}

export default {
  id: ID,
  name: 'Vataga',
  register(ctx) {
    rest = ctx.rest
    ctx.registerMany([
      { id: 'page', area: ROUTES_AREA, data: { path: PATH }, render: () => jsx('div', { className: 'flex h-full flex-col gap-3 p-4', children: jsx(EnginePage, {}) }) },
      { id: 'nav', area: SIDEBAR_NAV_AREA, data: { path: PATH, label: 'Vataga', codicon: 'list-tree' } }
    ])
  }
}

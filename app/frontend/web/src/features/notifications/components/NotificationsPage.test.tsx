// ABOUTME: NotificationsPage tests over the real /notifications route — auth branches, mark-read on click, pagination, mark-all-read, settings toggle.
// ABOUTME: Asserts mark-read/mark-all-read/settings wire calls (TEST-5); TEST-8 skeleton-unmount sync before list assertions.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { screen, waitFor, waitForElementToBeRemoved, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { discordWebhookStatus, jsonResponse } from '../../../test/http'
import { renderApp } from '../../../test/renderApp'
import { minutesFromNow } from '../../../test/dates'

const AUTHED = { character_id: 91000001, character_name: 'Sesta Hound' }
const N = (over: Record<string, unknown> = {}) => ({
  id: 1, type: 'watchlist_match', message: 'Rifter available in an auction priced 900,000 ISK in Jita IV - Moon 4',
  contract_id: 101, watch_type_id: 587, price: 900000, is_read: false, created_at: minutesFromNow(-30), ...over,
})

interface Call { url: string; method?: string; body?: string }
function stubFetch(handler: (url: string, call: Call) => Response): Call[] {
  const calls: Call[] = []
  vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
    const req = input as Request
    const url = req.url ?? String(input)
    const call: Call = { url, method: req.method ?? init?.method, body: await req.clone().text() }
    calls.push(call)
    return handler(url, call)
  })
  return calls
}
// Route notifications endpoints; the list vs count vs settings vs mark endpoints share a prefix.
function notificationsHandler(unread: typeof N extends never ? never : ReturnType<typeof N>[], settings = { watchlist_alerts_enabled: true }) {
  return (url: string): Response | null => {
    if (/\/me\/notification-settings/.test(url)) return jsonResponse(settings)
    if (/\/me\/discord-webhook/.test(url)) return jsonResponse(discordWebhookStatus())
    if (/\/me\/notifications\/mark-all-read/.test(url)) return new Response(null, { status: 204 })
    if (/\/me\/notifications\/\d+\/mark-read/.test(url)) return new Response(null, { status: 204 })
    if (/is_read=false&size=1/.test(url) || /size=1&is_read=false/.test(url)) return jsonResponse({ total: unread.length, page: 1, size: 1, items: [] })
    if (/\/me\/notifications\//.test(url)) {
      const u = new URL(url)
      const page = Number(u.searchParams.get('page') ?? '1')
      return jsonResponse({ total: unread.length, page, size: 20, items: unread })
    }
    return null
  }
}
afterEach(() => vi.unstubAllGlobals())

describe('NotificationsPage', () => {
  it('prompts anonymous users to sign in', async () => {
    stubFetch((url) => (/\/api\/v1\/me$/.test(url) ? jsonResponse({ detail: 'unauth' }, 401) : jsonResponse({ total: 0, page: 1, size: 20, items: [] })))
    renderApp('/notifications')
    expect(await screen.findByRole('heading', { name: /sign in to use notifications/i })).toBeInTheDocument()
  })

  it('lists notifications after the skeleton unmounts and links to the contract', async () => {
    const handle = notificationsHandler([N()])
    stubFetch((url) => (/\/api\/v1\/me$/.test(url) ? jsonResponse(AUTHED) : (handle(url) ?? jsonResponse({}, 404))))
    renderApp('/notifications')
    const skeleton = await screen.findByRole('status', { name: /loading notifications/i })
    await waitForElementToBeRemoved(skeleton)
    expect(screen.getByText(/rifter available/i)).toBeInTheDocument()
    expect(screen.getByRole('link', { name: /rifter available/i })).toHaveAttribute('href', '/contracts/101')
  })

  it('stamps each row with its own age', async () => {
    // Past offsets need no padding: elapsed render time only makes a past span
    // longer, and the formatter floors, so "-30 minutes" reads as "30m ago" for
    // the next full minute. created_at is clock-relative (TEST-17) and the
    // expected strings are literal.
    const handle = notificationsHandler([
      N({ id: 1, message: 'Half-hour alert', created_at: minutesFromNow(-30) }),
      N({ id: 2, message: 'Three-hour alert', created_at: minutesFromNow(-180) }),
      N({ id: 3, message: 'Fresh alert', created_at: minutesFromNow(0) }),
    ])
    stubFetch((url) => (/\/api\/v1\/me$/.test(url) ? jsonResponse(AUTHED) : (handle(url) ?? jsonResponse({}, 404))))
    renderApp('/notifications')
    await screen.findByText('Half-hour alert')
    expect(within(screen.getByRole('link', { name: /Half-hour alert/ })).getByText('30m ago')).toBeInTheDocument()
    expect(within(screen.getByRole('link', { name: /Three-hour alert/ })).getByText('3h ago')).toBeInTheDocument()
    expect(within(screen.getByRole('link', { name: /Fresh alert/ })).getByText('just now')).toBeInTheDocument()
  })

  it('marks a notification read on click', async () => {
    const handle = notificationsHandler([N()])
    const calls = stubFetch((url) => (/\/api\/v1\/me$/.test(url) ? jsonResponse(AUTHED) : (handle(url) ?? jsonResponse({}, 404))))
    renderApp('/notifications')
    await screen.findByText(/rifter available/i)
    await userEvent.click(screen.getByRole('link', { name: /rifter available/i }))
    await waitFor(() => expect(calls.some((c) => /\/me\/notifications\/1\/mark-read/.test(c.url) && c.method === 'POST')).toBe(true))
  })

  it('requests page 2 when Next is clicked', async () => {
    const many = Array.from({ length: 25 }, (_, i) => N({ id: i + 1, message: `Alert ${i + 1}`, contract_id: null }))
    const handle = notificationsHandler(many)
    const calls = stubFetch((url) => (/\/api\/v1\/me$/.test(url) ? jsonResponse(AUTHED) : (handle(url) ?? jsonResponse({}, 404))))
    renderApp('/notifications')
    await screen.findByText('Alert 1')
    await userEvent.click(screen.getByRole('button', { name: /next/i }))
    await waitFor(() => expect(calls.some((c) => /\/me\/notifications\//.test(c.url) && /page=2/.test(c.url))).toBe(true))
  })

  it('marks all read', async () => {
    const handle = notificationsHandler([N()])
    const calls = stubFetch((url) => (/\/api\/v1\/me$/.test(url) ? jsonResponse(AUTHED) : (handle(url) ?? jsonResponse({}, 404))))
    renderApp('/notifications')
    await screen.findByText(/rifter available/i)
    await userEvent.click(screen.getByRole('button', { name: /mark all as read/i }))
    await waitFor(() => expect(calls.some((c) => /\/me\/notifications\/mark-all-read/.test(c.url) && c.method === 'POST')).toBe(true))
  })

  it('toggles the watchlist-alerts setting (PUT body)', async () => {
    const handle = notificationsHandler([N()])
    const calls = stubFetch((url) => (/\/api\/v1\/me$/.test(url) ? jsonResponse(AUTHED) : (handle(url) ?? jsonResponse({}, 404))))
    renderApp('/notifications')
    await screen.findByText(/rifter available/i)
    await userEvent.click(await screen.findByLabelText(/watchlist alerts/i))
    await waitFor(() => expect(calls.some((c) => /\/me\/notification-settings/.test(c.url) && c.method === 'PUT')).toBe(true))
    const put = calls.find((c) => /\/me\/notification-settings/.test(c.url) && c.method === 'PUT')!
    expect(JSON.parse(put.body!)).toEqual({ watchlist_alerts_enabled: false })
  })

  it('shows the empty state only when the list is genuinely empty (total 0)', async () => {
    const handle = notificationsHandler([])
    stubFetch((url) => (/\/api\/v1\/me$/.test(url) ? jsonResponse(AUTHED) : (handle(url) ?? jsonResponse({}, 404))))
    renderApp('/notifications')
    expect(await screen.findByText(/no notifications yet/i)).toBeInTheDocument()
  })

  it('clamps to the last valid page when the current page is pruned to empty (not the empty state)', async () => {
    // Page 1 has a full page + a Next (total 40); page 2 comes back pruned to empty with total 20
    // (retention deleted its rows). The page must clamp back to the last valid page and render it,
    // never the "No notifications yet" card — that is reserved for total === 0 (finding 7).
    const page1 = Array.from({ length: 20 }, (_, i) => N({ id: i + 1, message: `Alert ${i + 1}`, contract_id: null }))
    stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/notification-settings/.test(url)) return jsonResponse({ watchlist_alerts_enabled: true })
      if (/\/me\/discord-webhook/.test(url)) return jsonResponse(discordWebhookStatus())
      if (/is_read=false&size=1/.test(url) || /size=1&is_read=false/.test(url)) return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
      if (/\/me\/notifications\//.test(url)) {
        const u = new URL(url)
        const page = Number(u.searchParams.get('page') ?? '1')
        if (page === 2) return jsonResponse({ total: 20, page: 2, size: 20, items: [] })
        return jsonResponse({ total: 40, page: 1, size: 20, items: page1 })
      }
      return jsonResponse({}, 404)
    })
    renderApp('/notifications')
    await screen.findByText('Alert 1')
    await userEvent.click(screen.getByRole('button', { name: /next/i }))
    await waitFor(() => expect(screen.getByText('Alert 1')).toBeInTheDocument())
    expect(screen.queryByText(/no notifications yet/i)).not.toBeInTheDocument()
  })

  it('disables the watchlist-alerts toggle until settings load (no PUT before load)', async () => {
    const calls: Call[] = []
    vi.stubGlobal('fetch', async (input: RequestInfo | URL, init?: RequestInit) => {
      const req = input as Request
      const url = req.url ?? String(input)
      calls.push({ url, method: req.method ?? init?.method, body: await req.clone().text() })
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      // Settings GET never resolves → useNotificationSettings stays isPending → the checkbox is disabled.
      if (/\/me\/notification-settings/.test(url)) return new Promise<Response>(() => {})
      if (/\/me\/discord-webhook/.test(url)) return jsonResponse(discordWebhookStatus())
      if (/\/me\/notifications\//.test(url)) return jsonResponse({ total: 1, page: 1, size: 20, items: [N()] })
      return jsonResponse({}, 404)
    })
    renderApp('/notifications')
    await screen.findByText(/rifter available/i)
    const toggle = screen.getByLabelText(/watchlist alerts/i)
    expect(toggle).toBeDisabled()
    await userEvent.click(toggle)   // disabled → no interaction, so no settings write
    expect(calls.some((c) => /\/me\/notification-settings/.test(c.url) && c.method === 'PUT')).toBe(false)
  })
})

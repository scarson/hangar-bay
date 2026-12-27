// ABOUTME: DiscordWebhookCard tests over the real /notifications route — every state, the save/test/replace/remove flows, and focus.
// ABOUTME: The pasted URL must be sent once and then be gone from the DOM, the caches, storage and the address bar.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { discordWebhookStatus, jsonResponse } from '../../../test/http'
import { renderApp } from '../../../test/renderApp'
import { minutesFromNow } from '../../../test/dates'

const AUTHED = { character_id: 91000001, character_name: 'Sesta Hound' }
const TOKEN = 'not-a-real-token-not-a-real-token-1234'
const SECRET_URL = `https://discord.com/api/webhooks/123456789012345344/${TOKEN}`

const UNCONFIGURED = discordWebhookStatus({ available: true })
const ACTIVE = discordWebhookStatus({ available: true, state: 'active', id_hint: '5344', created_at: minutesFromNow(-600) })
const disabled = (reason: string) => discordWebhookStatus({ ...ACTIVE, state: 'disabled', disabled_reason: reason, failing: true })

interface Call { method: string; path: string; body: string }
type Answer = Response | Promise<Response>

/** The page's whole backend. `status` is what GET answers and may be changed by a test at any time. */
function stubBackend(initial: Record<string, unknown>, answers: { put?: () => Answer; test?: () => Answer; remove?: () => Answer } = {}) {
  const backend = { status: initial, statusFails: false, holdStatus: undefined as Promise<void> | undefined, alertsEnabled: true, calls: [] as Call[] }
  vi.stubGlobal('fetch', async (input: Request) => {
    const path = new URL(input.url).pathname.replace('/api/v1', '')
    if (path === '/me') return jsonResponse(AUTHED)
    if (path === '/me/notification-settings') {
      if (input.method === 'PUT') backend.alertsEnabled = ((await input.json()) as { watchlist_alerts_enabled: boolean }).watchlist_alerts_enabled
      return jsonResponse({ watchlist_alerts_enabled: backend.alertsEnabled })
    }
    if (path.startsWith('/me/discord-webhook')) {
      backend.calls.push({ method: input.method, path, body: await input.clone().text() })
      if (input.method === 'PUT') return answers.put!()
      if (input.method === 'POST') return answers.test!()
      if (input.method === 'DELETE') return answers.remove!()
      await backend.holdStatus
      return backend.statusFails ? jsonResponse({ detail: 'boom' }, 500) : jsonResponse(backend.status)
    }
    return jsonResponse({ total: 0, page: 1, size: 20, items: [] })
  })
  return backend
}

const card = () => screen.findByRole('region', { name: 'Discord' })
const field = () => screen.getByLabelText('Webhook URL')
const heading = () => screen.getByRole('heading', { name: 'Discord' })
const button = (name: string | RegExp) => screen.getByRole('button', { name })
/** The page's own live region: the only unnamed status node once everything has loaded. */
const announced = () => screen.getAllByRole('status').filter((node) => !node.hasAttribute('aria-label')).map((node) => node.textContent).join('')

/** Resolves once the page has rendered the notifications list and the webhook status has arrived. */
async function pageSettled(queryClient: ReturnType<typeof renderApp>['queryClient']) {
  await screen.findByText(/no notifications yet/i)
  await waitFor(() => expect(queryClient.isFetching()).toBe(0))
}

function held() {
  let release: (response: Response) => void = () => {}
  const answer = new Promise<Response>((resolve) => { release = resolve })
  return { answer, release: (response: Response) => act(async () => release(response)) }
}

const OFF_DETAIL = 'Discord delivery is not available'
const refusal = (detail: string, status = 502) => jsonResponse({ detail }, status)

afterEach(() => vi.unstubAllGlobals())

describe('DiscordWebhookCard states', () => {
  it('shows nothing while the feature is off and no webhook is saved', async () => {
    const backend = stubBackend(discordWebhookStatus())
    const { queryClient } = renderApp('/notifications')
    await pageSettled(queryClient)
    expect(backend.calls).toHaveLength(1)
    expect(screen.queryByText(/discord/i)).not.toBeInTheDocument()
  })

  it('offers only Remove when the feature is off but a webhook is saved', async () => {
    stubBackend({ ...ACTIVE, available: false })
    renderApp('/notifications')
    const section = await card()
    expect(section).toHaveTextContent('Discord delivery is paused')
    expect(within(section).getAllByRole('button').map((b) => b.textContent)).toEqual(['Remove'])
    expect(section).not.toHaveTextContent('Sending to webhook')
  })

  it('masks the URL without a password field, so that no password manager offers to keep it', async () => {
    const supports = vi.fn(() => true)
    vi.stubGlobal('CSS', { supports })
    stubBackend(UNCONFIGURED)
    renderApp('/notifications')
    await card()
    expect(supports).toHaveBeenCalledWith('-webkit-text-security', 'disc')
    expect(field()).toHaveAttribute('type', 'text')
    expect(field()).toHaveAttribute('spellcheck', 'false')
    expect(field()).toHaveAttribute('autocorrect', 'off')
    expect(field()).toHaveAttribute('autocapitalize', 'none')
    expect(field()).toHaveAttribute('autocomplete', 'off')
    expect(field()).not.toHaveAttribute('name')
  })

  it.each([
    ['the browser cannot mask a text field', { supports: () => false }],
    ['the browser cannot say', undefined],
  ])('falls back to a password field when %s', async (_name, css) => {
    vi.stubGlobal('CSS', css)
    stubBackend(UNCONFIGURED)
    renderApp('/notifications')
    await card()
    expect(field()).toHaveAttribute('type', 'password')
    expect(field()).toHaveAttribute('autocomplete', 'off')
  })

  it('asks for the URL when nothing is saved', async () => {
    stubBackend(UNCONFIGURED)
    renderApp('/notifications')
    await card()
    // There is nothing to go back to.
    expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument()
    // Without a name, no native form submission could put the value in the address bar.
    expect(field()).not.toHaveAttribute('name')
    expect(field()).toHaveAccessibleDescription(/integrations.*webhooks/i)
    expect(button('Save and send test')).toBeDisabled()
  })

  it('names the saved webhook and says when it last delivered', async () => {
    stubBackend({ ...ACTIVE, last_delivered_at: minutesFromNow(-180) })
    renderApp('/notifications')
    const section = await card()
    expect(section).toHaveTextContent('Sending to webhook …5344')
    expect(section).toHaveTextContent('Last alert delivered 3h ago')
    expect(section).not.toHaveTextContent(/failing/)
    expect(within(section).getAllByRole('button').map((b) => b.textContent)).toEqual(['Send test', 'Replace', 'Remove'])
    expect(screen.queryByLabelText('Webhook URL')).not.toBeInTheDocument()
  })

  it('says so when nothing has been delivered yet', async () => {
    stubBackend(ACTIVE)
    renderApp('/notifications')
    expect(await card()).toHaveTextContent('No alerts delivered yet')
  })

  it('says that delivery is failing without blaming Discord', async () => {
    stubBackend({ ...ACTIVE, failing: true })
    renderApp('/notifications')
    expect(await card()).toHaveTextContent('Delivery is failing right now. We’ll keep trying.')
  })

  it.each([
    ['gone', /no longer exists/],
    ['unauthorized', /no longer accepts/],
    ['rejected', /refused several messages/],
  ])('explains a webhook disabled as %s and offers to re-enable it', async (reason, text) => {
    stubBackend(disabled(reason))
    renderApp('/notifications')
    const section = await card()
    expect(section).toHaveTextContent(text)
    expect(section).toHaveTextContent('…5344')
    expect(section).not.toHaveTextContent(/keep trying/)
    expect(within(section).getAllByRole('button').map((b) => b.textContent)).toEqual(['Re-enable', 'Replace', 'Remove'])
  })

  it('notes that nothing is sent while watchlist alerts are off, and follows the checkbox', async () => {
    const note = /nothing is sent to discord while watchlist alerts are off/i
    stubBackend(ACTIVE)
    renderApp('/notifications')
    await card()
    const alerts = await screen.findByLabelText('Watchlist alerts')
    await waitFor(() => expect(alerts).toBeChecked())
    expect(screen.queryByText(note)).not.toBeInTheDocument()
    await userEvent.click(alerts)
    expect(await screen.findByText(note)).toBeInTheDocument()
  })

  it('reports a status that could not be loaded', async () => {
    const backend = stubBackend(ACTIVE)
    backend.statusFails = true
    renderApp('/notifications')
    expect(await screen.findByText(/couldn’t load your discord settings/i)).toHaveAttribute('role', 'alert')
  })

  it('stays visible and usable when a refetch fails after a successful load, then recovers (TEST-29)', async () => {
    const backend = stubBackend(ACTIVE, { test: () => jsonResponse(ACTIVE) })
    const { queryClient } = renderApp('/notifications')
    await card()
    backend.statusFails = true
    await act(() => queryClient.refetchQueries({ queryKey: ['notifications', 'discordWebhook'] }))
    expect(queryClient.getQueryState(['notifications', 'discordWebhook', AUTHED.character_id])?.status).toBe('error')
    expect(await card()).toHaveTextContent('Sending to webhook …5344')
    expect(screen.queryByText(/couldn’t load/i)).not.toBeInTheDocument()

    await userEvent.click(button('Send test'))
    await waitFor(() => expect(announced()).toMatch(/test message sent/i))
    backend.statusFails = false
    backend.status = { ...ACTIVE, failing: true }
    await act(() => queryClient.refetchQueries({ queryKey: ['notifications', 'discordWebhook'] }))
    expect(await screen.findByText(/failing right now/)).toBeInTheDocument()
  })
})

describe('saving a webhook', () => {
  it('sends the URL once and leaves it nowhere', async () => {
    const backend = stubBackend(UNCONFIGURED, { put: () => jsonResponse(ACTIVE) })
    const { container, queryClient, router } = renderApp('/notifications')
    await card()
    await userEvent.click(field())
    await userEvent.paste(SECRET_URL)
    await userEvent.click(button('Save and send test'))

    expect(await screen.findByText('Sending to webhook …5344')).toBeInTheDocument()
    const puts = backend.calls.filter((c) => c.method === 'PUT')
    expect(puts).toHaveLength(1)
    expect(JSON.parse(puts[0].body)).toEqual({ url: SECRET_URL })

    expect(announced()).toMatch(/discord is connected/i)
    const caches = [queryClient.getQueryCache().getAll().map((q) => [q.queryKey, q.state]), queryClient.getMutationCache().getAll().map((m) => m.state)]
    expect(JSON.stringify(caches)).not.toContain(TOKEN)
    expect(container.innerHTML).not.toContain(TOKEN)
    expect(router.state.location.href).not.toContain(TOKEN)
    expect(JSON.stringify([{ ...localStorage }, { ...sessionStorage }])).not.toContain(TOKEN)

    await userEvent.click(button('Replace'))
    expect(field()).toHaveValue('')
  })

  it('never writes the typed URL into the markup', async () => {
    stubBackend(UNCONFIGURED)
    const { container } = renderApp('/notifications')
    await card()
    await userEvent.type(field(), SECRET_URL)
    expect(field()).toHaveValue(SECRET_URL)
    expect(container.innerHTML).not.toContain(TOKEN)
  })

  it('moves focus to the card when the form goes away', async () => {
    stubBackend(UNCONFIGURED, { put: () => jsonResponse(ACTIVE) })
    renderApp('/notifications')
    await card()
    await userEvent.type(field(), `${SECRET_URL}{Enter}`)
    await waitFor(() => expect(screen.getByRole('heading', { name: 'Discord' })).toHaveFocus())
  })

  it('keeps the URL after a refusal, explains it and returns to the field', async () => {
    const detail = 'Discord doesn\'t recognise this webhook. Check that it still exists. Nothing was saved.'
    stubBackend(UNCONFIGURED, { put: () => jsonResponse({ detail }, 400) })
    renderApp('/notifications')
    await card()
    await userEvent.type(field(), SECRET_URL)
    await userEvent.click(button('Save and send test'))

    expect(await screen.findByText(detail)).toBeInTheDocument()
    await waitFor(() => expect(field()).toHaveFocus())
    expect(field()).toHaveValue(SECRET_URL)
    expect(field()).toHaveAttribute('aria-invalid', 'true')
    expect(field()).toHaveAccessibleDescription(expect.stringContaining(detail))

    await userEvent.type(field(), 'x')
    expect(screen.queryByText(detail)).not.toBeInTheDocument()
    expect(field()).not.toHaveAttribute('aria-invalid')
  })

  it('does not call the URL invalid when Discord could not be reached', async () => {
    stubBackend(UNCONFIGURED, { put: () => jsonResponse({ detail: 'Discord couldn\'t be reached. Nothing was saved.' }, 502) })
    renderApp('/notifications')
    await card()
    await userEvent.type(field(), SECRET_URL)
    await userEvent.click(button('Save and send test'))
    await waitFor(() => expect(field()).toHaveAccessibleDescription(/couldn't be reached/))
    expect(field()).not.toHaveAttribute('aria-invalid')
  })

  it('shows its own message when the request fails without one', async () => {
    stubBackend(UNCONFIGURED, { put: () => Promise.reject(new TypeError('Failed to fetch')) })
    renderApp('/notifications')
    await card()
    await userEvent.type(field(), SECRET_URL)
    await userEvent.click(button('Save and send test'))
    expect(await screen.findByText('Couldn’t save the webhook. Try again.')).toBeInTheDocument()
    expect(screen.queryByText(/failed to fetch/i)).not.toBeInTheDocument()
  })

  it('stops announcing the test message when the save fails', async () => {
    stubBackend(UNCONFIGURED, { put: () => refusal('No answer.') })
    renderApp('/notifications')
    await card()
    await userEvent.type(field(), SECRET_URL)
    await userEvent.click(button('Save and send test'))
    await screen.findByText('No answer.')
    await waitFor(() => expect(announced()).toBe(''))
  })

  it('says why when the feature was switched off while the form was open, and keeps focus on the page', async () => {
    const backend = stubBackend(UNCONFIGURED, {
      put: () => {
        backend.status = discordWebhookStatus()
        return refusal(OFF_DETAIL, 503)
      },
    })
    renderApp('/notifications')
    await card()
    await userEvent.type(field(), SECRET_URL)
    await userEvent.click(button('Save and send test'))
    await waitFor(() => expect(screen.queryByLabelText('Webhook URL')).not.toBeInTheDocument())
    expect(screen.getByText(OFF_DETAIL)).toHaveAttribute('role', 'alert')
    expect(heading()).toHaveFocus()
  })

  it('moves focus to the heading when the status reload takes the focused field away', async () => {
    let releaseStatus = () => {}
    const backend = stubBackend(UNCONFIGURED, {
      put: () => {
        backend.holdStatus = new Promise((resolve) => { releaseStatus = resolve })
        backend.status = discordWebhookStatus()
        return refusal(OFF_DETAIL, 503)
      },
    })
    renderApp('/notifications')
    await card()
    await userEvent.type(field(), SECRET_URL)
    await userEvent.click(button('Save and send test'))
    await waitFor(() => expect(field()).toHaveFocus())
    releaseStatus()
    await waitFor(() => expect(screen.queryByLabelText('Webhook URL')).not.toBeInTheDocument())
    expect(heading()).toHaveFocus()
  })

  it('returns to the field at once, without waiting for the status to reload', async () => {
    const backend = stubBackend(UNCONFIGURED, {
      put: () => {
        backend.holdStatus = new Promise(() => {})
        return refusal('No answer.')
      },
    })
    renderApp('/notifications')
    await card()
    await userEvent.type(field(), SECRET_URL)
    await userEvent.click(button('Save and send test'))
    await screen.findByText('No answer.')
    await waitFor(() => expect(field()).toHaveFocus())
  })

  it('locks the form while the request is running', async () => {
    const put = held()
    const backend = stubBackend(UNCONFIGURED, { put: () => put.answer })
    renderApp('/notifications')
    await card()
    await userEvent.type(field(), SECRET_URL)
    await userEvent.click(button('Save and send test'))
    expect(button('Sending test…')).toBeDisabled()
    expect(field()).toHaveAttribute('readonly')
    await userEvent.type(field(), 'x{Enter}')
    expect(backend.calls.filter((c) => c.method === 'PUT')).toHaveLength(1)
    await put.release(jsonResponse(ACTIVE))
    expect(await screen.findByText('Sending to webhook …5344')).toBeInTheDocument()
  })
})

describe('managing a saved webhook', () => {
  it('sends a test message', async () => {
    const test = held()
    const backend = stubBackend(ACTIVE, { test: () => test.answer })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Send test'))
    for (const name of ['Sending test…', 'Replace', 'Remove']) expect(button(name)).toBeDisabled()
    await test.release(jsonResponse(ACTIVE))
    await waitFor(() => expect(announced()).toMatch(/test message sent/i))
    expect(within(await card()).getByText(/test message sent/i)).toBeVisible()
    expect(backend.calls.at(-1)).toMatchObject({ method: 'POST', path: '/me/discord-webhook/test' })
    expect(button('Send test')).toBeEnabled()
  })

  it('shows the disabled state and the reason when a test finds the webhook gone', async () => {
    const backend = stubBackend(ACTIVE, {
      test: () => {
        backend.status = disabled('gone')
        return jsonResponse({ detail: 'Discord doesn\'t recognise this webhook.' }, 400)
      },
    })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Send test'))
    expect(await screen.findByRole('button', { name: 'Re-enable' })).toBeInTheDocument()
    expect(screen.getByText('Discord doesn\'t recognise this webhook.')).toHaveAttribute('role', 'alert')
  })

  it('leaves focus alone when the user has moved to another part of the page', async () => {
    const test = held()
    stubBackend(ACTIVE, { test: () => test.answer })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Send test'))
    act(() => screen.getByLabelText('Watchlist alerts').focus())
    await test.release(jsonResponse(ACTIVE))
    await waitFor(() => expect(announced()).toMatch(/test message sent/i))
    expect(button('Send test')).toBeEnabled()
    expect(screen.getByLabelText('Watchlist alerts')).toHaveFocus()
  })

  it('stops announcing the test message when the test fails', async () => {
    stubBackend(ACTIVE, { test: () => refusal('No answer.') })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Send test'))
    await screen.findByText('No answer.')
    await waitFor(() => expect(announced()).toBe(''))
  })

  it.each([
    ['the feature was switched off', { ...ACTIVE, available: false }, OFF_DETAIL, 503],
    ['the webhook was removed in another tab', UNCONFIGURED, 'No Discord webhook is saved', 404],
  ])('keeps focus in the card when a test fails because %s', async (_name, status, detail, code) => {
    const backend = stubBackend(ACTIVE, {
      test: () => {
        backend.status = status
        return refusal(detail, code)
      },
    })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Send test'))
    await waitFor(() => expect(screen.queryByRole('button', { name: 'Send test' })).not.toBeInTheDocument())
    expect(screen.getByText(detail)).toBeInTheDocument()
    expect(heading()).toHaveFocus()
  })

  it.each([
    ['Send test', ACTIVE],
    ['Re-enable', disabled('gone')],
  ])('does not claim success when %s finds the webhook already removed', async (name, status) => {
    stubBackend(status, { test: () => jsonResponse(UNCONFIGURED) })
    renderApp('/notifications')
    const section = await card()
    await userEvent.click(button(name))
    await waitFor(() => expect(announced()).toMatch(/no longer saved/i))
    expect(announced()).not.toMatch(/sent|back on/i)
    expect(section).toHaveTextContent(/no longer saved/i)
    expect(section).not.toHaveTextContent(/message sent|back on/i)
    expect(heading()).toHaveFocus()
  })

  it('does not claim success for a webhook that replaced the tested one meanwhile', async () => {
    stubBackend(ACTIVE, { test: () => jsonResponse({ ...ACTIVE, id_hint: '9911', created_at: minutesFromNow(0) }) })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Send test'))
    await waitFor(() => expect(announced()).toMatch(/was replaced/i))
    expect(announced()).not.toMatch(/message sent/i)
  })

  it('does not claim that delivery is back on when the returned webhook is disabled', async () => {
    stubBackend(disabled('gone'), { test: () => jsonResponse(disabled('gone')) })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Re-enable'))
    await waitFor(() => expect(announced()).toMatch(/still off/i))
  })

  it('hides the success message once delivery is failing', async () => {
    const backend = stubBackend(ACTIVE, { test: () => jsonResponse(ACTIVE) })
    const { queryClient } = renderApp('/notifications')
    const section = await card()
    await userEvent.click(button('Send test'))
    await within(section).findByText(/test message sent/i)
    backend.status = { ...ACTIVE, failing: true }
    await act(() => queryClient.refetchQueries({ queryKey: ['notifications', 'discordWebhook'] }))
    await within(section).findByText(/failing right now/)
    expect(within(section).queryByText(/test message sent/i)).not.toBeInTheDocument()
  })

  it('drops the success message once the webhook is no longer working', async () => {
    const backend = stubBackend(ACTIVE, { test: () => jsonResponse(ACTIVE) })
    const { queryClient } = renderApp('/notifications')
    const section = await card()
    await userEvent.click(button('Send test'))
    expect(await within(section).findByText(/test message sent/i)).toBeInTheDocument()
    backend.status = disabled('gone')
    await act(() => queryClient.refetchQueries({ queryKey: ['notifications', 'discordWebhook'] }))
    expect(await within(section).findByText(/no longer exists/)).toBeInTheDocument()
    expect(within(section).queryByText(/test message sent/i)).not.toBeInTheDocument()
  })

  it('re-enables a disabled webhook', async () => {
    stubBackend(disabled('gone'), { test: () => jsonResponse(ACTIVE) })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Re-enable'))
    expect(await screen.findByText('Sending to webhook …5344')).toBeInTheDocument()
    expect(announced()).toMatch(/delivery is back on/i)
  })

  it('replaces the webhook, moving focus into the field and back out', async () => {
    stubBackend(ACTIVE, { put: () => jsonResponse({ ...ACTIVE, id_hint: '9911' }) })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Replace'))
    expect(field()).toHaveFocus()
    await userEvent.type(field(), SECRET_URL)
    await userEvent.click(button('Cancel'))
    expect(screen.queryByLabelText('Webhook URL')).not.toBeInTheDocument()
    expect(button('Replace')).toHaveFocus()

    await userEvent.click(button('Replace'))
    expect(field()).toHaveValue('')
    await userEvent.type(field(), SECRET_URL)
    await userEvent.click(button('Save and send test'))
    expect(await screen.findByText('Sending to webhook …9911')).toBeInTheDocument()
    expect(screen.queryByLabelText('Webhook URL')).not.toBeInTheDocument()
  })

  it('removes the webhook only after a second click', async () => {
    const backend = stubBackend(ACTIVE, { remove: () => new Response(null, { status: 204 }) })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Remove'))
    expect(backend.calls.some((c) => c.method === 'DELETE')).toBe(false)
    await userEvent.click(button('Confirm remove?'))
    await waitFor(() => expect(announced()).toMatch(/webhook removed/i))
    expect(field()).toHaveValue('')
    expect(screen.getByRole('heading', { name: 'Discord' })).toHaveFocus()
  })

  it('confirms a removal made while the feature is off', async () => {
    stubBackend({ ...ACTIVE, available: false }, { remove: () => new Response(null, { status: 204 }) })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Remove'))
    await userEvent.click(button('Confirm remove?'))
    const section = await card()
    await waitFor(() => expect(section).toHaveTextContent(/webhook removed/i))
    expect(within(section).queryByRole('button')).not.toBeInTheDocument()
    expect(within(section).queryByLabelText('Webhook URL')).not.toBeInTheDocument()
  })

  it('reports a removal that failed', async () => {
    stubBackend(ACTIVE, { remove: () => jsonResponse({}, 502) })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Remove'))
    await userEvent.click(button('Confirm remove?'))
    expect(await screen.findByText('Couldn’t remove the webhook. Try again.')).toHaveAttribute('role', 'alert')
    expect(await card()).toHaveTextContent('Sending to webhook …5344')
  })

  it('keeps focus on the Remove button when a removal fails', async () => {
    const remove = held()
    stubBackend(ACTIVE, { remove: () => remove.answer })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Remove'))
    await userEvent.click(button('Confirm remove?'))
    // A browser moves focus to the body when the focused button is disabled; jsdom does not.
    act(() => {
      screen.getByLabelText('Watchlist alerts').focus()
      screen.getByLabelText('Watchlist alerts').blur()
    })
    expect(document.body).toHaveFocus()
    await remove.release(refusal('No answer.'))
    await waitFor(() => expect(button(/remove/i)).toHaveFocus())
  })

  it('keeps focus in the card when a removal fails but the webhook is gone', async () => {
    const backend = stubBackend(ACTIVE, {
      remove: () => {
        backend.status = UNCONFIGURED
        return refusal('No answer.')
      },
    })
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Remove'))
    await userEvent.click(button('Confirm remove?'))
    await waitFor(() => expect(screen.getByLabelText('Webhook URL')).toBeInTheDocument())
    expect(heading()).toHaveFocus()
  })

  it('disarms Remove when focus leaves it', async () => {
    stubBackend(ACTIVE)
    renderApp('/notifications')
    await card()
    await userEvent.click(button('Remove'))
    expect(button('Confirm remove?')).toBeInTheDocument()
    await userEvent.tab()
    expect(button('Remove')).toBeInTheDocument()
  })

  it('disarms Remove after 5 seconds', async () => {
    stubBackend(ACTIVE)
    renderApp('/notifications')
    await card()
    // Faked only once the page has loaded, and clicked with fireEvent: userEvent waits on real timers.
    vi.useFakeTimers()
    try {
      fireEvent.click(button('Remove'))
      act(() => { vi.advanceTimersByTime(4999) })
      expect(button('Confirm remove?')).toBeInTheDocument()
      act(() => { vi.advanceTimersByTime(1) })
      expect(button('Remove')).toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })

  describe('starting something new clears what the last action said', () => {
    const FAILED = 'No answer.'
    const removeIt = async () => {
      await userEvent.click(button('Remove'))
      await userEvent.click(button('Confirm remove?'))
    }

    it('a failed test, once the webhook is removed', async () => {
      stubBackend(ACTIVE, { test: () => refusal(FAILED), remove: () => new Response(null, { status: 204 }) })
      renderApp('/notifications')
      const section = await card()
      await userEvent.click(button('Send test'))
      await screen.findByText(FAILED)
      await removeIt()
      expect(await within(section).findByText('Discord webhook removed.')).toBeInTheDocument()
      expect(screen.queryByText(FAILED)).not.toBeInTheDocument()
    })

    it('a failed removal, once a test succeeds', async () => {
      stubBackend(ACTIVE, { test: () => jsonResponse(ACTIVE), remove: () => refusal(FAILED) })
      renderApp('/notifications')
      const section = await card()
      await removeIt()
      await screen.findByText(FAILED)
      await userEvent.click(button('Send test'))
      expect(await within(section).findByText(/test message sent/i)).toBeInTheDocument()
      expect(screen.queryByText(FAILED)).not.toBeInTheDocument()
    })

    it('a failed save that lost its form, once the webhook is removed', async () => {
      const backend = stubBackend(ACTIVE, {
        put: () => {
          backend.status = { ...ACTIVE, available: false }
          return refusal(OFF_DETAIL, 503)
        },
        remove: () => new Response(null, { status: 204 }),
      })
      renderApp('/notifications')
      const section = await card()
      await userEvent.click(button('Replace'))
      await userEvent.type(field(), SECRET_URL)
      await userEvent.click(button('Save and send test'))
      expect(await screen.findByText(/delivery is paused/i)).toBeInTheDocument()
      expect(screen.getByText(OFF_DETAIL)).toHaveAttribute('role', 'alert')
      expect(heading()).toHaveFocus()
      await removeIt()
      expect(await within(section).findByText('Discord webhook removed.')).toBeInTheDocument()
      expect(screen.queryByText(OFF_DETAIL)).not.toBeInTheDocument()
    })

    it('a failed save, once it is cancelled', async () => {
      stubBackend(ACTIVE, { put: () => refusal(FAILED) })
      renderApp('/notifications')
      await card()
      await userEvent.click(button('Replace'))
      await userEvent.type(field(), SECRET_URL)
      await userEvent.click(button('Save and send test'))
      await screen.findByText(FAILED)
      await userEvent.click(button('Cancel'))
      expect(screen.queryByText(FAILED)).not.toBeInTheDocument()
    })

    it('a success message, on screen and announced, once the form is opened', async () => {
      stubBackend(ACTIVE, { test: () => jsonResponse(ACTIVE) })
      renderApp('/notifications')
      const section = await card()
      await userEvent.click(button('Send test'))
      await within(section).findByText(/test message sent/i)
      await userEvent.click(button('Replace'))
      expect(within(section).queryByText(/test message sent/i)).not.toBeInTheDocument()
      expect(announced()).toBe('')
    })
  })

  it('drops a half-typed URL when another character signs in', async () => {
    stubBackend(ACTIVE)
    const { queryClient } = renderApp('/notifications')
    await card()
    await userEvent.click(button('Replace'))
    await userEvent.type(field(), SECRET_URL)
    act(() => { queryClient.setQueryData(['auth', 'me'], { character_id: 91000002, character_name: 'Other Pilot' }) })
    await waitFor(() => expect(screen.queryByLabelText('Webhook URL')).not.toBeInTheDocument())
    expect(await screen.findByRole('button', { name: 'Replace' })).toBeInTheDocument()
  })
})

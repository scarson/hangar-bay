// ABOUTME: Automated axe accessibility checks for the Discord card in each state a user can meet, including a refused URL.
// ABOUTME: Mirrors NotificationsPage.a11y.test.tsx (vitest-axe over the real route).
import { afterEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { axe } from 'vitest-axe'
import * as matchers from 'vitest-axe/matchers'
import { discordWebhookStatus, jsonResponse } from '../../../test/http'
import { renderApp } from '../../../test/renderApp'
import { minutesFromNow } from '../../../test/dates'

expect.extend(matchers)

const ACTIVE = { available: true, state: 'active', id_hint: '5344', last_delivered_at: minutesFromNow(-30) }

function stubStatus(overrides: Record<string, unknown>) {
  vi.stubGlobal('fetch', async (input: Request) => {
    if (/\/api\/v1\/me$/.test(input.url)) return jsonResponse({ character_id: 91000001, character_name: 'Sesta Hound' })
    if (/\/me\/notification-settings/.test(input.url)) return jsonResponse({ watchlist_alerts_enabled: false })
    if (/\/me\/discord-webhook/.test(input.url)) {
      return input.method === 'PUT' ? jsonResponse({ detail: 'That isn\'t a Discord webhook URL.' }, 400) : jsonResponse(discordWebhookStatus(overrides))
    }
    return jsonResponse({ total: 0, page: 1, size: 20, items: [] })
  })
}

afterEach(() => vi.unstubAllGlobals())

describe('accessibility (axe) — Discord card', () => {
  it.each([
    ['feature off with a saved webhook', { ...ACTIVE, available: false }],
    ['not configured', { available: true }],
    ['active and failing', { ...ACTIVE, failing: true }],
    ['disabled', { ...ACTIVE, state: 'disabled', disabled_reason: 'gone' }],
  ])('%s has no violations', async (_name, status) => {
    stubStatus(status)
    const { container } = renderApp('/notifications')
    await screen.findByRole('region', { name: 'Discord' })
    expect(await axe(container)).toHaveNoViolations()
  })

  it('a refused URL has no violations', async () => {
    stubStatus({ available: true })
    const { container } = renderApp('/notifications')
    await userEvent.type(await screen.findByLabelText('Discord webhook URL'), 'https://example.com/')
    await userEvent.click(screen.getByRole('button', { name: 'Save and send test' }))
    await screen.findByText(/isn't a discord webhook url/i)
    expect(await axe(container)).toHaveNoViolations()
  })
})

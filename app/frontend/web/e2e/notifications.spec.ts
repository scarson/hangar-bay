import { expect, test } from '@playwright/test'
import { SEVEN_SHIPS, pageOf } from './fixtures/contracts'
import { makeCurrentUser } from './fixtures/auth'
import { makeDiscordWebhook, makeNotification } from './fixtures/account'
import { interceptContractList, interceptCurrentUser, interceptDiscordWebhook, interceptNotifications, stubPortraits, interceptTaxonomy } from './helpers/api'


// Every contracts view queries the taxonomy endpoint for the item-level
// readiness signal. Routing it here keeps the fixture lane hermetic; a test
// that needs the surface open registers its own interceptTaxonomy, which wins
// because page.route handlers run last-registered-first.
test.beforeEach(async ({ page }) => {
  await interceptTaxonomy(page)
})

test.describe('notifications', () => {
  test('header bell renders the unread count from total', async ({ page }) => {
    await interceptCurrentUser(page, makeCurrentUser())
    await interceptNotifications(page, { unread: 4 })
    await interceptContractList(page, pageOf(SEVEN_SHIPS))
    await stubPortraits(page)

    await page.goto('/contracts')
    const bell = page.getByRole('link', { name: /notifications \(4 unread\)/i })
    await expect(bell).toBeVisible()
    await expect(bell).toContainText('4')
  })

  test('notifications page lists rows (after skeleton unmount) and marks all read', async ({ page }) => {
    await interceptCurrentUser(page, makeCurrentUser())
    const calls = await interceptNotifications(page, {
      items: [makeNotification({ id: 1, message: 'Rifter available in an auction priced 900,000 ISK' })],
      unread: 1,
    })
    await interceptDiscordWebhook(page)
    await stubPortraits(page)

    await page.goto('/notifications')
    // TEST-8: the loading skeleton (role=status "Loading notifications") must unmount before the list
    // shows. `interceptNotifications` resolves instantly, so asserting the skeleton *visible* first
    // would race the fixture; instead use the loaded row as the deterministic synchronization gate,
    // then assert the skeleton has detached (a non-vacuous check now that content is confirmed loaded).
    // Do NOT weaken this to a bare toHaveCount(0) before the row renders (TEST-2 / TEST-8).
    await expect(page.getByText(/rifter available/i)).toBeVisible()
    await expect(page.getByRole('status', { name: 'Loading notifications' })).toHaveCount(0)

    await page.getByRole('button', { name: /mark all as read/i }).click()
    await expect.poll(() => calls.some((c) => /\/mark-all-read$/.test(c.url.pathname) && c.method === 'POST')).toBe(true)
  })

  test('anonymous /notifications shows the sign-in prompt', async ({ page }) => {
    await interceptCurrentUser(page, { status: 401 })
    await page.goto('/notifications')
    await expect(page.getByRole('heading', { name: /sign in to use notifications/i })).toBeVisible()
  })
})

test.describe('discord webhook', () => {
  // The right shape, but not a webhook. Nothing in this lane reaches Discord: the app only ever
  // sends the URL to its own backend, which is intercepted.
  const TOKEN = 'not-a-real-token-not-a-real-token-1234'
  const WEBHOOK_URL = `https://discord.com/api/webhooks/123456789012345344/${TOKEN}`

  test.beforeEach(async ({ page }) => {
    await interceptCurrentUser(page, makeCurrentUser())
    await interceptNotifications(page)
    await stubPortraits(page)
  })

  test('is not offered while the feature is off', async ({ page }) => {
    const calls = await interceptDiscordWebhook(page)
    await page.goto('/notifications')
    await expect(page.getByRole('heading', { name: 'No notifications yet' })).toBeVisible()
    await expect.poll(() => calls.length).toBe(1)
    await expect(page.getByRole('region', { name: 'Discord' })).toHaveCount(0)
  })

  test('connects a webhook, then removes it', async ({ page }) => {
    const calls = await interceptDiscordWebhook(page, makeDiscordWebhook())
    const requested: string[] = []
    const logged: string[] = []
    page.on('request', (request) => requested.push(request.url()))
    page.on('console', (message) => logged.push(message.text()))
    await page.goto('/notifications')
    const card = page.getByRole('region', { name: 'Discord' })
    const save = card.getByRole('button', { name: 'Save and send test' })
    await expect(save).toBeDisabled()

    await card.getByLabel('Webhook URL').fill(WEBHOOK_URL)
    await save.click()
    await expect(card.getByText('Sending to webhook …5344')).toBeVisible()
    await expect(card.getByText(/discord is connected/i)).toBeVisible()
    await expect(card.getByRole('heading', { name: 'Discord' })).toBeFocused()
    expect(calls.filter((c) => c.method === 'PUT').map((c) => c.body)).toEqual([{ url: WEBHOOK_URL }])

    // The URL went out in one request body and is nowhere else.
    expect(requested.join('\n')).not.toContain(TOKEN)
    expect(logged.join('\n')).not.toContain(TOKEN)
    expect(page.url()).not.toContain(TOKEN)
    expect(await page.content()).not.toContain(TOKEN)
    expect(JSON.stringify(await page.context().storageState())).not.toContain(TOKEN)
    expect(await page.evaluate(() => JSON.stringify([{ ...localStorage }, { ...sessionStorage }]))).not.toContain(TOKEN)

    await card.getByRole('button', { name: 'Remove' }).click()
    expect(calls.some((c) => c.method === 'DELETE')).toBe(false)
    await card.getByRole('button', { name: 'Confirm remove?' }).click()
    await expect(card.getByLabel('Webhook URL')).toHaveValue('')
    await expect(card.getByText('Discord webhook removed.')).toBeVisible()
    expect(calls.filter((c) => c.method === 'DELETE')).toHaveLength(1)
  })

  test('explains a refused URL and keeps it for correction', async ({ page }) => {
    const detail = "That isn't a Discord webhook URL."
    await interceptDiscordWebhook(page, makeDiscordWebhook(), { save: { status: 400, body: { detail } } })
    await page.goto('/notifications')
    const field = page.getByRole('region', { name: 'Discord' }).getByLabel('Webhook URL')
    await field.fill('https://example.com/not-a-webhook')
    await page.getByRole('button', { name: 'Save and send test' }).click()
    await expect(page.getByRole('alert').filter({ hasText: detail })).toBeVisible()
    await expect(field).toBeFocused()
    await expect(field).toHaveValue('https://example.com/not-a-webhook')
    await expect(field).toHaveAccessibleDescription(new RegExp(detail))
  })

  test('masks the URL without a password field', async ({ page }) => {
    await interceptDiscordWebhook(page, makeDiscordWebhook())
    await page.goto('/notifications')
    const field = page.getByRole('region', { name: 'Discord' }).getByLabel('Webhook URL')
    await expect(field).toHaveAttribute('type', 'text')
    // Same length, very different widths: only a masked field draws them alike.
    const drawn = async (text: string) => {
      await field.fill(text)
      return (await field.screenshot({ animations: 'disabled' })).toString('base64')
    }
    const narrow = await drawn('iiiiiiiiii')
    expect(narrow).not.toBe(await drawn('iiiii'))
    // A boolean, so that a failure does not print two whole images.
    expect(narrow === (await drawn('WWWWWWWWWW'))).toBe(true)
  })

  const connected = makeDiscordWebhook({ state: 'active', id_hint: '5344' })
  const switchedOff = { status: 503, body: { detail: 'Discord delivery is not available' } }

  test('keeps keyboard focus when a removal fails', async ({ page }) => {
    await interceptDiscordWebhook(page, connected, { remove: { status: 502 } })
    await page.goto('/notifications')
    const card = page.getByRole('region', { name: 'Discord' })
    await card.getByRole('button', { name: 'Remove' }).click()
    await card.getByRole('button', { name: 'Confirm remove?' }).click()
    await expect(card.getByRole('alert')).toBeVisible()
    await expect(card.getByRole('button', { name: /remove/i })).toBeFocused()
  })

  test('keeps keyboard focus when a test finds the webhook gone', async ({ page }) => {
    const detail = 'No Discord webhook is saved'
    await interceptDiscordWebhook(page, connected, { test: { status: 404, body: { detail }, leaves: makeDiscordWebhook() } })
    await page.goto('/notifications')
    const card = page.getByRole('region', { name: 'Discord' })
    await card.getByRole('button', { name: 'Send test' }).click()
    await expect(card.getByLabel('Webhook URL')).toBeVisible()
    await expect(card.getByText(detail)).toBeVisible()
    await expect(card.getByRole('heading', { name: 'Discord' })).toBeFocused()
  })

  test('keeps keyboard focus when a save finds the feature switched off', async ({ page }) => {
    await interceptDiscordWebhook(page, makeDiscordWebhook(), { save: { ...switchedOff, leaves: makeDiscordWebhook({ available: false }) } })
    await page.goto('/notifications')
    const card = page.getByRole('region', { name: 'Discord' })
    await card.getByLabel('Webhook URL').fill(WEBHOOK_URL)
    await card.getByRole('button', { name: 'Save and send test' }).click()
    await expect(card.getByLabel('Webhook URL')).toHaveCount(0)
    await expect(card.getByText(switchedOff.body.detail)).toBeVisible()
    await expect(card.getByRole('heading', { name: 'Discord' })).toBeFocused()
  })

  test('re-enables a disabled webhook', async ({ page }) => {
    const calls = await interceptDiscordWebhook(page, makeDiscordWebhook({ state: 'disabled', disabled_reason: 'gone', id_hint: '5344', failing: true }))
    await page.goto('/notifications')
    const card = page.getByRole('region', { name: 'Discord' })
    await expect(card.getByText(/no longer exists/i)).toBeVisible()
    await card.getByRole('button', { name: 'Re-enable' }).click()
    await expect(card.getByText('Sending to webhook …5344')).toBeVisible()
    // The same button, now with its other name, keeps the keyboard user's place.
    await expect(card.getByRole('button', { name: 'Send test' })).toBeFocused()
    expect(calls.filter((c) => c.method === 'POST').map((c) => c.url.pathname)).toEqual(['/api/v1/me/discord-webhook/test'])
  })
})

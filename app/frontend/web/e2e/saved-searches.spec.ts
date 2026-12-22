import { expect, test, type Page } from '@playwright/test'
import { SEVEN_SHIPS, pageOf } from './fixtures/contracts'
import { makeCurrentUser } from './fixtures/auth'
import { makeSavedSearch } from './fixtures/account'
import { gate, interceptContractList, interceptCurrentUser, interceptNotifications, interceptSavedSearches, stubPortraits, interceptTaxonomy } from './helpers/api'


// Every contracts view queries the taxonomy endpoint for the item-level
// readiness signal. Routing it here keeps the fixture lane hermetic; a test
// that needs the surface open registers its own interceptTaxonomy, which wins
// because page.route handlers run last-registered-first.
test.beforeEach(async ({ page }) => {
  await interceptTaxonomy(page)
})

test.describe('saved searches', () => {
  test('anonymous /saved-searches shows the sign-in prompt', async ({ page }) => {
    await interceptCurrentUser(page, { status: 401 })
    await page.goto('/saved-searches')
    await expect(page.getByRole('heading', { name: /sign in to use saved searches/i })).toBeVisible()
    // The header banner also renders a "Log in with EVE" link for anonymous users, so scope
    // this assertion to the main content region where the RequireSignIn prompt lives.
    await expect(page.getByRole('main').getByRole('link', { name: /log in with eve/i })).toBeVisible()
  })

  test('authed user saves the current search and the POST carries search-minus-page', async ({ page }) => {
    await interceptCurrentUser(page, makeCurrentUser())
    await interceptNotifications(page, { unread: 0 })
    await interceptContractList(page, pageOf(SEVEN_SHIPS))
    const calls = await interceptSavedSearches(page, [])
    await stubPortraits(page)

    await page.goto('/contracts?min_price=1000&sort_by=price&sort_direction=asc')
    await page.getByRole('button', { name: /save search/i }).click()
    await page.getByLabel(/search name/i).fill('Cheap ships')
    await page.getByRole('button', { name: /^save$/i }).click()

    await expect.poll(() => calls.filter((c) => c.method === 'POST').length).toBe(1)
    const post = calls.find((c) => c.method === 'POST')!
    const body = post.body as { name: string; search_parameters: Record<string, unknown> }
    expect(body.name).toBe('Cheap ships')
    expect(body.search_parameters).toMatchObject({ min_price: 1000, ships_only: true, sort_by: 'price', sort_direction: 'asc' })
    expect(body.search_parameters).not.toHaveProperty('page')
  })

  test('authed header nav exposes both account links and reaches saved searches', async ({ page }) => {
    await interceptCurrentUser(page, makeCurrentUser())
    await interceptNotifications(page, { unread: 0 })
    await interceptContractList(page, pageOf(SEVEN_SHIPS))
    await interceptSavedSearches(page, [makeSavedSearch({ name: 'Cheap frigates' })])
    await stubPortraits(page)

    await page.goto('/contracts')
    const nav = page.getByRole('navigation', { name: /account/i })
    await expect(nav.getByRole('link', { name: /saved searches/i })).toBeVisible()
    await expect(nav.getByRole('link', { name: /watchlist/i })).toBeVisible()

    await nav.getByRole('link', { name: /saved searches/i }).click()
    await expect(page).toHaveURL(/\/saved-searches$/)
    await expect(page.getByRole('heading', { level: 1, name: /saved searches/i })).toBeVisible()
  })

  test('authed /saved-searches lists a saved search and applies it', async ({ page }) => {
    await interceptCurrentUser(page, makeCurrentUser())
    await interceptNotifications(page, { unread: 0 })
    await interceptContractList(page, pageOf(SEVEN_SHIPS))
    await interceptSavedSearches(page, [makeSavedSearch({ name: 'Cheap frigates' })])
    await stubPortraits(page)

    await page.goto('/saved-searches')
    await expect(page.getByText('Cheap frigates')).toBeVisible()
    await page.getByRole('button', { name: /apply/i }).click()
    await expect(page).toHaveURL(/\/contracts\?/)
    await expect(page).toHaveURL(/sort_by=price/)
  })
})

/**
 * A button that is disabled while its request is in flight cannot keep the
 * keyboard focus, and jsdom leaves the focus on it, so these run in a browser.
 */
test.describe('saved searches keyboard focus', () => {
  const SAVED_SEARCHES_URL = /\/api\/v1\/me\/saved-searches\//

  /** Every write is held until released and then fails; reads list one row. */
  async function failWritesWhenReleased(page: Page) {
    await interceptCurrentUser(page, makeCurrentUser())
    await interceptNotifications(page, { unread: 0 })
    await interceptContractList(page, pageOf(SEVEN_SHIPS))
    await interceptSavedSearches(page, [makeSavedSearch({ name: 'Cheap frigates' })])
    await stubPortraits(page)
    const { opened, release } = gate()
    await page.route(SAVED_SEARCHES_URL, async (route) => {
      if (route.request().method() === 'GET') return route.fallback()
      await opened
      await route.fulfill({ status: 500, contentType: 'application/json', body: '{"detail":"boom"}' })
    })
    return release
  }

  /** Nothing holds the focus once the browser drops it from the disabled button. */
  const expectFocusLost = (page: Page) =>
    expect.poll(() => page.evaluate(() => document.activeElement === document.body)).toBe(true)

  test('a failed save returns to the name, which opening the form had focused', async ({ page }) => {
    const release = await failWritesWhenReleased(page)
    await page.goto('/contracts')
    await page.getByRole('button', { name: 'Save search' }).press('Enter')
    const name = page.getByLabel('Search name')
    await expect(name).toBeFocused()

    await page.keyboard.type('Mine')
    await page.keyboard.press('Tab')
    await expect(page.getByRole('button', { name: 'Save', exact: true })).toBeFocused()
    await page.keyboard.press('Enter')
    await expectFocusLost(page)
    release()

    await expect(page.getByRole('alert')).toHaveText('Could not save the search. Try again.')
    await expect(name).toBeFocused()
  })

  test('a failed rename returns to the name', async ({ page }) => {
    const release = await failWritesWhenReleased(page)
    await page.goto('/saved-searches')
    await page.getByRole('button', { name: 'Rename' }).press('Enter')
    await page.getByRole('button', { name: 'Save', exact: true }).press('Enter')
    await expectFocusLost(page)
    release()

    await expect(page.getByRole('alert')).toHaveText('Could not rename this search. Try again.')
    await expect(page.getByLabel('New name')).toBeFocused()
  })

  test('a failed delete returns to the delete button', async ({ page }) => {
    const release = await failWritesWhenReleased(page)
    await page.goto('/saved-searches')
    await page.getByRole('button', { name: 'Delete' }).press('Enter')
    await page.getByRole('button', { name: 'Confirm delete?' }).press('Enter')
    await expectFocusLost(page)
    release()

    await expect(page.getByRole('alert')).toHaveText('Could not delete this search. Try again.')
    await expect(page.getByRole('button', { name: /delete/i })).toBeFocused()
  })

  test('a failure leaves the focus where the user has moved it', async ({ page }) => {
    const release = await failWritesWhenReleased(page)
    await page.goto('/saved-searches')
    await page.getByRole('button', { name: 'Delete' }).press('Enter')
    await page.getByRole('button', { name: 'Confirm delete?' }).press('Enter')
    await expectFocusLost(page)
    const apply = page.getByRole('button', { name: 'Apply' })
    await apply.focus()
    release()

    await expect(page.getByRole('alert')).toHaveText('Could not delete this search. Try again.')
    await expect(apply).toBeFocused()
  })
})

test.describe('saved searches on a 320 px screen', () => {
  test.use({ viewport: { width: 320, height: 640 } })

  test('a row shows its whole name and summary, and nothing scrolls sideways', async ({ page }) => {
    const name = 'Cheap frigates and destroyers around Jita for the weekend'
    await interceptCurrentUser(page, makeCurrentUser())
    await interceptNotifications(page, { unread: 0 })
    await interceptSavedSearches(page, [makeSavedSearch({ name }), makeSavedSearch({ id: 2, name: 'x'.repeat(100) })])
    await stubPortraits(page)
    await page.goto('/saved-searches')

    const row = page.getByRole('listitem').filter({ hasText: name })
    for (const text of [row.getByText(name), row.getByText(/sorted by price asc/)]) {
      await expect(text).toBeVisible()
      // Text cut off by an ellipsis is wider than the box it is shown in.
      expect(await text.evaluate((node) => node.scrollWidth <= node.clientWidth)).toBe(true)
      expect(await text.evaluate((node) => node.clientWidth)).toBeGreaterThan(200)
    }

    const fitsAcross = () =>
      page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)
    expect(await fitsAcross()).toBe(true)
    // The confirmation is the widest the actions get.
    await row.getByRole('button', { name: 'Delete' }).click()
    await expect(row.getByRole('button', { name: 'Confirm delete?' })).toBeVisible()
    expect(await fitsAcross()).toBe(true)
  })
})

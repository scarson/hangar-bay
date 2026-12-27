// ABOUTME: Courier distance on the contract list — jumps, the kind of route, and reward per jump.
// ABOUTME: Covers what each row discloses and that both columns sort on the wire and on screen.
import { expect, test, type Page } from '@playwright/test'
import { COURIER_CONTRACTS, pageOf, type WireContract } from './fixtures/contracts'
import { interceptContractList, interceptCurrentUser, interceptTaxonomy, type ListResponder } from './helpers/api'
import { rowLinks } from './helpers/ui'

const [LONG_WAY_ROUND, THROUGH_LOW_SEC, UNKNOWN_DISTANCE] = COURIER_CONTRACTS
const COURIERS_URL = '/contracts?contract_type=courier&ships_only=false'

const labels = (rows: WireContract[]) => rows.map((row) => row.primary_label)

/** Orders the couriers as the backend does: unknown last, whichever way the sort runs. */
const respond: ListResponder = (params) => {
  const field = params.get('sort_by')
  if (field !== 'jumps' && field !== 'reward_per_jump') return pageOf(COURIER_CONTRACTS)
  const factor = params.get('sort_direction') === 'asc' ? 1 : -1
  const known = COURIER_CONTRACTS.filter((row) => row[field] !== null)
  const unknown = COURIER_CONTRACTS.filter((row) => row[field] === null)
  return pageOf([
    ...known.sort((a, b) => (Number(a[field]) - Number(b[field])) * factor),
    ...unknown,
  ])
}

/** The cell a courier's row holds under the named column header. */
async function cellUnder(page: Page, courier: WireContract, header: string) {
  const headers = await page.getByRole('columnheader').allTextContents()
  const index = headers.findIndex((text) => text.replace(/[▲▼]/g, '').trim() === header)
  expect(index, `no ${header} column among ${headers.join(', ')}`).toBeGreaterThanOrEqual(0)
  const row = page
    .getByRole('row')
    .filter({ has: page.getByRole('link', { name: courier.primary_label, exact: true }) })
  return row.getByRole('cell').nth(index)
}

test.beforeEach(async ({ page }) => {
  await interceptTaxonomy(page)
  await interceptCurrentUser(page, { status: 401 })
})

test('each courier row says how far, and along which kind of route', async ({ page }) => {
  await interceptContractList(page, respond)
  await page.goto(COURIERS_URL)
  await expect(rowLinks(page)).toHaveCount(COURIER_CONTRACTS.length)

  await expect(await cellUnder(page, LONG_WAY_ROUND, 'Jumps')).toHaveText(
    '34High-sec. Shortest route is 11 jumps, not all high-sec',
  )
  await expect(await cellUnder(page, LONG_WAY_ROUND, 'Reward/jump')).toHaveText('3,529,412')

  await expect(await cellUnder(page, THROUGH_LOW_SEC, 'Jumps')).toHaveText('9Not all high-sec')
  await expect(await cellUnder(page, THROUGH_LOW_SEC, 'Reward/jump')).toHaveText('5,000,000')

  await expect(await cellUnder(page, UNKNOWN_DISTANCE, 'Jumps')).toHaveText('—Jump count unknown')
  await expect(await cellUnder(page, UNKNOWN_DISTANCE, 'Reward/jump')).toHaveText('—')

  // High-sec is not a promise of safety, so the page may never make one.
  await expect(page.getByRole('region', { name: 'Contract results' }).getByText(/safe/i)).toHaveCount(0)
})

test('hidden explanations in a long list do not stretch the page', async ({ page }) => {
  // The rows scroll inside their own box. Visually hidden text is absolutely positioned,
  // so without a positioned cell around it, it escapes that box and lengthens the page.
  const rows = Array.from({ length: 50 }, (_, i) => ({
    ...(i % 2 ? UNKNOWN_DISTANCE : LONG_WAY_ROUND),
    contract_id: 990_000 + i,
  }))
  await interceptContractList(page, pageOf(rows))
  await page.goto(COURIERS_URL)
  await expect(rowLinks(page)).toHaveCount(rows.length)

  const overflow = await page.evaluate(() => {
    const app = document.querySelector('#root')!.getBoundingClientRect()
    const root = document.documentElement
    return {
      below: root.scrollHeight - Math.max(root.clientHeight, Math.ceil(app.bottom + scrollY)),
      right: root.scrollWidth - root.clientWidth,
    }
  })
  expect(overflow.below).toBeLessThanOrEqual(0)
  expect(overflow.right).toBeLessThanOrEqual(0)
})

for (const width of [1280, 1440]) {
  test(`every courier column is in view on a ${width}px screen`, async ({ page }) => {
    // The last two columns, Deadline and Time left, are the ones a too-wide table
    // scrolls out of sight. The page reaches its full width at 1440px.
    test.skip(test.info().project.name === 'mobile', 'this is about the desktop layout')
    await page.setViewportSize({ width, height: 900 })
    const rich = { ...LONG_WAY_ROUND, contract_id: 990_001, reward: 12_500_000_000, reward_per_jump: 367_647_059 }
    await interceptContractList(page, pageOf([...COURIER_CONTRACTS, rich]))
    await page.goto(COURIERS_URL)
    await expect(rowLinks(page)).toHaveCount(COURIER_CONTRACTS.length + 1)
    await page.evaluate(() => document.fonts.ready)

    const hidden = await page
      .getByRole('table')
      .evaluate((table) => table.parentElement!.scrollWidth - table.parentElement!.clientWidth)
    expect(hidden).toBe(0)
  })
}

test('a long origin does not hide the destination', async ({ page }) => {
  await interceptContractList(page, pageOf(COURIER_CONTRACTS))
  await page.goto(COURIERS_URL)
  await expect(rowLinks(page)).toHaveCount(COURIER_CONTRACTS.length)
  await page.evaluate(() => document.fonts.ready)

  const route = (await cellUnder(page, LONG_WAY_ROUND, 'Route')).getByText('→')
  const arrow = await route.evaluate((box) => {
    const text = document.createTreeWalker(box, NodeFilter.SHOW_TEXT)
    for (let node = text.nextNode(); node; node = text.nextNode()) {
      const at = node.textContent!.indexOf('→')
      if (at < 0) continue
      const range = document.createRange()
      range.setStart(node, at)
      // The arrow and the first letters of the place it points to.
      range.setEnd(node, at + 8)
      return { right: range.getBoundingClientRect().right, edge: box.getBoundingClientRect().right }
    }
    throw new Error('no arrow in the route')
  })
  expect(arrow.right).toBeLessThanOrEqual(arrow.edge)
})

for (const { header, field, first, firstOrder, thenOrder } of [
  {
    header: 'Reward/jump',
    field: 'reward_per_jump',
    first: 'desc',
    firstOrder: [THROUGH_LOW_SEC, LONG_WAY_ROUND, UNKNOWN_DISTANCE],
    thenOrder: [LONG_WAY_ROUND, THROUGH_LOW_SEC, UNKNOWN_DISTANCE],
  },
  {
    header: 'Jumps',
    field: 'jumps',
    first: 'asc',
    firstOrder: [THROUGH_LOW_SEC, LONG_WAY_ROUND, UNKNOWN_DISTANCE],
    thenOrder: [LONG_WAY_ROUND, THROUGH_LOW_SEC, UNKNOWN_DISTANCE],
  },
]) {
  test(`${header} sorts best first, then flips`, async ({ page }) => {
    const second = first === 'asc' ? 'desc' : 'asc'
    const spoken = { asc: 'ascending', desc: 'descending' } as Record<string, string>
    const calls = await interceptContractList(page, respond)
    await page.goto(COURIERS_URL)
    await expect(rowLinks(page)).toHaveText(labels(COURIER_CONTRACTS))

    const button = page.getByRole('button', { name: header, exact: true })
    const column = page.getByRole('columnheader', { name: header, exact: true })

    await button.click()
    await expect(rowLinks(page)).toHaveText(labels(firstOrder))
    await expect(column).toHaveAttribute('aria-sort', spoken[first])
    await expect(page).toHaveURL(new RegExp(`sort_by=${field}`))
    expect(calls.at(-1)!.params.get('sort_by')).toBe(field)
    expect(calls.at(-1)!.params.get('sort_direction')).toBe(first)

    await button.click()
    await expect(rowLinks(page)).toHaveText(labels(thenOrder))
    await expect(column).toHaveAttribute('aria-sort', spoken[second])
    expect(calls.at(-1)!.params.get('sort_direction')).toBe(second)
  })
}

import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import {
  anonymousMe,
  jsonResponse,
  taxonomyResponse,
  withTaxonomy,
  type FetchHandler,
} from '../../../test/http'
import { renderApp } from '../../../test/renderApp'
import { daysFromNow, minutesFromNow } from '../../../test/dates'
import type { ContractSearch } from '../filters'
import { Pagination } from './Pagination'

/**
 * A list row: the summaries the server derives (primary_label, the blueprint
 * flag, composition) and no item array — the shape GET /contracts/ returns.
 */
const ROW = {
  contract_id: 101,
  issuer_id: 1,
  issuer_corporation_id: 101,
  start_location_id: 60003760,
  collateral: 0,
  type: 'item_exchange',
  title: 'Tristan for Sale',
  for_corporation: false,
  date_issued: '2026-07-01T00:00:00Z',
  date_expired: daysFromNow(7),
  price: 1000000,
  start_location_name: 'Jita IV - Moon 4 - Caldari Navy Assembly Plant',
  // Clock-anchored like date_expired: the detail view renders it through a
  // relative formatter that reads the real Date.now() (TEST-17).
  last_seen_at: minutesFromNow(-11),
  is_ship_contract: true,
  is_blueprint_copy_contract: false,
  primary_label: 'Tristan',
  composition: null,
}

/** The same contract as GET /contracts/{id} returns it: the row plus its items. */
const CONTRACT = {
  ...ROW,
  items: [
    {
      record_id: 1011,
      type_id: 587,
      quantity: 1,
      is_included: true,
      type_name: 'Tristan',
    },
  ],
}

/**
 * The list envelope. Every response carries per-type segment counts (all five
 * keys, zero-filled) and the coverage block, so a fixture is never a response
 * the real API could not produce. Counts are derived from the rows served here
 * — the request in these tests never filters by type, which is the one case
 * where the page's own rows ARE the segment population.
 */
function listPage(rows: { type: string; primary_label?: string }[], overrides: Record<string, unknown> = {}) {
  const segment_counts: Record<string, number> = {
    item_exchange: 0,
    auction: 0,
    courier: 0,
    loan: 0,
    unknown: 0,
  }
  for (const row of rows) segment_counts[row.type] += 1
  return {
    total: rows.length,
    page: 1,
    size: 50,
    items: rows,
    segment_counts,
    coverage: { ingested_region_ids: [10000002], as_of: minutesFromNow(-5) },
    ...overrides,
  }
}

/**
 * The rendered column labels, in order. The ▲/▼ glyph on the active header is
 * aria-hidden decoration rather than part of the label, so it is stripped here
 * instead of leaking into every expected column set.
 */
function headerNames(): string[] {
  return screen.getAllByRole('columnheader').map((th) => th.textContent!.replace(/[▲▼]/g, '').trim())
}

/**
 * The contract-LIST request among the captured calls. `/contracts/taxonomy` is
 * a sibling path under the same prefix and every contracts view queries it, so
 * a substring match on `/api/v1/contracts/` returns whichever fired first
 * rather than the one the assertion is about. The list request always carries a
 * query string — `toApiQuery` emits page, size and both sort keys unconditionally.
 */
function listCall(calls: string[]): string {
  return calls.find((url) => /\/api\/v1\/contracts\/\?/.test(url))!
}

function stubFetch(handler: FetchHandler) {
  const calls: string[] = []
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const url =
      typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
    calls.push(url)
    return handler(url)
  })
  return calls
}

afterEach(() => vi.unstubAllGlobals())

describe('ContractsPage', () => {
  it('renders fetched contracts in the table', async () => {
    stubFetch(anonymousMe(() => jsonResponse(listPage([ROW]))))

    renderApp('/contracts')

    expect(await screen.findByText('Tristan')).toBeInTheDocument()
    expect(screen.getByText(/1,000,000/)).toBeInTheDocument()
    // Descriptive per-view title (WCAG 2.4.2), not the scaffold's "web".
    expect(document.title).toBe('Ship Contracts — Hangar Bay')
    // Column headers are sticky so the labels/sort toggles survive a 50-row
    // scroll (JSDOM can't lay out `position: sticky`; guard the intent instead).
    expect(screen.getAllByRole('columnheader')[0].className).toContain('sticky')
    // The Time left cell renders a live countdown, not "Expired". This is the only
    // assertion that reads timeRemaining's output at a production call site, and it
    // is what keeps CONTRACT.date_expired anchored to the clock: with a fixed literal
    // the cell silently flips to "Expired" once the date passes, and nothing else
    // here would notice (testing-pitfalls TEST-17).
    expect(screen.getByText(/^\d+d \d+h$/)).toBeInTheDocument()
    expect(screen.queryByText('Expired')).not.toBeInTheDocument()
  })

  it('renders each row its own countdown, across the day, hour, and minute buckets', async () => {
    // Every offset carries a half-minute of padding so the truncating formatter
    // lands on the same bucket however long the render takes — a bare
    // minutesFromNow(20) is 20 minutes exactly and floors to "19m" the instant
    // any time elapses. The offsets are clock-relative (TEST-17) and the
    // expected strings are literal, so nothing here re-implements the formatter.
    const rows = [
      { name: 'Rifter', minutes: 3 * 1440 + 5 * 60 + 30, expected: '3d 5h' },
      { name: 'Myrmidon', minutes: 6 * 60 + 12.5, expected: '6h 12m' },
      { name: 'Dominix', minutes: 20.5, expected: '20m' },
    ]
    const items = rows.map((row, index) => ({
      ...ROW,
      contract_id: 200 + index,
      date_expired: minutesFromNow(row.minutes),
      primary_label: row.name,
    }))
    stubFetch(anonymousMe(() => jsonResponse(listPage(items))))

    renderApp('/contracts')

    await screen.findByText('Rifter')
    for (const row of rows) {
      const cells = within(screen.getByRole('row', { name: new RegExp(row.name) }))
      expect(cells.getByText(row.expected)).toBeInTheDocument()
    }
  })

  it('announces the result count in a polite status region (WCAG 4.1.3)', async () => {
    stubFetch(anonymousMe(() => jsonResponse(listPage([ROW]))))

    renderApp('/contracts')

    // Wait for load so the skeleton's own role="status" has unmounted, leaving
    // only the count region — filter/sort/page outcomes reach assistive tech
    // without moving focus off a rail control.
    await screen.findByText('Tristan')
    const status = screen.getByRole('status')
    expect(status).toHaveTextContent('1 contract matches your filters')
    expect(status).toHaveAttribute('aria-live', 'polite')
  })

  it('renders the row link from the label the server derived, id fallback included', async () => {
    // Real ESI data: title is "" (not null) and non-ship contracts often have
    // no resolvable type_name, so the server's last resort is "Contract <id>".
    // The row renders that verbatim rather than deriving its own — an empty
    // link would be unclickable-looking (found live during M1 acceptance).
    const untitled = {
      ...ROW,
      contract_id: 555,
      title: '',
      primary_label: 'Contract 555',
    }
    stubFetch(anonymousMe(() => jsonResponse(listPage([untitled]))))

    renderApp('/contracts')

    expect(await screen.findByRole('link', { name: 'Contract 555' })).toBeInTheDocument()
  })

  it('counts the rest of a bundle from the composition, in item rows not quantities', async () => {
    // The row carries no items, so the "+N more" suffix reads the server's
    // composition. total_item_rows counts item ROWS: a bundle of three rows is
    // "+2 more" however many units each row stacks.
    const bundle = {
      ...ROW,
      contract_id: 606,
      primary_label: 'Myrmidon',
      composition: {
        categories: [
          { category_id: 7, name: 'Module', item_row_count: 2 },
          { category_id: 6, name: 'Ship', item_row_count: 1 },
        ],
        total_item_rows: 3,
        total_volume: 120_000,
      },
    }
    stubFetch(anonymousMe(() => jsonResponse(listPage([bundle, ROW]))))

    renderApp('/contracts')

    const bundled = within(await screen.findByRole('row', { name: /Myrmidon/ }))
    expect(bundled.getByText('+2 more')).toBeInTheDocument()
    // A single-item contract gets no composition at all, so nothing to add.
    const single = within(screen.getByRole('row', { name: /Tristan/ }))
    expect(single.queryByText(/more/)).not.toBeInTheDocument()
  })

  it.each([
    { heading: 'Price (ISK)', type: 'item_exchange', url: '/contracts' },
    { heading: 'Starting bid', type: 'auction', url: '/contracts?contract_type=auction' },
  ])(
    'says beside the $heading figure when the contract also requests items',
    async ({ heading, type, url }) => {
      // An Orca at 1 ISK plus 494 PLEX sorts first by price, so a bare "1" makes
      // a trap read as the best bargain on the page. The cell is found by its
      // accessible name, which carries the full wording; the "+ items" a sighted
      // reader sees is the same statement at table density.
      const trap = {
        ...ROW,
        type,
        contract_id: 901,
        price: 1,
        primary_label: 'Orca',
        requested_item_row_count: 1,
      }
      const sale = { ...ROW, type, contract_id: 902, requested_item_row_count: 0 }
      const unfetched = {
        ...ROW,
        type,
        contract_id: 903,
        primary_label: 'Contract 903',
        requested_item_row_count: null,
      }
      stubFetch(anonymousMe(() => jsonResponse(listPage([trap, sale, unfetched]))))

      renderApp(url)

      const trapRow = within(await screen.findByRole('row', { name: /Orca/ }))
      expect(headerNames()).toContain(heading)
      expect(trapRow.getByRole('cell', { name: '1 plus requested items' })).toBeInTheDocument()
      expect(trapRow.getByText('+ items')).toBeInTheDocument()
      // Neither a sale that requests nothing nor a contract whose items are not
      // held says anything about requested items.
      for (const name of [/Tristan/, /Contract 903/]) {
        const row = within(screen.getByRole('row', { name }))
        expect(row.getByRole('cell', { name: '1,000,000' })).toBeInTheDocument()
        expect(row.queryByText(/items/)).not.toBeInTheDocument()
      }
    },
  )

  it('shows the empty state for zero results', async () => {
    stubFetch(anonymousMe(() => jsonResponse(listPage([]))))

    renderApp('/contracts')

    expect(await screen.findByText(/no contracts match/i)).toBeInTheDocument()
  })

  it('shows the error state with a retry control on failure', async () => {
    stubFetch(anonymousMe(() => jsonResponse({ detail: 'boom' }, 500)))

    renderApp('/contracts')

    expect(await screen.findByRole('alert')).toHaveTextContent(/failed to load/i)
    expect(screen.getByRole('button', { name: /retry/i })).toBeInTheDocument()
  })

  it('reads filters from the URL and sends them to the API', async () => {
    const calls = stubFetch(
      anonymousMe(() => jsonResponse(listPage([]))),
    )

    renderApp('/contracts?region_ids=10000002&is_bpc=true&sort_by=price&sort_direction=asc')

    await screen.findByText(/no contracts match/i)
    // Order-independent: whether /me, the taxonomy query or the contracts query
    // fires first is scheduling, not contract.
    const request = listCall(calls)
    expect(request).toContain('region_ids=10000002')
    expect(request).toContain('is_bpc=true')
    expect(request).toContain('sort_by=price')
  })

  it('carries a repeated region_ids URL through to repeated API params (shareable-URL contract)', async () => {
    // Drives the full multi-value inbound seam end-to-end: TanStack Router's
    // qss decode of ?region_ids=…&region_ids=… -> parseContractSearch array
    // coercion -> toApiQuery -> openapi-fetch's repeated-array serializer.
    // Guards the two-repeat case that single-value URL tests can't (TEST-5).
    // Both regions are covered in this response so the empty state stays the
    // ordinary one — an uncovered selection renders the coverage explanation
    // instead, which is a different branch than the one this test waits on.
    const calls = stubFetch(
      anonymousMe(() =>
        jsonResponse(
          listPage([], {
            coverage: { ingested_region_ids: [10000002, 10000020], as_of: minutesFromNow(-5) },
          }),
        ),
      ),
    )

    renderApp('/contracts?region_ids=10000002&region_ids=10000020')

    await screen.findByText(/no contracts match/i)
    // Order-independent: see the rationale above.
    expect(listCall(calls)).toContain('region_ids=10000002&region_ids=10000020')
  })

  it('redirects an out-of-range page to the last page instead of a false empty state', async () => {
    // A shared ?page=9 URL past the last page: the backend echoes {total>0,
    // items:[]} without clamping. The app must navigate to the last valid page
    // and render the row — never the contradictory "no contracts match" card
    // (which the "30 matching" header would flatly contradict).
    stubFetch(
      anonymousMe((url) =>
        url.includes('page=9')
          ? jsonResponse(listPage([], { total: 30, page: 9 }))
          : jsonResponse(listPage([ROW], { total: 30 })),
      ),
    )

    const { router } = renderApp('/contracts?page=9')

    expect(await screen.findByText('Tristan')).toBeInTheDocument()
    await waitFor(() => expect(router.state.location.search).toMatchObject({ page: 1 }))
    expect(screen.queryByText(/no contracts match/i)).not.toBeInTheDocument()
  })

  it('keeps the out-of-range redirect transient state visibly loading', async () => {
    // Hold the corrective REPLACE at the real history boundary so the transient
    // render stays observable. Without this branch, the stale page-9 envelope
    // would render as an empty 31-result table while the redirect is pending.
    // The page-9 total differs from page 1's so the count below can only come from
    // the page-9 response, never from the page-1 rows held while it loads.
    stubFetch(
      anonymousMe((url) =>
        url.includes('page=9')
          ? jsonResponse(listPage([], { total: 31, page: 9 }))
          : jsonResponse(listPage([ROW], { total: 30 })),
      ),
    )

    const { router } = renderApp('/contracts')
    await screen.findByText('Tristan')
    const unblock = router.history.block({
      blockerFn: ({ action }) => action === 'REPLACE',
    })
    try {
      await router.navigate({ to: '/contracts', search: (previous) => ({ ...previous, page: 9 }) })

      expect(await screen.findByText('31 matching')).toBeInTheDocument()
      expect(router.state.location.search).toMatchObject({ page: 9 })
      expect(screen.getByRole('status', { name: 'Loading contracts' })).toBeInTheDocument()
      expect(screen.queryByRole('table')).not.toBeInTheDocument()
    } finally {
      unblock()
    }
  })

  it('uses the default page size when a defensive response omits size', async () => {
    // Defensive impossible-wire fixture: ContractPageSchema requires size, but
    // the component deliberately retains a fallback for a malformed/partial
    // envelope. With 51 results, the default 50 makes page 2 the last page.
    stubFetch(
      anonymousMe((url) =>
        url.includes('page=3')
          ? jsonResponse(listPage([], { total: 51, page: 3, size: undefined }))
          : jsonResponse(listPage([ROW], { total: 51, page: 2, size: undefined })),
      ),
    )

    const { router } = renderApp('/contracts?page=3')

    expect(await screen.findByText('Tristan')).toBeInTheDocument()
    await waitFor(() => expect(router.state.location.search).toMatchObject({ page: 2 }))
    expect(await screen.findByText('Page 2 of 2 · 51 contracts')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Previous/ })).toBeEnabled()
    expect(screen.getByRole('button', { name: /Next/ })).toBeDisabled()
  })

  it('shows the disclosure glyph that matches the filter rail state', async () => {
    stubFetch(anonymousMe(() => jsonResponse(listPage([ROW]))))

    renderApp('/contracts')
    await screen.findByText('Tristan')

    const filters = screen.getByRole('button', { name: 'Filters' })
    expect(filters.querySelector('[aria-hidden="true"]')).toHaveTextContent('+')

    await userEvent.click(filters)
    expect(filters).toHaveAttribute('aria-expanded', 'true')
    expect(filters.querySelector('[aria-hidden="true"]')).toHaveTextContent('−')

    await userEvent.click(filters)
    expect(filters).toHaveAttribute('aria-expanded', 'false')
    expect(filters.querySelector('[aria-hidden="true"]')).toHaveTextContent('+')
  })

  it.each([
    { label: 'Search', value: 'raven', parameter: 'search', expected: 'raven' },
    { label: 'Minimum price', value: '11', parameter: 'min_price', expected: 11 },
    { label: 'Maximum price', value: '22', parameter: 'max_price', expected: 22 },
    { label: 'Minimum runs', value: '3', parameter: 'min_runs', expected: 3 },
    { label: 'Maximum runs', value: '4', parameter: 'max_runs', expected: 4 },
    { label: 'Minimum material efficiency', value: '5', parameter: 'min_me', expected: 5 },
    { label: 'Maximum material efficiency', value: '6', parameter: 'max_me', expected: 6 },
    { label: 'Minimum time efficiency', value: '7', parameter: 'min_te', expected: 7 },
    { label: 'Maximum time efficiency', value: '8', parameter: 'max_te', expected: 8 },
  ])(
    '$label text changes replace history entries',
    async ({ label, value, parameter, expected }) => {
      stubFetch(withTaxonomy(anonymousMe(segmentedPage), READY_TAXONOMY))

      const { router } = renderApp('/contracts')
      await screen.findByText('Tristan')
      expect(router.history.canGoBack()).toBe(false)

      await userEvent.type(screen.getByLabelText(label, { exact: true }), value)

      await waitFor(() =>
        expect(router.state.location.search).toMatchObject({ [parameter]: expected }),
      )
      // Every keystroke replaced the sole entry. A push at any point makes this
      // true and forces Back to replay the input one character at a time.
      expect(router.history.canGoBack()).toBe(false)
    },
  )

  it('resets to page 1 when a filter changes', async () => {
    const calls = stubFetch(
      anonymousMe(() => jsonResponse(listPage([ROW], { total: 200, page: 3 }))),
    )

    const { router } = renderApp('/contracts?page=3')
    await screen.findByText('Tristan')

    await userEvent.click(screen.getByLabelText(/blueprint copies only/i))

    await waitFor(() => expect(router.state.location.search).toMatchObject({ page: 1 }))
    // Router state updates before TanStack Query issues the refetch — the
    // request assertions must also wait (TEST-2: fix the sync, never weaken).
    await waitFor(() => {
      expect(calls.at(-1)).toContain('is_bpc=true')
      expect(calls.at(-1)).toContain('page=1')
    })
  })
})

/**
 * A list response that names the request it answers, so an assertion on the
 * rendered row identifies WHICH request's rows are on screen (TEST-25).
 */
function labelledPage(label: string, total: number, page: number) {
  return jsonResponse(listPage([{ ...ROW, primary_label: `${label} page ${page}` }], { total, page }))
}

describe('page correction belongs to the response it was computed from', () => {
  const params = (url: string) => new URL(url).searchParams
  const isListRequest = (url: string) => new URL(url).pathname === '/api/v1/contracts/'

  it('restores a valid page on Back from a search with fewer pages', async () => {
    // Rifter's one-page total stays on screen for the whole debounce window
    // after Back. It says nothing about how many pages Tristan has.
    stubFetch(
      withTaxonomy(
        anonymousMe((url) => {
          const search = params(url).get('search')!
          return labelledPage(search, search === 'Rifter' ? 10 : 200, Number(params(url).get('page')))
        }),
      ),
    )

    const { router } = renderApp('/contracts?search=Tristan&page=3')
    await screen.findByText('Tristan page 3')
    await userEvent.click(screen.getByRole('button', { name: /Next/ }))
    await screen.findByText('Tristan page 4')
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search' }), { target: { value: 'Rifter' } })
    await screen.findByText('Rifter page 1')

    act(() => router.history.back())

    await screen.findByText('Tristan page 3')
    expect(router.state.location.search).toMatchObject({ search: 'Tristan', page: 3 })
    expect(screen.queryByText('Tristan page 1')).not.toBeInTheDocument()
  })

  it('counts each of two quick Next clicks before any new rows arrive', async () => {
    // Only the page differs from the request the held rows answer, so their
    // total still holds and the pager can follow the URL.
    stubFetch(
      withTaxonomy(
        anonymousMe((url) => {
          const page = Number(params(url).get('page'))
          return page === 1 ? labelledPage('Tristan', 200, 1) : new Promise<Response>(() => {})
        }),
      ),
    )
    const { router } = renderApp('/contracts?search=Tristan')
    await screen.findByText('Tristan page 1')
    const pager = screen.getByRole('navigation', { name: 'Pagination' })
    const next = screen.getByRole('button', { name: /Next/ })

    await userEvent.click(next)
    await waitFor(() => expect(router.state.location.search).toMatchObject({ page: 2 }))
    await waitFor(() => expect(pager).toHaveTextContent('Page 2 of 4 · 200 contracts'))
    await userEvent.click(next)

    await waitFor(() => expect(router.state.location.search).toMatchObject({ page: 3 }))
    expect(pager).toHaveTextContent('Page 3 of 4 · 200 contracts')
    expect(screen.getByText('Tristan page 1')).toBeInTheDocument()
  })

  it('keeps the held rows readable through the debounce window after Back', async () => {
    // The narrow search's rows are a settled response, not placeholder data, for
    // the whole window. Judging them against the restored page would swap them
    // for a skeleton even when the URL itself is left alone.
    stubFetch(
      withTaxonomy(
        anonymousMe((url) => {
          const search = params(url).get('search')!
          return labelledPage(search, search === 'Rifter' ? 10 : 200, Number(params(url).get('page')))
        }),
      ),
    )
    const { router } = renderApp('/contracts?search=Tristan&page=3')
    await screen.findByText('Tristan page 3')
    await userEvent.click(screen.getByRole('button', { name: /Next/ }))
    await screen.findByText('Tristan page 4')
    fireEvent.change(screen.getByRole('searchbox', { name: 'Search' }), { target: { value: 'Rifter' } })
    await screen.findByText('Rifter page 1')

    vi.useFakeTimers()
    try {
      act(() => router.history.back())
      await act(() => vi.advanceTimersByTimeAsync(100))
      expect(router.state.location.search).toMatchObject({ search: 'Tristan', page: 3 })
      expect(screen.getByText('Rifter page 1')).toBeInTheDocument()
      expect(screen.queryByRole('status', { name: 'Loading contracts' })).not.toBeInTheDocument()
      // The pager counts the held rows' pages, so it names their page too.
      const pager = screen.getByRole('navigation', { name: 'Pagination' })
      expect(pager).toHaveTextContent('Page 1 of 1 · 10 contracts')

      await act(() => vi.advanceTimersByTimeAsync(300))
      expect(screen.getByText('Tristan page 3')).toBeInTheDocument()
      expect(pager).toHaveTextContent('Page 3 of 4 · 200 contracts')
      expect(router.state.location.search).toMatchObject({ search: 'Tristan', page: 3 })
    } finally {
      vi.useRealTimers()
    }
  })

  it('leaves the requested page alone while another population is still on screen', async () => {
    // No text change, so nothing is debounced: the held rows are placeholder
    // data for a request that is genuinely in flight.
    let releaseAuctions: (() => void) | undefined
    stubFetch(
      withTaxonomy(
        anonymousMe((url) => {
          if (params(url).get('contract_type') !== 'auction') return labelledPage('Exchange', 10, 1)
          return new Promise<Response>((resolve) => {
            releaseAuctions = () => resolve(labelledPage('Auction', 200, Number(params(url).get('page'))))
          })
        }),
      ),
    )

    const { router } = renderApp('/contracts?contract_type=item_exchange')
    await screen.findByText('Exchange page 1')
    await act(async () => {
      await router.navigate({ to: '/contracts', search: { contract_type: ['auction'], page: 3 } })
    })
    await waitFor(() => expect(releaseAuctions).toBeDefined())

    expect(screen.getByText('Exchange page 1')).toBeInTheDocument()
    expect(router.state.location.search).toMatchObject({ contract_type: ['auction'], page: 3 })

    releaseAuctions!()
    await screen.findByText('Auction page 3')
    expect(router.state.location.search).toMatchObject({ contract_type: ['auction'], page: 3 })
  })

  it.each([
    { label: 'padding around the same term', first: 'Rifter', second: ' Rifter ' },
    { label: 'a different term too short to be sent', first: 'ab', second: ' xy' },
  ])('corrects from a cached response shared through $label', async ({ first, second }) => {
    // Both raw texts make the same request, so they share one cache entry. The
    // refetch behind the second visit never answers: the cached response is
    // the only thing the correction can come from.
    let holdPageNine = false
    stubFetch(
      withTaxonomy(
        anonymousMe((url) => {
          if (params(url).get('page') !== '9') return labelledPage('Shared', 30, 1)
          if (holdPageNine) return new Promise<Response>(() => {})
          return jsonResponse(listPage([], { total: 30, page: 9 }))
        }),
      ),
    )

    const { router } = renderApp(`/contracts?search=${encodeURIComponent(first)}&page=9`)
    await screen.findByText('Shared page 1')
    await waitFor(() => expect(router.state.location.search).toMatchObject({ search: first, page: 1 }))

    holdPageNine = true
    await act(async () => {
      await router.navigate({ to: '/contracts', search: { search: second, page: 9 } })
    })

    await waitFor(() => expect(router.state.location.search).toMatchObject({ search: second, page: 1 }))
  })

  it('keeps the requested page when the matching response is empty', async () => {
    // Zero results have no last page to go to; the empty state answers instead.
    const calls = stubFetch(
      withTaxonomy(anonymousMe(() => jsonResponse(listPage([], { total: 0, page: 3 })))),
    )

    const { router } = renderApp('/contracts?page=3')

    expect(await screen.findByText('No contracts match these filters')).toBeInTheDocument()
    expect(router.state.location.search).toMatchObject({ page: 3 })
    expect(calls.filter(isListRequest)).toHaveLength(1)
  })
})

describe('over-long search text', () => {
  const TOO_LONG = 'a'.repeat(101)
  const GUIDANCE = 'Search must be 100 characters or fewer. Shorten the search text to load contracts.'
  const listCalls = (calls: string[]) =>
    calls.filter((url) => new URL(url).pathname === '/api/v1/contracts/')
  const searchField = () => screen.getByRole('searchbox', { name: 'Search' })

  it('explains a shared over-long URL instead of loading, failing, or rewriting it', async () => {
    const calls = stubFetch(withTaxonomy(anonymousMe(() => jsonResponse(listPage([ROW])))))

    const { router, queryClient } = renderApp(`/contracts?search=${TOO_LONG}&min_price=5&page=9`)

    expect(await screen.findByRole('alert')).toHaveTextContent(GUIDANCE)
    // The list only ever waits for readiness, so once that is known a request
    // that was going to be sent has been.
    await waitFor(() =>
      expect(queryClient.getQueryState(['contracts', 'taxonomy'])?.status).toBe('success'),
    )
    await act(async () => {})
    expect(listCalls(calls)).toEqual([])
    expect(screen.queryByRole('status', { name: 'Loading contracts' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument()
    expect(router.state.location.search).toMatchObject({ search: TOO_LONG, min_price: 5, page: 9 })
    expect(searchField()).toHaveValue(TOO_LONG)
  })

  it('leads from the message to the field, opening the collapsed filters', async () => {
    // Below lg the rail holding the field is hidden behind the Filters button,
    // so the message has to be readable without it and has to lead back to it.
    stubFetch(withTaxonomy(anonymousMe(() => jsonResponse(listPage([ROW])))))
    renderApp(`/contracts?search=${TOO_LONG}`)
    const message = await screen.findByRole('alert')
    const disclosure = screen.getByRole('button', { name: /^Filters/ })
    expect(disclosure).toHaveAttribute('aria-expanded', 'false')
    expect(document.getElementById('filter-rail')).not.toContainElement(message)

    await userEvent.click(within(message).getByRole('button', { name: 'Edit search' }))

    expect(disclosure).toHaveAttribute('aria-expanded', 'true')
    expect(searchField()).toHaveFocus()
  })

  it('takes stale results down on an over-long paste and loads the corrected text', async () => {
    const calls = stubFetch(
      withTaxonomy(
        anonymousMe((url) => {
          const search = new URL(url).searchParams.get('search')!
          return jsonResponse(
            listPage([{ ...ROW, primary_label: `Matches ${search}` }], { total: 200 }),
          )
        }),
      ),
    )
    const { router } = renderApp('/contracts?search=rifter&min_price=5')
    await screen.findByText('Matches rifter')
    const beforePaste = listCalls(calls).length
    const expectNoResults = () => {
      expect(screen.queryByText('Matches rifter')).not.toBeInTheDocument()
      expect(screen.queryByText('200 matching')).not.toBeInTheDocument()
      expect(screen.queryByText(/Data as of/)).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: /^Auction/ })).not.toBeInTheDocument()
      expect(screen.queryByRole('navigation', { name: 'Pagination' })).not.toBeInTheDocument()
      expect(screen.queryByText(/match your filters/)).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument()
      expect(listCalls(calls)).toHaveLength(beforePaste)
    }

    vi.useFakeTimers()
    try {
      const settle = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms))
      expect(screen.getByRole('button', { name: /^Auction/ })).toBeInTheDocument()

      fireEvent.change(searchField(), { target: { value: TOO_LONG } })
      await settle(0)
      expect(screen.getByRole('alert')).toHaveTextContent(GUIDANCE)
      expectNoResults()
      await settle(400)
      expect(screen.getByRole('alert')).toHaveTextContent(GUIDANCE)
      expectNoResults()

      // A filter changed meanwhile is kept for the corrected request, not sent.
      fireEvent.click(screen.getByRole('checkbox', { name: 'Ships only' }))
      await settle(400)
      expect(router.state.location.search).toMatchObject({ search: TOO_LONG, ships_only: false })
      expectNoResults()

      // Corrected, but the over-long text is still the one the query holds.
      fireEvent.change(searchField(), { target: { value: 'a'.repeat(100) } })
      await settle(100)
      expect(screen.queryByRole('alert')).not.toBeInTheDocument()
      expect(screen.getByRole('status', { name: 'Loading contracts' })).toBeInTheDocument()
      expectNoResults()

      // The debounce fires and sends the request; the second step delivers it.
      await settle(300)
      await settle(50)
      expect(screen.getByText(`Matches ${'a'.repeat(100)}`)).toBeInTheDocument()
      expect(screen.getByText('200 matching')).toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
    expect(listCalls(calls)).toHaveLength(beforePaste + 1)
    const sent = new URL(listCalls(calls).at(-1)!).searchParams
    expect(sent.get('search')).toBe('a'.repeat(100))
    expect(sent.get('min_price')).toBe('5')
    expect(sent.has('is_ship_contract')).toBe(false)
  })
})

describe('ContractDetailPage', () => {
  it('renders a contract with its items', async () => {
    stubFetch(anonymousMe(() => jsonResponse(CONTRACT)))

    renderApp('/contracts/101')

    // Heading is hull-first; the seller's title renders as a quoted subtitle.
    expect(await screen.findByRole('heading', { name: 'Tristan' })).toBeInTheDocument()
    expect(screen.getByText(/Tristan for Sale/)).toBeInTheDocument()
    // The list item renders as "1× Tristan" across text nodes — match the
    // full normalized text, not the bare name (which also appears in the h1).
    expect(screen.getByText(/1× Tristan/)).toBeInTheDocument()
    expect(screen.getByText(/jita/i)).toBeInTheDocument()
    // Detail title carries the hull name (WCAG 2.4.2 / shareable-URL principle).
    expect(document.title).toBe('Tristan — Hangar Bay')
  })

  it('renders an unknown price as a bare dash, never as an amount of ISK', async () => {
    // ESI marks price optional on the public route and the column is nullable;
    // a dash is not an amount, so it must not carry the unit. The list cell
    // already routes through formatIsk (dash, no unit) — this pins the detail
    // page, whose Economics field appends the unit itself.
    const priceless = { ...CONTRACT, contract_id: 779, price: null }
    stubFetch(anonymousMe(() => jsonResponse(priceless)))

    renderApp('/contracts/779')

    await screen.findByRole('heading', { name: 'Tristan' })
    // Scoped to the Price row itself: the label's own definition-list row must
    // hold the bare dash, and no ISK unit may appear anywhere in Economics —
    // other rows' dashes cannot satisfy either assertion.
    const economics = within(screen.getByRole('region', { name: 'Economics' }))
    const priceRow = economics.getByText('Price').closest('div')!
    expect(within(priceRow).getByText('—')).toBeInTheDocument()
    expect(economics.queryByText(/ISK/)).not.toBeInTheDocument()
  })

  it('heads with the label the server derived, "Contract <id>" last resort included', async () => {
    // The heading is the server's primary_label verbatim, so the detail page and
    // the list row can never name the same contract differently. Both ends of the
    // server's fallback chain render: a hull name, and the bare id a contract with
    // a blank-"" ESI title and no resolvable item name falls through to.
    const untitled = { ...CONTRACT, contract_id: 777, title: '' }
    stubFetch(anonymousMe(() => jsonResponse(untitled)))
    const named = renderApp('/contracts/777')
    expect(await screen.findByRole('heading', { name: 'Tristan' })).toBeInTheDocument()
    named.unmount()
    vi.unstubAllGlobals()

    const bare = {
      ...CONTRACT,
      contract_id: 778,
      title: '',
      primary_label: 'Contract 778',
      items: [{ ...CONTRACT.items[0], type_name: null }],
    }
    stubFetch(anonymousMe(() => jsonResponse(bare)))
    renderApp('/contracts/778')
    expect(await screen.findByRole('heading', { name: 'Contract 778' })).toBeInTheDocument()
  })

  it('badges a contract past its expiry and drops the countdown, keeping both while it is live', async () => {
    // The detail endpoint deliberately keeps serving contracts past
    // date_expired even though the list endpoint filters them out, so a
    // past-dated detail response is one the real API still produces. Both the
    // badge and the parenthetical countdown hang off timeRemaining's 'Expired'
    // sentinel, and neither branch had an assertion.
    stubFetch(anonymousMe(() => jsonResponse({ ...CONTRACT, date_expired: daysFromNow(-1) })))
    const expired = renderApp('/contracts/101')

    expect(await screen.findByText('Expired')).toBeInTheDocument()
    expect(screen.queryByText(/^\(.+\)$/)).not.toBeInTheDocument()
    expired.unmount()
    vi.unstubAllGlobals()

    stubFetch(anonymousMe(() => jsonResponse(CONTRACT)))
    renderApp('/contracts/101')

    await screen.findByRole('heading', { name: 'Tristan' })
    expect(screen.getByText(/^\(\d+d \d+h\)$/)).toBeInTheDocument()
    expect(screen.queryByText('Expired')).not.toBeInTheDocument()
  })

  it('shows not-found for a 404', async () => {
    stubFetch(anonymousMe(() => jsonResponse({ detail: 'Contract not found' }, 404)))

    renderApp('/contracts/999')

    expect(await screen.findByText(/not found/i)).toBeInTheDocument()
    expect(document.title).toBe('Contract not found — Hangar Bay')
  })

  it('shows not-found for a non-numeric id without issuing a request', async () => {
    // /contracts/abc -> Number('abc') -> NaN. The component's NaN guard must
    // short-circuit to NotFound; useContract(NaN) is a disabled query, so no
    // request should ever leave. Locks both the NotFound rendering and the
    // no-wasted-request behavior — if the guard is reordered below the
    // isPending branch, the disabled query's isPending stays true forever and
    // this page would render an eternal "Loading contract…" instead.
    const calls = stubFetch(anonymousMe(() => jsonResponse(CONTRACT)))

    renderApp('/contracts/abc')

    expect(await screen.findByText(/not found/i)).toBeInTheDocument()
    // The guarded behavior is "no CONTRACTS request" — the header's own /me
    // request is expected and unrelated to the NaN-guard this test pins.
    expect(calls.filter((u) => !u.includes('/api/v1/me'))).toHaveLength(0)
  })

  it('back link restores the exact list filter/sort state via history when navigated in-app', async () => {
    // Detail is reached from a FILTERED list, so the back link must return to
    // that list with every URL param intact (PRODUCT #2: the URL is the
    // interface). It uses router.history.back() when the list is behind us,
    // rather than a bare to="/contracts" that would reset to defaults.
    stubFetch(
      anonymousMe((url) =>
        /\/contracts\/\d+/.test(url)
          ? jsonResponse(CONTRACT)
          : jsonResponse(listPage([ROW])),
      ),
    )

    const { router } = renderApp(
      '/contracts?is_bpc=true&sort_by=price&sort_direction=asc&ships_only=false',
    )

    await userEvent.click(await screen.findByRole('link', { name: 'Tristan' }))
    await screen.findByRole('heading', { name: 'Tristan' })
    expect(router.state.location.pathname).toBe('/contracts/101')

    await userEvent.click(screen.getByRole('button', { name: /all contracts/i }))

    await waitFor(() => expect(router.state.location.pathname).toBe('/contracts'))
    expect(router.state.location.search).toMatchObject({
      is_bpc: true,
      sort_by: 'price',
      sort_direction: 'asc',
      ships_only: false,
    })
  })

  it('says when the contract was last seen in the corpus', async () => {
    // Criterion 7.1: last_seen_at is computed at ingestion and, until now, was
    // returned to nobody. A market row nobody can date is a row nobody can
    // trust — the price could be from a minute ago or from last week.
    stubFetch(anonymousMe(() => jsonResponse(CONTRACT)))

    renderApp('/contracts/101')

    await screen.findByRole('heading', { name: 'Tristan' })
    expect(screen.getByText('Last seen')).toBeInTheDocument()
    expect(screen.getByText('11m ago')).toBeInTheDocument()
  })

  it('omits the last-seen row entirely for a contract carrying no stamp', async () => {
    // The field is nullable, and an unstamped row has no freshness to report.
    // A dash there would read as "we looked and there is nothing", which is a
    // different claim from "we never recorded when we looked".
    stubFetch(anonymousMe(() => jsonResponse({ ...CONTRACT, last_seen_at: null })))

    renderApp('/contracts/101')

    await screen.findByRole('heading', { name: 'Tristan' })
    expect(screen.queryByText('Last seen')).not.toBeInTheDocument()
  })

  it('back link falls back to the default list on a cold deep link (no in-app history)', async () => {
    // A shared /contracts/$id opened fresh has nothing behind it, so the back
    // control is a plain link to the list rather than a history button.
    stubFetch(anonymousMe(() => jsonResponse(CONTRACT)))

    renderApp('/contracts/101')

    await screen.findByRole('heading', { name: 'Tristan' })
    const back = screen.getByRole('link', { name: /all contracts/i })
    expect(back).toHaveAttribute('href', '/contracts')
  })
})


// A courier carries no items, prices at 0, and puts its money in the reward and
// the collateral. It reaches the UI whenever the ships-only default is turned off.
// With no item to name it after, the server's label falls through to the seller's
// own title.
const COURIER_ROW = {
  contract_id: 505,
  issuer_id: 9,
  issuer_corporation_id: 99,
  start_location_id: 60013288,
  collateral: 8_000_000_000,
  type: 'courier',
  title: 'Jita to Amarr rush',
  for_corporation: false,
  date_issued: '2026-07-01T00:00:00Z',
  // Anchored to the clock like ROW: a fixed expiry is a response the real
  // API cannot produce (the list filters date_expired > now()) and silently
  // repaints "Time left" as Expired once it passes (testing-pitfalls TEST-17).
  date_expired: daysFromNow(7),
  price: 0,
  reward: 80_000_000,
  volume: 899_999,
  reward_per_volume: 80_000_000 / 899_999,
  start_location_name: 'Airaken V - Moon 6 - Impro Warehouse',
  end_location_name: 'Amarr VIII (Oris) - Emperor Family Academy',
  days_to_complete: 3,
  is_ship_contract: false,
  is_blueprint_copy_contract: false,
  primary_label: 'Jita to Amarr rush',
  composition: null,
}

const COURIER = { ...COURIER_ROW, items: [] }

describe('courier contracts', () => {
  it('labels a courier row "Courier", not "Exchange"', async () => {
    stubFetch(anonymousMe(() => jsonResponse(listPage([COURIER_ROW]))))

    renderApp('/contracts?ships_only=false')

    // Scoped to the row: the segment toolbar above the table carries a Courier
    // control of its own, and the assertion is about the row's type badge.
    const row = within(await screen.findByRole('row', { name: /Jita to Amarr rush/ }))
    expect(row.getByText('Courier')).toBeInTheDocument()
    expect(row.queryByText('Exchange')).not.toBeInTheDocument()
  })

  it('shows the courier badge, collateral and volume on the detail view', async () => {
    stubFetch(anonymousMe(() => jsonResponse(COURIER)))

    renderApp('/contracts/505')

    expect(await screen.findByText('Courier')).toBeInTheDocument()
    expect(screen.queryByText('Exchange')).not.toBeInTheDocument()
    // The courier list shows neither figure, so this page is where a hauler reads them.
    expect(screen.getByText('Collateral')).toBeInTheDocument()
    expect(screen.getByText(/8,000,000,000/)).toBeInTheDocument()
    expect(screen.getByText('Volume')).toBeInTheDocument()
    expect(screen.getByText('899,999 m³')).toBeInTheDocument()
  })

  it('renders a contract ESI sent without a start location without printing "null"', async () => {
    // start_location_id is not required by ESI's schema; the id fallback must not
    // interpolate a missing value into the page.
    const nowhere = { ...COURIER, start_location_id: null, start_location_name: null }
    stubFetch(anonymousMe(() => jsonResponse(nowhere)))

    renderApp('/contracts/505')

    expect(await screen.findByText('Unknown location')).toBeInTheDocument()
    expect(screen.queryByText(/Location null/)).not.toBeInTheDocument()
  })
})

const AUCTION_ROW = {
  ...ROW,
  contract_id: 303,
  type: 'auction',
  title: 'Vargur, no reserve',
  primary_label: 'Vargur',
}

// Loans carry no items, exactly like couriers, so nothing in one can satisfy
// ships-only. They get no segment control (spec Criterion 1.1) but stay
// reachable by URL and counted.
const LOAN_ROW = {
  ...ROW,
  contract_id: 404,
  type: 'loan',
  title: 'Capital fleet float',
  is_ship_contract: false,
  primary_label: 'Capital fleet float',
}

/**
 * Per-type counts as the server computes them: over the whole matching
 * population with the contract_type predicate lifted, and — for the item-less
 * types — with ships-only lifted too, so the courier figure is its true total
 * rather than the zero a ships-only view would return (Criterion 1.8). Nothing
 * here is derived from the page's own rows.
 */
const SEGMENT_COUNTS = { item_exchange: 1240, auction: 60, courier: 115, loan: 2, unknown: 1 }

/** Rows keyed off the requested segment, so a render can't drift from the request. */
function segmentedPage(url: string) {
  const type = new URL(url, 'http://localhost').searchParams.get('contract_type')
  const rows =
    type === 'courier'
      ? [COURIER_ROW]
      : type === 'auction'
        ? [AUCTION_ROW]
        : type === 'loan'
          ? [LOAN_ROW]
          : [ROW]
  return jsonResponse(listPage(rows, { segment_counts: SEGMENT_COUNTS }))
}

describe('contract-type segments', () => {
  it('counts All over the item-bearing types only while ships-only is on', async () => {
    // The item-less counts beside it are deliberately lifted figures (Criterion
    // 1.8) describing a view ships-only cannot show, so summing all five would
    // overstate what All actually renders: 1240 + 60, not + 115 + 2 + 1.
    stubFetch(anonymousMe(segmentedPage))

    renderApp('/contracts')

    expect(await screen.findByRole('button', { name: /^All 1,300$/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    expect(screen.getByRole('button', { name: /^Item exchange 1,240$/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^Auction 60$/ })).toBeInTheDocument()
    // The courier control advertises its true total rather than the 0 the
    // ships-only view would return — the label must not flip on click.
    expect(screen.getByRole('button', { name: /^Courier 115$/ })).toBeInTheDocument()
    // loan and unknown are counted but get no control of their own.
    expect(screen.queryByRole('button', { name: /Loan/ })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Unknown/ })).not.toBeInTheDocument()
  })

  it('counts All over every type once the view is already widened', async () => {
    // ships_only=false with no segment selected: the item-less types are part of
    // what All renders, so they are part of what it claims — 1240+60+115+2+1.
    stubFetch(anonymousMe(segmentedPage))

    renderApp('/contracts?ships_only=false')

    expect(await screen.findByRole('button', { name: /^All 1,418$/ })).toBeInTheDocument()
  })

  it('names an unknown-segment deep link and sends its type without ships-only', async () => {
    const unknown = {
      ...LOAN_ROW,
      contract_id: 405,
      type: 'unknown',
      title: 'Unclassified public contract',
      primary_label: 'Unclassified public contract',
    }
    const calls = stubFetch(
      anonymousMe(() => jsonResponse(listPage([unknown], { segment_counts: SEGMENT_COUNTS }))),
    )

    renderApp('/contracts?contract_type=unknown&ships_only=false')

    expect(
      await screen.findByRole('heading', { level: 1, name: 'Unknown Contracts' }),
    ).toBeInTheDocument()
    expect(document.title).toBe('Unknown Contracts — Hangar Bay')
    expect(await screen.findByText('Unclassified public contract')).toBeInTheDocument()
    expect(listCall(calls)).toContain('contract_type=unknown')
    expect(listCall(calls)).not.toContain('is_ship_contract')
  })

  it('renders zero for a defensively missing segment-count key', async () => {
    // Defensive impossible-wire fixture: the backend zero-fills all five enum
    // keys. The component still promises a zero fallback if an older or partial
    // envelope omits one, so the button must remain numeric rather than blank.
    const missingAuction = { item_exchange: 1240, courier: 115, loan: 2, unknown: 1 }
    stubFetch(anonymousMe(() => jsonResponse(listPage([ROW], { segment_counts: missingAuction }))))

    renderApp('/contracts')

    expect(await screen.findByRole('button', { name: /^Auction 0$/ })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /^All 1,240$/ })).toBeInTheDocument()
  })

  it('selecting Courier clears ships-only visibly and asks the API for couriers', async () => {
    const calls = stubFetch(anonymousMe(segmentedPage))

    const { router } = renderApp('/contracts')
    await screen.findByText('Tristan')

    await userEvent.click(screen.getByRole('button', { name: /^Courier 115$/ }))

    // One navigation carries both halves: the segment AND the cleared checkbox
    // (Criterion 1.7 — the combination must be unreachable, and visibly so).
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({
        contract_type: ['courier'],
        ships_only: false,
      }),
    )
    expect(screen.getByLabelText(/ships only/i)).not.toBeChecked()
    expect(screen.getByRole('button', { name: /^Courier 115$/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    // The segment names the view, in the heading and the tab label alike.
    expect(screen.getByRole('heading', { level: 1, name: 'Courier Contracts' })).toBeInTheDocument()
    await waitFor(() => expect(document.title).toBe('Courier Contracts — Hangar Bay'))

    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).toContain('contract_type=courier')
      expect(listCall).not.toContain('is_ship_contract')
    })
  })

  it('returning to All removes both parameters and restores the ships-only default', async () => {
    const calls = stubFetch(anonymousMe(segmentedPage))

    const { router } = renderApp('/contracts?contract_type=courier&ships_only=false')
    await screen.findByText('Jita to Amarr rush')

    await userEvent.click(screen.getByRole('button', { name: /^All$/ }))

    // Criterion 1.9: the patch REMOVES ships_only rather than setting it true,
    // so the restored state is whatever the default is rather than a value
    // frozen at the call site. The route's validateSearch then re-derives that
    // default and writes it back out, exactly as Clear filters already does —
    // what must not survive is the explicit false that "cleared" is stored as.
    await waitFor(() => expect(router.state.location.searchStr).not.toContain('contract_type'))
    expect(router.state.location.searchStr).not.toContain('ships_only=false')
    expect(router.state.location.search).toMatchObject({ ships_only: true })
    expect(screen.getByLabelText(/ships only/i)).toBeChecked()
    expect(screen.getByRole('heading', { level: 1, name: 'Ship Contracts' })).toBeInTheDocument()

    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).toContain('is_ship_contract=true')
      expect(listCall).not.toContain('contract_type')
    })
  })

  it('resets a sort the destination segment cannot express', async () => {
    // Reward/m³ exists only on the courier column set. Carrying it into All
    // would order the list by a criterion no on-screen header discloses or can
    // clear — an invisible sort is the silent-control defect in sort form.
    const calls = stubFetch(anonymousMe(segmentedPage))

    const { router } = renderApp(
      '/contracts?contract_type=courier&ships_only=false&sort_by=reward_per_volume&sort_direction=asc',
    )
    await screen.findByText('Jita to Amarr rush')

    await userEvent.click(screen.getByRole('button', { name: /^All$/ }))

    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ sort_by: 'date_issued' }),
    )
    expect(router.state.location.searchStr).not.toContain('reward_per_volume')
    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).toContain('sort_by=date_issued')
      expect(listCall).not.toContain('reward_per_volume')
    })
  })

  it('sorts by Deadline from its header, and shows the sort it applied', async () => {
    // Register C9. days_to_complete is a SERVER sort (§6.2), so the header exists to
    // disclose it — a sort reachable only by hand-editing the URL, with no header to
    // show or clear it, is the invisible-ordering defect the column's own comment
    // names. Untested in unit AND e2e, so nothing connected the click to the wire.
    const calls = stubFetch(anonymousMe(segmentedPage))

    const { router } = renderApp('/contracts?contract_type=courier&ships_only=false')
    await screen.findByText('Jita to Amarr rush')

    const header = screen.getByRole('columnheader', { name: /Deadline/ })
    await userEvent.click(within(header).getByRole('button'))

    // URL...
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ sort_by: 'days_to_complete' }),
    )
    // ...wire...
    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).toContain('sort_by=days_to_complete')
      // DEFAULT_DIRECTION for this field is desc — most days to deliver in first.
      expect(listCall).toContain('sort_direction=desc')
    })
    // ...and the header says so, which is the whole reason it is clickable.
    await waitFor(() =>
      expect(screen.getByRole('columnheader', { name: /Deadline/ })).toHaveAttribute(
        'aria-sort',
        'descending',
      ),
    )
  })

  it('flips the Deadline direction when its header is clicked again', async () => {
    // Re-clicking the ACTIVE field reverses it rather than re-applying the default,
    // which is what makes the header a control rather than a one-way switch.
    const calls = stubFetch(anonymousMe(segmentedPage))

    const { router } = renderApp(
      '/contracts?contract_type=courier&ships_only=false&sort_by=days_to_complete&sort_direction=desc',
    )
    await screen.findByText('Jita to Amarr rush')

    await userEvent.click(
      within(screen.getByRole('columnheader', { name: /Deadline/ })).getByRole('button'),
    )

    // URL as well as wire: the first click asserts both, and a flip that reached the
    // request without reaching the address bar would produce a link that does not
    // reproduce what the reader is looking at.
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({
        sort_by: 'days_to_complete',
        sort_direction: 'asc',
      }),
    )
    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).toContain('sort_direction=asc')
    })
    await waitFor(() =>
      expect(screen.getByRole('columnheader', { name: /Deadline/ })).toHaveAttribute(
        'aria-sort',
        'ascending',
      ),
    )
  })

  it('resets the ship-name sort to a field the courier set can disclose', async () => {
    // The courier Contract column deliberately drops the ship_name sortField —
    // and the courier set has no Issued column either, so the parser's fallback
    // is the Time-left field every set shares. The sort must end VISIBLE: a
    // header carrying aria-sort, not an invisible default.
    const calls = stubFetch(anonymousMe(segmentedPage))

    const { router } = renderApp('/contracts?sort_by=ship_name&sort_direction=asc')
    await screen.findByText('Tristan')

    await userEvent.click(screen.getByRole('button', { name: /^Courier 115$/ }))

    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ sort_by: 'date_expired' }),
    )
    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).not.toContain('ship_name')
      expect(listCall).toContain('sort_by=date_expired')
    })
    await screen.findByText('Jita to Amarr rush')
    const sortedHeaders = screen
      .getAllByRole('columnheader')
      .filter((th) => th.getAttribute('aria-sort') !== null)
    expect(sortedHeaders).toHaveLength(1)
    expect(sortedHeaders[0]).toHaveTextContent(/Time left/)
  })

  it('gives a courier deep link a sort its own columns disclose', async () => {
    // Codex PR-C finding: the parser default was date_issued, which no courier
    // header carries — every default courier view was invisibly sorted.
    const calls = stubFetch(anonymousMe(segmentedPage))

    renderApp('/contracts?contract_type=courier&ships_only=false')
    await screen.findByText('Jita to Amarr rush')

    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).toContain('sort_by=date_expired')
    })
    const sortedHeaders = screen
      .getAllByRole('columnheader')
      .filter((th) => th.getAttribute('aria-sort') !== null)
    expect(sortedHeaders).toHaveLength(1)
  })

  it('clears an orphaned sort when Clear filters drops the segment that offered it', async () => {
    // Reconciliation lives in the parser, so it also covers routes that never
    // touch the segment buttons — Clear filters keeps the sort keys but drops
    // the auction segment, and buyout has no header outside it.
    const calls = stubFetch(anonymousMe(segmentedPage))

    const { router } = renderApp(
      '/contracts?contract_type=auction&sort_by=buyout&sort_direction=asc',
    )
    await screen.findByText('Vargur')

    await userEvent.click(screen.getByRole('button', { name: 'Clear filters' }))

    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ sort_by: 'date_issued' }),
    )
    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).not.toContain('buyout')
    })
  })

  it('shows the All control without a count while an item-less segment is active', async () => {
    // The request that produced this envelope carried no ships-only filter, so
    // the item-bearing counts are lifted — but clicking All restores ships-only,
    // a population those counts cannot describe. No numeral beats a wrong one.
    stubFetch(anonymousMe(segmentedPage))

    renderApp('/contracts?contract_type=courier&ships_only=false')
    await screen.findByText('Jita to Amarr rush')

    const all = screen.getByRole('button', { name: /^All$/ })
    expect(all.textContent).toBe('All')
  })

  it('shows the typed item-bearing controls without counts while an item-less segment is active', async () => {
    // The same rule as the All control one test up: this envelope's
    // item-exchange/auction counts were served ships-lifted, but clicking
    // either button RESTORES ships-only (Criterion 1.9), so the numeral would
    // advertise a population the click cannot deliver. Courier's own numeral
    // is honest in this state — its count is the lifted figure and its page is
    // the lifted view — so it stays.
    stubFetch(anonymousMe(segmentedPage))

    renderApp('/contracts?contract_type=courier&ships_only=false')
    await screen.findByText('Jita to Amarr rush')

    expect(screen.getByRole('button', { name: /^Item exchange$/ }).textContent).toBe('Item exchange')
    expect(screen.getByRole('button', { name: /^Auction$/ }).textContent).toBe('Auction')
    expect(screen.getByRole('button', { name: /^Courier 115$/ })).toBeInTheDocument()
  })

  it('keeps the typed numerals off until the new segment response lands', async () => {
    // keepPreviousData holds the courier envelope on screen while the
    // item-exchange response loads, and the numerals' meaning comes off that
    // captured envelope, not the live URL (WEB-1): read from the URL, the
    // lifted numbers would resurrect for exactly the window the old rows are
    // still up.
    let releaseExchange!: (page: Response) => void
    const exchangeInFlight = new Promise<Response>((resolve) => {
      releaseExchange = resolve
    })
    const calls = stubFetch(
      anonymousMe((url) =>
        url.includes('contract_type=item_exchange') ? exchangeInFlight : segmentedPage(url),
      ),
    )

    renderApp('/contracts?contract_type=courier&ships_only=false')
    await screen.findByText('Jita to Amarr rush')

    await userEvent.click(screen.getByRole('button', { name: /^Item exchange$/ }))
    await waitFor(() =>
      expect(calls.some((url) => url.includes('contract_type=item_exchange'))).toBe(true),
    )

    // The pressed state follows the live URL...
    expect(screen.getByRole('button', { name: /^Item exchange$/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    // ...but the counts on screen are still the lifted envelope's, so the
    // numerals stay off until the response for this segment arrives.
    expect(screen.getByRole('button', { name: /^Item exchange$/ }).textContent).toBe('Item exchange')

    releaseExchange(jsonResponse(listPage([ROW], { segment_counts: SEGMENT_COUNTS })))
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^Item exchange 1,240$/ })).toBeInTheDocument(),
    )
  })

  it('drops the numerals the moment an item-less segment is clicked from a widened view', async () => {
    // The reverse transition: the widened envelope's numerals are still on
    // screen when Courier is clicked, but the live URL is already the
    // item-less selection — so clicking All or a typed control from here
    // RESTORES ships-only, a population the widened figures do not describe.
    // Either context being item-less poisons the numeral's meaning: the
    // captured one says what the figures are, the live one says what a click
    // delivers, and the numeral must be honest about both.
    let releaseCourier!: (page: Response) => void
    const courierInFlight = new Promise<Response>((resolve) => {
      releaseCourier = resolve
    })
    const calls = stubFetch(
      anonymousMe((url) =>
        url.includes('contract_type=courier') ? courierInFlight : segmentedPage(url),
      ),
    )

    renderApp('/contracts?ships_only=false')
    await screen.findByText('Tristan')
    expect(screen.getByRole('button', { name: /^Item exchange 1,240$/ })).toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: /^Courier 115$/ }))
    await waitFor(() =>
      expect(calls.some((url) => url.includes('contract_type=courier'))).toBe(true),
    )

    expect(screen.getByRole('button', { name: /^Courier/ })).toHaveAttribute('aria-pressed', 'true')
    expect(screen.getByRole('button', { name: /^Item exchange$/ }).textContent).toBe('Item exchange')
    expect(screen.getByRole('button', { name: /^All$/ }).textContent).toBe('All')

    releaseCourier(jsonResponse(listPage([COURIER_ROW], { segment_counts: SEGMENT_COUNTS })))
    // Settled on courier, the item-less control's own (honest) numeral is back.
    await waitFor(() =>
      expect(screen.getByRole('button', { name: /^Courier 115$/ })).toBeInTheDocument(),
    )
  })

  it('suppresses ships-only counts while an item-less segment request is in flight', async () => {
    // This direction starts from the default ships-only population. Once
    // Courier is live in the URL, All and the item-bearing
    // controls restore ships-only on click, so held figures cannot label them.
    let releaseCourier!: (page: Response) => void
    const courierInFlight = new Promise<Response>((resolve) => {
      releaseCourier = resolve
    })
    const calls = stubFetch(
      anonymousMe((url) =>
        url.includes('contract_type=courier') ? courierInFlight : segmentedPage(url),
      ),
    )

    renderApp('/contracts')
    await screen.findByText('Tristan')
    expect(screen.getByRole('button', { name: /^All 1,300$/ })).toBeInTheDocument()

    await userEvent.click(screen.getByRole('button', { name: /^Courier 115$/ }))
    await waitFor(() =>
      expect(calls.some((url) => url.includes('contract_type=courier'))).toBe(true),
    )

    expect(screen.getByRole('button', { name: /^All$/ }).textContent).toBe('All')
    expect(screen.getByRole('button', { name: /^Item exchange$/ }).textContent).toBe(
      'Item exchange',
    )
    expect(screen.getByRole('button', { name: /^Auction$/ }).textContent).toBe('Auction')
    expect(screen.getByRole('button', { name: /^Courier 115$/ })).toHaveAttribute(
      'aria-pressed',
      'true',
    )

    releaseCourier(jsonResponse(listPage([COURIER_ROW], { segment_counts: SEGMENT_COUNTS })))
    await screen.findByText('Jita to Amarr rush')
  })

  it('keeps a sort both segments can express', async () => {
    // Price is sortable in All and in Auction alike — resetting it would throw
    // away the user's choice for no disclosure gain.
    const calls = stubFetch(anonymousMe(segmentedPage))

    const { router } = renderApp('/contracts?sort_by=price&sort_direction=asc')
    await screen.findByText('Tristan')

    await userEvent.click(screen.getByRole('button', { name: /^Auction 60$/ }))

    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({
        contract_type: ['auction'],
        sort_by: 'price',
        sort_direction: 'asc',
      }),
    )
    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).toContain('sort_by=price')
      expect(listCall).toContain('sort_direction=asc')
    })
  })

  it('keeps the default column set for All and for item exchange', async () => {
    // The segment selects the columns (spec §8 axis 1), so the two segments
    // that describe a fixed-price sale keep the set the table has always had —
    // the auction and courier sets below are departures from THIS.
    stubFetch(anonymousMe(segmentedPage))

    renderApp('/contracts')
    await screen.findByText('Tristan')
    expect(headerNames()).toEqual([
      'Ship / Contract',
      'Type',
      'Price (ISK)',
      'Location',
      'Time left',
      'Issued',
    ])

    await userEvent.click(screen.getByRole('button', { name: /^Item exchange 1,240$/ }))

    await waitFor(() =>
      expect(headerNames()).toEqual([
        'Ship / Contract',
        'Type',
        'Price (ISK)',
        'Location',
        'Time left',
        'Issued',
      ]),
    )
  })

  it('reaches a loan segment by URL alone, without a control and without ships-only', async () => {
    // Criterion 1.1: a type with no control is still reachable and counted. The
    // parser's item-less normalization has to hold at the wire, not just in its
    // own unit test — a shared ?contract_type=loan URL that still sent
    // is_ship_contract would be a guaranteed-empty request.
    const calls = stubFetch(anonymousMe(segmentedPage))

    renderApp('/contracts?contract_type=loan')

    expect(await screen.findByText('Capital fleet float')).toBeInTheDocument()
    expect(screen.getByRole('heading', { level: 1, name: 'Loan Contracts' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Loan/ })).not.toBeInTheDocument()
    // No control claims the view: All is not selected either.
    expect(screen.getByRole('button', { name: /^All/ })).toHaveAttribute('aria-pressed', 'false')

    const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
    expect(listCall).toContain('contract_type=loan')
    expect(listCall).not.toContain('is_ship_contract')
  })
})

/**
 * Two auctions with distinct bids and buyouts, one of them with no buyout at
 * all — the case Criterion 4.3 says the row must state in words.
 */
const AUCTION_ROWS = [
  {
    ...ROW,
    contract_id: 301,
    type: 'auction',
    title: 'Vargur, no reserve',
    primary_label: 'Vargur',
    price: 1_900_000_000,
    buyout: 2_600_000_000,
  },
  {
    ...ROW,
    contract_id: 302,
    type: 'auction',
    title: '',
    primary_label: 'Cynabal',
    price: 240_000_000,
    buyout: null,
  },
]

/**
 * Two couriers: one fully resolved, and one whose destination is a player
 * structure nothing could name, carrying no rate, distance or deadline either.
 */
const COURIER_ROWS = [
  {
    ...COURIER_ROW,
    jumps: 34,
    shortest_jumps: 11,
    route_security_tier: 'high_sec',
    reward_per_jump: 80_000_000 / 34,
  },
  {
    ...COURIER_ROW,
    contract_id: 506,
    title: 'Bulk ore run',
    primary_label: 'Bulk ore run',
    end_location_name: null,
    reward: 5_000_000,
    collateral: 0,
    volume: 0,
    reward_per_volume: null,
    days_to_complete: null,
  },
]

/** Rows keyed off the requested segment, so a column set can't drift from its rows. */
function typedPage(url: string) {
  const type = new URL(url, 'http://localhost').searchParams.get('contract_type')
  const rows = type === 'auction' ? AUCTION_ROWS : type === 'courier' ? COURIER_ROWS : [ROW]
  return jsonResponse(listPage(rows))
}

describe('per-segment column sets', () => {
  it('gives the auction segment a starting bid and a buyout instead of one price', async () => {
    // Criterion 4.2: a bid is not a price, and a buyout is a third thing again.
    // The Type column goes with them — every row in this segment is an auction,
    // so the badge would repeat the segment control back at the reader.
    stubFetch(anonymousMe(typedPage))

    renderApp('/contracts?contract_type=auction')

    await screen.findByText('Vargur')
    expect(headerNames()).toEqual([
      'Ship / Contract',
      'Starting bid',
      'Buyout',
      'Location',
      'Time left',
      'Issued',
    ])

    const vargur = within(screen.getByRole('row', { name: /Vargur/ }))
    expect(vargur.getByText('1,900,000,000')).toBeInTheDocument()
    expect(vargur.getByText('2,600,000,000')).toBeInTheDocument()
  })

  it('says a buyout-less auction has none rather than leaving the cell blank', async () => {
    // Criterion 4.3: not 0 (which reads as "buy it for nothing"), not a dash
    // (which reads as missing data), but the fact that the seller set none.
    stubFetch(anonymousMe(typedPage))

    renderApp('/contracts?contract_type=auction')

    const cynabal = within(await screen.findByRole('row', { name: /Cynabal/ }))
    expect(cynabal.getByText('No buyout')).toBeInTheDocument()
    expect(cynabal.queryByText('—')).not.toBeInTheDocument()
    expect(cynabal.queryByText('0')).not.toBeInTheDocument()
  })

  it('sorts the auction segment on buyout from its own header', async () => {
    const calls = stubFetch(anonymousMe(typedPage))

    const { router } = renderApp('/contracts?contract_type=auction')
    await screen.findByText('Vargur')

    await userEvent.click(screen.getByRole('button', { name: 'Buyout' }))

    await waitFor(() => expect(router.state.location.search).toMatchObject({ sort_by: 'buyout' }))
    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).toContain('sort_by=buyout')
    })
  })

  it('gives the courier segment route, reward, distance, both rates and deadline', async () => {
    // Criterion 5.3's list columns, plus 5.4's rate and the distance beside its tier
    // (F008 spec §15.2). There is no Location column: the origin is half the
    // route, and repeating it would cost a column the deadline needs. Collateral and
    // volume are on the contract page, which has room for them.
    stubFetch(anonymousMe(typedPage))

    renderApp('/contracts?contract_type=courier')

    await screen.findByText('Jita to Amarr rush')
    expect(headerNames()).toEqual([
      'Contract',
      'Route',
      'Reward',
      'Reward/m³',
      'Jumps',
      'Reward/jump',
      'Deadline',
      'Time left',
    ])

    const rush = within(screen.getByRole('row', { name: /Jita to Amarr rush/ }))
    expect(
      rush.getByText('Airaken V - Moon 6 - Impro Warehouse → Amarr VIII (Oris) - Emperor Family Academy'),
    ).toBeInTheDocument()
    expect(rush.getByText('80,000,000')).toBeInTheDocument()
    expect(rush.getByText('88.89')).toBeInTheDocument()
    expect(rush.getByText('High-sec')).toBeInTheDocument()
    expect(rush.getByText('2,352,941')).toBeInTheDocument()
    expect(rush.getByText('3d')).toBeInTheDocument()
  })

  it('names an unresolvable courier destination instead of blanking the route', async () => {
    // Spec §8: about 5% of Forge courier destinations are player structures no
    // public token can resolve. The row says so; the figures it also lacks (rate,
    // deadline, and the distance and reward per jump that need a destination) fall
    // back to the dash, which is a different statement.
    stubFetch(anonymousMe(typedPage))

    renderApp('/contracts?contract_type=courier')

    const bulk = within(await screen.findByRole('row', { name: /Bulk ore run/ }))
    expect(
      bulk.getByText('Airaken V - Moon 6 - Impro Warehouse → Unknown structure'),
    ).toBeInTheDocument()
    expect(bulk.queryByText(/Location \d/)).not.toBeInTheDocument()
    expect(bulk.getAllByText('—')).toHaveLength(4)
  })

  it('describes the rows still on screen with their own columns while the next segment loads', async () => {
    // The table holds the previous segment's rows until the new response lands
    // (keepPreviousData), and the unfiltered list takes seconds in production —
    // this window is not a sub-frame flicker. Columns taken from the URL rather
    // than from the rows would describe THIS sale as a hauling job: its price
    // read as a reward, its hull volume read as cargo, and a destination
    // invented for a contract that has no route at all.
    let releaseCouriers!: (page: Response) => void
    const couriersInFlight = new Promise<Response>((resolve) => {
      releaseCouriers = resolve
    })
    const calls = stubFetch(
      anonymousMe((url) =>
        url.includes('contract_type=courier') ? couriersInFlight : typedPage(url),
      ),
    )

    renderApp('/contracts')
    await screen.findByText('Tristan')

    await userEvent.click(screen.getByRole('button', { name: /^Courier/ }))
    await waitFor(() => expect(calls.some((url) => url.includes('contract_type=courier'))).toBe(true))

    expect(screen.getByRole('row', { name: /Tristan/ })).toBeInTheDocument()
    expect(headerNames()).toEqual([
      'Ship / Contract',
      'Type',
      'Price (ISK)',
      'Location',
      'Time left',
      'Issued',
    ])
    // Spec §8 reserves this wording for a courier endpoint no public token can
    // resolve; a sale has no endpoint to fail to resolve.
    expect(screen.queryByText(/Unknown structure/)).not.toBeInTheDocument()

    releaseCouriers(jsonResponse(listPage(COURIER_ROWS)))

    expect(await screen.findByText('Jita to Amarr rush')).toBeInTheDocument()
    expect(headerNames()).toEqual([
      'Contract',
      'Route',
      'Reward',
      'Reward/m³',
      'Jumps',
      'Reward/jump',
      'Deadline',
      'Time left',
    ])
    expect(screen.queryByRole('row', { name: /Tristan/ })).not.toBeInTheDocument()
  })

  /** One courier row's Jumps and Reward/jump cells, found by their headers. */
  async function distanceCells(fields: object) {
    stubFetch(anonymousMe(() => jsonResponse(listPage([{ ...COURIER_ROW, ...fields }]))))
    renderApp('/contracts?contract_type=courier')
    const row = await screen.findByRole('row', { name: /Jita to Amarr rush/ })
    const cells = within(row).getAllByRole('cell')
    return {
      jumps: cells[headerNames().indexOf('Jumps')],
      rate: cells[headerNames().indexOf('Reward/jump')],
    }
  }

  it('shows a high-sec distance with its tier and the rate the server derived', async () => {
    // Deliberately not reward / jumps: the list is ordered by the served rate, so a
    // cell that divided for itself could contradict the order it sits in.
    const { jumps, rate } = await distanceCells({
      jumps: 34,
      shortest_jumps: 11,
      route_security_tier: 'high_sec',
      reward_per_jump: 1_234_567,
    })

    // In the text as well as the title: a title reaches neither a keyboard, a touch
    // screen, nor most screen readers.
    expect(jumps).toHaveTextContent(/^34High-sec\. Shortest route is 11 jumps, not all high-sec$/)
    expect(within(jumps).getByTitle('Shortest route is 11 jumps, not all high-sec')).toBeVisible()
    expect(rate).toHaveTextContent(/^1,234,567$/)
  })

  it('says when no route stays in high-sec', async () => {
    const { jumps } = await distanceCells({
      jumps: 42,
      shortest_jumps: 42,
      route_security_tier: 'crosses_low_sec',
      reward_per_jump: 1_904_762,
    })

    expect(jumps).toHaveTextContent(/^42Not all high-sec$/)
    // The count is already the shortest, so there is no other route to mention.
    expect(within(jumps).getByText('Not all high-sec')).not.toHaveAttribute('title')
  })

  it('does not claim that a delivery within one low-sec system leaves high-sec', async () => {
    const { jumps } = await distanceCells({
      jumps: 0,
      shortest_jumps: 0,
      route_security_tier: 'crosses_low_sec',
      reward_per_jump: null,
    })

    expect(jumps).toHaveTextContent(/^0Not all high-sec$/)
  })

  it('shows a delivery within one system as zero jumps with no rate', async () => {
    const { jumps, rate } = await distanceCells({
      jumps: 0,
      shortest_jumps: 0,
      route_security_tier: 'high_sec',
      reward_per_jump: null,
    })

    expect(jumps).toHaveTextContent(/^0High-sec$/)
    expect(rate).toHaveTextContent(/^—$/)
  })

  it.each([
    ['null', { jumps: null, shortest_jumps: null, route_security_tier: null, reward_per_jump: null }],
    // What an API older than the page sends during a deploy.
    ['absent', {}],
  ])('shows an unknown distance (%s) as unknown, with no tier', async (_label, fields) => {
    const { jumps, rate } = await distanceCells(fields)

    expect(jumps).toHaveTextContent(/^—Jump count unknown$/)
    expect(within(jumps).getByTitle('Jump count unknown')).toBeInTheDocument()
    expect(rate).toHaveTextContent(/^—$/)
  })

  it.each([
    { header: 'Jumps', field: 'jumps', first: 'asc', aria: 'ascending' },
    { header: 'Reward/jump', field: 'reward_per_jump', first: 'desc', aria: 'descending' },
  ])('sorts the courier segment on $field from its $header header', async ({
    header,
    field,
    first,
    aria,
  }) => {
    const calls = stubFetch(anonymousMe(typedPage))

    const { router } = renderApp('/contracts?contract_type=courier')
    await screen.findByText('Jita to Amarr rush')

    await userEvent.click(screen.getByRole('button', { name: header }))

    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ sort_by: field, sort_direction: first }),
    )
    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).toContain(`sort_by=${field}`)
      expect(listCall).toContain(`sort_direction=${first}`)
    })
    await waitFor(() =>
      expect(screen.getByRole('columnheader', { name: new RegExp(`^${header}`) })).toHaveAttribute(
        'aria-sort',
        aria,
      ),
    )
  })

  it('sorts the courier segment on reward per m³ from its own header', async () => {
    const calls = stubFetch(anonymousMe(typedPage))

    const { router } = renderApp('/contracts?contract_type=courier')
    await screen.findByText('Jita to Amarr rush')

    await userEvent.click(screen.getByRole('button', { name: 'Reward/m³' }))

    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ sort_by: 'reward_per_volume' }),
    )
    await waitFor(() => {
      const listCall = calls.filter((u) => u.includes('/api/v1/contracts/')).at(-1)!
      expect(listCall).toContain('sort_by=reward_per_volume')
    })
  })
})

describe('freshness and coverage', () => {
  /** The results section alone: the filter rail carries a Clear filters button of its own. */
  function results() {
    return within(screen.getByRole('region', { name: 'Contract results' }))
  }

  it('states how fresh the corpus is beside the result count', async () => {
    // Criterion 7.1. The stamp is the envelope's, not the row's: it describes
    // the dataset the page was drawn from, so it belongs with the count rather
    // than in a column.
    stubFetch(anonymousMe(() => jsonResponse(listPage([ROW]))))

    renderApp('/contracts')

    expect(await screen.findByText('Data as of 5m ago')).toBeInTheDocument()
  })

  it('claims no freshness at all when nothing has been stamped', async () => {
    // coverage.as_of is null before the first ingestion run finishes. That is
    // the absence of a freshness signal, and rendering a dash beside "Data as
    // of" would dress the absence up as a reading.
    stubFetch(
      anonymousMe(() =>
        jsonResponse(listPage([ROW], { coverage: { ingested_region_ids: [], as_of: null } })),
      ),
    )

    renderApp('/contracts')

    await screen.findByText('Tristan')
    expect(screen.queryByText(/Data as of/)).not.toBeInTheDocument()
  })

  it('explains an empty result for a region the corpus does not cover', async () => {
    // Criterion 7.2/7.3: "not covered" and "nothing matched" are different
    // facts, and the region that separates them is named from the envelope's
    // ids — the client embeds no region literal of its own.
    stubFetch(anonymousMe(() => jsonResponse(listPage([]))))

    renderApp('/contracts?region_ids=10000043')

    expect(await screen.findByRole('heading', { name: 'No data for Domain yet' })).toBeInTheDocument()
    expect(screen.getByText(/currently covers The Forge/)).toBeInTheDocument()
    // The covered-empty advice is a false lead here: no price bound loosens
    // its way into a region that holds no rows at all.
    expect(screen.queryByText(/Loosen a price bound/)).not.toBeInTheDocument()
    expect(results().getByRole('button', { name: 'Clear filters' })).toBeInTheDocument()
  })

  it('pluralizes the coverage explanation for several uncovered regions', async () => {
    // Only the singular ternary arm was pinned before; a swapped pair would
    // have shipped green.
    stubFetch(anonymousMe(() => jsonResponse(listPage([]))))

    renderApp('/contracts?region_ids=10000043&region_ids=10000030')

    expect(
      await screen.findByRole('heading', { name: /No data for (Domain and Heimatar|Heimatar and Domain) yet/ }),
    ).toBeInTheDocument()
    expect(screen.getByText(/Those regions hold nothing here yet/)).toBeInTheDocument()
    expect(screen.queryByText(/That region holds/)).not.toBeInTheDocument()
  })

  it('announces the coverage gap in the same breath as the zero count', async () => {
    // The polite live region is what assistive tech hears. "0 contracts match"
    // alone is misleading when the real story is "that region is not covered" —
    // the explanation must ride the same announcement, not sit in a card the
    // listener has to go find.
    stubFetch(anonymousMe(() => jsonResponse(listPage([]))))

    renderApp('/contracts?region_ids=10000043')

    await screen.findByRole('heading', { name: 'No data for Domain yet' })
    const status = screen.getByRole('status')
    expect(status).toHaveTextContent('0 contracts match your filters')
    expect(status).toHaveTextContent('Domain is not covered yet')
  })

  it('keeps the courier coverage statement on an empty courier view', async () => {
    // Criterion 5.7's reader is exactly the hauler staring at zero jobs: the
    // statement that origins are one region's worth must not vanish with the
    // rows.
    stubFetch(anonymousMe(() => jsonResponse(listPage([]))))

    renderApp('/contracts?contract_type=courier&ships_only=false')

    await screen.findByText(/no contracts match/i)
    expect(screen.getByText('Couriers originating in The Forge only.')).toBeInTheDocument()
  })

  it('makes no courier-origin claim when the coverage list is empty', async () => {
    stubFetch(
      anonymousMe(() =>
        jsonResponse(listPage([], { coverage: { ingested_region_ids: [], as_of: null } })),
      ),
    )

    renderApp('/contracts?contract_type=courier&ships_only=false')

    expect(await screen.findByRole('heading', { name: 'No data ingested yet' })).toBeInTheDocument()
    expect(screen.queryByText(/Couriers originating in/)).not.toBeInTheDocument()
  })

  it('says nothing is ingested yet when the corpus is empty, instead of blaming filters', async () => {
    // Codex PR-C finding: with ingested_region_ids empty and no region filter,
    // the covered-empty branch advised loosening filters no filter can help.
    stubFetch(
      anonymousMe(() =>
        jsonResponse(listPage([], { coverage: { ingested_region_ids: [], as_of: null } })),
      ),
    )

    renderApp('/contracts')

    expect(await screen.findByRole('heading', { name: 'No data ingested yet' })).toBeInTheDocument()
    expect(screen.queryByText(/Loosen a price bound/)).not.toBeInTheDocument()
    const status = screen.getByRole('status')
    expect(status).toHaveTextContent('No region has been ingested yet')
  })

  it('keeps the loosen-your-filters copy when every selected region is covered', async () => {
    // A covered region that happens to hold nothing matching is the ordinary
    // empty, and the advice that fits it must not be replaced by a coverage
    // story that would be false.
    stubFetch(anonymousMe(() => jsonResponse(listPage([]))))

    renderApp('/contracts?region_ids=10000002')

    expect(await screen.findByText(/no contracts match/i)).toBeInTheDocument()
    expect(screen.getByText(/Loosen a price bound/)).toBeInTheDocument()
    expect(screen.queryByText(/currently covers/)).not.toBeInTheDocument()
  })

  it('separates the uncovered half of a mixed selection from the covered half', async () => {
    // With both kinds selected the empty result has two causes at once, and
    // naming only the uncovered one would imply the covered selection was
    // never consulted.
    stubFetch(anonymousMe(() => jsonResponse(listPage([]))))

    renderApp('/contracts?region_ids=10000002&region_ids=10000043')

    expect(await screen.findByRole('heading', { name: 'No data for Domain yet' })).toBeInTheDocument()
    expect(screen.getByText(/also selected The Forge, which matched nothing/)).toBeInTheDocument()
  })

  it('names the covered regions in the empty state even before anything is ingested', async () => {
    // A corpus with no rows yet covers nothing, so there is no covered set to
    // name — the sentence has to change rather than read "currently covers .".
    stubFetch(
      anonymousMe(() =>
        jsonResponse(listPage([], { coverage: { ingested_region_ids: [], as_of: null } })),
      ),
    )

    renderApp('/contracts?region_ids=10000002')

    expect(
      await screen.findByRole('heading', { name: 'No data for The Forge yet' }),
    ).toBeInTheDocument()
    // The sentence appears twice on purpose: in the visible card AND in the
    // polite live region, so assistive tech hears the same truth it shows.
    expect(screen.getAllByText(/No region has been ingested yet/)).toHaveLength(2)
  })

  it('keeps describing the result on screen while the next region loads', async () => {
    // WEB-1: keepPreviousData holds the previous empty result through the whole
    // of the next request, so an explanation read off the live URL would call
    // Domain uncovered while the rows on screen came from a Forge query — a
    // specific, confident falsehood for as long as the request takes.
    let releaseDomain!: (page: Response) => void
    const domainInFlight = new Promise<Response>((resolve) => {
      releaseDomain = resolve
    })
    const calls = stubFetch(
      anonymousMe((url) =>
        url.includes('region_ids=10000043') ? domainInFlight : jsonResponse(listPage([])),
      ),
    )

    renderApp('/contracts?region_ids=10000002')
    await screen.findByText(/Loosen a price bound/)

    await userEvent.click(screen.getByLabelText('Domain'))
    await waitFor(() =>
      expect(calls.some((url) => url.includes('region_ids=10000043'))).toBe(true),
    )

    expect(screen.getByText(/Loosen a price bound/)).toBeInTheDocument()
    expect(screen.queryByText(/No data for Domain/)).not.toBeInTheDocument()

    releaseDomain(jsonResponse(listPage([])))

    expect(await screen.findByRole('heading', { name: 'No data for Domain yet' })).toBeInTheDocument()
  })

  it('states where couriers may originate, above the courier rows', async () => {
    // Criterion 5.7. A hauler reading a route list has to know the origins are
    // one region's worth rather than the whole cluster's.
    stubFetch(anonymousMe(() => jsonResponse(listPage([COURIER_ROW]))))

    renderApp('/contracts?contract_type=courier')

    expect(await screen.findByText('Couriers originating in The Forge only.')).toBeInTheDocument()
  })

  it('makes no origin claim outside the courier segment', async () => {
    // The statement is about routes; a sale has an origin only in the sense
    // that everything in the corpus does.
    stubFetch(anonymousMe(() => jsonResponse(listPage([ROW]))))

    renderApp('/contracts')

    await screen.findByText('Tristan')
    expect(screen.queryByText(/originating in/)).not.toBeInTheDocument()
  })
})

/**
 * The item-level surface waits on observed reality rather than on a flag
 * (decision log D1): `GET /contracts/taxonomy` reports `complete` only once the
 * corpus is enriched at the current enrichment version, which follows the
 * post-release resweep on its own. Until then the controls are honestly absent
 * and a filter that arrived by URL says the results may be short.
 */
const INDEXING_LINE = 'Item filters are still indexing.'
const INCOMPLETE_NOTICE = 'Item filters are still indexing; results may be incomplete.'

/** A taxonomy the resweep has finished with — the state that opens the surface. */
const READY_TAXONOMY = taxonomyResponse({
  coverage: 'complete',
  categories: [
    { category_id: 6, name: 'Ship' },
    { category_id: 7, name: 'Module' },
  ],
  groups: [
    { group_id: 25, category_id: 6, name: 'Frigate' },
    { group_id: 60, category_id: 7, name: 'Shield Booster' },
  ],
})

describe('item-level surface gate', () => {
  it('asks the taxonomy endpoint for the readiness signal, at its schema path', async () => {
    const calls = stubFetch(withTaxonomy(anonymousMe(() => jsonResponse(listPage([ROW])))))

    renderApp('/contracts')

    await screen.findByText('Tristan')
    expect(calls.filter((url) => /\/api\/v1\/contracts\/taxonomy$/.test(url))).toHaveLength(1)
  })

  it('offers no item filters while the corpus is still being enriched', async () => {
    stubFetch(withTaxonomy(anonymousMe(() => jsonResponse(listPage([ROW])))))

    renderApp('/contracts')

    await screen.findByText('Tristan')
    expect(await screen.findByText(INDEXING_LINE)).toBeInTheDocument()
  })

  it('opens the item filters once the corpus is enriched', async () => {
    stubFetch(withTaxonomy(anonymousMe(() => jsonResponse(listPage([ROW]))), READY_TAXONOMY))

    renderApp('/contracts')

    await screen.findByText('Tristan')
    await waitFor(() => expect(screen.queryByText(INDEXING_LINE)).not.toBeInTheDocument())
  })

  it('treats an unreachable taxonomy endpoint as still indexing, without a retry control', async () => {
    // A 500 leaves the readiness unknown, and unknown is not ready: offering
    // controls whose option list never arrived would be worse than saying so.
    // No spinner and no Retry — the state is expected for the ~80 minutes after
    // a release, and inviting a retry frames it as a failure of this page.
    stubFetch(
      anonymousMe((url) =>
        /\/contracts\/taxonomy$/.test(url)
          ? jsonResponse({ detail: 'boom' }, 500)
          : jsonResponse(listPage([ROW])),
      ),
    )

    renderApp('/contracts')

    await screen.findByText('Tristan')
    expect(await screen.findByText(INDEXING_LINE)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument()
  })

  it('closes over a retained complete answer once its refresh fails, and reopens on recovery', async () => {
    // A failed refresh leaves the last successful taxonomy in the cache, so the
    // coverage field alone still reads complete (TEST-29). The rows on screen
    // keep the readiness they were fetched under until others replace them.
    let taxonomyAnswer: () => Response | Promise<Response> = () => jsonResponse(READY_TAXONOMY)
    let holdLists = false
    const heldLists: (() => void)[] = []
    stubFetch(
      anonymousMe((url) => {
        if (/\/contracts\/taxonomy$/.test(url)) return taxonomyAnswer()
        const respond = () => labelledPage(`ME ${new URL(url).searchParams.get('min_me')}`, 1, 1)
        if (!holdLists) return respond()
        return new Promise<Response>((resolve) => heldLists.push(() => resolve(respond())))
      }),
    )
    const taxonomyKey = ['contracts', 'taxonomy']
    const { queryClient, router } = renderApp('/contracts?min_me=5')
    const capturedReadiness = (minMe: number) =>
      queryClient
        .getQueryCache()
        .findAll({ queryKey: ['contracts', 'list'] })
        .map((query) => query.state.data as { countsSearch: ContractSearch; itemSurfaceReady: boolean } | undefined)
        .filter((data) => data?.countsSearch.min_me === minMe)
        .map((data) => data!.itemSurfaceReady)
    const releaseLists = async () => {
      await waitFor(() => expect(heldLists.length).toBeGreaterThan(0))
      act(() => heldLists.splice(0).forEach((release) => release()))
    }

    await screen.findByText('ME 5 page 1')
    expect(screen.getByRole('group', { name: 'Category' })).toBeInTheDocument()
    expect(screen.queryByText(INCOMPLETE_NOTICE)).not.toBeInTheDocument()

    // An ordinary refresh in flight still stands on the last successful answer.
    let settleTaxonomy: ((response: Response) => void) | undefined
    taxonomyAnswer = () => new Promise<Response>((resolve) => (settleTaxonomy = resolve))
    act(() => void queryClient.refetchQueries({ queryKey: taxonomyKey }))
    await waitFor(() => expect(settleTaxonomy).toBeDefined())
    expect(queryClient.getQueryState(taxonomyKey)).toMatchObject({ status: 'success', fetchStatus: 'fetching' })
    expect(screen.getByRole('group', { name: 'Category' })).toBeInTheDocument()

    // The refresh fails with the complete answer still cached.
    holdLists = true
    await act(async () => settleTaxonomy!(jsonResponse({ detail: 'boom' }, 500)))
    await waitFor(() => expect(queryClient.getQueryState(taxonomyKey)?.status).toBe('error'))
    expect(queryClient.getQueryData(taxonomyKey)).toMatchObject({ coverage: 'complete' })
    expect(await screen.findByText(INDEXING_LINE)).toBeInTheDocument()
    expect(screen.queryByRole('group', { name: 'Category' })).not.toBeInTheDocument()
    expect(screen.getByText('ME 5 page 1')).toBeInTheDocument()
    expect(screen.queryByText(INCOMPLETE_NOTICE)).not.toBeInTheDocument()

    // Rows fetched from here on describe themselves as possibly short.
    await act(async () => {
      await router.navigate({ to: '/contracts', search: { min_me: 6 } })
    })
    await releaseLists()
    await screen.findByText('ME 6 page 1')
    expect(capturedReadiness(6)).toEqual([false])
    expect(screen.getByText(INCOMPLETE_NOTICE)).toBeInTheDocument()

    // Recovery reopens the controls at once, and the warning with the new rows.
    taxonomyAnswer = () => jsonResponse(READY_TAXONOMY)
    await act(async () => {
      await queryClient.refetchQueries({ queryKey: taxonomyKey })
    })
    expect(await screen.findByRole('group', { name: 'Category' })).toBeInTheDocument()
    expect(screen.getByText(INCOMPLETE_NOTICE)).toBeInTheDocument()
    await releaseLists()
    await waitFor(() => expect(screen.queryByText(INCOMPLETE_NOTICE)).not.toBeInTheDocument())
    expect(screen.getByText('ME 6 page 1')).toBeInTheDocument()
    expect(capturedReadiness(6).sort()).toEqual([false, true])
  })

  it('warns that a deep-linked item filter may be answered from a half-enriched corpus', async () => {
    // The request still goes out: the rows it matches are real, and a 422 here
    // would break every saved search the moment a future resweep starts.
    const calls = stubFetch(withTaxonomy(anonymousMe(() => jsonResponse(listPage([ROW])))))

    renderApp('/contracts?category_id=6')

    expect(await screen.findByText(INCOMPLETE_NOTICE)).toBeInTheDocument()
    expect(calls.some((url) => /[?&]category_id=6(&|$)/.test(url))).toBe(true)
  })

  it('keeps warning about the rows on screen while an unfiltered page loads over them', async () => {
    // WEB-1: the warning is a claim about the RESULTS, and `keepPreviousData`
    // holds the filtered rows on screen for the whole of the request that drops
    // the filter. Reading the live URL would withdraw the warning while the
    // rows it was about are still the ones being read.
    let releaseUnfiltered: (() => void) | undefined
    stubFetch(
      withTaxonomy(
        anonymousMe((url) => {
          if (/\/contracts\/\?/.test(url) && !/[?&]min_me=/.test(url)) {
            return new Promise<Response>((resolve) => {
              releaseUnfiltered = () => resolve(jsonResponse(listPage([ROW])))
            })
          }
          return jsonResponse(listPage([ROW]))
        }),
      ),
    )

    // Navigated rather than typed: the rail's ME control is itself gated shut
    // while the corpus is partial, and a shared link is exactly how a filter
    // reaches this state anyway.
    const { router } = renderApp('/contracts?min_me=5')
    expect(await screen.findByText(INCOMPLETE_NOTICE)).toBeInTheDocument()

    await router.navigate({ to: '/contracts', search: {} })

    // The unfiltered response is still in flight; the filtered rows are still
    // what the reader is looking at, so the warning about them stands.
    await waitFor(() => expect(releaseUnfiltered).toBeDefined())
    expect(screen.getByText(INCOMPLETE_NOTICE)).toBeInTheDocument()

    releaseUnfiltered!()
    await waitFor(() => expect(screen.queryByText(INCOMPLETE_NOTICE)).not.toBeInTheDocument())
  })

  it('drops the incomplete-results warning once the corpus is enriched', async () => {
    stubFetch(withTaxonomy(anonymousMe(() => jsonResponse(listPage([ROW]))), READY_TAXONOMY))

    renderApp('/contracts?min_me=5')

    await screen.findByText('Tristan')
    await waitFor(() => expect(screen.queryByText(INCOMPLETE_NOTICE)).not.toBeInTheDocument())
  })

  it('warns only when a filter that reads the new item columns is in play', async () => {
    // is_bpc reads is_blueprint_copy, which ingestion has written since M1, so
    // it answers just as completely mid-resweep as it does after one. Warning
    // about it would cry wolf on the one item filter that was never at risk.
    stubFetch(withTaxonomy(anonymousMe(() => jsonResponse(listPage([ROW])))))

    renderApp('/contracts?is_bpc=true')

    await screen.findByText('Tristan')
    expect(screen.queryByText(INCOMPLETE_NOTICE)).not.toBeInTheDocument()
    // The rail still says the controls are not ready — that claim is about the
    // controls, not about this request.
    expect(screen.getByText(INDEXING_LINE)).toBeInTheDocument()
  })
})

/**
 * The cascading dogma filter (Criteria 3.2–3.4). The option lists come from the
 * server so the client embeds no taxonomy of its own (Criterion 3.5), and the
 * group list is scoped client-side because §17.6 serves it flat for exactly
 * that reason — narrowing a category costs no round trip.
 */
describe('taxonomy filters', () => {
  const readyList = (rows = [ROW]) =>
    withTaxonomy(anonymousMe(() => jsonResponse(listPage(rows))), READY_TAXONOMY)

  it('offers the categories the corpus actually holds', async () => {
    stubFetch(readyList())

    renderApp('/contracts')

    expect(await screen.findByRole('checkbox', { name: 'Ship' })).toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: 'Module' })).toBeInTheDocument()
  })

  it('scopes the group list to the selected categories', async () => {
    stubFetch(readyList())

    renderApp('/contracts?category_id=6')

    // Frigate belongs to Ship; Shield Booster belongs to Module, which is not
    // selected, so offering it would offer a combination matching nothing.
    expect(await screen.findByRole('checkbox', { name: 'Frigate' })).toBeInTheDocument()
    expect(screen.queryByRole('checkbox', { name: 'Shield Booster' })).not.toBeInTheDocument()
  })

  it('offers every group while no category narrows the list', async () => {
    stubFetch(readyList())

    renderApp('/contracts')

    expect(await screen.findByRole('checkbox', { name: 'Frigate' })).toBeInTheDocument()
    expect(screen.getByRole('checkbox', { name: 'Shield Booster' })).toBeInTheDocument()
  })

  it('narrows the group list by type-ahead, and says when nothing matches', async () => {
    // Criterion 3.3: the Module category alone holds hundreds of groups in the
    // real taxonomy, so the list is unusable without one.
    const user = userEvent.setup()
    stubFetch(readyList())

    renderApp('/contracts')
    await screen.findByRole('checkbox', { name: 'Frigate' })

    await user.type(screen.getByLabelText('Filter group list'), 'fri')
    expect(screen.getByRole('checkbox', { name: 'Frigate' })).toBeInTheDocument()
    expect(screen.queryByRole('checkbox', { name: 'Shield Booster' })).not.toBeInTheDocument()

    await user.clear(screen.getByLabelText('Filter group list'))
    await user.type(screen.getByLabelText('Filter group list'), 'zzz')
    expect(screen.getByText('No group matches “zzz”')).toBeInTheDocument()
  })

  it('sends a category selection to the API and puts it in the URL', async () => {
    const user = userEvent.setup()
    const calls = stubFetch(readyList())

    const { router } = renderApp('/contracts')
    await screen.findByRole('checkbox', { name: 'Ship' })

    await user.click(screen.getByRole('checkbox', { name: 'Ship' }))

    await waitFor(() => expect(router.state.location.search).toMatchObject({ category_id: [6] }))
    await waitFor(() =>
      expect(calls.some((url) => /[?&]category_id=6(&|$)/.test(url))).toBe(true),
    )
  })

  it('prunes group selections the narrowed category scope no longer contains', async () => {
    // One navigation, not two: leaving Shield Booster in the URL after its
    // category goes would keep filtering on a group no visible control could
    // clear.
    const user = userEvent.setup()
    stubFetch(readyList())

    const { router } = renderApp('/contracts?category_id=6&category_id=7&group_id=25&group_id=60')
    await screen.findByRole('checkbox', { name: 'Module' })
    expect(screen.getByRole('checkbox', { name: 'Shield Booster' })).toBeChecked()

    await user.click(screen.getByRole('checkbox', { name: 'Module' }))

    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ category_id: [6], group_id: [25] }),
    )
  })

  it('keeps every group selection when the category scope opens up again', async () => {
    // Deselecting the last category widens the scope to every group, so nothing
    // is out of scope and nothing may be pruned.
    const user = userEvent.setup()
    stubFetch(readyList())

    const { router } = renderApp('/contracts?category_id=6&group_id=25')
    await screen.findByRole('checkbox', { name: 'Ship' })

    await user.click(screen.getByRole('checkbox', { name: 'Ship' }))

    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({ group_id: [25] }),
    )
    expect(router.state.location.search).not.toHaveProperty('category_id')
  })

  it('says in words that the group list follows the category selection', async () => {
    // Criterion 12: changing category changes the available groups, and that
    // has to be announced — as plain described-by text, not invented ARIA.
    stubFetch(readyList())

    renderApp('/contracts?category_id=6')

    const groups = await screen.findByRole('group', { name: /^Group/ })
    expect(groups).toHaveAccessibleDescription('1 group within the selected categories')
  })

  it('describes an unscoped group list as the whole taxonomy', async () => {
    stubFetch(readyList())

    renderApp('/contracts')

    const groups = await screen.findByRole('group', { name: /^Group/ })
    expect(groups).toHaveAccessibleDescription(
      'All 2 groups; select a category to narrow this list',
    )
  })

  it('announces the new scope when a category change resizes the group list', async () => {
    // A described-by sentence is read when focus reaches the fieldset — which
    // is not where the reader is when they tick a category. Criterion 12 asks
    // for the CHANGE to be announced, so the sentence is a polite live region
    // and carries the count that makes each change audible.
    const user = userEvent.setup()
    stubFetch(readyList())

    renderApp('/contracts')
    const scope = await screen.findByText('All 2 groups; select a category to narrow this list')
    expect(scope).toHaveAttribute('aria-live', 'polite')

    await user.click(screen.getByRole('checkbox', { name: 'Ship' }))

    expect(await screen.findByText('1 group within the selected categories')).toBeInTheDocument()
  })

  it('never puts the blueprint columns over rows fetched before the corpus was enriched', async () => {
    // The defect two review rounds chased. Invalidating on the readiness flip
    // narrows the window but does not close it: `keepPreviousData` holds the
    // partial rows on screen for the whole refetch, so a live readiness read
    // still lands the new columns on old rows — a contract whose BPC badge is
    // right there beside three empty cells. Readiness therefore travels WITH
    // the rows, and this test holds the refetch open to prove it.
    let coverage = 'partial'
    let releaseSecondList: (() => void) | undefined
    let listCalls = 0
    const bpcRow = {
      ...ROW,
      contract_id: 909,
      primary_label: 'Draugur Blueprint',
      is_blueprint_copy_contract: true,
      blueprint_summary: {
        copy_count: 1,
        runs: null,
        material_efficiency: null,
        time_efficiency: null,
      },
    }
    stubFetch(
      anonymousMe((url) => {
        if (/\/contracts\/taxonomy$/.test(url)) return jsonResponse(taxonomyResponse({ coverage }))
        listCalls += 1
        if (listCalls === 1) return jsonResponse(listPage([bpcRow]))
        return new Promise<Response>((resolve) => {
          releaseSecondList = () => resolve(jsonResponse(listPage([bpcRow])))
        })
      }),
    )

    const { queryClient } = renderApp('/contracts')
    await screen.findByText('Draugur Blueprint')
    expect(headerNames()).not.toContain('Runs')

    // The corpus finishes enriching and the readiness poll picks it up, which
    // invalidates the list — but that refetch has not landed yet.
    coverage = 'complete'
    await queryClient.refetchQueries({ queryKey: ['contracts', 'taxonomy'] })
    await waitFor(() => expect(releaseSecondList).toBeDefined())

    // The rows on screen are still the ones fetched under `partial`, so they
    // must still be described under `partial` — no blueprint columns yet.
    expect(screen.getByText('Draugur Blueprint')).toBeInTheDocument()
    expect(headerNames()).not.toContain('Runs')

    releaseSecondList!()
    await waitFor(() => expect(headerNames()).toContain('Runs'))
  })

  it('offers no taxonomy controls while the corpus is still being enriched', async () => {
    stubFetch(withTaxonomy(anonymousMe(() => jsonResponse(listPage([ROW])))))

    renderApp('/contracts')

    await screen.findByText(INDEXING_LINE)
    expect(screen.queryByRole('checkbox', { name: 'Ship' })).not.toBeInTheDocument()
    expect(screen.queryByRole('group', { name: /^Group/ })).not.toBeInTheDocument()
  })

  it('holds the rows back until readiness is known, rather than guessing', async () => {
    // Genuinely unresolved, not "partial arrived quickly" — this is the
    // first-paint state, and it is distinct from the partial-coverage case
    // above. Nothing may be fetched or described until the answer lands: the
    // rows carry the readiness they were fetched under, so a row fetched
    // against an unknown answer would carry a guess.
    let releaseTaxonomy: (() => void) | undefined
    let listCalls = 0
    stubFetch(
      anonymousMe((url) => {
        if (/\/contracts\/taxonomy$/.test(url)) {
          return new Promise<Response>((resolve) => {
            releaseTaxonomy = () => resolve(jsonResponse(taxonomyResponse({ coverage: 'partial' })))
          })
        }
        listCalls += 1
        return jsonResponse(listPage([ROW]))
      }),
    )

    renderApp('/contracts')

    await waitFor(() => expect(releaseTaxonomy).toBeDefined())
    expect(await screen.findByRole('status', { name: 'Loading contracts' })).toBeInTheDocument()
    expect(listCalls).toBe(0)
    expect(screen.queryByLabelText('Filter group list')).not.toBeInTheDocument()
    expect(screen.queryByLabelText('Minimum runs')).not.toBeInTheDocument()

    releaseTaxonomy!()
    await screen.findByText('Tristan')
    expect(listCalls).toBe(1)
  })

  it('keeps the taxonomy controls on an item-less segment, and says why they cannot match', async () => {
    // Hiding a control whose parameter is still set hides an ACTIVE filter: the
    // reader gets an empty page with no way to find or clear the cause. The
    // controls stay, and a sentence explains what the segment cannot do.
    stubFetch(withTaxonomy(anonymousMe(segmentedPage), READY_TAXONOMY))

    renderApp('/contracts?contract_type=courier&category_id=6')

    expect(await screen.findByRole('checkbox', { name: 'Ship' })).toBeChecked()
    expect(
      screen.getByText('These match on a contract’s items, and this type carries none.'),
    ).toBeInTheDocument()
  })

  it('explains an empty item-less segment rather than blaming the price bounds', async () => {
    // Criterion 7.2's explain-rather-than-empty rule. The generic card would
    // tell this reader to loosen a price bound, which cannot help: no courier
    // has an item for the category filter to match.
    stubFetch(
      withTaxonomy(
        anonymousMe(() => jsonResponse(listPage([], { segment_counts: SEGMENT_COUNTS }))),
        READY_TAXONOMY,
      ),
    )

    renderApp('/contracts?contract_type=courier&category_id=6')

    expect(
      await screen.findByRole('heading', { name: 'These contracts carry no items to filter on' }),
    ).toBeInTheDocument()
    expect(screen.queryByText(/Loosen a price bound/)).not.toBeInTheDocument()
  })

  it('does not claim an item-less mismatch for is_bpc=false, which such contracts satisfy', async () => {
    // `is_bpc=false` is NOT EXISTS(offered copy), so every courier satisfies it.
    // An empty result there is an ordinary empty result, not a mismatch.
    stubFetch(
      withTaxonomy(
        anonymousMe(() => jsonResponse(listPage([], { segment_counts: SEGMENT_COUNTS }))),
        READY_TAXONOMY,
      ),
    )

    renderApp('/contracts?contract_type=courier&is_bpc=false')

    expect(await screen.findByText(/Loosen a price bound/)).toBeInTheDocument()
    expect(
      screen.queryByRole('heading', { name: 'These contracts carry no items to filter on' }),
    ).not.toBeInTheDocument()
  })

  it('keeps an item-less segment’s served count under an item-level filter', async () => {
    // The count is computed with every filter but contract_type applied, so a
    // zero is what selecting the segment delivers, and the empty state above
    // explains it. An earlier revision suppressed the numeral to cover for a
    // parser that destroyed the filter on the way in; that parser change is gone.
    stubFetch(withTaxonomy(anonymousMe(segmentedPage), READY_TAXONOMY))

    renderApp('/contracts?category_id=6')

    expect(await screen.findByRole('button', { name: /^Courier 115$/ })).toBeInTheDocument()
  })

  it('carries a taxonomy filter through an item-less segment and back out again', async () => {
    // The round trip an earlier revision broke: it dropped the filter on the
    // way in, so returning to All silently produced a wider view than the one
    // the reader left.
    const user = userEvent.setup()
    stubFetch(withTaxonomy(anonymousMe(segmentedPage), READY_TAXONOMY))

    const { router } = renderApp('/contracts?category_id=6')
    await screen.findByRole('button', { name: /^Courier/ })

    await user.click(screen.getByRole('button', { name: /^Courier/ }))
    await waitFor(() =>
      expect(router.state.location.search).toMatchObject({
        contract_type: ['courier'],
        category_id: [6],
      }),
    )

    await user.click(screen.getByRole('button', { name: /^All/ }))
    await waitFor(() => expect(router.state.location.search).toMatchObject({ category_id: [6] }))
  })

  it('offers Clear filters for a taxonomy selection that arrived by URL', async () => {
    // The rail's Clear button is the only way back from a deep link, and the
    // predicate behind it has to know about every param the parser accepts.
    // Rows on screen deliberately: the empty-state card carries a Clear button
    // of its own, which would answer this query whatever the rail decided.
    stubFetch(readyList())

    renderApp('/contracts?group_id=25')

    await screen.findByText('Tristan')
    expect(screen.getByRole('button', { name: 'Clear filters' })).toBeInTheDocument()
  })
})

/**
 * The blueprint and composition cells (Criteria 2.2, 6.1–6.3, 8.1, §8's
 * discriminator). Every one of them reads a column the F008 resweep fills, so
 * every one of them is behind the readiness gate: a column that is blank across
 * a mostly-unenriched corpus reads as breakage, which is the state §7 gates.
 */
describe('blueprint and composition cells', () => {
  const readyList = (rows: { type: string }[]) =>
    withTaxonomy(anonymousMe(() => jsonResponse(listPage(rows))), READY_TAXONOMY)

  /** A contract offering exactly one blueprint copy — §8's "values" case. */
  const ONE_COPY = {
    ...ROW,
    contract_id: 811,
    primary_label: 'Draugur Blueprint',
    is_blueprint_copy_contract: true,
    blueprint_summary: { copy_count: 1, runs: 10, material_efficiency: 4, time_efficiency: 8 },
  }

  /** Several copies: no single set of terms describes them (§8's "count" case). */
  const THREE_COPIES = {
    ...ROW,
    contract_id: 822,
    primary_label: 'Blueprint lot',
    is_blueprint_copy_contract: true,
    blueprint_summary: {
      copy_count: 3,
      runs: null,
      material_efficiency: null,
      time_efficiency: null,
    },
  }

  /** The Runs / ME / TE cells of a row, in order. */
  function blueprintCells(rowName: RegExp): string[] {
    const cells = within(screen.getByRole('row', { name: rowName })).getAllByRole('cell')
    const headers = headerNames()
    return ['Runs', 'ME', 'TE'].map((label) => cells[headers.indexOf(label)].textContent!)
  }

  it('reads a single offered copy’s terms across the three columns', async () => {
    stubFetch(readyList([ONE_COPY]))

    renderApp('/contracts')

    await screen.findByText('Draugur Blueprint')
    expect(headerNames()).toEqual(
      expect.arrayContaining(['Runs', 'ME', 'TE']),
    )
    expect(blueprintCells(/Draugur Blueprint/)).toEqual(['10', '4', '8'])
  })

  it('leaves one missing figure blank on a single-copy blueprint row', async () => {
    const missingMaterialEfficiency = {
      ...ONE_COPY,
      contract_id: 812,
      blueprint_summary: { ...ONE_COPY.blueprint_summary, material_efficiency: null },
    }
    stubFetch(readyList([missingMaterialEfficiency]))

    renderApp('/contracts')

    await screen.findByText('Draugur Blueprint')
    expect(blueprintCells(/Draugur Blueprint/)).toEqual(['10', '', '8'])
  })

  it('counts several copies instead of reporting one of them, and links to the detail', async () => {
    // There is no single ME/TE to report, and picking one copy's numbers would
    // misdescribe the others — so the cell says how many and where to look.
    stubFetch(readyList([THREE_COPIES]))

    renderApp('/contracts')

    const link = await screen.findByRole('link', { name: '3 BPCs' })
    expect(link).toHaveAttribute('href', '/contracts/822')
    // The count lands in Runs alone. Repeating it under ME and TE would claim
    // three figures where the contract supports none.
    expect(blueprintCells(/Blueprint lot/)).toEqual(['3 BPCs', '', ''])
  })

  it('leaves the blueprint cell empty for a contract offering no copy', async () => {
    // §8's third case. Empty, not a dash: a dash reads as "we looked and found
    // nothing", and there was nothing to look for.
    stubFetch(readyList([ROW]))

    renderApp('/contracts')

    await screen.findByText('Tristan')
    expect(blueprintCells(/Tristan/)).toEqual(['', '', ''])
  })

  it('omits the blueprint column entirely while the corpus is still being enriched', async () => {
    // Omitted rather than emptied: runs/ME/TE are NULL for most of the corpus
    // mid-resweep, and a column blank down its whole length reads as breakage.
    stubFetch(withTaxonomy(anonymousMe(() => jsonResponse(listPage([ONE_COPY])))))

    renderApp('/contracts')

    await screen.findByText('Draugur Blueprint')
    for (const label of ['Runs', 'ME', 'TE']) expect(headerNames()).not.toContain(label)
  })

  it('gives the auction segment the blueprint column too, and the courier segment never', async () => {
    // §8: blueprint columns are per-row content within the two item-bearing
    // segments, not a segment of their own. A courier carries no items at all.
    stubFetch(withTaxonomy(anonymousMe(segmentedPage), READY_TAXONOMY))

    const auction = renderApp('/contracts?contract_type=auction')
    await screen.findByText('Vargur')
    expect(headerNames()).toEqual(expect.arrayContaining(['Runs', 'ME', 'TE']))
    auction.unmount()
    vi.unstubAllGlobals()

    stubFetch(withTaxonomy(anonymousMe(segmentedPage), READY_TAXONOMY))
    renderApp('/contracts?contract_type=courier')
    await screen.findByText('Jita to Amarr rush')
    for (const label of ['Runs', 'ME', 'TE']) expect(headerNames()).not.toContain(label)
  })

  it('gives no blueprint columns to loan or unknown, which carry no items either', async () => {
    // Criterion 1.2: ingestion fetches items for loan and unknown exactly as it
    // does for courier, so these columns would be blank on those segments
    // forever rather than until the next resweep.
    stubFetch(withTaxonomy(anonymousMe(segmentedPage), READY_TAXONOMY))

    renderApp('/contracts?contract_type=loan')

    await screen.findByText('Capital fleet float')
    for (const label of ['Runs', 'ME', 'TE']) expect(headerNames()).not.toContain(label)
  })

  it('describes a mixed lot by category instead of only counting the rest of it', async () => {
    // Criterion 6.1: a bare "+2 more" says how much is in the bundle and
    // nothing about what — the breakdown is what lets a reader judge it.
    const bundle = {
      ...ROW,
      contract_id: 833,
      primary_label: 'Myrmidon',
      composition: {
        categories: [
          { category_id: 7, name: 'Module', item_row_count: 3 },
          { category_id: 6, name: 'Ship', item_row_count: 1 },
        ],
        total_item_rows: 4,
        total_volume: 120_000,
      },
    }
    stubFetch(readyList([bundle]))

    renderApp('/contracts')

    await screen.findByText('Myrmidon')
    expect(screen.getByText('3 Modules · 1 Ship · 120,000 m³')).toBeInTheDocument()
    expect(screen.queryByText('+3 more')).not.toBeInTheDocument()
  })

  it('falls back to the bundle count while the categories are still being named', async () => {
    // Mid-resweep the categories are mostly unnamed, so the breakdown would
    // read "4 other" — less than the count it replaced.
    const bundle = {
      ...ROW,
      contract_id: 844,
      primary_label: 'Myrmidon',
      composition: {
        categories: [{ category_id: null, name: null, item_row_count: 4 }],
        total_item_rows: 4,
        total_volume: 120_000,
      },
    }
    stubFetch(withTaxonomy(anonymousMe(() => jsonResponse(listPage([bundle])))))

    renderApp('/contracts')

    await screen.findByText('Myrmidon')
    expect(screen.getByText('+3 more')).toBeInTheDocument()
  })
})

describe('ContractDetailPage item sides', () => {
  const OFFERED = {
    record_id: 1,
    type_id: 587,
    quantity: 1,
    is_included: true,
    type_name: 'Rifter',
    category: 'ship',
  }
  const REQUESTED = {
    record_id: 2,
    type_id: 34,
    quantity: 1_000_000,
    is_included: false,
    type_name: 'Tritanium',
  }

  it('renders what is offered and what is asked for as two separate lists', async () => {
    // Criterion 8.1. Merged, the two sides read as one inventory and a
    // want-to-buy contract looks like a sale of the thing it wants to buy.
    stubFetch(anonymousMe(() => jsonResponse({ ...CONTRACT, items: [OFFERED, REQUESTED] })))

    renderApp('/contracts/101')

    const offered = within(await screen.findByRole('region', { name: /^Offered/ }))
    expect(offered.getByText(/Rifter/)).toBeInTheDocument()
    expect(offered.queryByText(/Tritanium/)).not.toBeInTheDocument()

    const requested = within(screen.getByRole('region', { name: /^Requested/ }))
    expect(requested.getByText(/Tritanium/)).toBeInTheDocument()
    expect(requested.queryByText(/Rifter/)).not.toBeInTheDocument()
  })

  it.each([
    { requested_item_row_count: 1, price: '1 ISK plus requested items' },
    { requested_item_row_count: 0, price: '1 ISK' },
    { requested_item_row_count: null, price: '1 ISK' },
  ])(
    'states the price as "$price" when $requested_item_row_count item rows are requested',
    async ({ requested_item_row_count, price }) => {
      // The Requested section follows the whole offered list, which on a large
      // bundle is far below the headline price.
      stubFetch(
        anonymousMe(() =>
          jsonResponse({ ...CONTRACT, price: 1, items: [OFFERED], requested_item_row_count }),
        ),
      )

      renderApp('/contracts/101')

      const economics = within(await screen.findByRole('region', { name: 'Economics' }))
      const term = economics.getByText('Price')
      expect(term.nextElementSibling).toHaveTextContent(new RegExp(`^${price}$`))
    },
  )

  it('renders the requested side of a want-to-buy contract that offers nothing', async () => {
    stubFetch(anonymousMe(() => jsonResponse({ ...CONTRACT, items: [REQUESTED] })))

    renderApp('/contracts/101')

    const requested = within(await screen.findByRole('region', { name: /^Requested/ }))
    expect(requested.getByText(/Tritanium/)).toBeInTheDocument()
    expect(screen.queryByRole('region', { name: /^Offered/ })).not.toBeInTheDocument()
  })

  it('names an unresolved requested item by its type id rather than dropping the row', async () => {
    // The A7 completion-predicate widening guarantees a route back for a
    // contract whose requested item failed name resolution; until it lands,
    // the row must still say something rather than vanish.
    stubFetch(
      anonymousMe(() =>
        jsonResponse({ ...CONTRACT, items: [{ ...REQUESTED, type_name: null }] }),
      ),
    )

    renderApp('/contracts/101')

    const requested = within(await screen.findByRole('region', { name: /^Requested/ }))
    expect(requested.getByText(/Type 34/)).toBeInTheDocument()
  })

  it('shows each offered copy’s terms, so the row’s "N BPCs" link answers what it raises', async () => {
    stubFetch(
      anonymousMe(() =>
        jsonResponse({
          ...CONTRACT,
          items: [
            { ...OFFERED, record_id: 3, type_name: 'Draugur Blueprint', category: null, is_blueprint_copy: true, runs: 10, material_efficiency: 4, time_efficiency: 8 },
            { ...OFFERED, record_id: 4, type_name: 'Phoenix Blueprint', category: null, is_blueprint_copy: true, runs: 3, material_efficiency: 2, time_efficiency: 0 },
          ],
        }),
      ),
    )

    renderApp('/contracts/101')

    const offered = within(await screen.findByRole('region', { name: /^Offered/ }))
    expect(offered.getByText('10 runs · ME 4 · TE 8')).toBeInTheDocument()
    expect(offered.getByText('3 runs · ME 2 · TE 0')).toBeInTheDocument()
  })
})

describe('search request debouncing', () => {
  const listCalls = (calls: string[]) => calls.filter((url) => url.includes('/api/v1/contracts/?'))

  it('sends one search request for a typed word, not one per keystroke', async () => {
    // The search field updates the URL per keystroke (the URL is the
    // interface), but the DATA layer debounces the search param feeding the
    // query key — typing "raven" must cost one corpus-scale request, not one
    // per keystroke from the third character on.
    const calls = stubFetch(anonymousMe(segmentedPage))

    renderApp('/contracts')
    await screen.findByText('Tristan')

    await userEvent.type(screen.getByLabelText('Search', { exact: true }), 'raven')

    await waitFor(() =>
      expect(calls.some((url) => url.includes('search=raven'))).toBe(true),
    )
    const searchRequests = listCalls(calls).filter((url) => url.includes('search='))
    expect(searchRequests).toHaveLength(1)
  })

  it('typing from a later page costs one settled request, not an immediate old-search one', async () => {
    // The keystroke resets page to 1 in the URL immediately; the REQUEST must
    // not follow until the text settles — otherwise every search begun from
    // page 2+ fires a page-1 request under the OLD text and a second one
    // 300ms later under the new. The whole effective query freezes while the
    // text is mid-edit.
    const calls = stubFetch(
      anonymousMe((url) => {
        const params = new URL(url, 'http://localhost').searchParams
        return jsonResponse(
          listPage([ROW], { total: 10, page: Number(params.get('page') ?? '1'), size: 3 }),
        )
      }),
    )

    renderApp('/contracts?page=2&size=3')
    await screen.findByText('Tristan')
    const before = listCalls(calls).length

    await userEvent.type(screen.getByLabelText('Search', { exact: true }), 'raven')
    await waitFor(() => expect(calls.some((url) => url.includes('search=raven'))).toBe(true))

    const after = listCalls(calls).slice(before)
    expect(after).toHaveLength(1)
    expect(after[0]).toContain('search=raven')
    expect(after[0]).toContain('page=1')
  })

  it('sends a deep-linked search with the first request, not after a debounce delay', async () => {
    // Cold loads have nothing to debounce: the hook's debounced value starts
    // AT the incoming value, so a shared URL's search rides request one.
    const calls = stubFetch(anonymousMe(segmentedPage))

    renderApp('/contracts?search=drake')

    await waitFor(() => expect(listCalls(calls).length).toBeGreaterThan(0))
    expect(listCalls(calls)[0]).toContain('search=drake')
  })
})

describe('ContractDetailPage Reward row', () => {
  // Register C6. `data.reward != null && data.reward > 0` is two decisions, and
  // neither the render nor the suppression was asserted anywhere. Zero is falsy, so
  // the `> 0` half is what stops a price-only contract growing a meaningless
  // "0 ISK" Reward row — and a truthiness-narrowed regression keeps both arms
  // looking right until you check the zero case specifically.
  it('renders the reward on a courier, where it is the headline figure', async () => {
    stubFetch(anonymousMe(() => jsonResponse({ ...CONTRACT, type: 'courier', reward: 4_500_000 })))

    renderApp('/contracts/101')

    const reward = await screen.findByText('Reward')
    expect(reward.parentElement).toHaveTextContent('4,500,000')
  })

  it.each([
    { label: 'zero', reward: 0 },
    { label: 'absent', reward: null },
  ])('suppresses the row entirely when the reward is $label', async ({ reward }) => {
    stubFetch(anonymousMe(() => jsonResponse({ ...CONTRACT, reward })))

    renderApp('/contracts/101')

    // Wait on a sibling field so the assertion runs against a rendered page rather
    // than against one that has not loaded yet — otherwise it passes vacuously.
    await screen.findByText('Price')
    expect(screen.queryByText('Reward')).not.toBeInTheDocument()
  })
})

describe('ContractDetailPage empty contents', () => {
  // Both item-less types, not just courier: the register names the courier/LOAN
  // state, and a single courier fixture is satisfied by a gate that requires
  // `type === 'courier'` — which would silently drop the card from every loan.
  it.each(['courier', 'loan'])('says so plainly when a %s records no items', async (type) => {
    // Register C7. Without the card the Contents heading renders above nothing at
    // all, which reads as a failed load rather than as a contract that legitimately
    // carries no items.
    stubFetch(anonymousMe(() => jsonResponse({ ...CONTRACT, type, items: [] })))

    renderApp('/contracts/101')

    expect(await screen.findByText(/No item data recorded for this contract/)).toBeInTheDocument()
    // The heading still stands, so the card is an explanation rather than a gap.
    expect(screen.getByRole('heading', { name: 'Contents' })).toBeInTheDocument()
  })
})

describe('ContractDetailPage watch button gate', () => {
  // Register C10: `item.is_included && item.category === 'ship'`. Both arms
  // unasserted at this layer. Watching a type you can only ever be ASKED for, or
  // one that is not a ship at all, is an alert for a thing this feature does not
  // track.
  const OFFERED_SHIP = {
    record_id: 1, type_id: 587, quantity: 1, is_included: true,
    type_name: 'Rifter', category: 'ship',
  }

  // The button is auth-gated (`if (!user) return null`), so these must sign in. Using
  // the anonymous stub made the NEGATIVE arms pass for the wrong reason — no button
  // renders for a signed-out reader whatever the item is — which the positive arm
  // caught by failing.
  const AUTHED = { character_id: 42, character_name: 'Pilot', watchlist_alerts_enabled: true }
  const signedIn = (handler: (url: string) => Response) => (url: string) => {
    if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
    if (new URL(url).pathname === '/api/v1/me/notifications/') {
      return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
    }
    return handler(url)
  }

  it('offers the watch button on an OFFERED ship', async () => {
    stubFetch(signedIn(() => jsonResponse({ ...CONTRACT, items: [OFFERED_SHIP] })))

    renderApp('/contracts/101')

    const offered = within(await screen.findByRole('region', { name: /^Offered/ }))
    expect(offered.getByText(/Rifter/)).toBeInTheDocument()
    expect(offered.getByRole('button', { name: /watch/i })).toBeInTheDocument()
  })

  it.each([
    {
      label: 'a REQUESTED ship (wrong side)',
      item: { ...OFFERED_SHIP, record_id: 3, is_included: false },
      region: /^Requested/,
    },
    {
      label: 'an offered NON-ship (wrong category)',
      item: { ...OFFERED_SHIP, record_id: 4, type_id: 34, type_name: 'Tritanium', category: null },
      region: /^Offered/,
    },
  ])('withholds it from $label', async ({ item, region }) => {
    stubFetch(signedIn(() => jsonResponse({ ...CONTRACT, items: [item] })))

    renderApp('/contracts/101')

    // The row itself must be present — otherwise "no watch button" would hold
    // merely because nothing rendered.
    const scope = within(await screen.findByRole('region', { name: region }))
    expect(scope.getByText(new RegExp(item.type_name))).toBeInTheDocument()
    expect(scope.queryByRole('button', { name: /watch/i })).not.toBeInTheDocument()
  })
})

describe('responsive column classes reach the DOM', () => {
  // The columns.test.ts policy states which columns hide at which breakpoint, but
  // that is METADATA — deleting `column.hiddenClass` from the <th>/<td> className in
  // ContractTable leaves every one of those assertions green while mobile rendering
  // breaks entirely. This asserts the class actually lands on both the header and
  // the body cell; e2e/responsive.spec.ts asserts the breakpoint then does its job,
  // which jsdom cannot (it evaluates no media queries).
  it.each([
    { column: 'Location', hiddenClass: 'max-lg:hidden' },
    { column: 'Issued', hiddenClass: 'max-sm:hidden' },
  ])(
    'applies $hiddenClass to the $column header AND its cells',
    async ({ column, hiddenClass }) => {
      stubFetch(anonymousMe(() => jsonResponse(listPage([ROW]))))

    renderApp('/contracts')
    await screen.findByRole('columnheader', { name: new RegExp(column) })

    const header = screen.getByRole('columnheader', { name: new RegExp(column) })
    expect(header).toHaveClass(hiddenClass)

      // The body cell too: hiding only the header leaves an orphaned column of data
      // under a missing heading, which is worse than either alone.
      const index = screen.getAllByRole('columnheader').indexOf(header)
      const bodyRow = screen.getAllByRole('row')[1]
      expect(within(bodyRow).getAllByRole('cell')[index]).toHaveClass(hiddenClass)
    },
  )

  it('leaves an always-visible column unhidden in its header AND its cells', async () => {
    // Anti-vacuity, and it has to cover the CELL as well as the header: `hiddenClass`
    // is not the only way a column can disappear. A `max-lg:hidden` added to
    // PRICE_COLUMN.cellClass hides every Price <td> on mobile while leaving
    // hiddenClass undefined — so a header-only check reports an always-visible
    // column that is in fact invisible below `lg` wherever the figures actually are.
    stubFetch(anonymousMe(() => jsonResponse(listPage([ROW]))))
    renderApp('/contracts')

    const price = await screen.findByRole('columnheader', { name: /Price/ })
    expect(price.className).not.toContain('hidden')

    const index = screen.getAllByRole('columnheader').indexOf(price)
    const bodyRow = screen.getAllByRole('row')[1]
    const cell = within(bodyRow).getAllByRole('cell')[index]
    expect(cell.className).not.toContain('hidden')
    // ...and nothing INSIDE it either: wrapping the figure in a hidden span leaves the
    // padded <td> box visible while the number itself disappears, which a class check
    // on the cell alone cannot see.
    expect(cell.querySelector('[class*="hidden"]')).toBeNull()
  })
})

describe('table rendering states', () => {
  it('keeps nonsortable headers inert and renders the active sort-direction glyph', async () => {
    stubFetch(anonymousMe(() => jsonResponse(listPage([ROW]))))
    renderApp('/contracts')
    await screen.findByText('Tristan')

    const typeHeader = screen.getByRole('columnheader', { name: 'Type' })
    expect(within(typeHeader).queryByRole('button')).not.toBeInTheDocument()

    const issuedHeader = screen.getByRole('columnheader', { name: /Issued/ })
    expect(issuedHeader).toHaveAttribute('aria-sort', 'descending')
    expect(issuedHeader.querySelector('[aria-hidden="true"]')).toHaveTextContent('▼')

    await userEvent.click(within(issuedHeader).getByRole('button'))

    await waitFor(() =>
      expect(screen.getByRole('columnheader', { name: /Issued/ })).toHaveAttribute(
        'aria-sort',
        'ascending',
      ),
    )
    expect(
      screen.getByRole('columnheader', { name: /Issued/ }).querySelector('[aria-hidden="true"]'),
    ).toHaveTextContent('▲')
  })

  it('dims held rows only while their replacement request is in flight', async () => {
    let releaseSorted!: (page: Response) => void
    const sortedInFlight = new Promise<Response>((resolve) => {
      releaseSorted = resolve
    })
    const calls = stubFetch(
      anonymousMe((url) =>
        url.includes('sort_by=price') ? sortedInFlight : jsonResponse(listPage([ROW])),
      ),
    )
    renderApp('/contracts')

    const row = await screen.findByRole('row', { name: /Tristan/ })
    const table = row.closest('table')!
    expect(table).not.toHaveClass('opacity-60')

    await userEvent.click(
      within(screen.getByRole('columnheader', { name: /Price/ })).getByRole('button'),
    )
    await waitFor(() => expect(calls.some((url) => url.includes('sort_by=price'))).toBe(true))
    expect(screen.getByRole('row', { name: /Tristan/ })).toBeInTheDocument()
    expect(table).toHaveClass('opacity-60')

    releaseSorted(jsonResponse(listPage([ROW])))
    await waitFor(() => expect(table).not.toHaveClass('opacity-60'))
  })

  it('warns only on an expired list cell', async () => {
    // A response can cross its expiry boundary between fetch and paint; the
    // client must carry the warning styling alongside the Expired text.
    const justExpired = { ...ROW, contract_id: 102, date_expired: daysFromNow(-1) }
    stubFetch(anonymousMe(() => jsonResponse(listPage([justExpired, ROW]))))
    renderApp('/contracts')

    const expired = await screen.findByText('Expired')
    expect(expired.closest('td')).toHaveClass('text-warn')
    expect(expired.closest('td')).not.toHaveClass('text-ink-dim')
    const live = screen.getByText(/^\d+d \d+h$/)
    expect(live.closest('td')).toHaveClass('text-ink-dim')
    expect(live.closest('td')).not.toHaveClass('text-warn')
  })
})

describe('ContractDetailPage optional fields and recovery', () => {
  it.each([0, -1])(
    'rejects the non-positive contract id %s before fetching it',
    async (contractId) => {
      const calls = stubFetch(anonymousMe(() => jsonResponse(CONTRACT)))

      renderApp(`/contracts/${contractId}`)

      expect(await screen.findByText(/Contract not found/i)).toBeInTheDocument()
      expect(calls.filter((url) => !url.includes('/api/v1/me'))).toHaveLength(0)
    },
  )

  it('suppresses zero collateral instead of presenting it as hauler risk', async () => {
    stubFetch(anonymousMe(() => jsonResponse({ ...CONTRACT, collateral: 0 })))
    renderApp('/contracts/101')

    const economics = within(await screen.findByRole('region', { name: 'Economics' }))
    expect(economics.getByText('Price')).toBeInTheDocument()
    expect(economics.queryByText('Collateral')).not.toBeInTheDocument()
  })

  it.each([
    { label: 'recorded', volume: 12_345, expected: '12,345 m³' },
    { label: 'missing', volume: null, expected: '—' },
  ])('renders the $label detail volume explicitly', async ({ volume, expected }) => {
    stubFetch(anonymousMe(() => jsonResponse({ ...CONTRACT, volume })))
    renderApp('/contracts/101')

    const economics = within(await screen.findByRole('region', { name: 'Economics' }))
    const volumeRow = economics.getByText('Volume').closest('div')!
    expect(within(volumeRow).getByText(expected)).toBeInTheDocument()
  })

  it.each([
    { forCorporation: true, expected: 'Yes' },
    { forCorporation: false, expected: 'No' },
  ])('renders For corporation = $expected', async ({ forCorporation, expected }) => {
    stubFetch(anonymousMe(() => jsonResponse({ ...CONTRACT, for_corporation: forCorporation })))
    renderApp('/contracts/101')

    const economics = within(await screen.findByRole('region', { name: 'Economics' }))
    const corporationRow = economics.getByText('For corporation').closest('div')!
    expect(within(corporationRow).getByText(expected)).toBeInTheDocument()
  })

  it('falls back to issuer and corporation ids when names are absent', async () => {
    stubFetch(
      anonymousMe(() =>
        jsonResponse({
          ...CONTRACT,
          issuer_name: null,
          issuer_corporation_name: null,
        }),
      ),
    )
    renderApp('/contracts/101')

    const identification = within(await screen.findByRole('region', { name: 'Identification' }))
    expect(identification.getByText('Character 1')).toBeInTheDocument()
    expect(identification.getByText('Corporation 101')).toBeInTheDocument()
  })

  it('does not repeat a seller title that equals the primary label', async () => {
    stubFetch(anonymousMe(() => jsonResponse({ ...CONTRACT, title: 'Tristan' })))
    renderApp('/contracts/101')

    expect(await screen.findByRole('heading', { name: 'Tristan' })).toBeInTheDocument()
    expect(screen.queryByText('“Tristan”')).not.toBeInTheDocument()
  })

  it('retries a failed detail request and renders the recovered contract', async () => {
    let detailAttempts = 0
    stubFetch(
      anonymousMe((url) => {
        if (/\/api\/v1\/contracts\/101$/.test(url)) {
          detailAttempts += 1
          return detailAttempts <= 2
            ? jsonResponse({ detail: 'unavailable' }, 500)
            : jsonResponse(CONTRACT)
        }
        return jsonResponse({ detail: 'unexpected request' }, 500)
      }),
    )
    renderApp('/contracts/101')

    const alert = await screen.findByRole('alert', undefined, { timeout: 3_000 })
    expect(alert).toHaveTextContent('Failed to load this contract.')
    await userEvent.click(within(alert).getByRole('button', { name: 'Retry' }))

    expect(await screen.findByRole('heading', { name: 'Tristan' })).toBeInTheDocument()
    expect(detailAttempts).toBe(3)
  })
})

describe('Pagination', () => {
  it('clamps an empty result to one page and uses the supplied unit label', () => {
    render(<Pagination page={1} size={50} total={0} unitLabel="results" onPage={() => {}} />)

    expect(screen.getByText('Page 1 of 1 · 0 results')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Previous/ })).toBeDisabled()
    expect(screen.getByRole('button', { name: /Next/ })).toBeDisabled()
  })
})

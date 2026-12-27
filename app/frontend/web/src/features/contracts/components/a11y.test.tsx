// Automated accessibility assertions on the two key views (M1 spec Testing
// posture: vitest-axe on list + detail once the designed UI exists).
import { afterEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'
import { axe } from 'vitest-axe'
import * as matchers from 'vitest-axe/matchers'
import { anonymousMe, jsonResponse, taxonomyResponse, withTaxonomy } from '../../../test/http'
import { renderApp } from '../../../test/renderApp'
import { daysFromNow, minutesFromNow } from '../../../test/dates'

expect.extend(matchers)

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
  issuer_name: 'Test Pilot',
  issuer_corporation_name: 'Test Corp',
  is_ship_contract: true,
  is_blueprint_copy_contract: false,
  primary_label: 'Tristan',
  composition: null,
}

/** An item-less row, so the segmented view under test is one with a cleared ships-only. */
const COURIER_ROW = {
  ...ROW,
  contract_id: 505,
  type: 'courier',
  title: 'Jita to Amarr rush',
  is_ship_contract: false,
  primary_label: 'Jita to Amarr rush',
  jumps: 34,
  shortest_jumps: 11,
  route_security_tier: 'high_sec',
  reward_per_jump: 2_352_941.18,
}

/** Its distance is unknown, which renders a visually hidden explanation. */
const UNMEASURED_COURIER_ROW = {
  ...COURIER_ROW,
  contract_id: 506,
  title: 'Bulk ore run',
  primary_label: 'Bulk ore run',
  jumps: null,
  shortest_jumps: null,
  route_security_tier: null,
  reward_per_jump: null,
}

const CONTRACT = {
  ...ROW,
  items: [
    {
      record_id: 1011,
      type_id: 587,
      quantity: 1,
      is_included: true,
      is_blueprint_copy: false,
      type_name: 'Tristan',
    },
  ],
}

/** The list envelope, with the segment counts and coverage every response carries. */
function listPage(rows: { type: string }[]) {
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
  }
}

function stubFetch(handler: (url: string) => Response) {
  vi.stubGlobal('fetch', async (input: RequestInfo | URL) => {
    const url =
      typeof input === 'string' ? input : input instanceof URL ? input.toString() : input.url
    return handler(url)
  })
}

afterEach(() => vi.unstubAllGlobals())

describe('accessibility (axe)', () => {
  it('contract list view has no violations', async () => {
    const requestsItems = {
      ...ROW,
      contract_id: 102,
      primary_label: 'Orca',
      requested_item_row_count: 1,
    }
    stubFetch(anonymousMe(() => jsonResponse(listPage([ROW, requestsItems]))))
    const { container } = renderApp('/contracts')
    await screen.findByText('Tristan')

    expect(await axe(container)).toHaveNoViolations()
  })

  it('contract detail view has no violations', async () => {
    stubFetch(anonymousMe(() => jsonResponse(CONTRACT)))
    const { container } = renderApp('/contracts/101')
    await screen.findByRole('heading', { name: 'Tristan' })

    expect(await axe(container)).toHaveNoViolations()
  })

  it('the two sides of a want-to-buy contract have no violations', async () => {
    // Two aria-labelledby regions where there was one, each with its own
    // heading — axe checks the heading order and that both labels resolve.
    const wtb = {
      ...CONTRACT,
      items: [
        { record_id: 2001, type_id: 587, quantity: 1, is_included: true, type_name: 'Rifter', category: 'ship' },
        { record_id: 2002, type_id: 34, quantity: 1_000_000, is_included: false, type_name: 'Tritanium' },
      ],
    }
    stubFetch(anonymousMe(() => jsonResponse(wtb)))
    const { container } = renderApp('/contracts/101')
    await screen.findByRole('region', { name: /^Requested/ })

    expect(await axe(container)).toHaveNoViolations()
  })

  it('the contract-type segments have no violations with one selected', async () => {
    // The segment toolbar exposes its selected state with aria-pressed on plain
    // buttons inside a labelled fieldset (Criterion 12), which axe checks for
    // name/role/value coherence as well as the surrounding grouping.
    stubFetch(anonymousMe(() => jsonResponse(listPage([COURIER_ROW, UNMEASURED_COURIER_ROW]))))
    const { container } = renderApp('/contracts?contract_type=courier&ships_only=false')
    await screen.findByText('Jita to Amarr rush')

    expect(await axe(container)).toHaveNoViolations()
  })

  it('the uncovered-region empty state has no violations', async () => {
    // A second heading-plus-explanation card in the results region, reached
    // only by a region selection the corpus holds nothing for — a state the
    // generic empty-state case above never renders.
    stubFetch(anonymousMe(() => jsonResponse(listPage([]))))
    const { container } = renderApp('/contracts?region_ids=10000043')
    await screen.findByRole('heading', { name: 'No data for Domain yet' })

    expect(await axe(container)).toHaveNoViolations()
  })

  it('the open item-level filters have no violations', async () => {
    // Two more grouped checkbox lists, one of them carrying a described-by
    // sentence about the other's scope (Criterion 12) — axe checks the fieldset
    // grouping, the label association on every box, and that the description
    // resolves to text that exists.
    stubFetch(
      withTaxonomy(
        anonymousMe(() => jsonResponse(listPage([ROW]))),
        taxonomyResponse({
          coverage: 'complete',
          categories: [{ category_id: 6, name: 'Ship' }],
          groups: [{ group_id: 25, category_id: 6, name: 'Frigate' }],
        }),
      ),
    )
    const { container } = renderApp('/contracts?category_id=6')
    await screen.findByRole('checkbox', { name: 'Frigate' })

    expect(await axe(container)).toHaveNoViolations()
  })

  it('empty and error states have no violations', async () => {
    stubFetch(anonymousMe(() => jsonResponse(listPage([]))))
    const empty = renderApp('/contracts')
    await screen.findByText(/no contracts match/i)
    expect(await axe(empty.container)).toHaveNoViolations()
    empty.unmount()

    stubFetch(anonymousMe(() => jsonResponse({ detail: 'boom' }, 500)))
    const errored = renderApp('/contracts?search=xyz')
    await screen.findByRole('alert')
    expect(await axe(errored.container)).toHaveNoViolations()
  })
})

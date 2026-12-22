// ABOUTME: SaveSearchControl integration over the real /contracts route — hidden when anonymous; posts search-minus-page; 409 inline.
// ABOUTME: Asserts the POSTed wire payload (TEST-5), incl. the sub-MIN_SEARCH_LENGTH search-drop that mirrors toApiQuery.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { anonymousMe, emptyContractPage, jsonResponse } from '../../../test/http'
import { renderApp } from '../../../test/renderApp'
import { parseContractSearch } from '../../contracts/filters'
import { toSavedSearchParameters } from './SaveSearchControl'

interface Call { url: string; method?: string; body?: string }

const AUTHED = { character_id: 91000001, character_name: 'Sesta Hound' }
const EMPTY_PAGE = emptyContractPage()

function stubFetch(handler: (url: string, call: Call) => Response | Promise<Response>): Call[] {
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

afterEach(() => vi.unstubAllGlobals())

describe('SaveSearchControl', () => {
  it('is hidden for anonymous users', async () => {
    stubFetch(anonymousMe(() => jsonResponse(EMPTY_PAGE)))
    renderApp('/contracts')
    await screen.findByRole('heading', { level: 1, name: /ship contracts/i })
    expect(screen.queryByRole('button', { name: /save search/i })).not.toBeInTheDocument()
  })

  it('posts search-minus-page with the correct wire payload', async () => {
    const calls = stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse({ id: 1, name: 'Cheap', search_parameters: {}, created_at: 'x', updated_at: 'x' }, 201)
      return jsonResponse(EMPTY_PAGE)
    })
    renderApp('/contracts?min_price=1000&contract_type=auction&sort_by=price&sort_direction=asc')
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    await userEvent.type(screen.getByLabelText(/search name/i), 'Cheap')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(calls.some((c) => /\/me\/saved-searches\//.test(c.url) && c.method === 'POST')).toBe(true))
    const post = calls.find((c) => /\/me\/saved-searches\//.test(c.url) && c.method === 'POST')!
    const payload = JSON.parse(post.body!)
    expect(payload.name).toBe('Cheap')
    expect(payload.search_parameters).toMatchObject({
      min_price: 1000,
      contract_type: ['auction'],
      ships_only: true,
      sort_by: 'price',
      sort_direction: 'asc',
    })
    expect(payload.search_parameters).not.toHaveProperty('page')
  })

  it('persists an item-less segment and the widening it forces, so applying it restores the same view', async () => {
    const calls = stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse({ id: 1, name: 'Hauls', search_parameters: {}, created_at: 'x', updated_at: 'x' }, 201)
      return jsonResponse(EMPTY_PAGE)
    })
    renderApp('/contracts?contract_type=courier&ships_only=false')
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    await userEvent.type(screen.getByLabelText(/search name/i), 'Hauls')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(calls.some((c) => /\/me\/saved-searches\//.test(c.url) && c.method === 'POST')).toBe(true))
    const post = calls.find((c) => /\/me\/saved-searches\//.test(c.url) && c.method === 'POST')!
    // Dropping the segment while keeping ships_only:false would persist a strictly
    // WIDER view than the one saved: every type, ships-only off.
    expect(JSON.parse(post.body!).search_parameters).toMatchObject({
      contract_type: ['courier'],
      ships_only: false,
    })
  })

  it('drops a sub-3-character search from the persisted payload (mirrors toApiQuery)', async () => {
    const calls = stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse({ id: 1, name: 'x', search_parameters: {}, created_at: 'x', updated_at: 'x' }, 201)
      return jsonResponse(EMPTY_PAGE)
    })
    renderApp('/contracts?search=ab')
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    await userEvent.type(screen.getByLabelText(/search name/i), 'Typo hunt')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(calls.some((c) => /\/me\/saved-searches\//.test(c.url) && c.method === 'POST')).toBe(true))
    const post = calls.find((c) => /\/me\/saved-searches\//.test(c.url) && c.method === 'POST')!
    expect(JSON.parse(post.body!).search_parameters).not.toHaveProperty('search')
  })

  it('persists the taxonomy and blueprint filters, which were unsaveable while inert', async () => {
    // F008 §14 / decision log D4: the blob deliberately rejected the ME/TE
    // params for as long as they filtered nothing. They filter now, so a saved
    // search that omitted them would restore a strictly wider view than the one
    // the reader saved — the same defect the courier case above pins.
    const calls = stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse({ id: 1, name: 'BPCs', search_parameters: {}, created_at: 'x', updated_at: 'x' }, 201)
      return jsonResponse(EMPTY_PAGE)
    })
    renderApp(
      '/contracts?category_id=9&group_id=105&min_runs=1&max_runs=20&min_me=2&max_me=10&min_te=4&max_te=20',
    )
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    await userEvent.type(screen.getByLabelText(/search name/i), 'BPCs')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(calls.some((c) => /\/me\/saved-searches\//.test(c.url) && c.method === 'POST')).toBe(true))
    const post = calls.find((c) => /\/me\/saved-searches\//.test(c.url) && c.method === 'POST')!
    expect(JSON.parse(post.body!).search_parameters).toMatchObject({
      category_id: [9],
      group_id: [105],
      min_runs: 1,
      max_runs: 20,
      min_me: 2,
      max_me: 10,
      min_te: 4,
      max_te: 20,
    })
  })

  it('renders an inline error when the name conflicts (409)', async () => {
    stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse({ detail: 'duplicate' }, 409)
      return jsonResponse(EMPTY_PAGE)
    })
    renderApp('/contracts')
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    await userEvent.type(screen.getByLabelText(/search name/i), 'Dupe')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    expect(await screen.findByText(/name already exists/i)).toBeInTheDocument()
  })

  // The failure a save reports decides what the user does next, so each asserts
  // its guidance and that the typed name survives to be corrected or resent.
  const LIMIT_DETAIL = 'Saved search limit reached (maximum 50).'
  const INVALID = 'The search name or criteria are invalid. Use a name of 100 characters or fewer, review the criteria, and save again.'
  const RETRY = 'Could not save the search. Try again.'
  const validationDetail = (...loc: string[]) => ({
    detail: [{ type: 'string_too_long', loc: ['body', ...loc], msg: 'String should have at most 100 characters', input: 'SUBMITTED-INPUT' }],
  })
  it.each([
    { label: 'the count limit', name: 'Mine', answer: () => jsonResponse({ detail: LIMIT_DETAIL }, 400), message: `${LIMIT_DETAIL} Remove a saved search before saving another.` },
    { label: 'an over-long name', name: 'n'.repeat(101), answer: () => jsonResponse(validationDetail('name'), 422), message: INVALID },
    { label: 'criteria the server rejects', name: 'Mine', answer: () => jsonResponse(validationDetail('search_parameters', 'search'), 422), message: INVALID },
    { label: 'a 422 with an unreadable body', name: 'Mine', answer: () => new Response('<html>', { status: 422 }), message: INVALID },
    { label: 'a 400 with an unreadable body', name: 'Mine', answer: () => new Response('<html>', { status: 400 }), message: RETRY },
    { label: 'a server failure', name: 'Mine', answer: () => jsonResponse({ detail: 'Internal Server Error' }, 500), message: RETRY },
    { label: 'a network failure', name: 'Mine', answer: () => { throw new TypeError('Failed to fetch') }, message: RETRY },
  ])('explains $label and keeps the name', async ({ name, answer, message }) => {
    stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/saved-searches\//.test(url)) return answer()
      return jsonResponse(EMPTY_PAGE)
    })
    renderApp('/contracts')
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    fireEvent.change(screen.getByLabelText(/search name/i), { target: { value: name } })
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    expect((await screen.findByRole('alert')).textContent).toBe(message)
    expect(screen.getByLabelText(/search name/i)).toHaveValue(name)
  })

  it('drops the previous failure on a fresh attempt and on cancel', async () => {
    let answer: () => Response | Promise<Response> = () => jsonResponse({ detail: LIMIT_DETAIL }, 400)
    stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/saved-searches\//.test(url)) return answer()
      return jsonResponse(EMPTY_PAGE)
    })
    renderApp('/contracts')
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    await userEvent.type(screen.getByLabelText(/search name/i), 'Mine')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await screen.findByRole('alert')

    let fail: (() => void) | undefined
    answer = () => new Promise<Response>((resolve) => { fail = () => resolve(jsonResponse({ detail: 'duplicate' }, 409)) })
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(fail).toBeDefined())
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    fail!()
    expect(await screen.findByRole('alert')).toHaveTextContent('A saved search with that name already exists.')

    await userEvent.click(screen.getByRole('button', { name: 'Cancel' }))
    await userEvent.click(screen.getByRole('button', { name: /save search/i }))
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('drops a failure about the name once the name is edited', async () => {
    stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse({ detail: 'duplicate' }, 409)
      return jsonResponse(EMPTY_PAGE)
    })
    renderApp('/contracts')
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    await userEvent.type(screen.getByLabelText(/search name/i), 'Dupe')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await screen.findByRole('alert')

    await userEvent.type(screen.getByLabelText(/search name/i), 's')
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    expect(screen.getByLabelText(/search name/i)).toHaveValue('Dupes')
  })

  it('keeps blocking a second save while the name is edited mid-request', async () => {
    let failSave: (() => void) | undefined
    stubFetch((url, call) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/saved-searches\//.test(url) && call.method === 'POST') {
        return new Promise<Response>((resolve) => { failSave = () => resolve(jsonResponse({ detail: 'duplicate' }, 409)) })
      }
      return jsonResponse(EMPTY_PAGE)
    })
    renderApp('/contracts')
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    await userEvent.type(screen.getByLabelText(/search name/i), 'Dupe')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(failSave).toBeDefined())

    await userEvent.type(screen.getByLabelText(/search name/i), 's')
    expect(screen.getByRole('button', { name: /^save$/i })).toBeDisabled()
    failSave!()
    expect(await screen.findByRole('alert')).toHaveTextContent('A saved search with that name already exists.')
  })

  it('sends one request when the form is submitted again before the answer', async () => {
    let answerSave: (() => void) | undefined
    const calls = stubFetch((url, call) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/saved-searches\//.test(url) && call.method === 'POST') {
        return new Promise<Response>((resolve) => {
          answerSave = () => resolve(jsonResponse({ id: 1, name: 'Mine', search_parameters: {}, created_at: 'x', updated_at: 'x' }, 201))
        })
      }
      return jsonResponse(EMPTY_PAGE)
    })
    renderApp('/contracts')
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    await userEvent.type(screen.getByLabelText(/search name/i), 'Mine')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(answerSave).toBeDefined())

    // A disabled button does not stop a submit event that reaches the form.
    fireEvent.submit(screen.getByRole('form', { name: 'Save this search' }))
    await act(async () => {})

    expect(calls.filter((c) => c.method === 'POST')).toHaveLength(1)
    answerSave!()
    await waitFor(() => expect(screen.queryByRole('form', { name: 'Save this search' })).not.toBeInTheDocument())
    expect(calls.filter((c) => c.method === 'POST')).toHaveLength(1)
  })
})

describe('SaveSearchControl criteria limits', () => {
  const CEILING = 1_000_000_000_000_000
  const TOO_LONG = 'a'.repeat(101)
  const isSave = (call: Call) => /\/me\/saved-searches\//.test(call.url) && call.method === 'POST'

  function stubSavable() {
    return stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse({ id: 1, name: 'Mine', search_parameters: {}, created_at: 'x', updated_at: 'x' }, 201)
      return jsonResponse(EMPTY_PAGE)
    })
  }

  it.each([
    {
      label: 'a minimum price above the saved ceiling',
      query: `min_price=${CEILING + 1}&region_ids=10000002`,
      message: 'Minimum price must be between 0 and 1,000,000,000,000,000 ISK to save this search.',
      field: 'Minimum price',
      corrected: String(CEILING),
      saved: { min_price: CEILING, region_ids: [10000002] },
    },
    {
      label: 'a maximum price above the saved ceiling',
      query: `max_price=${CEILING + 1}&region_ids=10000002`,
      message: 'Maximum price must be between 0 and 1,000,000,000,000,000 ISK to save this search.',
      field: 'Maximum price',
      corrected: String(CEILING),
      saved: { max_price: CEILING, region_ids: [10000002] },
    },
    {
      label: 'over-long search text',
      query: `search=${TOO_LONG}&region_ids=10000002`,
      message: 'Search must be 100 characters or fewer to save this search.',
      field: 'Search',
      corrected: 'a'.repeat(100),
      saved: { search: 'a'.repeat(100), region_ids: [10000002] },
    },
  ])('names $label, sends nothing, and saves once corrected', async ({ query, message, field, corrected, saved }) => {
    const calls = stubSavable()
    renderApp(`/contracts?${query}`)
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    const form = screen.getByRole('form', { name: 'Save this search' })
    await userEvent.type(within(form).getByLabelText(/search name/i), 'Mine')

    expect(within(form).getByRole('alert').textContent).toBe(message)
    expect(within(form).getByRole('button', { name: 'Save' })).toBeDisabled()
    // A disabled button does not stop a submit event that reaches the form.
    fireEvent.submit(form)
    await act(async () => {})
    expect(calls.filter(isSave)).toEqual([])
    expect(within(form).getByLabelText(/search name/i)).toHaveValue('Mine')

    fireEvent.change(screen.getByLabelText(field, { exact: true }), { target: { value: corrected } })
    await waitFor(() => expect(within(form).getByRole('button', { name: 'Save' })).toBeEnabled())
    expect(within(form).queryByRole('alert')).not.toBeInTheDocument()
    expect(within(form).getByLabelText(/search name/i)).toHaveValue('Mine')
    await userEvent.click(within(form).getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(calls.filter(isSave)).toHaveLength(1))
    const payload = JSON.parse(calls.find(isSave)!.body!)
    expect(payload.name).toBe('Mine')
    expect(payload.search_parameters).toMatchObject(saved)
  })

  it('names every bound that needs correcting', async () => {
    stubSavable()
    renderApp(`/contracts?min_price=${CEILING + 1}&max_price=${CEILING + 2}`)
    await userEvent.click(await screen.findByRole('button', { name: /save search/i }))
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent('Minimum price must be between')
    expect(alert).toHaveTextContent('Maximum price must be between')
  })

  it('still browses with a price above the saved ceiling', async () => {
    const calls = stubSavable()
    renderApp(`/contracts?min_price=${CEILING + 1}`)
    await screen.findByRole('button', { name: /save search/i })
    await waitFor(() => expect(calls.some((c) => /\/contracts\/\?/.test(c.url))).toBe(true))
    const list = calls.find((c) => /\/contracts\/\?/.test(c.url))!
    expect(new URL(list.url).searchParams.get('min_price')).toBe('1000000000000001')
  })

  it('serializes over-long text whole rather than saving a wider search', () => {
    const parameters = toSavedSearchParameters(parseContractSearch({ search: TOO_LONG }))
    expect(parameters.search).toBe(TOO_LONG)
  })

  it('omits two astral characters, which the server counts as too short', () => {
    expect(toSavedSearchParameters(parseContractSearch({ search: '\u{1F680}'.repeat(2) })).search).toBeUndefined()
  })
})

// ABOUTME: SavedSearchesPage tests over the real /saved-searches route — auth branches, empty state, Apply/Rename/Delete, error + skeleton sync.
// ABOUTME: TEST-8: wait for the loading skeleton (role=status "Loading saved searches") to unmount before asserting list content.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, fireEvent, screen, waitFor, waitForElementToBeRemoved, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { emptyContractPage, jsonResponse, taxonomyResponse } from '../../../test/http'
import { renderApp } from '../../../test/renderApp'
import { summarizeSearch } from './SavedSearchesPage'

const AUTHED = { character_id: 91000001, character_name: 'Sesta Hound' }
const SAVED = [
  { id: 1, name: 'Cheap frigates', search_parameters: { ships_only: true, min_price: 0, max_price: 5000000, size: 50, sort_by: 'price', sort_direction: 'asc' }, created_at: '2026-07-17T00:00:00Z', updated_at: '2026-07-17T00:00:00Z' },
]

interface Call { url: string; method?: string; body?: string }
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

describe('SavedSearchesPage', () => {
  it('prompts anonymous users to sign in', async () => {
    stubFetch((url) => (/\/api\/v1\/me$/.test(url) ? jsonResponse({ detail: 'unauthenticated' }, 401) : jsonResponse([])))
    renderApp('/saved-searches')
    expect(await screen.findByRole('heading', { name: /sign in to use saved searches/i })).toBeInTheDocument()
  })

  it('lists saved searches for an authed user after the skeleton unmounts (TEST-8)', async () => {
    stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/notifications\//.test(url)) return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse(SAVED)
      return jsonResponse([])
    })
    renderApp('/saved-searches')
    // Skeleton and the always-mounted live region are both role=status while loading;
    // sync on the skeleton unmounting before asserting content (TEST-8).
    const skeleton = await screen.findByRole('status', { name: /loading saved searches/i })
    await waitForElementToBeRemoved(skeleton)
    expect(screen.getByText('Cheap frigates')).toBeInTheDocument()
  })

  it('shows the empty state when the user has no saved searches', async () => {
    stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/notifications\//.test(url)) return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse([])
      return jsonResponse([])
    })
    renderApp('/saved-searches')
    expect(await screen.findByText(/no saved searches yet/i)).toBeInTheDocument()
  })

  it('shows an error state when the list fails to load (TEST-7: every call fails)', async () => {
    stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/notifications\//.test(url)) return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse({ detail: 'boom' }, 500)
      return jsonResponse([])
    })
    renderApp('/saved-searches')
    expect(await screen.findByRole('alert')).toHaveTextContent(/couldn.t load your saved searches/i)
  })

  it('applies a saved search by navigating to /contracts with the parsed params', async () => {
    stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/notifications\//.test(url)) return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse(SAVED)
      return jsonResponse({ total: 0, page: 1, size: 50, items: [] })
    })
    const { router } = renderApp('/saved-searches')
    await screen.findByText('Cheap frigates')
    await userEvent.click(screen.getByRole('button', { name: /apply/i }))
    await waitFor(() => expect(router.state.location.pathname).toBe('/contracts'))
    expect(router.state.location.searchStr).toContain('sort_by=price')
  })

  it('applies a stored over-long search with its other criteria, explained and correctable', async () => {
    const tooLong = 'a'.repeat(101)
    const stored = {
      ...SAVED[0],
      search_parameters: { ...SAVED[0].search_parameters, search: tooLong, region_ids: [10000002] },
    }
    const calls = stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/notifications\//.test(url)) return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse([stored])
      if (/\/contracts\/taxonomy$/.test(url)) return jsonResponse(taxonomyResponse())
      return jsonResponse(emptyContractPage())
    })
    const listCalls = () => calls.filter((c) => /\/api\/v1\/contracts\/\?/.test(c.url))
    const { router, queryClient } = renderApp('/saved-searches')
    await screen.findByText('Cheap frigates')
    await userEvent.click(screen.getByRole('button', { name: /apply/i }))

    expect(await screen.findByRole('alert')).toHaveTextContent('Search must be 100 characters or fewer.')
    expect(router.state.location.pathname).toBe('/contracts')
    expect(router.state.location.search).toMatchObject({ search: tooLong, max_price: 5000000, region_ids: [10000002], sort_by: 'price' })
    await waitFor(() => expect(queryClient.getQueryState(['contracts', 'taxonomy'])?.status).toBe('success'))
    await act(async () => {})
    expect(listCalls()).toEqual([])

    fireEvent.change(screen.getByRole('searchbox', { name: 'Search' }), { target: { value: 'rifter' } })
    await waitFor(() => expect(listCalls()).toHaveLength(1))
    const sent = new URL(listCalls()[0].url).searchParams
    expect(sent.get('search')).toBe('rifter')
    expect(sent.get('max_price')).toBe('5000000')
    expect(sent.getAll('region_ids')).toEqual(['10000002'])
    expect(sent.get('sort_by')).toBe('price')
  })

  it('renames a saved search (PUT with the new name)', async () => {
    const calls = stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/notifications\//.test(url)) return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
      if (/\/me\/saved-searches\/1/.test(url)) return jsonResponse({ ...SAVED[0], name: 'Renamed' })
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse(SAVED)
      return jsonResponse([])
    })
    renderApp('/saved-searches')
    await screen.findByText('Cheap frigates')
    await userEvent.click(screen.getByRole('button', { name: /rename/i }))
    const input = screen.getByLabelText(/new name/i)
    await userEvent.clear(input)
    await userEvent.type(input, 'Renamed')
    await userEvent.click(screen.getByRole('button', { name: /^save$/i }))
    await waitFor(() => expect(calls.some((c) => /\/me\/saved-searches\/1/.test(c.url) && c.method === 'PUT')).toBe(true))
    const put = calls.find((c) => /\/me\/saved-searches\/1/.test(c.url) && c.method === 'PUT')!
    expect(JSON.parse(put.body!)).toEqual({ name: 'Renamed' })
  })

  it('requires a second click to delete (two-step)', async () => {
    const calls = stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/notifications\//.test(url)) return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
      if (/\/me\/saved-searches\/1/.test(url)) return new Response(null, { status: 204 })
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse(SAVED)
      return jsonResponse([])
    })
    renderApp('/saved-searches')
    await screen.findByText('Cheap frigates')
    await userEvent.click(screen.getByRole('button', { name: /^delete$/i }))
    // First click arms; no request yet.
    expect(calls.some((c) => c.method === 'DELETE')).toBe(false)
    await userEvent.click(screen.getByRole('button', { name: /confirm delete/i }))
    await waitFor(() => expect(calls.some((c) => /\/me\/saved-searches\/1/.test(c.url) && c.method === 'DELETE')).toBe(true))
  })

  it('auto-disarms the two-step delete after 5s (timeout reset)', async () => {
    stubFetch((url) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/notifications\//.test(url)) return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
      if (/\/me\/saved-searches\//.test(url)) return jsonResponse(SAVED)
      return jsonResponse([])
    })
    renderApp('/saved-searches')
    await screen.findByText('Cheap frigates')
    // Enable fake timers AFTER the initial load so the arming click schedules the 5s timeout on the
    // fake clock. The arming click uses fireEvent (synchronous), not userEvent: userEvent's async
    // event wrapper awaits an internal setTimeout-based flush that deadlocks once the global clock is
    // faked (the advanceTimers hook only drives userEvent's own inter-event delay, not that flush).
    vi.useFakeTimers()
    try {
      fireEvent.click(screen.getByRole('button', { name: /^delete$/i }))
      expect(screen.getByRole('button', { name: /confirm delete/i })).toBeInTheDocument()
      act(() => { vi.advanceTimersByTime(5000) })
      expect(screen.queryByRole('button', { name: /confirm delete/i })).not.toBeInTheDocument()
    } finally {
      vi.useRealTimers()
    }
  })
})

describe('SavedSearchesPage row failures', () => {
  const ROWS = [SAVED[0], { ...SAVED[0], id: 2, name: 'Second search' }]
  const GONE = 'This saved search no longer exists. Reload the page to update the list.'
  type Answer = () => Response | Promise<Response>

  /** Both rows over a list that reflects successful mutations; writes answer whatever the test sets. */
  async function openRows(write: { answer: Answer }) {
    let rows = ROWS
    const calls = stubFetch(async (url, call) => {
      if (/\/api\/v1\/me$/.test(url)) return jsonResponse(AUTHED)
      if (/\/me\/notifications\//.test(url)) return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
      if (call.method === 'GET') return jsonResponse(rows)
      const response = await write.answer()
      const id = Number(url.split('/').at(-1))
      if (response.ok && call.method === 'DELETE') rows = rows.filter((row) => row.id !== id)
      if (response.ok && call.method === 'PUT') {
        rows = rows.map((row) => (row.id === id ? { ...row, name: JSON.parse(call.body!).name } : row))
      }
      return response
    })
    renderApp('/saved-searches')
    await screen.findByText('Second search')
    const [first, second] = screen.getAllByRole('listitem').map((item) => within(item))
    return { first, second, writes: () => calls.filter((call) => call.method !== 'GET') }
  }

  type Row = Awaited<ReturnType<typeof openRows>>['first']
  async function submitRename(row: Row, name: string) {
    await userEvent.click(row.getByRole('button', { name: 'Rename' }))
    fireEvent.change(row.getByLabelText('New name'), { target: { value: name } })
    await userEvent.click(row.getByRole('button', { name: 'Save' }))
  }
  async function confirmDelete(row: Row) {
    await userEvent.click(row.getByRole('button', { name: 'Delete' }))
    await userEvent.click(row.getByRole('button', { name: 'Confirm delete?' }))
  }

  it.each([
    { label: 'a name conflict', answer: () => jsonResponse({ detail: 'duplicate' }, 409), message: 'A saved search with that name already exists. Choose another name.' },
    { label: 'a name the server rejects', answer: () => jsonResponse({ detail: [{ loc: ['body', 'name'], msg: 'too long' }] }, 422), message: 'That name is not valid. Use a name of 100 characters or fewer.' },
    { label: 'a row that is gone', answer: () => jsonResponse({ detail: 'not found' }, 404), message: GONE },
    { label: 'a server failure', answer: () => jsonResponse({ detail: 'boom' }, 500), message: 'Could not rename this search. Try again.' },
    { label: 'a network failure', answer: () => { throw new TypeError('Failed to fetch') }, message: 'Could not rename this search. Try again.' },
  ])('explains $label on the renamed row alone and keeps the typed name', async ({ answer, message }) => {
    const { first, second } = await openRows({ answer })

    await submitRename(first, 'Existing name')

    expect((await first.findByRole('alert')).textContent).toBe(message)
    expect(first.getByLabelText('New name')).toHaveValue('Existing name')
    expect(first.getByLabelText('New name')).toHaveAccessibleDescription(message)
    expect(second.queryByRole('alert')).not.toBeInTheDocument()
    expect(second.getByText('Second search')).toBeInTheDocument()
  })

  it('clears a rename failure when the name is edited, then renames', async () => {
    const write: { answer: Answer } = { answer: () => jsonResponse({ detail: 'duplicate' }, 409) }
    const { first, writes } = await openRows(write)
    await submitRename(first, 'Second search')
    await first.findByRole('alert')

    fireEvent.change(first.getByLabelText('New name'), { target: { value: 'Third search' } })
    expect(first.queryByRole('alert')).not.toBeInTheDocument()

    write.answer = () => jsonResponse({ ...ROWS[0], name: 'Third search' })
    await userEvent.click(first.getByRole('button', { name: 'Save' }))
    expect(await first.findByText('Third search')).toBeInTheDocument()
    expect(first.queryByRole('alert')).not.toBeInTheDocument()
    expect(writes().map((call) => JSON.parse(call.body!).name)).toEqual(['Second search', 'Third search'])
  })

  it('clears a rename failure on cancel and does not bring it back on reopening', async () => {
    const { first } = await openRows({ answer: () => jsonResponse({ detail: 'duplicate' }, 409) })
    await submitRename(first, 'Second search')
    await first.findByRole('alert')

    await userEvent.click(first.getByRole('button', { name: 'Cancel' }))
    expect(first.queryByRole('alert')).not.toBeInTheDocument()
    expect(first.getByText('Cheap frigates')).toBeInTheDocument()

    await userEvent.click(first.getByRole('button', { name: 'Rename' }))
    expect(first.queryByRole('alert')).not.toBeInTheDocument()
    expect(first.getByLabelText('New name')).toHaveValue('Cheap frigates')
  })

  it.each([
    { label: 'a server failure', answer: () => jsonResponse({ detail: 'boom' }, 500), message: 'Could not delete this search. Try again.' },
    { label: 'a network failure', answer: () => { throw new TypeError('Failed to fetch') }, message: 'Could not delete this search. Try again.' },
    { label: 'a row that is gone', answer: () => jsonResponse({ detail: 'not found' }, 404), message: GONE },
  ])('explains $label on the row that was not deleted', async ({ answer, message }) => {
    const { first, second } = await openRows({ answer })

    await confirmDelete(first)

    expect((await first.findByRole('alert')).textContent).toBe(message)
    expect(first.getByText('Cheap frigates')).toBeInTheDocument()
    expect(second.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('clears a delete failure when a fresh attempt is armed, then deletes', async () => {
    const write: { answer: Answer } = { answer: () => jsonResponse({ detail: 'boom' }, 500) }
    const { first } = await openRows(write)
    await confirmDelete(first)
    await first.findByRole('alert')
    // Moving on from the confirmation leaves the plain Delete button behind.
    fireEvent.blur(first.getByRole('button', { name: 'Confirm delete?' }))
    expect(first.getByRole('alert')).toBeInTheDocument()

    await userEvent.click(first.getByRole('button', { name: 'Delete' }))
    expect(first.queryByRole('alert')).not.toBeInTheDocument()

    write.answer = () => new Response(null, { status: 204 })
    await userEvent.click(first.getByRole('button', { name: 'Confirm delete?' }))
    await waitFor(() => expect(screen.queryByText('Cheap frigates')).not.toBeInTheDocument())
    expect(screen.getByText('Second search')).toBeInTheDocument()
    expect(screen.queryByRole('alert')).not.toBeInTheDocument()
  })

  it('shows a delete failure that arrives after the confirmation has disarmed', async () => {
    let fail: (() => void) | undefined
    const { first, writes } = await openRows({
      answer: () => new Promise<Response>((resolve) => { fail = () => resolve(jsonResponse({ detail: 'boom' }, 500)) }),
    })
    await confirmDelete(first)
    await waitFor(() => expect(fail).toBeDefined())
    fireEvent.blur(first.getByRole('button', { name: 'Confirm delete?' }))

    // Re-arming mid-request must neither offer a second delete nor lose sight
    // of the first one.
    await userEvent.click(first.getByRole('button', { name: 'Delete' }))
    expect(first.getByRole('button', { name: 'Confirm delete?' })).toBeDisabled()
    fireEvent.blur(first.getByRole('button', { name: 'Confirm delete?' }))
    expect(first.getByRole('button', { name: 'Delete' })).toBeInTheDocument()

    fail!()
    expect(await first.findByRole('alert')).toHaveTextContent('Could not delete this search. Try again.')
    expect(first.getByRole('button', { name: 'Delete' })).toBeInTheDocument()
    expect(writes()).toHaveLength(1)
  })

  it('shows a delete failure that arrives while a rename failure is on the row', async () => {
    let failDelete: (() => void) | undefined
    const write: { answer: Answer } = {
      answer: () => new Promise<Response>((resolve) => { failDelete = () => resolve(jsonResponse({ detail: 'boom' }, 500)) }),
    }
    const { first } = await openRows(write)
    await confirmDelete(first)
    await waitFor(() => expect(failDelete).toBeDefined())
    write.answer = () => jsonResponse({ detail: 'duplicate' }, 409)
    await submitRename(first, 'Second search')
    expect(await first.findByRole('alert')).toHaveTextContent('A saved search with that name already exists.')

    failDelete!()
    await waitFor(() => expect(first.getByRole('alert')).toHaveTextContent('Could not delete this search. Try again.'))
    expect(first.getByRole('alert')).toHaveTextContent('A saved search with that name already exists.')
  })

  describe('a rename cancelled while its request is in flight', () => {
    /** Submits a rename that answers only when told to, then cancels it. */
    async function cancelRenameInFlight() {
      let settle: ((response: Response) => void) | undefined
      const write: { answer: Answer } = {
        answer: () => new Promise<Response>((resolve) => { settle = resolve }),
      }
      const page = await openRows(write)
      await submitRename(page.first, 'Second search')
      await waitFor(() => expect(settle).toBeDefined())
      await userEvent.click(page.first.getByRole('button', { name: 'Cancel' }))
      return { ...page, write, settleRename: (response: Response) => settle!(response) }
    }

    it('leaves a reopened form open when the rename succeeds', async () => {
      const { first, settleRename } = await cancelRenameInFlight()
      await userEvent.click(first.getByRole('button', { name: 'Rename' }))
      fireEvent.change(first.getByLabelText('New name'), { target: { value: 'Third search' } })
      // One rename at a time, so the later name cannot be overtaken by the earlier.
      expect(first.getByRole('button', { name: 'Save' })).toBeDisabled()

      settleRename(jsonResponse({ ...ROWS[0], name: 'Second search' }))

      await waitFor(() => expect(first.getByRole('button', { name: 'Save' })).toBeEnabled())
      expect(first.getByLabelText('New name')).toHaveValue('Third search')
    })

    it('opens on the stored name after the rename succeeds', async () => {
      const { first, settleRename } = await cancelRenameInFlight()
      settleRename(jsonResponse({ ...ROWS[0], name: 'Second search' }))
      // The list then reports the name that was submitted.
      await waitFor(() => expect(screen.getAllByText('Second search')).toHaveLength(2))

      await userEvent.click(first.getByRole('button', { name: 'Rename' }))
      expect(first.getByLabelText('New name')).toHaveValue('Second search')
    })

    it('says nothing in a reopened form when the rename fails', async () => {
      const { first, settleRename } = await cancelRenameInFlight()
      await userEvent.click(first.getByRole('button', { name: 'Rename' }))

      settleRename(jsonResponse({ detail: 'duplicate' }, 409))

      await waitFor(() => expect(first.getByRole('button', { name: 'Save' })).toBeEnabled())
      expect(first.queryByRole('alert')).not.toBeInTheDocument()
    })

    it('does not hide a later delete failure', async () => {
      const { first, write, settleRename } = await cancelRenameInFlight()
      await userEvent.click(first.getByRole('button', { name: 'Delete' }))
      await act(async () => settleRename(jsonResponse({ detail: 'duplicate' }, 409)))

      write.answer = () => jsonResponse({ detail: 'boom' }, 500)
      await userEvent.click(first.getByRole('button', { name: 'Confirm delete?' }))

      await waitFor(() =>
        expect(first.getByRole('alert').textContent).toBe('Could not delete this search. Try again.'),
      )
    })

    it('leaves a rename submitted afterwards to close its own form', async () => {
      const { first, write, settleRename } = await cancelRenameInFlight()
      await act(async () => settleRename(jsonResponse({ detail: 'duplicate' }, 409)))

      write.answer = () => jsonResponse({ ...ROWS[0], name: 'Third search' })
      await submitRename(first, 'Third search')

      expect(await first.findByText('Third search')).toBeInTheDocument()
      expect(first.queryByLabelText('New name')).not.toBeInTheDocument()
    })
  })

  it('returns to the sign-in prompt when a rename finds the session expired', async () => {
    let signedIn = true
    stubFetch((url, call) => {
      if (/\/api\/v1\/me$/.test(url)) return signedIn ? jsonResponse(AUTHED) : jsonResponse({ detail: 'unauthenticated' }, 401)
      if (/\/me\/notifications\//.test(url)) return jsonResponse({ total: 0, page: 1, size: 1, items: [] })
      if (call.method === 'GET') return jsonResponse(SAVED)
      signedIn = false
      return jsonResponse({ detail: 'unauthenticated' }, 401)
    })
    renderApp('/saved-searches')
    await screen.findByText('Cheap frigates')
    await submitRename(within(screen.getByRole('listitem')), 'Renamed')
    expect(await screen.findByRole('heading', { name: /sign in to use saved searches/i })).toBeInTheDocument()
  })
})

describe('summarizeSearch', () => {
  it.each([
    { types: ['item_exchange'], expected: 'Types: item exchange' },
    { types: ['auction'], expected: 'Types: auction' },
    { types: ['courier'], expected: 'Types: courier' },
    { types: ['loan'], expected: 'Types: loan' },
    { types: ['unknown'], expected: 'Types: unknown' },
    { types: ['courier', 'auction'], expected: 'Types: courier, auction' },
  ] as const)('names the selected contract types $types', ({ types, expected }) => {
    expect(summarizeSearch({ ships_only: false, contract_type: [...types] })).toBe(
      `All contracts · ${expected} · sorted by date issued desc`,
    )
  })

  it.each([
    { stored: true, expected: 'All contracts · BPC only · sorted by date issued desc' },
    // Excluding copies still lists contracts holding no blueprint at all, so it
    // must not read as a search for originals.
    { stored: false, expected: 'All contracts · Excludes blueprint copies · sorted by date issued desc' },
    { stored: null, expected: 'All contracts · sorted by date issued desc' },
    { stored: undefined, expected: 'All contracts · sorted by date issued desc' },
  ])('reads a stored is_bpc of $stored', ({ stored, expected }) => {
    expect(summarizeSearch({ ships_only: false, is_bpc: stored })).toBe(expected)
  })

  it('claims no contract types when the stored list is empty or null', () => {
    expect(summarizeSearch({ contract_type: [] })).not.toContain('Types')
    expect(summarizeSearch({ contract_type: null })).not.toContain('Types')
  })

  it('names the taxonomy and blueprint criteria, so two such searches read differently', () => {
    // The line is what tells one saved search from another. Without these,
    // every blueprint search on the page reads "All contracts · sorted by …"
    // and the reader has to Apply each one to find out which is which.
    const summary = summarizeSearch({
      ships_only: false,
      category_id: [9],
      group_id: [105, 106],
      min_runs: 1,
      max_runs: 20,
      min_me: 5,
      min_te: 10,
      max_te: 20,
      size: 50,
      sort_by: 'price',
      sort_direction: 'asc',
    })
    expect(summary).toContain('1 category')
    expect(summary).toContain('2 groups')
    expect(summary).toContain('Runs 1–20')
    // An open-ended bound reads as open-ended rather than silently dropping the
    // half that was set, exactly as the ISK range does.
    expect(summary).toContain('ME 5–∞')
    expect(summary).toContain('TE 10–20')
  })

  it('claims no blueprint criteria when none were stored', () => {
    expect(summarizeSearch({ ships_only: true })).not.toContain('ME')
    expect(summarizeSearch({ ships_only: true })).not.toContain('category')
  })

  it('defaults the sort fields when an older stored blob omits them', () => {
    // Older blobs may omit the server-defaulted sort_by/sort_direction; the summary must still render
    // (a `.replace()` on undefined would be a TS build error and a runtime crash).
    expect(summarizeSearch({})).toContain('sorted by date issued desc')
  })
})

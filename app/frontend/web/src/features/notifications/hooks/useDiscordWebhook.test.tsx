// ABOUTME: Discord webhook hook contracts — wire calls, cache updates, and that the pasted URL never enters a TanStack cache.
// ABOUTME: Failures carry the backend's message and refresh the status, because a failed test can disable the webhook.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { jsonResponse } from '../../../test/http'
import {
  useDiscordWebhook,
  useRemoveDiscordWebhook,
  useSaveDiscordWebhook,
  useTestDiscordWebhook,
} from './useDiscordWebhook'

const AUTHED = { character_id: 91000001, character_name: 'Sesta Hound' }
const KEY = ['notifications', 'discordWebhook', AUTHED.character_id]
const SECRET_URL = 'https://discord.com/api/webhooks/123456789012345344/not-a-real-token-not-a-real-token-1234'
const NOT_CONFIGURED = { available: true, state: 'not_configured', failing: false, id_hint: null, disabled_reason: null, last_delivered_at: null, created_at: null }
const ACTIVE = { ...NOT_CONFIGURED, state: 'active', id_hint: '5344', created_at: '2026-01-01T00:00:00Z' }

interface Call { url: string; method: string; body: string }
type Answer = (call: Call) => Response | Promise<Response>

/** Answers /me as signed in; everything else goes to `answer`, and only that is captured. */
function stubWebhook(answer: Answer): Call[] {
  const calls: Call[] = []
  vi.stubGlobal('fetch', async (input: Request) => {
    if (/\/api\/v1\/me$/.test(input.url)) return jsonResponse(AUTHED)
    const call = { url: input.url, method: input.method, body: await input.clone().text() }
    calls.push(call)
    return answer(call)
  })
  return calls
}

/** Everything TanStack Query holds, as text: query keys and state, mutation variables, data and errors. */
function cachedText(client: QueryClient): string {
  const queries = client.getQueryCache().getAll().map((q) => [q.queryKey, q.state])
  const mutations = client.getMutationCache().getAll().map((m) => [m.options.mutationKey, m.state, String(m.state.error)])
  return JSON.stringify([queries, mutations])
}

function setup<T>(hook: () => T) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const invalidate = vi.spyOn(client, 'invalidateQueries')
  const wrapper = ({ children }: { children: React.ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  return { client, invalidate, ...renderHook(() => ({ status: useDiscordWebhook(), action: hook() }), { wrapper }) }
}

afterEach(() => vi.unstubAllGlobals())

describe('useDiscordWebhook', () => {
  it('GETs the status and caches it under the character id', async () => {
    const calls = stubWebhook(() => jsonResponse(ACTIVE))
    const { client, result } = setup(() => null)
    await waitFor(() => expect(result.current.status.data).toEqual(ACTIVE))
    expect(calls[0].url).toMatch(/\/api\/v1\/me\/discord-webhook$/)
    expect(client.getQueryData(KEY)).toEqual(ACTIVE)
  })

  it('does not fetch while anonymous', async () => {
    const urls: string[] = []
    vi.stubGlobal('fetch', async (input: Request) => {
      urls.push(input.url)
      return jsonResponse({ detail: 'unauth' }, 401)
    })
    const { client, result } = setup(() => null)
    await waitFor(() => expect(client.getQueryData(['auth', 'me'])).toBeNull())
    expect(result.current.status.fetchStatus).toBe('idle')
    expect(urls.some((url) => /discord-webhook/.test(url))).toBe(false)
  })
})

describe('useSaveDiscordWebhook', () => {
  it('PUTs the URL and caches the returned status without another GET', async () => {
    const calls = stubWebhook((call) => jsonResponse(call.method === 'PUT' ? ACTIVE : NOT_CONFIGURED))
    const { result } = setup(useSaveDiscordWebhook)
    await waitFor(() => expect(result.current.status.data).toEqual(NOT_CONFIGURED))
    act(() => result.current.action.mutate(() => SECRET_URL))
    await waitFor(() => expect(result.current.status.data).toEqual(ACTIVE))
    expect(calls.map((c) => c.method)).toEqual(['GET', 'PUT'])
    expect(JSON.parse(calls[1].body)).toEqual({ url: SECRET_URL })
    expect(calls[1].url).toMatch(/\/api\/v1\/me\/discord-webhook$/)
  })

  it('keeps the URL out of both caches while saving, after success and after failure', async () => {
    let answerPut: (response: Response) => void = () => {}
    stubWebhook((call) => (call.method === 'PUT' ? new Promise((resolve) => { answerPut = resolve }) : jsonResponse(NOT_CONFIGURED)))
    const { client, result } = setup(useSaveDiscordWebhook)
    await waitFor(() => expect(result.current.status.data).toBeDefined())

    act(() => result.current.action.mutate(() => SECRET_URL))
    await waitFor(() => expect(result.current.action.isPending).toBe(true))
    expect(client.getMutationCache().getAll()).toHaveLength(1)
    expect(cachedText(client)).not.toContain('not-a-real-token')

    await act(async () => answerPut(jsonResponse({ detail: 'Discord refused the test message. Nothing was saved.' }, 400)))
    await waitFor(() => expect(result.current.action.isError).toBe(true))
    expect(cachedText(client)).not.toContain('not-a-real-token')

    act(() => result.current.action.mutate(() => SECRET_URL))
    await waitFor(() => expect(result.current.action.isPending).toBe(true))
    await act(async () => answerPut(jsonResponse(ACTIVE)))
    await waitFor(() => expect(result.current.action.isSuccess).toBe(true))
    expect(cachedText(client)).not.toContain('not-a-real-token')
  })

  it('is not overwritten by a status request that was already on its way', async () => {
    let answerRefetch: (response: Response) => void = () => {}
    let gets = 0
    stubWebhook((call) => {
      if (call.method === 'PUT') return jsonResponse(ACTIVE)
      gets += 1
      return gets === 1 ? jsonResponse(NOT_CONFIGURED) : new Promise((resolve) => { answerRefetch = resolve })
    })
    const { client, result } = setup(useSaveDiscordWebhook)
    await waitFor(() => expect(result.current.status.data).toEqual(NOT_CONFIGURED))
    let refetch: Promise<unknown> = Promise.resolve()
    act(() => { refetch = result.current.status.refetch() })
    await waitFor(() => expect(gets).toBe(2))

    act(() => result.current.action.mutate(() => SECRET_URL))
    await waitFor(() => expect(result.current.action.isSuccess).toBe(true))
    // Settles when the late answer has been handled or, once cancelled, straight away.
    await act(async () => {
      answerRefetch(jsonResponse(NOT_CONFIGURED))
      await refetch
    })
    expect(client.getQueryData(KEY)).toEqual(ACTIVE)
  })

  it('surfaces the backend message', async () => {
    stubWebhook((call) => (call.method === 'PUT' ? jsonResponse({ detail: "That isn't a Discord webhook URL." }, 400) : jsonResponse(NOT_CONFIGURED)))
    const { result } = setup(useSaveDiscordWebhook)
    act(() => result.current.action.mutate(() => 'nonsense'))
    await waitFor(() => expect(result.current.action.error).toMatchObject({ status: 400, detail: "That isn't a Discord webhook URL." }))
  })

  it('collapses the session on a 401', async () => {
    stubWebhook((call) => (call.method === 'PUT' ? jsonResponse({ detail: 'Not authenticated' }, 401) : jsonResponse(NOT_CONFIGURED)))
    const { invalidate, result } = setup(useSaveDiscordWebhook)
    act(() => result.current.action.mutate(() => SECRET_URL))
    await waitFor(() => expect(result.current.action.isError).toBe(true))
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['auth', 'me'] })
  })
})

describe('useTestDiscordWebhook', () => {
  it('POSTs to /test and caches the returned status', async () => {
    const calls = stubWebhook((call) => jsonResponse(call.method === 'POST' ? ACTIVE : { ...ACTIVE, state: 'disabled', disabled_reason: 'gone' }))
    const { result } = setup(useTestDiscordWebhook)
    await waitFor(() => expect(result.current.status.data?.state).toBe('disabled'))
    act(() => result.current.action.mutate())
    await waitFor(() => expect(result.current.status.data).toEqual(ACTIVE))
    expect(calls.map((c) => c.method)).toEqual(['GET', 'POST'])
    expect(calls[1].url).toMatch(/\/api\/v1\/me\/discord-webhook\/test$/)
  })

  it('reloads the status after a failure, which may have disabled the webhook', async () => {
    let disabled = false
    stubWebhook((call) => {
      if (call.method === 'POST') {
        disabled = true
        return jsonResponse({ detail: "Discord doesn't recognise this webhook." }, 400)
      }
      return jsonResponse(disabled ? { ...ACTIVE, state: 'disabled', disabled_reason: 'gone' } : ACTIVE)
    })
    const { result } = setup(useTestDiscordWebhook)
    await waitFor(() => expect(result.current.status.data?.state).toBe('active'))
    act(() => result.current.action.mutate())
    await waitFor(() => expect(result.current.status.data?.state).toBe('disabled'))
    expect(result.current.action.isError).toBe(true)
  })
})

describe('useRemoveDiscordWebhook', () => {
  it('DELETEs and caches the unconfigured state, keeping the feature flag as it was', async () => {
    const calls = stubWebhook((call) => (call.method === 'DELETE' ? new Response(null, { status: 204 }) : jsonResponse({ ...ACTIVE, available: false })))
    const { result } = setup(useRemoveDiscordWebhook)
    await waitFor(() => expect(result.current.status.data?.state).toBe('active'))
    act(() => result.current.action.mutate())
    await waitFor(() => expect(result.current.status.data).toEqual({ available: false, state: 'not_configured', failing: false }))
    expect(calls.map((c) => c.method)).toEqual(['GET', 'DELETE'])
    expect(calls[1].url).toMatch(/\/api\/v1\/me\/discord-webhook$/)
  })
})

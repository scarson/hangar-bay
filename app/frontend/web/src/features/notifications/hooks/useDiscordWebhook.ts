// ABOUTME: TanStack Query hooks for a user's Discord webhook — status, save, test and remove.
// ABOUTME: The pasted URL is a credential, so it is read at send time and never held in the query or mutation cache.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, extractDetail, raiseApiError, type DiscordWebhookStatus } from '../../../lib/api/client'
import { useCurrentUser } from '../../auth/hooks/useCurrentUser'

const NOT_AVAILABLE: DiscordWebhookStatus = { available: false, state: 'not_configured', failing: false }

function webhookKey(characterId: number | undefined) {
  return ['notifications', 'discordWebhook', characterId]
}

export function useDiscordWebhook() {
  const queryClient = useQueryClient()
  const { data: user } = useCurrentUser()
  return useQuery<DiscordWebhookStatus>({
    queryKey: webhookKey(user?.character_id),
    enabled: !!user,
    queryFn: async () => {
      const { data, error, response } = await api.GET('/me/discord-webhook')
      // The route always exists where the feature does, so this is a backend without it, as after a
      // rollback.
      if (response.status === 404) return NOT_AVAILABLE
      if (data === undefined) raiseApiError(queryClient, response.status, extractDetail(error))
      return data
    },
  })
}

function useWebhookCache() {
  const queryClient = useQueryClient()
  const { data: user } = useCurrentUser()
  const currentKey = webhookKey(user?.character_id)
  return {
    /** For `onMutate`. A running mutation picks up the callbacks of later renders, so without this a
     * late answer would be filed under whoever is signed in by then. */
    rememberKey: () => currentKey,
    /** Cancels a status request already on its way first: its answer predates this change. */
    write: async (key: typeof currentKey, update: (current?: DiscordWebhookStatus) => DiscordWebhookStatus | undefined) => {
      await queryClient.cancelQueries({ queryKey: key, exact: true })
      queryClient.setQueryData<DiscordWebhookStatus>(key, update)
    },
    reload: (key: typeof currentKey | undefined) => {
      void queryClient.invalidateQueries({ queryKey: key ?? currentKey, exact: true })
    },
  }
}

export function useSaveDiscordWebhook() {
  const queryClient = useQueryClient()
  const cache = useWebhookCache()
  return useMutation({
    // Mutation variables stay in the mutation cache for as long as a component observes them, so
    // the variable is a way to read the URL, not the URL.
    mutationFn: async (readUrl: () => string) => {
      const { data, error, response } = await api.PUT('/me/discord-webhook', { body: { url: readUrl() } })
      if (data === undefined) raiseApiError(queryClient, response.status, extractDetail(error))
      return data
    },
    onMutate: cache.rememberKey,
    onSuccess: (saved, _readUrl, key) => cache.write(key, () => saved),
    onError: (_error, _variables, key) => cache.reload(key),
  })
}

/** Also re-enables a disabled webhook. A failure can disable an active one. */
export function useTestDiscordWebhook() {
  const queryClient = useQueryClient()
  const cache = useWebhookCache()
  return useMutation({
    mutationFn: async () => {
      const { data, error, response } = await api.POST('/me/discord-webhook/test')
      if (data === undefined) raiseApiError(queryClient, response.status, extractDetail(error))
      return data
    },
    onMutate: cache.rememberKey,
    onSuccess: (tested, _nothing, key) => cache.write(key, () => tested),
    onError: (_error, _variables, key) => cache.reload(key),
  })
}

export function useRemoveDiscordWebhook() {
  const queryClient = useQueryClient()
  const cache = useWebhookCache()
  return useMutation({
    mutationFn: async () => {
      const { error, response } = await api.DELETE('/me/discord-webhook')
      if (!response.ok) raiseApiError(queryClient, response.status, extractDetail(error))
    },
    onMutate: cache.rememberKey,
    onSuccess: (_removed, _nothing, key) =>
      cache.write(key, (current) => current && { available: current.available, state: 'not_configured', failing: false }),
    onError: (_error, _variables, key) => cache.reload(key),
  })
}

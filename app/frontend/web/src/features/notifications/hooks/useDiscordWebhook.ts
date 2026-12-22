// ABOUTME: TanStack Query hooks for a user's Discord webhook — status, save, test and remove.
// ABOUTME: The pasted URL is a credential, so it is read at send time and never held in the query or mutation cache.
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { api, extractDetail, raiseApiError, type DiscordWebhookStatus } from '../../../lib/api/client'
import { useCurrentUser } from '../../auth/hooks/useCurrentUser'

const WEBHOOK_KEY = ['notifications', 'discordWebhook']

export function useDiscordWebhook() {
  const queryClient = useQueryClient()
  const { data: user } = useCurrentUser()
  return useQuery<DiscordWebhookStatus>({
    queryKey: [...WEBHOOK_KEY, user?.character_id],
    enabled: !!user,
    queryFn: async () => {
      const { data, error, response } = await api.GET('/me/discord-webhook')
      if (data === undefined) raiseApiError(queryClient, response.status, extractDetail(error))
      return data
    },
  })
}

function useWebhookCache() {
  const queryClient = useQueryClient()
  const { data: user } = useCurrentUser()
  return {
    /** Cancels a status request already on its way first: its answer predates this change. */
    write: async (update: (current?: DiscordWebhookStatus) => DiscordWebhookStatus | undefined) => {
      await queryClient.cancelQueries({ queryKey: WEBHOOK_KEY })
      queryClient.setQueryData<DiscordWebhookStatus>([...WEBHOOK_KEY, user?.character_id], update)
    },
    reload: () => {
      void queryClient.invalidateQueries({ queryKey: WEBHOOK_KEY })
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
    onSuccess: (saved) => cache.write(() => saved),
    onError: cache.reload,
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
    onSuccess: (tested) => cache.write(() => tested),
    onError: cache.reload,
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
    onSuccess: () =>
      cache.write((current) => current && { available: current.available, state: 'not_configured', failing: false }),
    onError: cache.reload,
  })
}

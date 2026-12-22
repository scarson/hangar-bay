// ABOUTME: Settings card for delivering watchlist alerts to Discord — connect, test, replace, re-enable and remove a webhook.
// ABOUTME: Renders nothing while the feature is off, unless a webhook is saved. The pasted URL lives only in the uncontrolled field.
import { useEffect, useRef, useState, type FormEvent, type ReactNode, type RefObject } from 'react'
import { Button } from '../../../components/Button'
import { Input } from '../../../components/Input'
import { ApiError, type DiscordWebhookStatus } from '../../../lib/api/client'
import { timeAgo } from '../../../lib/timeAgo'
import {
  useDiscordWebhook,
  useRemoveDiscordWebhook,
  useSaveDiscordWebhook,
  useTestDiscordWebhook,
} from '../hooks/useDiscordWebhook'
import { useNotificationSettings } from '../hooks/useNotifications'

const DISABLED_EXPLANATIONS = {
  gone: 'Discord says this webhook no longer exists, so delivery is off. If you deleted it, replace it with a new one.',
  unauthorized: 'Discord no longer accepts this webhook, so delivery is off. Copy its URL from Discord again and replace it.',
  rejected: 'Discord refused several messages in a row, so delivery is off.',
}

/** The backend's messages are written for users and never repeat the URL. */
function failureMessage(error: unknown, fallback: string): string | undefined {
  if (!error) return undefined
  return (error instanceof ApiError && error.detail) || fallback
}

export function DiscordWebhookCard({ announce }: { announce: (message: string) => void }) {
  const { data: status, isError } = useDiscordWebhook()
  const { data: settings } = useNotificationSettings()
  const save = useSaveDiscordWebhook()
  const test = useTestDiscordWebhook()
  const remove = useRemoveDiscordWebhook()
  const [replacing, setReplacing] = useState(false)
  // Shown only while the state it reports still holds: a later refetch can find the webhook disabled.
  const [notice, setNotice] = useState<{ text: string; state: DiscordWebhookStatus['state'] }>()

  const card = useRef<HTMLElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const urlField = useRef<HTMLInputElement>(null)
  const testButton = useRef<HTMLButtonElement>(null)
  const replaceButton = useRef<HTMLButtonElement>(null)

  const busy = save.isPending || test.isPending || remove.isPending

  // Buttons lose focus when they are disabled or replaced, so each action names where focus goes
  // next. It moves once that element is on screen and enabled, and only if the user has not moved
  // on to another part of the page meanwhile.
  const focusNext = useRef<RefObject<HTMLElement | null> | null>(null)
  useEffect(() => {
    if (busy || !focusNext.current) return
    const target = focusNext.current.current
    focusNext.current = null
    const active = document.activeElement
    if (active === document.body || card.current?.contains(active)) target?.focus()
  })

  if (!status) {
    return isError ? (
      <div role="alert" className="mt-2 rounded-md border border-danger/40 bg-danger-wash px-4 py-3 text-sm text-ink">
        Couldn’t load your Discord settings. Reload the page to try again.
      </div>
    ) : null
  }

  const begin = (announcement: string) => {
    save.reset()
    test.reset()
    remove.reset()
    setNotice(undefined)
    announce(announcement)
  }
  const succeed = (text: string, state: DiscordWebhookStatus['state']) => {
    setNotice({ text, state })
    announce(text)
  }

  const submitUrl = () => {
    begin('Sending a test message…')
    save.mutate(() => urlField.current?.value ?? '', {
      onSuccess: () => {
        setReplacing(false)
        focusNext.current = heading
        succeed('Discord is connected. Check your channel for the test message.', 'active')
      },
      onError: () => {
        announce('')
        focusNext.current = urlField
      },
    })
  }

  const sendTest = () => {
    const reenabling = status.state === 'disabled'
    begin('Sending a test message…')
    focusNext.current = testButton
    test.mutate(undefined, {
      onSuccess: () =>
        succeed(
          reenabling
            ? 'Discord delivery is back on. Check your channel for the test message.'
            : 'Test message sent. Check your channel.',
          'active',
        ),
      onError: () => announce(''),
    })
  }

  const removeWebhook = () => {
    begin('')
    remove.mutate(undefined, {
      onSuccess: () => {
        focusNext.current = heading
        succeed('Discord webhook removed.', 'not_configured')
      },
    })
  }

  const openReplacement = () => {
    begin('')
    setReplacing(true)
    focusNext.current = urlField
  }
  const cancelReplacement = () => {
    save.reset()
    setReplacing(false)
    focusNext.current = replaceButton
  }

  const configured = status.state !== 'not_configured'
  const askingForUrl = status.available && (!configured || replacing)
  const saveFailure = failureMessage(save.error, 'Couldn’t save the webhook. Try again.')
  const failure =
    failureMessage(test.error, 'Couldn’t send the test message. Try again.') ??
    failureMessage(remove.error, 'Couldn’t remove the webhook. Try again.') ??
    (askingForUrl ? undefined : saveFailure)

  const currentNotice = notice?.state === status.state ? notice.text : undefined

  if (!status.available && !configured && !currentNotice && !failure) return null

  return (
    <section ref={card} aria-labelledby="discord-heading" className="mt-2 flex flex-col gap-2 rounded-md border border-line bg-surface px-4 py-3">
      <h2 ref={heading} id="discord-heading" tabIndex={-1} className="self-start text-sm font-medium text-ink">
        Discord
      </h2>

      {configured ? <WebhookSummary status={status} /> : null}
      {status.available && settings?.watchlist_alerts_enabled === false ? (
        <Line>Nothing is sent to Discord while watchlist alerts are off.</Line>
      ) : null}

      {askingForUrl ? (
        <WebhookUrlForm
          fieldRef={urlField}
          busy={busy}
          failure={saveFailure}
          // The other failures are about reaching Discord or our own limits, not about the URL.
          urlRefused={save.error instanceof ApiError && save.error.status === 400}
          onEdit={() => {
            if (save.isError) save.reset()
          }}
          onSubmit={submitUrl}
          onCancel={configured ? cancelReplacement : undefined}
        />
      ) : configured ? (
        <div className="flex flex-wrap gap-2">
          {status.available ? (
            <>
              <Button ref={testButton} onClick={sendTest} disabled={busy}>
                {test.isPending ? 'Sending test…' : status.state === 'disabled' ? 'Re-enable' : 'Send test'}
              </Button>
              <Button ref={replaceButton} onClick={openReplacement} disabled={busy}>Replace</Button>
            </>
          ) : null}
          <RemoveButton onConfirm={removeWebhook} disabled={busy} />
        </div>
      ) : null}

      {failure ? (
        <p role="alert" aria-live="polite" className="text-xs text-danger">{failure}</p>
      ) : currentNotice ? (
        <p className="text-xs text-ok">{currentNotice}</p>
      ) : null}
    </section>
  )
}

function Line({ children }: { children: ReactNode }) {
  return <p className="max-w-[65ch] text-sm text-ink-dim">{children}</p>
}

function WebhookSummary({ status }: { status: DiscordWebhookStatus }) {
  if (!status.available) {
    return <Line>Discord delivery is paused. New matches still appear on this page.</Line>
  }
  if (status.state === 'disabled') {
    return (
      <>
        <p className="text-sm text-ink">Not sending to webhook …{status.id_hint}</p>
        <Line>{status.disabled_reason ? DISABLED_EXPLANATIONS[status.disabled_reason] : 'Delivery is off.'}</Line>
        <Line>Re-enabling sends a test message. Matches found while delivery is off appear only on this page.</Line>
      </>
    )
  }
  return (
    <>
      <p className="text-sm text-ink">Sending to webhook …{status.id_hint}</p>
      <Line>{status.last_delivered_at ? `Last alert delivered ${timeAgo(status.last_delivered_at)}` : 'No alerts delivered yet'}</Line>
      {status.failing ? <p className="text-sm text-warn">Delivery is failing right now. We’ll keep trying.</p> : null}
    </>
  )
}

function WebhookUrlForm({
  fieldRef,
  busy,
  failure,
  urlRefused,
  onEdit,
  onSubmit,
  onCancel,
}: {
  fieldRef: RefObject<HTMLInputElement | null>
  busy: boolean
  failure: string | undefined
  urlRefused: boolean
  onEdit: () => void
  onSubmit: () => void
  onCancel?: () => void
}) {
  const [hasUrl, setHasUrl] = useState(false)
  const submit = (event: FormEvent) => {
    event.preventDefault()
    onSubmit()
  }
  return (
    <form onSubmit={submit} noValidate aria-label="Connect a Discord webhook" className="flex flex-col gap-1">
      <label htmlFor="discord-webhook-url" className="text-label">Discord webhook URL</label>
      <div className="flex flex-wrap items-center gap-2">
        {/* Uncontrolled, because React mirrors a controlled value into the DOM's value attribute and
            holds it in component state. Unnamed, so no native submission can put it in the address
            bar. Masked because players stream their screens. */}
        <div className="min-w-[12rem] flex-1">
          <Input
            ref={fieldRef}
            id="discord-webhook-url"
            type="password"
            autoComplete="off"
            readOnly={busy}
            onChange={(event) => {
              setHasUrl(event.target.value.trim() !== '')
              onEdit()
            }}
            aria-invalid={urlRefused ? true : undefined}
            aria-describedby={failure ? 'discord-webhook-hint discord-webhook-error' : 'discord-webhook-hint'}
          />
        </div>
        <Button type="submit" variant="primary" disabled={busy || !hasUrl}>
          {busy ? 'Sending test…' : 'Save and send test'}
        </Button>
        {onCancel ? <Button type="button" onClick={onCancel} disabled={busy}>Cancel</Button> : null}
      </div>
      {failure ? (
        <p id="discord-webhook-error" role="alert" aria-live="polite" className="text-xs text-danger">{failure}</p>
      ) : null}
      <p id="discord-webhook-hint" className="max-w-[65ch] text-xs text-ink-dim">
        In Discord, open Edit Channel, then Integrations, then Webhooks. Create one and copy its URL.
      </p>
    </form>
  )
}

function RemoveButton({ onConfirm, disabled }: { onConfirm: () => void; disabled: boolean }) {
  const [confirming, setConfirming] = useState(false)

  // Auto-disarm after 5s so a stray first click can't leave the button armed indefinitely (blur also
  // disarms; this covers the focus-retained case).
  useEffect(() => {
    if (!confirming) return
    const timer = setTimeout(() => setConfirming(false), 5000)
    return () => clearTimeout(timer)
  }, [confirming])

  return confirming ? (
    <Button className="text-danger" disabled={disabled} onClick={onConfirm} onBlur={() => setConfirming(false)}>
      Confirm remove?
    </Button>
  ) : (
    <Button className="text-danger" disabled={disabled} onClick={() => setConfirming(true)}>Remove</Button>
  )
}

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

/** Whether the browser can mask a plain text field. */
function canMaskText(): boolean {
  return globalThis.CSS?.supports?.('-webkit-text-security', 'disc') ?? false
}

type Notice = { text: string; state: DiscordWebhookStatus['state']; success: boolean }

/** What to say about an answered save or test. The answer describes the webhook saved by then, which
 * another tab can have removed or replaced since this one last loaded it. */
function describeAnswer(answer: DiscordWebhookStatus, successText: string, tested?: DiscordWebhookStatus): Notice {
  const { state } = answer
  if (state === 'not_configured') {
    return { text: 'That webhook is no longer saved. Connect it again to get alerts on Discord.', state, success: false }
  }
  if (tested && answer.created_at !== tested.created_at) {
    return { text: 'The webhook was replaced in the meantime. Send another test to check the new one.', state, success: false }
  }
  if (state === 'disabled') {
    return { text: `Discord delivery is ${tested?.state === 'disabled' ? 'still' : 'now'} off.`, state, success: false }
  }
  return { text: successText, state, success: true }
}

export function DiscordWebhookCard({ announce }: { announce: (message: string) => void }) {
  const { data: status, isError } = useDiscordWebhook()
  const { data: settings } = useNotificationSettings()
  const save = useSaveDiscordWebhook()
  const test = useTestDiscordWebhook()
  const remove = useRemoveDiscordWebhook()
  const [replacing, setReplacing] = useState(false)
  // Shown only while the state it reports still holds: a later refetch can find the webhook disabled.
  const [notice, setNotice] = useState<Notice>()

  const card = useRef<HTMLElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const urlField = useRef<HTMLInputElement>(null)
  const testButton = useRef<HTMLButtonElement>(null)
  const replaceButton = useRef<HTMLButtonElement>(null)
  const removeButton = useRef<HTMLButtonElement>(null)

  const busy = save.isPending || test.isPending || remove.isPending

  // Buttons lose focus when they are disabled or replaced, so each action names where focus goes
  // next. It moves once the action has finished, and only if the user has not moved on to another
  // part of the page meanwhile.
  const focusNext = useRef<RefObject<HTMLElement | null> | null>(null)
  // The element in the card that has focus. A status reload can take it off the page.
  const focused = useRef<Element | null>(null)
  useEffect(() => {
    const active = document.activeElement
    if (!busy && focusNext.current) {
      const target = focusNext.current.current ?? heading.current
      focusNext.current = null
      if (active === document.body || card.current?.contains(active)) target?.focus()
    } else if (focused.current && !focused.current.isConnected) {
      focused.current = null
      if (active === document.body) heading.current?.focus()
    }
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
  const report = (outcome: Notice) => {
    setNotice(outcome)
    announce(outcome.text)
  }

  const submitUrl = () => {
    begin('Sending a test message…')
    save.mutate(() => urlField.current?.value ?? '', {
      onSuccess: (saved) => {
        setReplacing(false)
        focusNext.current = heading
        report(describeAnswer(saved, 'Discord is connected. Check your channel for the test message.'))
      },
      onError: () => {
        announce('')
        focusNext.current = urlField
      },
    })
  }

  const sendTest = () => {
    const successText =
      status.state === 'disabled'
        ? 'Discord delivery is back on. Check your channel for the test message.'
        : 'Test message sent. Check your channel.'
    begin('Sending a test message…')
    focusNext.current = testButton
    test.mutate(undefined, {
      onSuccess: (answer) => report(describeAnswer(answer, successText, status)),
      onError: () => announce(''),
    })
  }

  const removeWebhook = () => {
    begin('')
    focusNext.current = removeButton
    remove.mutate(undefined, {
      onSuccess: () => {
        focusNext.current = heading
        report({ text: 'Discord webhook removed.', state: 'not_configured', success: true })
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

  const currentNotice = notice?.state === status.state && !status.failing ? notice : undefined

  if (!status.available && !configured && !currentNotice && !failure) return null

  return (
    <section
      ref={card}
      aria-labelledby="discord-heading"
      onFocus={(event) => { focused.current = event.target }}
      onBlur={() => { focused.current = null }}
      className="mt-2 flex flex-col gap-2 rounded-md border border-line bg-surface px-4 py-3"
    >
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
          <RemoveButton buttonRef={removeButton} onConfirm={removeWebhook} disabled={busy} />
        </div>
      ) : null}

      {failure ? (
        <p role="alert" aria-live="polite" className="text-xs text-danger">{failure}</p>
      ) : currentNotice ? (
        <p className={`text-xs ${currentNotice.success ? 'text-ok' : 'text-ink-dim'}`}>{currentNotice.text}</p>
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
      <label htmlFor="discord-webhook-url" className="text-label">Webhook URL</label>
      <div className="flex flex-wrap items-center gap-2">
        {/* Uncontrolled, because React mirrors a controlled value into the DOM's value attribute and
            holds it in component state. Unnamed, so no native submission can put it in the address
            bar. Masked because players stream their screens, and by styling where the browser can:
            browsers offer to save what a password field holds. Autocomplete is off so that browsers
            leave a text field's value out of the sessions they save to disk. */}
        <div className="min-w-[12rem] flex-1">
          <Input
            ref={fieldRef}
            id="discord-webhook-url"
            type={canMaskText() ? 'text' : 'password'}
            className="[-webkit-text-security:disc]"
            autoComplete="off"
            autoCorrect="off"
            autoCapitalize="none"
            spellCheck={false}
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
      <p id="discord-webhook-hint" className="text-xs text-ink-dim">
        In Discord, open Edit Channel, then Integrations, then Webhooks. Create one and copy its URL.
      </p>
    </form>
  )
}

function RemoveButton({
  buttonRef,
  onConfirm,
  disabled,
}: {
  buttonRef: RefObject<HTMLButtonElement | null>
  onConfirm: () => void
  disabled: boolean
}) {
  const [confirming, setConfirming] = useState(false)

  // Auto-disarm after 5s so a stray first click can't leave the button armed indefinitely (blur also
  // disarms; this covers the focus-retained case).
  useEffect(() => {
    if (!confirming) return
    const timer = setTimeout(() => setConfirming(false), 5000)
    return () => clearTimeout(timer)
  }, [confirming])

  return confirming ? (
    <Button ref={buttonRef} className="text-danger" disabled={disabled} onClick={onConfirm} onBlur={() => setConfirming(false)}>
      Confirm remove?
    </Button>
  ) : (
    <Button ref={buttonRef} className="text-danger" disabled={disabled} onClick={() => setConfirming(true)}>Remove</Button>
  )
}

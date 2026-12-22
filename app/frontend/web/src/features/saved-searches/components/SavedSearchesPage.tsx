// ABOUTME: F005 saved-searches manage page — auth-gated list with per-row Apply (navigate to /contracts), inline Rename, and two-step Delete.
// ABOUTME: summarizeSearch renders a human-readable criteria line from the stored SavedSearchParameters blob.
import { useEffect, useRef, useState } from 'react'
import { useNavigate } from '@tanstack/react-router'
import { Button } from '../../../components/Button'
import { Input } from '../../../components/Input'
import { ApiError, type SavedSearch } from '../../../lib/api/client'
import type { components } from '../../../lib/api/schema'
import { useDocumentTitle } from '../../../lib/useDocumentTitle'
import { useFocusAfterFailure } from '../../../lib/useFocusAfterFailure'
import { RequireSignIn } from '../../auth/components/RequireSignIn'
import { useCurrentUser } from '../../auth/hooks/useCurrentUser'
import { parseContractSearch } from '../../contracts/filters'
import { formatIsk } from '../../contracts/format'
import { useDeleteSavedSearch, useRenameSavedSearch, useSavedSearches } from '../hooks/useSavedSearches'

type SavedSearchParameters = components['schemas']['SavedSearchParameters']

export function summarizeSearch(p: Partial<SavedSearchParameters>): string {
  const parts: string[] = []
  if (p.search) parts.push(`“${p.search}”`)
  parts.push(p.ships_only ? 'Ships only' : 'All contracts')
  if (p.contract_type?.length) {
    parts.push(`Types: ${p.contract_type.map((type) => type.replaceAll('_', ' ')).join(', ')}`)
  }
  // Excluding copies is not a search for originals: contracts holding no
  // blueprint at all satisfy it too.
  if (p.is_bpc === true) parts.push('BPC only')
  else if (p.is_bpc === false) parts.push('Excludes blueprint copies')
  if (p.min_price != null || p.max_price != null) {
    const lo = p.min_price != null ? formatIsk(p.min_price) : '0'
    const hi = p.max_price != null ? formatIsk(p.max_price) : '∞'
    parts.push(`${lo}–${hi} ISK`)
  }
  if (p.region_ids && p.region_ids.length > 0) {
    parts.push(`${p.region_ids.length} region${p.region_ids.length === 1 ? '' : 's'}`)
  }
  // Counted, not named: the taxonomy names live behind GET /contracts/taxonomy
  // and this page does not query it — the same treatment the region ids get,
  // one line up, for the same reason.
  if (p.category_id && p.category_id.length > 0) {
    parts.push(`${p.category_id.length} categor${p.category_id.length === 1 ? 'y' : 'ies'}`)
  }
  if (p.group_id && p.group_id.length > 0) {
    parts.push(`${p.group_id.length} group${p.group_id.length === 1 ? '' : 's'}`)
  }
  // The three blueprint windows. Without them every blueprint search on the
  // page reads identically and the only way to tell two apart is to apply both.
  for (const [label, lo, hi] of [
    ['Runs', p.min_runs, p.max_runs],
    ['ME', p.min_me, p.max_me],
    ['TE', p.min_te, p.max_te],
  ] as const) {
    if (lo != null || hi != null) parts.push(`${label} ${lo ?? 0}–${hi ?? '∞'}`)
  }
  // The parameter is Partial: a stored blob from an older schema version may omit any field,
  // including the server-defaulted sort_by/sort_direction. Default before use — a `.replace()` on
  // undefined would crash at runtime (and would be a TS18048 error were these non-optional here).
  parts.push(`sorted by ${(p.sort_by ?? 'date_issued').replace(/_/g, ' ')} ${p.sort_direction ?? 'desc'}`)
  return parts.join(' · ')
}

export function SavedSearchesPage() {
  useDocumentTitle('Saved Searches')
  const { data: user, isPending } = useCurrentUser()

  if (isPending) {
    return (
      <div role="status" aria-label="Loading account" className="mx-auto max-w-3xl">
        <span className="skeleton block h-7 w-48" />
        <span className="sr-only">Loading…</span>
      </div>
    )
  }
  if (!user) return <RequireSignIn feature="saved searches" />
  return <SavedSearchesList />
}

function SavedSearchesList() {
  const { data, isPending, isError } = useSavedSearches()
  return (
    <div className="mx-auto max-w-3xl">
      {/* Always-mounted polite region so mutation outcomes reach assistive tech (WCAG 4.1.3). */}
      <p className="sr-only" role="status" aria-live="polite" />
      <h1 className="text-h1 mb-4 font-semibold">Saved Searches</h1>
      {isPending ? (
        <div role="status" aria-label="Loading saved searches">
          <span className="skeleton block h-16 w-full" />
          <span className="sr-only">Loading saved searches…</span>
        </div>
      ) : isError ? (
        <div role="alert" className="rounded-md border border-danger/40 bg-danger-wash px-4 py-4 text-sm text-ink">
          Couldn’t load your saved searches. Reload the page to try again.
        </div>
      ) : data.length === 0 ? (
        <div className="rounded-md border border-line bg-surface px-5 py-8">
          <h2 className="text-base font-medium text-ink">No saved searches yet</h2>
          <p className="mt-1 max-w-[52ch] text-sm text-ink-dim">
            On the contracts page, set up a filter you like and choose “Save search” to keep it here.
          </p>
        </div>
      ) : (
        <ul className="flex flex-col gap-2">
          {data.map((saved) => (
            <SavedSearchRow key={saved.id} saved={saved} />
          ))}
        </ul>
      )}
    </div>
  )
}

/** What to do about a failed rename or delete. Only failures that can pass unchanged are told to try again. */
function rowFailureMessage(action: 'rename' | 'delete', error: Error): string {
  if (error instanceof ApiError) {
    if (error.status === 404) return 'This saved search no longer exists. Reload the page to update the list.'
    if (action === 'rename' && error.status === 409) {
      return 'A saved search with that name already exists. Choose another name.'
    }
    if (action === 'rename' && error.status === 422) {
      return 'That name is not valid. Use a name of 100 characters or fewer.'
    }
  }
  return `Could not ${action} this search. Try again.`
}

function SavedSearchRow({ saved }: { saved: SavedSearch }) {
  const navigate = useNavigate()
  const rename = useRenameSavedSearch()
  const remove = useDeleteSavedSearch()
  const [renaming, setRenaming] = useState(false)
  const [name, setName] = useState(saved.name)
  const [confirmDelete, setConfirmDelete] = useState(false)
  const renameCancelled = useRef(false)
  const nameField = useRef<HTMLInputElement>(null)
  const deleteButton = useRef<HTMLButtonElement>(null)
  useFocusAfterFailure(nameField, rename.error)
  useFocusAfterFailure(deleteButton, remove.error)

  // Auto-disarm the two-step delete after 5s so a stray first click can't leave the row armed
  // indefinitely (blur also disarms; this covers the focus-retained case). Cleared on unmount/re-arm.
  useEffect(() => {
    if (!confirmDelete) return
    const timer = setTimeout(() => setConfirmDelete(false), 5000)
    return () => clearTimeout(timer)
  }, [confirmDelete])

  // Only a failure is cleared: resetting a request still in flight would drop
  // the pending state that keeps it from being sent twice, and its outcome.
  const clearFailures = () => {
    if (rename.isError) rename.reset()
    if (remove.isError) remove.reset()
  }
  const renameFailure = rename.error !== null ? rowFailureMessage('rename', rename.error) : null
  const deleteFailure = remove.error !== null ? rowFailureMessage('delete', remove.error) : null
  // Both can stand at once: a delete can fail while a failed rename is being
  // corrected. One message is enough when they say the same thing.
  const failures = [...new Set([renameFailure, deleteFailure])].filter((message) => message !== null)
  const failureId = `saved-search-failure-${saved.id}`

  const apply = () =>
    // parseContractSearch returns a ContractSearch (an interface — no implicit index signature), but
    // the cross-route navigate `search` slot wants { [k: string]: unknown }. Bridge through unknown
    // (the two types don't overlap enough for a direct assertion); the runtime value is identical.
    navigate({
      to: '/contracts',
      search: parseContractSearch(saved.search_parameters as Record<string, unknown>) as unknown as Record<string, unknown>,
    })

  const openRename = () => {
    clearFailures()
    setName(saved.name)
    setRenaming(true)
  }

  const editName = (event: React.ChangeEvent<HTMLInputElement>) => {
    clearFailures()
    setName(event.target.value)
  }

  const submitRename = (event: React.FormEvent) => {
    event.preventDefault()
    const trimmed = name.trim()
    if (trimmed.length === 0) return
    renameCancelled.current = false
    rename.mutate(
      { id: saved.id, name: trimmed },
      {
        onSuccess: () => {
          if (!renameCancelled.current) setRenaming(false)
        },
        onError: () => {
          if (renameCancelled.current) rename.reset()
        },
      },
    )
  }

  // A request already sent cannot be recalled, and stays pending so a second
  // rename cannot race it. Its answer is no longer the user's concern: by then
  // the form may be open again for another name, or the row on its way out.
  const cancelRename = () => {
    renameCancelled.current = true
    clearFailures()
    setRenaming(false)
  }

  return (
    <li className="flex flex-wrap items-center gap-3 rounded-md border border-line bg-surface px-4 py-3">
      {/* Below sm the text takes a line to itself and wraps: beside the actions
          there is room for only a letter or two. */}
      <div className="min-w-0 basis-full sm:flex-1">
        {renaming ? (
          <form onSubmit={submitRename} className="flex flex-wrap items-center gap-2" aria-label={`Rename ${saved.name}`}>
            <label htmlFor={`rename-${saved.id}`} className="sr-only">New name</label>
            {/* autoFocus is safe here: the field is revealed by the user's own Rename click, so moving
                focus into it follows the disclosure (WCAG-recommended) rather than the page-load
                disorientation jsx-a11y/no-autofocus guards against. */}
            {/* eslint-disable-next-line jsx-a11y/no-autofocus */}
            <Input ref={nameField} id={`rename-${saved.id}`} value={name} onChange={editName} aria-describedby={renameFailure !== null ? failureId : undefined} autoFocus />
            <Button type="submit" variant="primary" disabled={rename.isPending || name.trim().length === 0}>Save</Button>
            <Button type="button" onClick={cancelRename}>Cancel</Button>
          </form>
        ) : (
          <>
            <p className="font-medium break-words text-ink sm:truncate">{saved.name}</p>
            <p className="text-xs break-words text-ink-dim sm:truncate">{summarizeSearch(saved.search_parameters as SavedSearchParameters)}</p>
          </>
        )}
      </div>
      {!renaming ? (
        <div className="flex flex-wrap items-center gap-2 sm:shrink-0">
          <Button variant="primary" onClick={apply}>Apply</Button>
          <Button onClick={openRename}>Rename</Button>
          {confirmDelete ? (
            <Button
              ref={deleteButton}
              className="text-danger"
              disabled={remove.isPending}
              onClick={() => remove.mutate(saved.id)}
              onBlur={() => setConfirmDelete(false)}
            >
              Confirm delete?
            </Button>
          ) : (
            <Button ref={deleteButton} className="text-danger" onClick={() => { clearFailures(); setConfirmDelete(true) }}>Delete</Button>
          )}
        </div>
      ) : null}
      {/* Beside the rename form and the confirmation, not inside either: a failure
          can land after its own controls have closed. */}
      {failures.length > 0 ? (
        <p id={failureId} role="alert" aria-live="polite" className="w-full text-xs text-danger">
          {failures.join(' ')}
        </p>
      ) : null}
    </li>
  )
}

// ABOUTME: Authed-only "Save search" control for the ContractsPage results header — inline name disclosure, posts search-minus-page.
// ABOUTME: toSavedSearchParameters drops `page` and gates a sub-MIN_SEARCH_LENGTH search exactly as toApiQuery does, so a mid-typing 1–2-char search never 422s the save.
import { useRef, useState } from 'react'
import { Button } from '../../../components/Button'
import { Input } from '../../../components/Input'
import { ApiError } from '../../../lib/api/client'
import type { components } from '../../../lib/api/schema'
import { useFocusAfterFailure } from '../../../lib/useFocusAfterFailure'
import { useCurrentUser } from '../../auth/hooks/useCurrentUser'
import { MAX_SEARCH_LENGTH, searchText, type ContractSearch } from '../../contracts/filters'
import { useCreateSavedSearch } from '../hooks/useSavedSearches'

type SavedSearchCreateParameters = components['schemas']['SavedSearchCreate']['search_parameters']

/** The saved-search schema's price ceiling. Browsing has none, so a search can list and still not save. */
const MAX_SAVED_PRICE = 1_000_000_000_000_000

export function toSavedSearchParameters(search: ContractSearch): SavedSearchCreateParameters {
  return {
    min_price: search.min_price,
    max_price: search.max_price,
    region_ids: search.region_ids,
    contract_type: search.contract_type,
    // The taxonomy and blueprint params (decision log D4): the blob rejected
    // the ME/TE four for as long as they filtered nothing, and F008 made all
    // eight real. Omitting them would persist a strictly WIDER view than the
    // one being saved — the same defect the item-less segment case has.
    category_id: search.category_id,
    group_id: search.group_id,
    min_runs: search.min_runs,
    max_runs: search.max_runs,
    min_me: search.min_me,
    max_me: search.max_me,
    min_te: search.min_te,
    max_te: search.max_te,
    is_bpc: search.is_bpc,
    ships_only: search.ships_only,
    size: search.size,
    sort_by: search.sort_by,
    sort_direction: search.sort_direction,
    search: searchText(search.search).text,
  }
}

/** What keeps the current criteria from being saved, one sentence per field to correct. */
function saveRestrictions(search: ContractSearch): string[] {
  const restrictions: string[] = []
  if (searchText(search.search).error !== undefined) {
    restrictions.push(`Search must be ${MAX_SEARCH_LENGTH} characters or fewer to save this search.`)
  }
  for (const [label, price] of [
    ['Minimum price', search.min_price],
    ['Maximum price', search.max_price],
  ] as const) {
    if (price !== undefined && !(price >= 0 && price <= MAX_SAVED_PRICE)) {
      restrictions.push(
        `${label} must be between 0 and ${MAX_SAVED_PRICE.toLocaleString('en-US')} ISK to save this search.`,
      )
    }
  }
  return restrictions
}

/** What to do about a failed save. Only failures that can pass unchanged are told to try again. */
function saveFailureMessage(error: Error): string {
  if (error instanceof ApiError) {
    if (error.status === 409) return 'A saved search with that name already exists.'
    if (error.status === 400 && error.detail?.toLowerCase().includes('limit')) {
      return `${error.detail} Remove a saved search before saving another.`
    }
    // Covers the name as well as the criteria: the server's field list does not
    // reach here, so naming one of them could send the reader to the wrong field.
    if (error.status === 422) {
      return 'The search name or criteria are invalid. Use a name of 100 characters or fewer, review the criteria, and save again.'
    }
  }
  return 'Could not save the search. Try again.'
}

export function SaveSearchControl({ search }: { search: ContractSearch }) {
  const { data: user } = useCurrentUser()
  const [open, setOpen] = useState(false)
  const [name, setName] = useState('')
  const create = useCreateSavedSearch()
  const nameField = useRef<HTMLInputElement>(null)
  useFocusAfterFailure(nameField, create.error)

  if (!user) return null

  if (!open) {
    return (
      <Button
        className="ml-auto"
        onClick={() => {
          create.reset()
          setOpen(true)
        }}
      >
        Save search
      </Button>
    )
  }

  const restrictions = saveRestrictions(search)
  const message =
    restrictions.length > 0
      ? restrictions.join(' ')
      : create.error !== null
        ? saveFailureMessage(create.error)
        : null
  const close = () => {
    setOpen(false)
    setName('')
    create.reset()
  }

  const editName = (event: React.ChangeEvent<HTMLInputElement>) => {
    // Only a failure is cleared: resetting a save still in flight would drop
    // the pending state that keeps it from being sent twice.
    if (create.isError) create.reset()
    setName(event.target.value)
  }

  const submit = (event: React.FormEvent) => {
    event.preventDefault()
    if (create.isPending) return
    create.reset()
    const trimmed = name.trim()
    // Repeats the button's disabled condition: a submit event can reach the
    // form without going through the button.
    if (trimmed.length === 0 || restrictions.length > 0) return
    create.mutate(
      { name: trimmed, search_parameters: toSavedSearchParameters(search) },
      { onSuccess: () => close() },
    )
  }

  return (
    <form onSubmit={submit} aria-label="Save this search" className="ml-auto flex flex-wrap items-center gap-2">
      <label htmlFor="save-search-name" className="sr-only">Search name</label>
      {/* autoFocus is safe here: the user's own Save search click reveals the
          field and removes the button that held the focus. */}
      {/* eslint-disable-next-line jsx-a11y/no-autofocus */}
      <Input ref={nameField} id="save-search-name" value={name} onChange={editName} placeholder="Name this search" autoFocus />
      <Button type="submit" variant="primary" disabled={create.isPending || name.trim().length === 0 || restrictions.length > 0}>
        Save
      </Button>
      <Button type="button" onClick={close}>Cancel</Button>
      {message !== null ? (
        <p role="alert" aria-live="polite" className="w-full text-xs text-danger">
          {message}
        </p>
      ) : null}
    </form>
  )
}

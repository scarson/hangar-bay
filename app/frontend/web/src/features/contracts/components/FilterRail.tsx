import { useState } from 'react'
import { Button } from '../../../components/Button'
import { CheckboxField } from '../../../components/Checkbox'
import { Input } from '../../../components/Input'
import {
  MIN_SEARCH_LENGTH,
  hasOfferedItemFilters,
  isItemLessSelection,
  searchText,
  type ContractSearch,
} from '../filters'
import { useItemSurfaceReady } from '../hooks/useTaxonomy'
import { REGIONS } from '../regions'
import { BlueprintFilter } from './BlueprintFilter'
import { TaxonomyFilter } from './TaxonomyFilter'

/** Lets the results area send the reader to the field it is asking them to correct. */
export const SEARCH_FIELD_ID = 'contract-search'

export function FilterRail({
  search,
  onUpdate,
  onReset,
}: {
  search: ContractSearch
  /** Text inputs pass { replace: true } to avoid per-keystroke history entries. */
  onUpdate: (patch: Partial<ContractSearch>, options?: { replace?: boolean }) => void
  onReset: () => void
}) {
  const [regionQuery, setRegionQuery] = useState('')
  const searchError = searchText(search.search).error
  const itemSurfaceReady = useItemSurfaceReady()
  // A courier, loan or unknown contract carries no offered items. That does not
  // make the item-level controls dead — their parameters still travel and still
  // mean something — but it does mean the rail owes the reader a sentence about
  // why nothing they pick here can match.
  const itemLess = isItemLessSelection(search)
  const selectedRegions = new Set(search.region_ids ?? [])
  const query = regionQuery.trim().toLowerCase()
  const visibleRegions = query
    ? REGIONS.filter((region) => region.name.toLowerCase().includes(query))
    : REGIONS

  // A segment counts as an active filter even though its control lives above
  // the table rather than in this rail: Clear filters resets it along with
  // everything else, so offering the button is what makes that discoverable.
  const hasActiveFilters =
    search.search !== undefined ||
    search.min_price !== undefined ||
    search.max_price !== undefined ||
    search.region_ids !== undefined ||
    search.contract_type !== undefined ||
    hasOfferedItemFilters(search) ||
    !search.ships_only

  const toggleRegion = (id: number, checked: boolean) => {
    const next = new Set(selectedRegions)
    if (checked) next.add(id)
    else next.delete(id)
    onUpdate({ region_ids: next.size > 0 ? [...next].sort((a, b) => a - b) : undefined })
  }

  return (
    <div className="flex flex-col gap-5">
      <div>
        <label className="flex flex-col gap-1.5">
          <span className="text-label">Search</span>
          <Input
            id={SEARCH_FIELD_ID}
            type="search"
            placeholder="Ship or contract name…"
            aria-invalid={searchError !== undefined ? true : undefined}
            aria-describedby="contract-search-help"
            value={search.search ?? ''}
            onChange={(event) =>
              onUpdate({ search: event.target.value || undefined }, { replace: true })
            }
          />
        </label>
        {/* Plain description, not an alert: the results area announces the same
            problem, and it is the part still visible when this rail is collapsed. */}
        <p
          id="contract-search-help"
          className={`mt-1 text-xs ${searchError !== undefined ? 'text-danger' : 'text-ink-faint'}`}
        >
          {searchError ?? `Searches from ${MIN_SEARCH_LENGTH} characters`}
        </p>
      </div>

      <fieldset className="flex flex-col gap-1" aria-describedby={itemLess ? 'show-scope' : undefined}>
        <legend className="text-label mb-1.5">Show</legend>
        {itemLess ? (
          <p id="show-scope" className="mb-0.5 text-xs text-ink-faint">
            Both read the contract’s items, and this type carries none.
          </p>
        ) : null}
        <CheckboxField
          label="Ships only"
          checked={search.ships_only}
          // Criterion 1.7 forces this off for an item-less selection and the
          // parser enforces it, so the box would never stay checked — a dead
          // control since Task C3. Disabled, with the sentence above saying
          // why, rather than left to silently refuse the click.
          disabled={itemLess}
          onChange={(checked) => onUpdate({ ships_only: checked })}
        />
        <CheckboxField
          label="Blueprint copies only"
          checked={search.is_bpc === true}
          // NOT disabled on an item-less selection: `is_bpc` survives the
          // parser, and both of its values are meaningful there — false is
          // satisfied by every item-less contract, true by none.
          onChange={(checked) => onUpdate({ is_bpc: checked ? true : undefined })}
        />
      </fieldset>

      <fieldset>
        <legend className="text-label mb-1.5">Price (ISK)</legend>
        <div className="flex items-center gap-2">
          <label className="flex-1">
            <span className="sr-only">Minimum price</span>
            <Input
              type="number"
              min="0"
              placeholder="Min"
              className="text-data"
              value={search.min_price ?? ''}
              onChange={(event) =>
                onUpdate(
                  { min_price: event.target.value === '' ? undefined : Number(event.target.value) },
                  { replace: true },
                )
              }
            />
          </label>
          <span aria-hidden="true" className="text-ink-faint">
            –
          </span>
          <label className="flex-1">
            <span className="sr-only">Maximum price</span>
            <Input
              type="number"
              min="0"
              placeholder="Max"
              className="text-data"
              value={search.max_price ?? ''}
              onChange={(event) =>
                onUpdate(
                  { max_price: event.target.value === '' ? undefined : Number(event.target.value) },
                  { replace: true },
                )
              }
            />
          </label>
        </div>
      </fieldset>

      <fieldset>
        <legend className="text-label mb-1.5">
          Regions
          {selectedRegions.size > 0 ? (
            <span className="ml-1.5 rounded-sm bg-brand-wash px-1 font-mono text-brand normal-case">
              {selectedRegions.size}
            </span>
          ) : null}
        </legend>
        <label className="mb-1.5 block">
          <span className="sr-only">Filter region list</span>
          <Input
            type="search"
            placeholder="Filter regions…"
            value={regionQuery}
            onChange={(event) => setRegionQuery(event.target.value)}
          />
        </label>
        {/* Desktop: size the region list to the viewport (30rem = rail content above
            the list + margin/Clear-button reserve below), floored at the mobile cap
            so short windows never shrink it. Mobile keeps the fixed cap — the rail
            is a toggled panel there and 100vh-relative sizing would overflow it. */}
        <div className="max-h-52 overflow-y-auto rounded-sm border border-line bg-surface px-1.5 py-1 lg:max-h-[max(13rem,calc(100vh-30rem))]">
          {visibleRegions.length === 0 ? (
            <p className="px-1 py-2 text-xs text-ink-faint">No region matches “{regionQuery}”</p>
          ) : (
            visibleRegions.map((region) => (
              <CheckboxField
                key={region.id}
                label={region.name}
                checked={selectedRegions.has(region.id)}
                onChange={(checked) => toggleRegion(region.id, checked)}
              />
            ))
          )}
        </div>
      </fieldset>

      {/* The item-level controls sit below the region list rather than above
          it: the list's desktop height is sized against the rail content that
          precedes it, and this region's height changes with the readiness
          signal. They come last for the same reason they are gated — they are
          the specialist's filters, and until the corpus is enriched they are
          the ones that cannot answer.

          No spinner and no retry while it is closed (decision log D1): the
          state is expected for the ~80 minutes after a release and briefly on
          a fresh dev boot, and dressing it as a failure of this page would
          invite the reader to fix something that is already fixing itself. */}
      {itemSurfaceReady ? (
        <>
          {/* Rendered on an item-less segment too, deliberately. Nothing here
              can match a contract that carries no items, but hiding a control
              whose parameter is still set hides an ACTIVE filter — the reader
              would see an empty page and no way to find or clear the cause.
              The empty state names the mismatch instead (Criterion 7.2). */}
          {itemLess ? (
            <p className="text-xs text-ink-faint">
              These match on a contract’s items, and this type carries none.
            </p>
          ) : null}
          <TaxonomyFilter search={search} onUpdate={onUpdate} />
          <BlueprintFilter search={search} onUpdate={onUpdate} />
        </>
      ) : (
        <p className="text-xs text-ink-faint">Item filters are still indexing.</p>
      )}

      {hasActiveFilters ? (
        <Button onClick={onReset} className="self-start">
          Clear filters
        </Button>
      ) : null}
    </div>
  )
}

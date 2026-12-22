import { Link, useRouter } from '@tanstack/react-router'
import { Badge } from '../../../components/Badge'
import { Button } from '../../../components/Button'
import { ApiError, type ContractItem } from '../../../lib/api/client'
import { timeAgo } from '../../../lib/timeAgo'
import { useDocumentTitle } from '../../../lib/useDocumentTitle'
import {
  contractTypeLabel,
  formatBlueprintTerms,
  formatIsk,
  locationLabel,
  requestsItems,
  timeRemaining,
} from '../format'
import { useContract } from '../hooks/useContract'
import { WatchButton } from '../../watchlists/components/WatchButton'

const DATETIME = new Intl.DateTimeFormat('en-US', {
  dateStyle: 'medium',
  timeStyle: 'short',
  timeZone: 'UTC',
})

const BACK_LINK_CLASS = 'text-sm text-ink-dim transition-colors duration-150 hover:text-brand'

function BackLink() {
  const router = useRouter()
  // When the list is behind us in this tab's history (the user filtered/sorted,
  // then opened a contract), go back to it so their full URL state — filters,
  // sort, page — is restored exactly (PRODUCT principle #2: the URL is the
  // interface). On a cold deep link (a shared /contracts/$id opened fresh) there
  // is nothing to return to, so fall back to the default list.
  if (router.history.canGoBack()) {
    return (
      <button type="button" onClick={() => router.history.back()} className={BACK_LINK_CLASS}>
        ← All contracts
      </button>
    )
  }
  return (
    <Link to="/contracts" className={BACK_LINK_CLASS}>
      ← All contracts
    </Link>
  )
}

function Field({
  label,
  children,
  mono = true,
  // Defaults to the standard value color; callers override for emphasis (e.g.
  // the copper Price row) so the definition-list row is defined in ONE place.
  valueClassName = 'text-ink',
}: {
  label: string
  children: React.ReactNode
  mono?: boolean
  valueClassName?: string
}) {
  return (
    <div className="flex items-baseline justify-between gap-4 border-b border-line py-2 last:border-b-0">
      <dt className="text-sm text-ink-dim">{label}</dt>
      <dd className={`text-right ${mono ? 'text-data' : 'text-sm'} ${valueClassName}`}>{children}</dd>
    </div>
  )
}

/**
 * One side of the trade. Renders nothing when that side is empty, so an
 * ordinary sale shows no vacant "Requested" heading and a want-to-buy contract
 * shows no vacant "Offered" one.
 *
 * A copy's terms ride the row itself, ungated: they are per-item values that
 * are simply absent until enrichment fills them, and an absent figure renders
 * as nothing — there is no blank column here to read as breakage, and this page
 * is where the list's "3 BPCs" link sends a reader asking exactly this question.
 */
function ItemSide({ title, items }: { title: string; items: ContractItem[] }) {
  if (items.length === 0) return null
  const headingId = `${title.toLowerCase()}-heading`
  return (
    <section aria-labelledby={headingId} className="mt-8">
      <h2 id={headingId} className="text-label mb-2">
        {title} · {items.length.toLocaleString('en-US')}
      </h2>
      <ul className="rounded-md border border-line">
        {items.map((item) => {
          const terms = item.is_blueprint_copy
            ? formatBlueprintTerms({
                copy_count: 1,
                runs: item.runs,
                material_efficiency: item.material_efficiency,
                time_efficiency: item.time_efficiency,
              })
            : ''
          return (
            <li
              key={item.record_id}
              className="flex flex-wrap items-center gap-x-2 gap-y-1 border-b border-line px-4 py-2 last:border-b-0"
            >
              <span className="text-data text-ink">
                {item.quantity.toLocaleString('en-US')}× {item.type_name ?? `Type ${item.type_id}`}
              </span>
              {item.category === 'ship' ? <Badge tone="neutral">Ship</Badge> : null}
              {item.is_blueprint_copy ? <Badge tone="copper">BPC</Badge> : null}
              {terms ? <span className="text-data text-xs text-ink-dim">{terms}</span> : null}
              {item.is_included && item.category === 'ship' ? (
                <span className="ml-auto">
                  <WatchButton typeId={item.type_id} />
                </span>
              ) : null}
            </li>
          )
        })}
      </ul>
    </section>
  )
}

export function ContractDetailPage({ contractId }: { contractId: number }) {
  const { data, isPending, isError, error, refetch } = useContract(contractId)

  // One title source for every branch (invalid id, 404, loading, loaded) so the
  // parent effect never fights a child NotFound effect over document.title.
  const notFound =
    !Number.isInteger(contractId) ||
    contractId <= 0 ||
    (isError && error instanceof ApiError && error.status === 404)
  useDocumentTitle(notFound ? 'Contract not found' : data ? data.primary_label : 'Contract')

  if (!Number.isInteger(contractId) || contractId <= 0) {
    return <NotFound />
  }
  if (isPending) {
    return (
      <div className="mx-auto max-w-3xl" role="status" aria-label="Loading contract">
        <span className="skeleton block h-4 w-28" />
        <span className="skeleton mt-4 block h-7 w-64" />
        <span className="skeleton mt-6 block h-40 w-full" />
        <span className="sr-only">Loading contract…</span>
      </div>
    )
  }
  if (isError) {
    if (error instanceof ApiError && error.status === 404) return <NotFound />
    return (
      <div className="mx-auto max-w-3xl">
        <BackLink />
        <div
          role="alert"
          className="mt-4 flex flex-col items-start gap-3 rounded-md border border-danger/40 bg-danger-wash px-4 py-4"
        >
          <p className="text-sm text-ink">Failed to load this contract.</p>
          <Button onClick={() => refetch()}>Retry</Button>
        </div>
      </div>
    )
  }

  const expiry = timeRemaining(data.date_expired)

  return (
    <div className="mx-auto max-w-3xl">
      <BackLink />
      <header className="mt-3 mb-6">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          {/* Hull-first, matching the list: the server names a contract once
              (offered ship, then first offered item, then the seller's title,
              then a courier's destination, then the id) so every view agrees. */}
          <h1 className="text-h1 font-semibold">{data.primary_label}</h1>
          <span className="inline-flex gap-1.5">
            <Badge tone="neutral">{contractTypeLabel(data.type)}</Badge>
            {data.is_blueprint_copy_contract ? <Badge tone="copper">BPC</Badge> : null}
            {expiry === 'Expired' ? <Badge tone="neutral">Expired</Badge> : null}
          </span>
        </div>
        {/* The seller's own words, when they wrote any and they aren't already
            the heading. */}
        {data.title?.trim() && data.title.trim() !== data.primary_label ? (
          <p className="mt-1 text-sm text-ink-dim">“{data.title.trim()}”</p>
        ) : null}
      </header>

      <div className="grid gap-x-10 gap-y-6 md:grid-cols-2">
        <section aria-labelledby="economics-heading">
          <h2 id="economics-heading" className="text-label mb-1">
            Economics
          </h2>
          <dl>
            <Field label="Price" valueClassName="text-base font-medium text-(--color-copper)">
              {/* ESI marks price optional; a dash is not an amount, so no unit. */}
              {data.price == null ? '—' : <>{formatIsk(data.price)} ISK</>}
              {/* The Requested section below names them; a long offered list can
                  push it well out of sight of this figure. */}
              {requestsItems(data) ? (
                <div className="font-sans text-sm font-normal text-ink-dim">
                  {' '}
                  plus requested items
                </div>
              ) : null}
            </Field>
            {data.reward != null && data.reward > 0 ? (
              <Field label="Reward">{formatIsk(data.reward)} ISK</Field>
            ) : null}
            {/* What the hauler puts up against the cargo — on a courier this is the
                headline number, since price is 0 and the reward alone says nothing
                about the risk being taken on. */}
            {data.collateral > 0 ? (
              <Field label="Collateral">{formatIsk(data.collateral)} ISK</Field>
            ) : null}
            <Field label="Volume">
              {data.volume != null ? `${data.volume.toLocaleString('en-US')} m³` : '—'}
            </Field>
            <Field label="For corporation" mono={false}>
              {data.for_corporation ? 'Yes' : 'No'}
            </Field>
          </dl>
        </section>

        <section aria-labelledby="identification-heading">
          <h2 id="identification-heading" className="text-label mb-1">
            Identification
          </h2>
          <dl>
            <Field label="Issuer" mono={false}>
              {data.issuer_name ?? `Character ${data.issuer_id}`}
            </Field>
            <Field label="Corporation" mono={false}>
              {data.issuer_corporation_name ?? `Corporation ${data.issuer_corporation_id}`}
            </Field>
            <Field label="Location" mono={false}>
              {locationLabel(data)}
            </Field>
            <Field label="Issued">{DATETIME.format(new Date(data.date_issued))}</Field>
            <Field label="Expires">
              {DATETIME.format(new Date(data.date_expired))}
              {expiry !== 'Expired' ? (
                <span className="ml-2 text-ink-dim">({expiry})</span>
              ) : null}
            </Field>
            {/* Criterion 7.1: when ingestion last saw this contract still
                listed. A price nobody can date is a price nobody can act on.
                An unstamped row gets no row at all rather than a dash, which
                would read as "we looked and found nothing" instead of "we
                never recorded when we looked". */}
            {data.last_seen_at ? (
              <Field label="Last seen">{timeAgo(data.last_seen_at)}</Field>
            ) : null}
          </dl>
        </section>
      </div>

      {data.items.length === 0 ? (
        <section aria-labelledby="contents-heading" className="mt-8">
          <h2 id="contents-heading" className="text-label mb-2">
            Contents
          </h2>
          <p className="rounded-md border border-line bg-surface px-4 py-3 text-sm text-ink-dim">
            No item data recorded for this contract.
          </p>
        </section>
      ) : (
        <>
          {/* Criterion 8.1: the two sides of the trade are separately headed and
              never merged. Merged, a want-to-buy contract reads as a sale of the
              very thing it wants to buy — which is what the "asked for, not
              included" marker on a single list was left to carry alone. Each
              side renders only when it has rows: an empty "Requested" heading on
              an ordinary sale is furniture, and a want-to-buy contract offering
              nothing is a real shape the corpus holds. */}
          <ItemSide title="Offered" items={data.items.filter((item) => item.is_included)} />
          <ItemSide title="Requested" items={data.items.filter((item) => !item.is_included)} />
        </>
      )}
    </div>
  )
}

function NotFound() {
  return (
    <div className="mx-auto flex max-w-3xl flex-col items-start gap-3">
      <h1 className="text-h1 font-semibold">Contract not found.</h1>
      <p className="text-sm text-ink-dim">
        It may have expired, been claimed, or never existed in this dataset.
      </p>
      <BackLink />
    </div>
  )
}

// ABOUTME: Column definitions for the contract list table — label, sort field,
// ABOUTME: responsive visibility, and the per-column cell renderer.
import type { ReactNode } from 'react'
import { Link } from '@tanstack/react-router'
import type { Contract } from '../../lib/api/client'
import type { components } from '../../lib/api/schema'
import { Badge } from '../../components/Badge'
import {
  contractTypeLabel,
  formatComposition,
  formatDate,
  formatDeadline,
  formatIsk,
  formatJumps,
  formatRewardPerJump,
  formatRewardPerVolume,
  locationLabel,
  requestsItems,
  routeLabel,
  timeRemaining,
} from './format'
import { ITEM_LESS_TYPES, type ContractTypeValue, type SortField } from './filters'

type BlueprintSummary = components['schemas']['BlueprintSummary']
type RouteSecurityTier = components['schemas']['RouteSecurityTier']

/** Values shared by more than one renderer on the same row, computed once. */
export interface RowContext {
  expiry: string
  /**
   * Whether the corpus is enriched enough for the item-derived cells to say
   * anything (decision log D1). It selects the column SET as well, but the
   * label cell also chooses between two renderings on it, so it rides here
   * rather than being read twice.
   */
  itemSurfaceReady: boolean
}

export interface Column {
  key: string
  label: string
  sortField?: SortField
  align?: 'right'
  /**
   * ONE class list for both the `<th>` and the `<td>`, so a responsive
   * visibility rule cannot drift between a header and the cells under it.
   */
  hiddenClass?: string
  /**
   * Cell classes beyond the padding and alignment every cell shares. A
   * function where they depend on the row — the expiry cell warns once the
   * countdown has run out.
   */
  cellClass?: string | ((contract: Contract, ctx: RowContext) => string)
  cell: (contract: Contract, ctx: RowContext) => ReactNode
}

export function rowContext(contract: Contract, itemSurfaceReady: boolean): RowContext {
  return { expiry: timeRemaining(contract.date_expired), itemSurfaceReady }
}

/**
 * The row's headline and its only click target (no full-row ::after overlay) so
 * the spreadsheet-minded audience can still select/copy the price, location,
 * and time-left cell text.
 */
function labelCell(contract: Contract, ctx: RowContext): ReactNode {
  // Composition is served only for a contract offering more than one item row,
  // so its presence IS the "there is more in here" signal. Counts are item rows
  // rather than summed quantities — a bundle, not an ammunition stack.
  const composition =
    contract.composition && contract.composition.total_item_rows > 1 ? contract.composition : null
  return (
    <>
      <Link
        to="/contracts/$contractId"
        params={{ contractId: String(contract.contract_id) }}
        className="font-medium text-ink hover:text-brand-bright"
      >
        {contract.primary_label}
      </Link>
      {/* Criterion 6.1 wants the per-category breakdown, which needs the item
          categories named — so while the corpus is still being enriched the row
          falls back to the bare count it has always shown. A breakdown from an
          unnamed corpus would read "4 other", which says less than "+3 more". */}
      {composition ? (
        ctx.itemSurfaceReady ? (
          <div className="text-xs text-ink-faint">{formatComposition(composition)}</div>
        ) : (
          <span className="ml-1.5 text-xs text-ink-faint">
            +{composition.total_item_rows - 1} more
          </span>
        )
      ) : null}
    </>
  )
}

const NAME_COLUMN: Column = {
  key: 'name',
  label: 'Ship / Contract',
  sortField: 'ship_name',
  cellClass: 'text-sm',
  cell: labelCell,
}

const TYPE_COLUMN: Column = {
  key: 'type',
  label: 'Type',
  cell: (contract) => (
    <span className="inline-flex gap-1">
      <Badge tone="neutral">{contractTypeLabel(contract.type)}</Badge>
      {contract.is_blueprint_copy_contract ? <Badge tone="copper">BPC</Badge> : null}
    </span>
  ),
}

/**
 * What the issuer wants in exchange. A contract can request items as well as
 * ISK, and those sort to the top of a cheapest-first list on the ISK alone, so
 * the figure never stands by itself. The words sit under it rather than after
 * it, keeping the digits of every row on one right edge.
 */
function priceCell(contract: Contract): ReactNode {
  return (
    <>
      {formatIsk(contract.price)}
      {requestsItems(contract) ? (
        <div className="font-sans text-xs whitespace-nowrap text-ink-dim">
          <span aria-hidden="true">+ items</span>
          <span className="sr-only">plus requested items</span>
        </div>
      ) : null}
    </>
  )
}

const PRICE_COLUMN: Column = {
  key: 'price',
  label: 'Price (ISK)',
  sortField: 'price',
  align: 'right',
  cellClass: 'text-data text-ink',
  cell: priceCell,
}

const LOCATION_COLUMN: Column = {
  key: 'location',
  label: 'Location',
  hiddenClass: 'max-lg:hidden',
  cellClass: 'text-sm text-ink-dim',
  // truncate needs a block child: `max-width` on a table cell does not cap a
  // nowrap string's min-content width, so long Upwell structure names would
  // stretch the column and shove the price/time-left protagonists into
  // horizontal scroll.
  cell: (contract) => <div className="max-w-64 truncate">{locationLabel(contract)}</div>,
}

const EXPIRES_COLUMN: Column = {
  key: 'expires',
  label: 'Time left',
  sortField: 'date_expired',
  align: 'right',
  cellClass: (_contract, ctx) =>
    `text-data ${ctx.expiry === 'Expired' ? 'text-warn' : 'text-ink-dim'}`,
  cell: (_contract, ctx) => ctx.expiry,
}

const ISSUED_COLUMN: Column = {
  key: 'issued',
  label: 'Issued',
  sortField: 'date_issued',
  align: 'right',
  hiddenClass: 'max-sm:hidden',
  cellClass: 'text-data text-ink-dim',
  cell: (contract) => formatDate(contract.date_issued),
}

/**
 * The blueprint terms as three columns, per spec §8: "real columns in the
 * segment's column set", "always present in those segments; what varies is
 * whether a given row has values to put in them".
 *
 * The discriminator, also §8: exactly one offered copy shows its runs/ME/TE;
 * several have no single set of terms to report, so the Runs cell becomes a
 * count linking to the detail page and the other two stay empty rather than
 * repeating it; a row with no copy shows nothing at all.
 *
 * Never hidden at a breakpoint. Three numeric cells of two or three characters
 * are together NARROWER than the one combined cell an earlier revision used, so
 * the mobile row loses nothing by keeping them — and Criterion 2.2 ("BPC rows
 * display runs, ME and TE") carries no breakpoint exemption.
 */
function blueprintColumn(
  key: string,
  label: string,
  read: (summary: BlueprintSummary) => number | null | undefined,
  leadsWithCount = false,
): Column {
  return {
    key,
    label,
    align: 'right',
    // nowrap for the multi-copy count: the columns are sized for two-digit
    // numbers, so "3 BPCs" wraps across two lines and reads as two values.
    cellClass: 'text-data text-ink-dim whitespace-nowrap',
    cell: (contract) => {
      const summary = contract.blueprint_summary
      if (!summary) return null
      if (summary.copy_count > 1) {
        if (!leadsWithCount) return null
        return (
          <Link
            to="/contracts/$contractId"
            params={{ contractId: String(contract.contract_id) }}
            className="text-ink-dim hover:text-brand-bright"
          >
            {summary.copy_count} BPCs
          </Link>
        )
      }
      const value = read(summary)
      return value == null ? null : value
    },
  }
}

const BLUEPRINT_COLUMNS: Column[] = [
  blueprintColumn('runs', 'Runs', (summary) => summary.runs, true),
  blueprintColumn('me', 'ME', (summary) => summary.material_efficiency),
  blueprintColumn('te', 'TE', (summary) => summary.time_efficiency),
]

export const DEFAULT_COLUMNS: Column[] = [
  NAME_COLUMN,
  TYPE_COLUMN,
  PRICE_COLUMN,
  LOCATION_COLUMN,
  EXPIRES_COLUMN,
  ISSUED_COLUMN,
]

/**
 * Auctions. A bid is not a price and a buyout is a third thing again, so the
 * one price column splits in two; the type badge goes, because every row here
 * is an auction and the badge would only repeat the segment control.
 */
export const AUCTION_COLUMNS: Column[] = [
  NAME_COLUMN,
  {
    key: 'price',
    label: 'Starting bid',
    sortField: 'price',
    align: 'right',
    cellClass: 'text-data text-ink',
    cell: priceCell,
  },
  {
    key: 'buyout',
    label: 'Buyout',
    sortField: 'buyout',
    align: 'right',
    // A seller who set no buyout is not missing data, so the cell says so in
    // words and drops the mono treatment the figures wear (Criterion 4.3): a
    // dash reads as "we do not know", and 0 reads as "take it for free".
    cellClass: (contract) =>
      contract.buyout == null ? 'text-sm text-ink-faint' : 'text-data text-ink',
    cell: (contract) => (contract.buyout == null ? 'No buyout' : formatIsk(contract.buyout)),
  },
  LOCATION_COLUMN,
  EXPIRES_COLUMN,
  ISSUED_COLUMN,
]

/**
 * What each tier says about the counted route. Neither says "safe": staying in
 * high-sec is a fact about the systems on the way, not a promise about the trip.
 * The second covers a route that dips out of high-sec and one that was never in it.
 */
const TIER_LABELS: Record<RouteSecurityTier, string> = {
  high_sec: 'High-sec',
  crosses_low_sec: 'Not all high-sec',
}

/**
 * A distance never appears without the kind of route it was counted along. Where
 * keeping to high-sec is the long way round, the label gives the shortest count too:
 * as a title for a pointer, and as visually hidden text for a screen reader.
 */
function jumpsCell(contract: Contract): ReactNode {
  const { jumps, shortest_jumps: shortest, route_security_tier: tier } = contract
  if (jumps == null) {
    return (
      <span title="Jump count unknown">
        <span aria-hidden="true">{formatJumps(jumps)}</span>
        <span className="sr-only">Jump count unknown</span>
      </span>
    )
  }
  const detour =
    shortest != null && shortest < jumps
      ? `Shortest route is ${formatJumps(shortest)} jumps, not all high-sec`
      : undefined
  return (
    <>
      {formatJumps(jumps)}
      {tier ? (
        <div className="text-xs whitespace-nowrap text-ink-faint" title={detour}>
          {TIER_LABELS[tier]}
          {detour ? <span className="sr-only">. {detour}</span> : null}
        </div>
      ) : null}
    </>
  )
}

/**
 * Couriers. A hauling job's money is in the reward against the collateral, and
 * its shape is the route and the cargo — none of which the sale columns carry.
 * Collateral and volume are on the contract page only: with them the table is wider
 * than its container on every screen, and Deadline and Time left scroll out of sight.
 * Reward per m³ and reward per jump are both figures for comparing offers, not
 * haulage quotes, and a row whose distance is unknown says so rather than
 * implying one (F008 spec §15.2, the display rules for courier distance).
 */
export const COURIER_COLUMNS: Column[] = [
  { ...NAME_COLUMN, label: 'Contract', sortField: undefined },
  {
    key: 'route',
    label: 'Route',
    cellClass: 'text-sm text-ink-dim',
    // Truncated for the same reason the Location column is. `pre` keeps the label's
    // line break, so each place is cut off on its own line and a long origin cannot
    // push the destination out of sight. The narrow width is what lets every column
    // fit on a 1280px screen.
    cell: (contract) => (
      <div className="max-w-36 truncate whitespace-pre min-[1440px]:max-w-60">
        {routeLabel(contract)}
      </div>
    ),
  },
  {
    key: 'reward',
    label: 'Reward',
    align: 'right',
    cellClass: 'text-data text-ink',
    cell: (contract) => formatIsk(contract.reward),
  },
  {
    key: 'reward_per_volume',
    label: 'Reward/m³',
    sortField: 'reward_per_volume',
    align: 'right',
    cellClass: 'text-data text-ink',
    cell: (contract) => formatRewardPerVolume(contract.reward_per_volume),
  },
  {
    key: 'jumps',
    // Neither this nor Reward/jump is hidden at a breakpoint: the detail page
    // shows neither, and the rate means little without the tier beside it.
    label: 'Jumps',
    sortField: 'jumps',
    align: 'right',
    // relative: the cell's visually hidden text is absolutely positioned, and with
    // no positioned ancestor it escapes the table's scroll box and lengthens the page.
    cellClass: 'relative text-data text-ink-dim',
    cell: jumpsCell,
  },
  {
    key: 'reward_per_jump',
    label: 'Reward/jump',
    sortField: 'reward_per_jump',
    align: 'right',
    cellClass: 'text-data text-ink',
    cell: (contract) => formatRewardPerJump(contract.reward_per_jump),
  },
  {
    key: 'days_to_complete',
    // Never hidden at a breakpoint: the days a hauler has to deliver in appear
    // nowhere else in the app, so hiding the column deletes a field
    // Criterion 5.3 requires. "7d" is also the narrowest cell in the set.
    label: 'Deadline',
    // The server sorts on it (§6.2), so the header must disclose it — a sort
    // reachable only by URL with no header to show or clear it is the
    // invisible-ordering defect.
    sortField: 'days_to_complete',
    align: 'right',
    cellClass: 'text-data text-ink-dim',
    cell: (contract) => formatDeadline(contract.days_to_complete),
  },
  EXPIRES_COLUMN,
]

/**
 * The blueprint columns sit with the goods rather than with the money: right
 * before Location, so the terms read next to the item they describe.
 */
function withBlueprintColumns(columns: Column[]): Column[] {
  const before = columns.findIndex((column) => column.key === LOCATION_COLUMN.key)
  return [...columns.slice(0, before), ...BLUEPRINT_COLUMNS, ...columns.slice(before)]
}

/**
 * The columns a segment shows (spec §8 axis 1). The types with no set of their
 * own — item exchange, loan, unknown, and no selection at all — keep the
 * default: a loan has no route and no bid, and the default columns describe it
 * as well as anything else does.
 *
 * The blueprint columns are added only for a segment that can hold items.
 * §8 scopes them to the item-bearing segments, and Criterion 1.2 puts `loan`
 * and `unknown` on the item-less side of that line beside `courier` — ingestion
 * fetches items for none of the three, so on those segments the columns would
 * be blank down their whole length forever, not merely until a resweep.
 *
 * `itemSurfaceReady` OMITS them rather than emptying them while the corpus is
 * being enriched (decision log D1): runs/ME/TE are NULL for most of the corpus
 * mid-resweep, and a column blank down its whole length reads as a broken
 * feature rather than as a corpus of non-blueprints.
 */
export function columnsFor(
  type: ContractTypeValue | undefined,
  itemSurfaceReady = false,
): Column[] {
  if (type === 'courier') return COURIER_COLUMNS
  const columns = type === 'auction' ? AUCTION_COLUMNS : DEFAULT_COLUMNS
  const itemBearing = type === undefined || !ITEM_LESS_TYPES.includes(type)
  return itemSurfaceReady && itemBearing ? withBlueprintColumns(columns) : columns
}

/**
 * The sort fields a segment's column set can actually disclose in a header,
 * computed over the WIDEST set the segment can show. The gated columns carry no
 * `sortField` (pinned by a test), so readiness cannot change this answer — and
 * taking the widest set means a readiness flip could never silently reset a
 * sort the reader had chosen.
 */
export function sortableFieldsFor(type: ContractTypeValue | undefined): ReadonlySet<SortField> {
  return new Set(
    columnsFor(type, true).flatMap((column) => (column.sortField ? [column.sortField] : [])),
  )
}

from datetime import datetime
from enum import Enum
from typing import Annotated, Dict, List, Optional

from pydantic import AfterValidator, BaseModel, ConfigDict, Field

from .common import PaginatedResponse

# The widths of PostgreSQL's INTEGER and BIGINT. A request value beyond the column it
# is compared with fails in the driver, as a server error, unless the schema rejects it.
INTEGER_MAX = 2**31 - 1
BIGINT_MAX = 2**63 - 1

IntegerColumnValue = Annotated[int, Field(ge=-INTEGER_MAX - 1, le=INTEGER_MAX)]
BigIntegerColumnValue = Annotated[int, Field(ge=-BIGINT_MAX - 1, le=BIGINT_MAX)]

MAX_PAGE_SIZE = 100
# The last page whose row offset is still a BIGINT at the largest page size.
MAX_PAGE = BIGINT_MAX // MAX_PAGE_SIZE + 1


def require_storable(value: str) -> str:
    """PostgreSQL text cannot hold U+0000, not even as a bound search term, nor half of a
    surrogate pair, which JSON can escape but UTF-8 cannot encode. Pydantic refuses the second
    by itself only for a string with no validator like this one attached."""
    if "\x00" in value:
        raise ValueError("must not contain NUL characters")
    if any("\ud800" <= character <= "\udfff" for character in value):
        raise ValueError("must be valid Unicode text")
    return value


StorableText = Annotated[str, AfterValidator(require_storable)]


class ContractItemSchema(BaseModel):
    """Schema for an item within a contract.

    `is_singleton` and `raw_quantity` are deliberately absent. Both are fields of ESI's
    AUTHENTICATED character/corporation contract-item routes; the public item route
    Hangar Bay reads carries neither, so `is_singleton` is the mapping default and
    `raw_quantity` is NULL for every item in the corpus today. The columns stay — they
    fill in the moment a user's own contracts are ingested — but a wire field that can
    only misinform is worse than no wire field (ESI-3).
    """

    record_id: int
    type_id: int
    quantity: int
    is_included: bool
    is_blueprint_copy: Optional[bool] = None
    type_name: Optional[str] = None
    category: Optional[str] = None
    market_group_id: Optional[int] = None
    # Blueprint-copy terms from ESI's public item route. A blueprint ORIGINAL omits
    # `runs` entirely rather than sending -1, so absence means original (ESI-3).
    runs: Optional[int] = None
    material_efficiency: Optional[int] = None
    time_efficiency: Optional[int] = None
    # Dogma taxonomy ids; display names for categories live in esi_taxonomy_cache
    # and reach the client through CompositionSummary.
    category_id: Optional[int] = None
    group_id: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class CompositionCategory(BaseModel):
    """One category's share of a contract's offered item rows.

    `name` is NULL when the taxonomy name cache has not resolved that category yet,
    and `category_id` is NULL for the bucket holding rows whose category could not be
    determined at all — the client renders that bucket as "other".
    """

    category_id: Optional[int] = None
    name: Optional[str] = None
    item_row_count: int


class CompositionSummary(BaseModel):
    """What a multi-item contract is made of, structured rather than pre-rendered.

    Counts are item ROWS, not summed quantities: "3 modules" describes a bundle far
    better than "3,000 units of ammunition" does. Pluralization and truncation stay
    with the client, which is the layer that knows how much room it has.
    """

    categories: List[CompositionCategory]
    total_item_rows: int
    total_volume: Optional[float] = None


class BlueprintSummary(BaseModel):
    """The blueprint terms of a contract offering copies.

    With more than one copy on offer the three value fields are NULL: the terms belong
    to individual copies, and picking one to report would misdescribe the others.
    """

    runs: Optional[int] = None
    material_efficiency: Optional[int] = None
    time_efficiency: Optional[int] = None
    copy_count: int


class RouteSecurityTier(str, Enum):
    """Which route a courier's `jumps` was counted along. No route passes through Zarzakh,
    which haulers cannot cross, though one may begin or end there.

    Deliberately two values, neither of them "safe": this says whether the route stays in
    high-sec, not how dangerous it is.
    """

    high_sec = "high_sec"
    # At least one system on the route, either end included, is below high-sec. All of
    # them may be.
    crosses_low_sec = "crosses_low_sec"


class ContractListItemSchema(BaseModel):
    """A contract as it appears in a list row: a summary, carrying no item array.

    Everything a client used to derive by walking the items — the blueprint flag, the
    headline label, the composition breakdown — is computed here, so a row costs one
    contract's worth of payload instead of all its items, and every client agrees on
    what the row says.

    `status` and `date_completed` are deliberately absent. Both are fields of ESI's
    AUTHENTICATED character/corporation contract routes; the public route Hangar Bay
    reads carries neither, so the columns behind them hold a placeholder and a NULL for
    every contract in the corpus today. The columns stay — they fill in the moment a
    user's own contracts are ingested — but a wire field that can only misinform is
    worse than no wire field (ESI-3).
    """

    contract_id: int
    issuer_id: int
    issuer_corporation_id: int
    # ESI's public-contracts schema does not list start_location_id as required, and the
    # column is nullable to match. Declaring it a bare int made a spec-conformant row fail
    # response validation, which 500s the whole page that row lands on.
    start_location_id: Optional[int] = None
    # Resolved from the start location during ingestion. NULL for player-owned
    # structures, whose /universe/structures/ route needs an ACL-scoped token — so a
    # client can show the system where one is known and say "system unknown" where it
    # is not, rather than being unable to tell the two apart.
    start_location_system_id: Optional[int] = None
    end_location_id: Optional[int] = None
    type: str
    title: Optional[str] = None
    for_corporation: bool
    date_issued: datetime
    date_expired: datetime
    price: Optional[float] = None
    # Courier collateral: what the hauler puts up against the cargo. Filterable
    # (min_collateral/max_collateral) and sortable, so clients must be able to read
    # the value they are sorting and filtering on.
    collateral: float
    reward: Optional[float] = None
    volume: Optional[float] = None
    # Auction-only: the price that ends the auction immediately. ESI omits it for
    # non-auctions and for auctions without one, so absence stays distinguishable
    # from zero (ESI-3).
    buyout: Optional[float] = None
    # Courier-only: contracted days to deliver once accepted.
    days_to_complete: Optional[int] = None
    # reward / volume, the figure haulers compare offers on. NULL when either side
    # is absent or the volume is zero — 0.0 would read as free hauling (§9).
    reward_per_volume: Optional[float] = None
    # Courier-only: stargate jumps from start to end, along the shortest route that never
    # leaves high-sec, or along the shortest of any kind where there is no such route.
    # route_security_tier says which. All four are NULL when the distance is unknown (an
    # end with no known system, no gate route, or no solar-system map); 0 is a real
    # distance, a delivery within one system. No count uses Zarzakh as a through-route.
    jumps: Optional[int] = None
    route_security_tier: Optional[RouteSecurityTier] = None
    # The shortest route whatever its security. Less than `jumps` when staying in high-sec
    # means going the long way round.
    shortest_jumps: Optional[int] = None
    # reward / jumps. A figure for comparing offers, not a haulage quote. NULL when there
    # is no reward, or no jumps to divide it by.
    reward_per_jump: Optional[float] = None
    start_location_name: Optional[str] = None
    end_location_name: Optional[str] = None
    issuer_name: Optional[str] = None
    issuer_corporation_name: Optional[str] = None
    # When ingestion last saw this contract in ESI's public list, so a client can say
    # how fresh the row is rather than implying it is live.
    last_seen_at: Optional[datetime] = None
    is_ship_contract: bool
    # Offered items only (§3.1): a want-to-buy ad for a copy is not a copy on sale.
    is_blueprint_copy_contract: bool
    primary_label: str
    # NULL for single-item and item-less contracts — one row is not a breakdown.
    composition: Optional[CompositionSummary] = None
    # NULL unless the contract offers at least one blueprint copy.
    blueprint_summary: Optional[BlueprintSummary] = None
    # Item rows the issuer asks for on top of the price, kept apart from composition,
    # which counts the offered side only (Criterion 6.3). NULL when no item rows are
    # held for the contract: 0 claims nothing is requested, and that needs evidence.
    requested_item_row_count: Optional[int] = None

    model_config = ConfigDict(from_attributes=True)


class ContractDetailSchema(ContractListItemSchema):
    """A single contract with its full item array — REQUESTED items included, because
    the detail page shows both sides of the trade."""

    items: List[ContractItemSchema] = []


class CoverageInfo(BaseModel):
    """Which regions the corpus actually holds, and how fresh the newest of them is.

    Reported from observed rows rather than from the configured ingestion targets: the
    two diverge for the whole ingestion window after a coverage change, and during that
    window the configured value names a region holding nothing. A client that cannot
    read this has to either embed a region literal — wrong the day coverage expands —
    or infer coverage from an empty result, which reads a genuinely empty covered
    region as uncovered.
    """

    ingested_region_ids: List[int] = Field(
        ...,
        description=(
            "Every region id the contract corpus holds rows for, ascending. Empty "
            "before the first ingestion run completes."
        ),
    )
    as_of: Optional[datetime] = Field(
        default=None,
        description=(
            "The newest ingestion stamp across all covered regions. Null when nothing "
            "is ingested, and also when nothing carries a stamp yet — absence of a "
            "freshness signal, not a claim of freshness at the epoch."
        ),
    )


class ContractListResponse(PaginatedResponse[ContractListItemSchema]):
    """A page of contracts plus the figures that make the page readable in context.

    A bare total hides that system_ids can only ever match the locations we resolved:
    a search returning 3 results reads as "there are 3" when it may mean "there are 3
    we can place, and 40 more we cannot". Publishing the residual next to the number
    is the convention the EVE tooling ecosystem already uses for partial data —
    Adam4EVE prints a NoP (number of participants) column beside its aggregates,
    EVE Tycoon labels each row with the appraisal method behind it.
    """

    unknown_system_excluded: Optional[int] = Field(
        default=None,
        description=(
            "How many contracts matched every other filter but were excluded because "
            "their start location has no known solar system (player-owned structures, "
            "which need an ACL-scoped token to resolve). Null when system_ids was not "
            "applied — no results were dropped for that reason, which is different from "
            "none having been."
        ),
    )
    segment_counts: Dict[str, int] = Field(
        ...,
        description=(
            "Matching contracts per contract type, keyed by every ContractType value "
            "including the ones nothing matched, so a client renders a stable set of "
            "segments. Counts are of distinct contracts and are computed with the "
            "contract_type filter lifted and every other filter applied, so a segment "
            "the reader is not on still reports what selecting it would show. A stored "
            "type outside the enum is counted under 'unknown'."
        ),
    )
    coverage: CoverageInfo = Field(
        ...,
        description=(
            "Which regions the corpus actually holds and how fresh they are. Independent "
            "of the filters on this request — it describes the dataset, not the page, so "
            "a client can tell an uncovered region apart from a covered one that matched "
            "nothing."
        ),
    )


class TaxonomyCoverage(str, Enum):
    """Whether the item-level surface can be opened yet.

    "complete" means the corpus is enriched at the current enrichment version AND the
    name cache names every category that corpus holds. Anything short of both is
    "partial": a taxonomy filter offered over half-enriched items returns a page that
    is missing contracts for reasons the reader cannot see, which is worse than a
    control that is honestly not ready. Degrades on its own during any future
    enrichment resweep and restores on its own afterwards.
    """

    partial = "partial"
    complete = "complete"


class TaxonomyCategory(BaseModel):
    """One dogma category the filter rail can offer."""

    category_id: int
    name: str


class TaxonomyGroup(BaseModel):
    """One dogma group, carrying the category it belongs to so the client can scope
    the group list to the selected categories without a second request."""

    group_id: int
    # The cache column is nullable, so a group whose category ESI did not report
    # serves NULL rather than a fabricated parent — the client leaves it out of every
    # scoped list rather than filing it under the wrong category.
    category_id: Optional[int] = None
    name: str


class TaxonomyResponse(BaseModel):
    """The option lists behind the category and group filters, plus their readiness.

    Flat rather than nested (§17.6): the client filters groups down to the selected
    categories locally, so changing a category selection costs no round trip.
    """

    categories: List[TaxonomyCategory] = Field(
        ..., description="Every cached dogma category, ascending by name."
    )
    groups: List[TaxonomyGroup] = Field(
        ...,
        description=(
            "Every cached dogma group, ascending by name, each naming its category "
            "so the client can scope the list without refetching."
        ),
    )
    coverage: TaxonomyCoverage = Field(
        ...,
        description=(
            "Whether the item-level filters can be trusted yet, measured from observed "
            "rows: 'complete' only when the live corpus is enriched at the current "
            "enrichment version and every category on its items has a cached name. "
            "'partial' while either is still true, including on a cold cache."
        ),
    )


class ContractType(str, Enum):
    """Every contract type ESI can emit (confirmed against the committed spec
    snapshot). Typed as an enum so an unknown value 422s instead of silently
    matching nothing — the defect class this feature exists to remove (§17.8)."""

    item_exchange = "item_exchange"
    auction = "auction"
    courier = "courier"
    loan = "loan"
    unknown = "unknown"


# Contract types ESI never returns items for. The ship flag is derived from items,
# so a contract of one of these types is never a ship contract — which is why their
# segment counts are read with the ships-only filter lifted (Criterion 1.8).
ITEMLESS_CONTRACT_TYPES = frozenset({
    ContractType.courier.value,
    ContractType.loan.value,
    ContractType.unknown.value,
})

# The complement of ITEMLESS_CONTRACT_TYPES over the enum, derived rather than
# restated so a contract type can only ever be classified in one place. It lives
# beside the enum because both halves of the pipeline ask this question: the read
# path (which contracts can carry items, and so which segment counts lift the
# ships-only filter) and the ingestion writer (which contracts to fetch items FOR).
ITEM_BEARING_CONTRACT_TYPES = frozenset(
    contract_type.value for contract_type in ContractType
) - ITEMLESS_CONTRACT_TYPES


class SortableContractFields(str, Enum):
    """Fields that can be used for sorting contracts."""

    date_issued = "date_issued"
    date_expired = "date_expired"
    price = "price"
    collateral = "collateral"
    ship_name = "ship_name"
    volume = "volume"
    reward_per_volume = "reward_per_volume"
    jumps = "jumps"
    reward_per_jump = "reward_per_jump"
    days_to_complete = "days_to_complete"
    buyout = "buyout"


class SortDirection(str, Enum):
    asc = "asc"
    desc = "desc"


class ContractFilters(BaseModel):
    """
    Represents the available filters for the contracts endpoint.

    This Pydantic model serves as a pure data container for filter parameters.
    FastAPI uses it for dependency injection, automatically populating it from
    query parameters. This approach decouples the data schema from the API layer,
    allowing it to be safely instantiated in tests and other services.
    """

    # Text search
    search: Optional[StorableText] = Field(
        default=None,
        min_length=3,
        # Bounded: the box carries ship and contract names, and without a
        # ceiling arbitrary-length text binds into a double-wildcard ILIKE
        # over two columns on an anonymous endpoint.
        max_length=100,
        description="Case-insensitive search across contract title and ship name.",
    )
    # Numeric ranges
    min_price: Optional[float] = Field(default=None, ge=0, description="Minimum price.")
    max_price: Optional[float] = Field(default=None, ge=0, description="Maximum price.")
    min_collateral: Optional[float] = Field(
        default=None, ge=0, description="Minimum collateral."
    )
    max_collateral: Optional[float] = Field(
        default=None, ge=0, description="Maximum collateral."
    )
    # Blueprint attribute ranges. Each of the three families (runs, ME, TE) is one
    # correlated EXISTS over the contract's OFFERED items, so the bounds of a family
    # land on the same item while separate families may be satisfied by different
    # items (§3.1). A blueprint original omits `runs` rather than sending -1 (ESI-3),
    # so it matches no runs bound in either direction.
    min_runs: Optional[int] = Field(
        default=None,
        ge=-1,
        le=INTEGER_MAX,
        description=(
            "Minimum runs for BPCs. Matches contracts with at least one offered "
            "item satisfying every bound in this family."
        ),
    )
    max_runs: Optional[int] = Field(
        default=None,
        ge=-1,
        le=INTEGER_MAX,
        description=(
            "Maximum runs for BPCs. Matches contracts with at least one offered "
            "item satisfying every bound in this family."
        ),
    )
    min_me: Optional[int] = Field(
        default=None,
        ge=0,
        le=INTEGER_MAX,
        description=(
            "Minimum Material Efficiency for BPCs. Matches contracts with at least "
            "one offered item satisfying every bound in this family."
        ),
    )
    max_me: Optional[int] = Field(
        default=None,
        ge=0,
        le=INTEGER_MAX,
        description=(
            "Maximum Material Efficiency for BPCs. Matches contracts with at least "
            "one offered item satisfying every bound in this family."
        ),
    )
    min_te: Optional[int] = Field(
        default=None,
        ge=0,
        le=INTEGER_MAX,
        description=(
            "Minimum Time Efficiency for BPCs. Matches contracts with at least one "
            "offered item satisfying every bound in this family."
        ),
    )
    max_te: Optional[int] = Field(
        default=None,
        ge=0,
        le=INTEGER_MAX,
        description=(
            "Maximum Time Efficiency for BPCs. Matches contracts with at least one "
            "offered item satisfying every bound in this family."
        ),
    )
    # ID lists — bound as repeated query params via Annotated[ContractFilters, Query()]
    # in the endpoint (see pitfall FASTAPI-1: bare Depends() sends lists to the GET body).
    region_ids: Optional[List[IntegerColumnValue]] = Field(
        default=None, description="List of region IDs to filter by."
    )
    # NOTE: system_ids has PARTIAL coverage. Ingestion resolves start locations through
    # the public /universe/stations/ route, which answers for NPC stations only; a
    # contract in a player-owned Upwell structure keeps a NULL system and can never
    # match. A 5.9% sample of production (2026-08-01) put NPC stations at 99.80% of The
    # Forge's contracts, but that ratio is a property of THIS region — structure-based
    # trade dominates null/lowsec, so the unresolvable share rises sharply with coverage.
    # The list response's unknown_system_excluded field publishes the residual per query.
    system_ids: Optional[List[IntegerColumnValue]] = Field(
        default=None,
        description=(
            "List of solar system IDs to filter by. Partial coverage: contracts in NPC "
            "stations carry a resolved system, contracts in player-owned structures do "
            "not and never match. The response's unknown_system_excluded field reports "
            "how many results were dropped for that reason."
        ),
    )
    station_ids: Optional[List[BigIntegerColumnValue]] = Field(
        default=None, description="List of station IDs to filter by."
    )
    type_ids: Optional[List[IntegerColumnValue]] = Field(
        default=None, description="List of ship type IDs to filter by."
    )
    contract_type: Optional[List[ContractType]] = Field(
        default=None, description="Contract types to include (repeatable)."
    )
    # Taxonomy. One family, not two: a group belongs to a category, so both
    # predicates land on the SAME offered item (§3.1), which is also the only
    # pairing the cascading category -> group filter rail can produce.
    category_id: Optional[List[IntegerColumnValue]] = Field(
        default=None,
        description=(
            "Dogma category ids; matches contracts with at least one offered "
            "item in any of them."
        ),
    )
    group_id: Optional[List[IntegerColumnValue]] = Field(
        default=None,
        description=(
            "Dogma group ids, scoped within category_id when both are set (same "
            "offered item satisfies both)."
        ),
    )
    # Boolean
    is_bpc: Optional[bool] = Field(
        default=None, description="Filter for contracts containing blueprints (BPCs)."
    )
    is_ship_contract: Optional[bool] = Field(
        default=None,
        description="Filter for contracts flagged as ship contracts (contract-level flag).",
    )
    # Pagination
    page: int = Field(
        default=1,
        ge=1,
        le=MAX_PAGE,
        description="Page number.",
    )
    size: int = Field(
        default=50, ge=1, le=MAX_PAGE_SIZE, description="Number of items per page."
    )
    # Sorting
    sort_by: SortableContractFields = Field(
        default=SortableContractFields.date_issued, description="Field to sort by."
    )
    sort_direction: SortDirection = Field(
        default=SortDirection.desc, description="Sort direction."
    )

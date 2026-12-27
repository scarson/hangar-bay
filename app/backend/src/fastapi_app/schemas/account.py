# ABOUTME: Pydantic schemas for M3 saved searches — the extra="forbid" search_parameters model + CRUD request/response shapes.
# ABOUTME: search_parameters mirrors the frontend ContractSearch minus page; unknown keys are rejected at the boundary.
from datetime import datetime
from typing import Annotated, List, Literal, Optional

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    SecretStr,
    field_validator,
    model_validator,
)

from .contracts import (
    INTEGER_MAX,
    MAX_PAGE,
    MAX_PAGE_SIZE,
    ContractType,
    SortableContractFields,
    SortDirection,
    StorableText,
    require_storable,
)

# Upper bound for ISK price fields: 1e15, far above any real EVE price and well inside the
# NUMERIC(20,2) storage width, so a schema-valid price can never fail numeric persistence.
# Paired with allow_inf_nan=False so inf/NaN can't slip past the ge/le comparisons.
PRICE_CEILING = 1_000_000_000_000_000

# An id that fits the INTEGER columns it is compared with or stored in.
IntegerId = Annotated[PositiveInt, Field(le=INTEGER_MAX)]


class SavedSearchParameters(BaseModel):
    """Server-side validation model for a saved search's stored filter blob. Mirrors the
    frontend ContractSearch shape minus `page`; extra="forbid" rejects the wire-only
    `is_ship_contract`, `page`, and arbitrary junk (design §4.5). The type, taxonomy, and
    blueprint-attribute filters are held here because the contracts query honours them, and their
    lower bounds match ContractFilters. Its upper bounds, and its ban on NUL in `search`, are
    absent here because this model also reads stored rows; SavedSearchCreateParameters applies
    them to what may be written."""

    model_config = ConfigDict(extra="forbid")

    search: Optional[str] = Field(default=None, min_length=3)
    min_price: Optional[float] = Field(default=None, ge=0, le=PRICE_CEILING, allow_inf_nan=False)
    max_price: Optional[float] = Field(default=None, ge=0, le=PRICE_CEILING, allow_inf_nan=False)
    region_ids: Optional[List[PositiveInt]] = Field(default=None)
    contract_type: Optional[List[ContractType]] = Field(default=None)
    category_id: Optional[List[PositiveInt]] = Field(default=None)
    group_id: Optional[List[PositiveInt]] = Field(default=None)
    # -1 is ESI's absent-runs sentinel, so it is a legal bound rather than an underflow.
    min_runs: Optional[int] = Field(default=None, ge=-1)
    max_runs: Optional[int] = Field(default=None, ge=-1)
    min_me: Optional[int] = Field(default=None, ge=0)
    max_me: Optional[int] = Field(default=None, ge=0)
    min_te: Optional[int] = Field(default=None, ge=0)
    max_te: Optional[int] = Field(default=None, ge=0)
    is_bpc: Optional[bool] = Field(default=None)
    ships_only: bool = Field(default=True)
    size: int = Field(default=50, ge=1, le=100)
    sort_by: SortableContractFields = Field(default=SortableContractFields.date_issued)
    sort_direction: SortDirection = Field(default=SortDirection.desc)


class SavedSearchCreateParameters(SavedSearchParameters):
    """What a creation request may hold: the stored shape plus ContractFilters' limits on text and
    integers, so a search the contract list would reject is never saved. The limits live here
    rather than on the stored model because that model validates every read: one row beyond them
    would fail serialization and take its owner's whole list down with it (FASTAPI-3)."""

    search: Optional[StorableText] = Field(default=None, min_length=3, max_length=100)
    region_ids: Optional[List[IntegerId]] = Field(default=None)
    category_id: Optional[List[IntegerId]] = Field(default=None)
    group_id: Optional[List[IntegerId]] = Field(default=None)
    min_runs: Optional[int] = Field(default=None, ge=-1, le=INTEGER_MAX)
    max_runs: Optional[int] = Field(default=None, ge=-1, le=INTEGER_MAX)
    min_me: Optional[int] = Field(default=None, ge=0, le=INTEGER_MAX)
    max_me: Optional[int] = Field(default=None, ge=0, le=INTEGER_MAX)
    min_te: Optional[int] = Field(default=None, ge=0, le=INTEGER_MAX)
    max_te: Optional[int] = Field(default=None, ge=0, le=INTEGER_MAX)


def _trimmed_nonempty_name(value: str) -> str:
    value = value.strip()
    if not value:
        raise ValueError("name must not be empty")
    return require_storable(value)


class SavedSearchCreate(BaseModel):
    name: str = Field(..., max_length=100)
    search_parameters: SavedSearchCreateParameters

    _trim_name = field_validator("name")(_trimmed_nonempty_name)


class SavedSearchUpdate(BaseModel):
    name: str = Field(..., max_length=100)

    _trim_name = field_validator("name")(_trimmed_nonempty_name)


class SavedSearchSchema(BaseModel):
    id: int
    name: str
    search_parameters: SavedSearchParameters
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class WatchlistItemCreate(BaseModel):
    """Add-watchlist body: exactly one of type_id / type_name, plus optional max_price / notes."""

    type_id: Optional[IntegerId] = Field(default=None)
    type_name: Optional[StorableText] = Field(default=None, min_length=1, max_length=255)
    max_price: Optional[float] = Field(
        default=None, ge=0.01, le=PRICE_CEILING, allow_inf_nan=False,
        description="ISK; >= 0.01 when present.",
    )
    notes: Optional[StorableText] = Field(default=None, max_length=500)

    @field_validator("type_name", "notes")
    @classmethod
    def _strip_blank_to_none(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        v = v.strip()
        return v or None

    @model_validator(mode="after")
    def _exactly_one_identifier(self):
        if (self.type_id is None) == (self.type_name is None):
            raise ValueError("provide exactly one of type_id or type_name")
        return self


class WatchlistItemUpdate(BaseModel):
    """Partial update: omitted field preserves, explicit JSON null clears (via model_fields_set)."""

    max_price: Optional[float] = Field(default=None, ge=0.01, le=PRICE_CEILING, allow_inf_nan=False)
    notes: Optional[StorableText] = Field(default=None, max_length=500)


class WatchlistItemSchema(BaseModel):
    id: int
    type_id: int
    type_name: str
    max_price: Optional[float] = None
    notes: Optional[str] = None
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class NotificationSchema(BaseModel):
    id: int
    type: str
    message: str
    contract_id: Optional[int] = None
    watch_type_id: Optional[int] = None
    price: Optional[float] = None
    is_read: bool
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class NotificationSettingsSchema(BaseModel):
    watchlist_alerts_enabled: bool

    model_config = ConfigDict(from_attributes=True)


class DiscordWebhookUpdate(BaseModel):
    """The URL is a credential: SecretStr keeps it out of the model's repr."""

    url: SecretStr


class DiscordWebhookStatusSchema(BaseModel):
    """What the settings page may know. There is deliberately no URL, token or full id here."""

    available: bool = Field(
        ..., description="False while Discord delivery is switched off or not fully configured."
    )
    state: Literal["not_configured", "active", "disabled"]
    id_hint: Optional[str] = Field(None, description="Last four digits of the webhook id.")
    disabled_reason: Optional[Literal["gone", "unauthorized", "rejected"]] = None
    failing: bool = Field(False, description="True when the most recent attempt failed.")
    last_delivered_at: Optional[datetime] = None
    created_at: Optional[datetime] = None


class NotificationFilters(BaseModel):
    """Query-param model for GET /me/notifications/ — bind with Annotated[..., Query()] (FASTAPI-1)."""

    is_read: Optional[bool] = Field(default=None)
    page: int = Field(default=1, ge=1, le=MAX_PAGE)
    size: int = Field(default=50, ge=1, le=MAX_PAGE_SIZE)

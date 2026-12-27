from django.db.models import F, QuerySet
from django.db.models.lookups import IContains, PatternLookup

from .models import PropertyRecord

SORT_MAP = {
    "zipcode": "zipcode",
    "street_number": "street_number",
    "street_name": "street_name",
    "owner_name": "owner_name",
    "value": "value",
    "assessed_value": "assessed_value",
    "building_area": "building_area",
    "land_area": "land_area",
}


class _ILikeContains(PatternLookup):
    """Case-insensitive substring lookup using PostgreSQL ILIKE.

    Django's built-in ``__icontains`` emits ``UPPER(col) LIKE UPPER(...)``, which
    bypasses the raw-column ``pg_trgm`` GIN indexes created in migration 0011.
    """

    lookup_name = "ilike_contains"
    param_pattern = "%%%s%%"

    def as_postgresql(self, compiler, connection):
        lhs_sql, params = self.process_lhs(compiler, connection)
        rhs_sql, rhs_params = self.process_rhs(compiler, connection)
        params.extend(rhs_params)
        return f"{lhs_sql} ILIKE {rhs_sql}", params

    def as_sql(self, compiler, connection):
        return IContains(self.lhs, self.rhs).as_sql(compiler, connection)


def build_property_search_queryset(params: dict[str, str]) -> QuerySet:
    """Return a filtered and ordered PropertyRecord queryset based on search params.

    Only queryable records (residential and data-ready) are searchable, so every
    row offers links the comparables and report pages can honour.
    """

    qs = PropertyRecord.objects.queryable()

    address = params.get("address", "").strip()
    street_name = params.get("street_name", "").strip()
    zip_code = params.get("zip_code", "").strip()
    last_name = params.get("last_name", "").strip()
    first_name = params.get("first_name", "").strip()

    if address:
        qs = qs.filter(_ILikeContains(F("address"), address))
    if street_name:
        qs = qs.filter(_ILikeContains(F("street_name"), street_name))
    if zip_code:
        qs = qs.filter(_ILikeContains(F("zipcode"), zip_code))
    if last_name:
        qs = qs.filter(_ILikeContains(F("owner_name"), last_name))
    if first_name:
        qs = qs.filter(_ILikeContains(F("owner_name"), first_name))

    sort = params.get("sort", "zipcode")
    direction = params.get("dir", "asc")
    primary = SORT_MAP.get(sort, "zipcode")
    prefix = "-" if direction == "desc" else ""

    # The account number is unique. Without it, homes that tie, as the units of one building do, can
    # change places from page to page.
    return qs.order_by(f"{prefix}{primary}", "street_number", "street_name", "account_number")

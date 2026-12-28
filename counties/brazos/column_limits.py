"""Which numbers PostgreSQL stores in a column of a model, read from the model's fields.

A number that it refuses ends the whole write, so the Brazos imports ask here first. What
becomes of such a number is each import's own rule.
"""

from decimal import Decimal
from typing import cast

from django.db import connection, models

#: The most decimals that PostgreSQL reads, and the exponent from which it reads no number, not
#: even zero. Both apply before it rounds to a column's own decimals.
_MOST_DECIMALS = 16_383
_FIRST_UNREADABLE_EXPONENT = 1_073_741_823

#: A column holds the numbers between these two, which it does not hold itself.
Limits = tuple[Decimal | int, Decimal | int]


def limits_by_column(model: type[models.Model]) -> dict[str, Limits]:
    """The limits of each number column of ``model``."""
    limits: dict[str, Limits] = {}
    for field in model._meta.concrete_fields:
        if isinstance(field, models.DecimalField):
            # PostgreSQL rounds a half away from zero, so half of the last decimal below the
            # next power of ten is the first number that becomes too large.
            whole_digits = field.max_digits - field.decimal_places
            limit = Decimal(10) ** whole_digits - Decimal(5).scaleb(-field.decimal_places - 1)
            limits[field.name] = (-limit, limit)
        elif isinstance(field, models.IntegerField):
            smallest, largest = connection.ops.integer_field_range(field.get_internal_type())
            limits[field.name] = (smallest - 1, largest + 1)
    return limits


def fits_column(number: Decimal | int | None, limits: Limits) -> bool:
    """Whether PostgreSQL stores a finite ``number`` in the column with these ``limits``."""
    if number is None:
        return True
    low, high = limits
    if not low < number < high:
        return False
    # adjusted() is quick, and settles every number but those with an extreme exponent.
    return (
        isinstance(number, int)
        or -10_000 < number.adjusted() < 10_000
        or -_MOST_DECIMALS <= cast(int, number.as_tuple().exponent) < _FIRST_UNREADABLE_EXPONENT
    )

"""Staged homes and stored state for address-points.sh; run through ``manage.py shell``.

VERIFY_ACTION picks what to do, and VERIFY_FLAGS has the flags of the command.
"""

import os

from django.core.management import execute_from_command_line

from counties.brazos.models import (
    AddressPointEnrichmentAudit,
    CoordinateSource,
    PropertyAccount,
    PropertyImprovementDetail,
)
from counties.brazos.tests.fake_address_points import FakeAddressPoints, feature
from counties.common.models import ImportOperation

NO_POSITION = {
    "latitude": None,
    "longitude": None,
    "coordinate_source": "",
    "coordinate_source_year": None,
}
#: A point answers for the first home, the geocoder for the second, and neither for the third.
HOMES = {
    "BC0000000001": "21 HERON ST",
    "BC0000000002": "23 HERON ST",
    "BC0000000003": "25 HERON ST",
}
#: Homes with a parcel, for ``--check-accuracy``: how many metres north of the parcel their point
#: is, and its street type. BCAD's roll has "ST", so the last one is in the tier "no_street_type".
WITH_A_PARCEL = {
    "BC0000000004": (10, "ST"),
    "BC0000000005": (30, "ST"),
    "BC0000000006": (2000, "DR"),
}
METRES_IN_A_DEGREE = 111_195

action = os.environ["VERIFY_ACTION"]
homes = PropertyAccount.objects.filter(prop_id__in=HOMES).order_by("prop_id")

if action.startswith("stage"):
    for prop_id, address in HOMES.items():
        homes.filter(prop_id=prop_id).update(situs_address=address, living_area=None, **NO_POSITION)
    # The certified export knows the living area of the first home only.
    PropertyImprovementDetail.objects.filter(
        prop_id="BC0000000001", detail_description="MAIN AREA"
    ).update(detail_quantity=2150)
    if action == "stage-no-layer":
        PropertyAccount.objects.update(**NO_POSITION)
    print(f"{action}: {', '.join(HOMES)}")
elif action == "run":
    service = FakeAddressPoints(feature("21", "HERON", "ST", x=-96.33, y=30.63))
    for home in PropertyAccount.objects.filter(prop_id__in=WITH_A_PARCEL, latitude__isnull=False):
        metres, street_type = WITH_A_PARCEL[home.prop_id]
        service.features.append(
            feature(
                home.situs_address.split()[0],
                "GOLDEN",
                street_type,
                x=float(home.longitude),
                y=float(home.latitude) + metres / METRES_IN_A_DEGREE,
            )
        )
    service.geocoder.places["23 HERON ST"] = "Exact -96.335,30.635"
    # The command asks three times before it gives up.
    if os.environ["VERIFY_DOWN"] == "points":
        service.answers = [500] * 3
    elif os.environ["VERIFY_DOWN"] == "geocoder":
        service.geocoder.answers = [500] * 3
    with service.online():
        # As manage.py does it, so that the messages and the exit code are the operator's.
        execute_from_command_line(
            ["manage.py", "enrich_brazos_address_points", *os.environ["VERIFY_FLAGS"].split()]
        )
elif action == "state":
    for home in homes:
        print(
            "home     ",
            home.prop_id,
            (home.latitude, home.longitude),
            (home.coordinate_source, home.coordinate_source_year),
            "living area",
            home.living_area,
        )
    sources = (CoordinateSource.ADDRESS_POINT, CoordinateSource.STREET_GEOCODE)
    placed = PropertyAccount.objects.filter(coordinate_source__in=sources).order_by("prop_id")
    print("placed   ", list(placed.values_list("prop_id", flat=True)))
    operation = ImportOperation.objects.filter(intent__startswith="address_point").first()
    if operation is None:
        print("operation none")
    else:
        print("operation", str(operation.pk)[:8], operation.intent, operation.status)
        print("errors   ", operation.errors)
        print("measured ", operation.evidence.get("measured"))
        print("accuracy ", operation.evidence.get("accuracy"))
    audits = AddressPointEnrichmentAudit.objects.order_by("pk")
    print("audits   ", list(audits.values_list("target_year", "outcome", "updated_count")))
else:
    raise SystemExit(f"unknown VERIFY_ACTION {action!r}")

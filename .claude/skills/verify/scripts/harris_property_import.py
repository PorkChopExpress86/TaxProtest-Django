"""Synthetic sources and stored state for harris-property-import.sh, run in ``manage.py shell``.

VERIFY_ARGS holds the action and its arguments, already checked by the script. The HCAD
directories come from it too and lie inside the container, so nothing is written to the
checkout's ``counties/harris/var/``.
"""

import os
import tempfile
import zipfile
from pathlib import Path

import geopandas as gpd
from django.conf import settings
from django.contrib.auth import get_user_model
from shapely.geometry import Point

from counties.common import candidate_lifecycle
from counties.common.import_review import ImportReviewRejected
from counties.common.models import ImportCandidate, ImportOperation
from counties.harris.models import BuildingDetail, PropertyRecord
from counties.harris.source_catalog import DEFAULT_HCAD_SOURCE_CATALOG, HcadSourceId

SUBJECT = "HT0000000001"
OTHERS_VALUE, OTHERS_AREA = "350000", "2200"

action, *arguments = os.environ["VERIFY_ARGS"].split()


def write_zip(source_id: HcadSourceId, members: dict[str, str | bytes]) -> None:
    filename = DEFAULT_HCAD_SOURCE_CATALOG.source_for_id(source_id).filename
    archive = Path(settings.HCAD_DOWNLOAD_DIR) / filename
    archive.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as target:
        for name, content in members.items():
            target.writestr(name, content)


def table(*rows: tuple[str, ...]) -> str:
    return "".join("\t".join(row) + "\n" for row in rows)


def stage(year: str, value: str, area: str, *sources: str) -> None:
    # Leaving out a home that search shows would hold the import for a coverage review.
    homes = list(
        PropertyRecord.objects.queryable()
        .filter(latitude__isnull=False)
        .order_by("account_number")
        .values_list("account_number", "street_number", "latitude", "longitude")
    )
    if "property" in sources:
        header = "acct yr site_addr_1 site_addr_2 site_addr_3 str_num str state_class land_ar"
        rows = [
            (account, year, f"{number} Golden St", "Houston", "77040", number, "Golden St", "A1")
            + ("9000", value if account == SUBJECT else OTHERS_VALUE)
            for account, number, _, _ in homes
        ]
        write_zip(
            HcadSourceId.REAL_ACCOUNT_OWNER,
            {"real_acct.txt": table((*header.split(), "tot_appr_val"), *rows)},
        )
    if "building" in sources:
        buildings = [
            (account, "1", "A", "2005", area if account == SUBJECT else OTHERS_AREA)
            for account, *_ in homes
        ]
        rooms = [
            (account, "1", room, count)
            for account, *_ in homes
            for room, count in (("RMB", "4"), ("RMF", "2"))
        ]
        features = [(account, "1", "GAR") for account, *_ in homes]
        write_zip(
            HcadSourceId.REAL_BUILDING_LAND,
            {
                "building_res.txt": table(
                    ("acct", "bld_num", "qa_cd", "date_erected", "heat_ar"), *buildings
                ),
                "fixtures.txt": table(("acct", "bld_num", "type", "units"), *rooms),
                "extra_features.txt": table(("acct", "bld_num", "cd"), *features),
            },
        )
    if "gis" in sources:
        parcels = gpd.GeoDataFrame(
            {"HCAD_NUM": [account for account, *_ in homes]},
            geometry=[Point(longitude, latitude) for *_, latitude, longitude in homes],
            crs="EPSG:4326",
        ).to_crs("EPSG:2278")
        with tempfile.TemporaryDirectory() as folder:
            parcels.to_file(Path(folder) / "ParcelsCity.shp")
            write_zip(
                HcadSourceId.GIS_PARCELS,
                {path.name: path.read_bytes() for path in Path(folder).iterdir()},
            )
    print(f"staged    {year} {' '.join(sources)}: {len(homes)} homes, {SUBJECT} {value} {area}")


def apply(start: str = "") -> None:
    """Apply the newest Harris candidate whose id begins with ``start``, as the admin page does."""
    candidate = ImportCandidate.objects.filter(county="harris", pk__startswith=start).first()
    if candidate is None:
        raise SystemExit(f"no Harris candidate {start}")
    operator = get_user_model().objects.get(username="verify-admin")
    print("apply    ", str(candidate.pk)[:8], candidate.state)
    try:
        candidate_lifecycle.apply(candidate, user=operator, reason="Verification")
    except ImportReviewRejected as exc:
        raise SystemExit(f"refused   {exc}") from None


def state() -> None:
    subject = PropertyRecord.objects.filter(account_number=SUBJECT)
    area = BuildingDetail.objects.filter(account_number=SUBJECT, is_active=True)
    print("subject   value", *subject.values_list("value", flat=True), end="")
    print(", living area", *area.values_list("heat_area", flat=True))
    published = ImportCandidate.objects.filter(county="harris", state="published").first()
    print(
        "published", published and f"{str(published.pk)[:8]}, year {published.property_source_year}"
    )
    operation = ImportOperation.objects.filter(county="harris").first()
    if operation is None:
        print("operation none")
        return
    candidate = ImportCandidate.objects.filter(operation=operation).first()
    print("operation", str(operation.pk)[:8], operation.intent, operation.status, end="")
    print(f", requested {operation.requested_year}, candidate {candidate and candidate.state}")
    print("warnings ", operation.warnings)
    print("errors   ", operation.errors)


if action == "stage":
    year, value, area, *chosen = arguments
    stage(year, value, area, *(chosen or ("property", "building", "gis")))
elif action == "apply":
    apply(*arguments)
elif action == "state":
    state()
else:
    raise SystemExit(f"unknown action {action!r}")

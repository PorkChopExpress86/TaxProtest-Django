"""Synthetic sources and stored state for harris-property-import.sh, run in ``manage.py shell``.

VERIFY_ARGS holds the action and its arguments, already checked by the script. VERIFY_QUERY holds
the query of ``ends-before``, which can have spaces. The HCAD directories come from the environment
too and lie inside the container, so nothing is written to the checkout's
``counties/harris/var/``.
"""

import os
import signal
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path

import geopandas as gpd
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import execute_from_command_line
from django.db import connection
from shapely.geometry import Point

from counties.common import candidate_lifecycle
from counties.common.import_review import ImportReviewRejected
from counties.common.import_writers import recover_writer, writer_status
from counties.common.models import CountyWriter, ImportCandidate, ImportOperation
from counties.common.tests.lost_session import session_ends_before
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
            (account, "1", "1001", "A", "2005", area if account == SUBJECT else OTHERS_AREA)
            for account, *_ in homes
        ]
        rooms = [
            (account, "1", room, count)
            for account, *_ in homes
            for room, count in (("RMB", "4"), ("RMF", "2"), ("STY", "2"))
        ]
        features = [(account, "1", "GAR") for account, *_ in homes]
        conditions = [(account, "1", "PCR", "Good") for account, *_ in homes]
        write_zip(
            HcadSourceId.REAL_BUILDING_LAND,
            {
                "building_res.txt": table(
                    ("acct", "bld_num", "impr_tp", "qa_cd", "date_erected", "heat_ar"), *buildings
                ),
                "fixtures.txt": table(("acct", "bld_num", "type", "units"), *rooms),
                "extra_features.txt": table(("acct", "bld_num", "cd"), *features),
                "structural_elem1.txt": table(
                    ("acct", "bld_num", "type", "category_dscr"), *conditions
                ),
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


def interrupt(how: str, *command: str) -> None:
    """Send Ctrl-C to a real import while it holds the county writer.

    The import stands still meanwhile, so before it runs on, ``lost`` has ended its database
    session, and ``recovered`` has also freed its county writer. An import that either stopped in
    the middle of a query reports the closed connection, not Ctrl-C.
    """
    if (status := writer_status("harris")) != "Available":
        advice = "wait for that import to end" if status.startswith("Active") else "run: recover"
        raise SystemExit(f"the county writer is not free ({status}); {advice}")
    worker = subprocess.Popen(["python", "manage.py", *command])
    held = CountyWriter.objects.filter(county="harris", operation__writer_held_at__isnull=False)
    while (writer := held.first()) is None:
        if worker.poll() is not None:
            raise SystemExit("the import ended before it could be interrupted")
        time.sleep(0.01)
    worker.send_signal(signal.SIGSTOP)
    if how != "ctrl-c":
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s, 10000)", [writer.backend_pid])
    if how == "recovered":
        recover()
    worker.send_signal(signal.SIGINT)
    worker.send_signal(signal.SIGCONT)
    code = worker.wait()
    raise SystemExit(128 - code if code < 0 else code)  # as a shell reports the end by a signal


def ends_before(*command: str) -> None:
    """Run a real import whose database session ends just before the query in VERIFY_QUERY.

    It runs in this process, because the query is found on this process's connection.
    """
    with session_ends_before(os.environ["VERIFY_QUERY"]):
        execute_from_command_line(["manage.py", *command])


def recover() -> None:
    """Recover the county writer of a stopped import, as the admin page does."""
    writer = CountyWriter.objects.get(county="harris")
    if writer.operation is None:
        raise SystemExit("the county writer is free")
    recover_writer(writer.operation, actor="verify-admin", reason="Verification")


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
    print("ended    ", operation.finished_at is not None)
    print("writer   ", writer_status("harris"))


if action == "stage":
    year, value, area, *chosen = arguments
    stage(year, value, area, *(chosen or ("property", "building", "gis")))
elif action == "apply":
    apply(*arguments)
elif action == "interrupt":
    interrupt(*arguments)
elif action == "ends-before":
    ends_before(*arguments)
elif action == "recover":
    recover()
elif action == "state":
    state()
else:
    raise SystemExit(f"unknown action {action!r}")

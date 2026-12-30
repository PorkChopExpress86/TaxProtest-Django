"""Fixture builders for Brazoria tests: real-shaped PACS lines, archives, shapefiles, xlsx."""

from __future__ import annotations

import io
import tempfile
import zipfile
from collections.abc import Callable, Mapping
from pathlib import Path
from xml.sax.saxutils import escape

from counties.brazoria.parsers.pacs import (
    ENTITY_INFO_DESCRIPTION,
    IMPROVEMENT_DETAIL_ATTR_DESCRIPTION,
    IMPROVEMENT_DETAIL_DESCRIPTION,
    IMPROVEMENT_INFO_DESCRIPTION,
    INFO_DESCRIPTION,
    LAND_DETAIL_DESCRIPTION,
)

YEAR = 2026
PROP = "000000010013"
COMP_PROPS = ("000000020001", "000000020002", "000000020003")


def _line(length: int, fields: dict[tuple[int, int], str], fill: str = " ") -> str:
    chars = [fill] * length
    for (start, end), value in fields.items():
        value = str(value)[: end - start]
        chars[start : start + len(value)] = value
    return "".join(chars)


def info_line(
    prop_id: str = PROP,
    year: int = YEAR,
    *,
    owner: str = "TARGET OWNER",
    situs_number: str = "100",
    situs_street: str = "MAIN",
    situs_suffix: str = "ST",
    situs_city: str = "ANGLETON",
    situs_zip: str = "77515",
    total_value: int = 300000,
    land_value: int = 50000,
    improvement_value: int = 250000,
    homestead_cap: int = 0,
    circuit_breaker_cap: int = 0,
    property_type: str = "R",
    assessed_value: int = 300000,
) -> str:
    return _line(
        9714,
        {
            (0, 12): prop_id,
            (12, 17): property_type.ljust(5),
            (17, 22): f"0{year}",
            (608, 678): owner,
            (693, 753): "PO BOX 1",
            (753, 813): "",
            (813, 873): "",
            (873, 923): "ANGLETON",
            (923, 973): "TX",
            (978, 983): "77515",
            (1039, 1049): "",
            (1049, 1099): situs_street,
            (1099, 1109): situs_suffix,
            (1109, 1139): situs_city,
            (1139, 1149): situs_zip,
            (1795, 1810): f"{land_value:015d}",
            (1810, 1825): f"{0:015d}",
            (1825, 1840): f"{improvement_value:015d}",
            (1840, 1855): f"{0:015d}",
            (1930, 1945): f"{homestead_cap:015d}",
            (1945, 1960): f"{assessed_value:015d}",
            (4213, 4227): f"{total_value:014d}",
            (4459, 4474): situs_number,
            (4474, 4479): "",
            (9067, 9082): f"{circuit_breaker_cap:015d}",
        },
    )


def land_line(
    prop_id: str = PROP,
    year: int = YEAR,
    *,
    seq: int = 1,
    acreage: str = "0.2500",
    land_value: int = 50000,
    code: str = "S1",
    description: str = "PRIMARY SITE",
) -> str:
    acres = int(float(acreage) * 10000)
    return _line(
        199,
        {
            (0, 12): prop_id,
            (12, 16): str(year),
            (16, 28): f"{seq:012d}",
            (28, 32): code,
            (38, 63): description,
            (69, 83): f"{acres:014d}",
            (140, 154): f"{land_value:014d}",
        },
    )


def improvement_info_line(
    prop_id: str = PROP,
    year: int = YEAR,
    *,
    imp_id: str = "000000000001",
    improvement_type: str = "R",
    description: str = "Residential",
) -> str:
    return _line(
        114,
        {
            (0, 12): prop_id,
            (12, 16): str(year),
            (16, 28): imp_id,
            (28, 31): improvement_type,
            (38, 49): description,
        },
    )


def improvement_detail_line(
    prop_id: str = PROP,
    year: int = YEAR,
    *,
    imp_id: str = "000000000001",
    seq: int = 1,
    description: str = "MAIN AREA",
    class_code: str = "4",
    year_built: int = 1980,
    area: str = "2000.00",
    value: str = "200000.00",
) -> str:
    return _line(
        622,
        {
            (0, 12): prop_id,
            (12, 16): str(year),
            (16, 28): imp_id,
            (28, 40): f"{seq:012d}",
            (50, 75): description,
            (75, 85): class_code,
            (85, 89): f"{year_built:04d}",
            (93, 108): area,
            (108, 122): value,
        },
    )


def attr_line(
    prop_id: str = PROP,
    year: int = YEAR,
    *,
    imp_id: str = "000000000001",
    seq: int = 1,
    attribute_type: str,
    attribute_value: str,
) -> str:
    return _line(
        87,
        {
            (0, 12): prop_id,
            (12, 16): str(year),
            (16, 28): imp_id,
            (28, 40): f"{seq:012d}",
            (52, 77): attribute_type,
            (77, 87): attribute_value,
        },
    )


def entity_info_line(
    prop_id: str = PROP,
    year: int = YEAR,
    *,
    entity_id: str = "000000000049",
    entity_code: str = "CAD",
    entity_name: str = "BRAZORIA CENTRAL APPRAISAL DISTRICT",
    assessed: int = 300000,
    taxable: int = 300000,
    market: int = 300000,
    appraised: int = 300000,
    hs: int = 0,
    ov65: int = 0,
    dp: int = 0,
) -> str:
    return _line(
        3005,
        {
            (0, 12): prop_id,
            (12, 17): f"0{year}",
            (41, 53): entity_id,
            (53, 63): entity_code.ljust(10),
            (63, 113): entity_name,
            (148, 163): f"{assessed:015d}",
            (163, 178): f"{taxable:015d}",
            (298, 313): f"{hs:015d}",
            (313, 328): f"{ov65:015d}",
            (328, 343): f"{dp:015d}",
            (388, 403): f"{market:015d}",
            (403, 418): f"{appraised:015d}",
        },
    )


def write_cad_files(
    extract_dir: Path,
    *,
    year: int = YEAR,
    identities: tuple[str, ...] = (PROP,),
    with_entities: bool = True,
    owner: str = "TARGET OWNER",
    assessed: int = 300000,
    property_types: Mapping[str, str] | None = None,
    shared_owner: str | None = None,
    assessed_values: Mapping[str, int] | None = None,
    living_areas: Mapping[str, int] | None = None,
) -> None:
    """``property_types`` sets the type of each property it names; the others are ``R``.

    ``assessed_values`` and ``living_areas`` do the same for the assessed value, else ``assessed``,
    and the living area in whole square feet, else 2,500. A fifth of it is the second storey.

    ``shared_owner`` gives every property that one owner name.
    """
    extract_dir.mkdir(parents=True, exist_ok=True)
    owners = {
        prop: shared_owner or (owner if prop == PROP else f"OWNER {index}")
        for index, prop in enumerate(identities)
    }
    types = property_types or {}
    (extract_dir / INFO_DESCRIPTION.filename).write_text(
        "\n".join(
            info_line(
                prop,
                year,
                owner=owners[prop],
                situs_number=str(100 + index),
                property_type=types.get(prop, "R"),
            )
            for index, prop in enumerate(identities)
        )
        + "\n",
        encoding="utf-8",
    )
    (extract_dir / LAND_DETAIL_DESCRIPTION.filename).write_text(
        "\n".join(land_line(prop, year, seq=index + 1) for index, prop in enumerate(identities))
        + "\n",
        encoding="utf-8",
    )
    (extract_dir / IMPROVEMENT_INFO_DESCRIPTION.filename).write_text(
        "\n".join(improvement_info_line(prop, year) for prop in identities) + "\n",
        encoding="utf-8",
    )
    detail_rows = []
    attr_rows = []
    for prop in identities:
        area = (living_areas or {}).get(prop, 2500)
        upstairs = area // 5
        detail_rows.append(improvement_detail_line(prop, year, seq=1, area=f"{area - upstairs}.00"))
        detail_rows.append(
            improvement_detail_line(
                prop,
                year,
                seq=2,
                description="MAIN AREA 2 STORY",
                area=f"{upstairs}.00",
                value="50000.00",
            )
        )
        attr_rows.append(
            attr_line(prop, year, attribute_type="Exterior Wall", attribute_value="R1")
        )
        attr_rows.append(attr_line(prop, year, attribute_type="Foundation", attribute_value="1"))
        attr_rows.append(attr_line(prop, year, attribute_type="Plumbing", attribute_value="10"))
    (extract_dir / IMPROVEMENT_DETAIL_DESCRIPTION.filename).write_text(
        "\n".join(detail_rows) + "\n", encoding="utf-8"
    )
    (extract_dir / IMPROVEMENT_DETAIL_ATTR_DESCRIPTION.filename).write_text(
        "\n".join(attr_rows) + "\n", encoding="utf-8"
    )
    values = dict.fromkeys(identities, assessed) | dict(assessed_values or {})
    if with_entities:
        (extract_dir / ENTITY_INFO_DESCRIPTION.filename).write_text(
            "\n".join(
                entity_info_line(
                    prop,
                    year,
                    entity_code=code,
                    entity_id=f"{idx:012d}",
                    assessed=values[prop],
                    taxable=values[prop],
                    market=values[prop],
                    appraised=values[prop],
                )
                for prop in identities
                for idx, code in ((49, "CAD"), (50, "GBC"))
            )
            + "\n",
            encoding="utf-8",
        )
    else:
        (extract_dir / ENTITY_INFO_DESCRIPTION.filename).write_text("", encoding="utf-8")


def write_cad_archive(
    path: Path,
    *,
    year: int = YEAR,
    identities: tuple[str, ...] = (PROP,),
    prefix: str = "2026-07-23_003457_",
    assessed: int = 300000,
    property_types: Mapping[str, str] | None = None,
    shared_owner: str | None = None,
    assessed_values: Mapping[str, int] | None = None,
    living_areas: Mapping[str, int] | None = None,
) -> Path:
    with tempfile.TemporaryDirectory() as tmp:
        extract = Path(tmp) / str(year)
        write_cad_files(
            extract,
            year=year,
            identities=identities,
            assessed=assessed,
            property_types=property_types,
            shared_owner=shared_owner,
            assessed_values=assessed_values,
            living_areas=living_areas,
        )
        with zipfile.ZipFile(path, "w") as archive:
            for source in sorted(extract.iterdir()):
                archive.write(source, prefix + source.name)
    return path


def edit_member(archive: Path, filename: str, edit: Callable[[list[str]], list[str]]) -> None:
    """Rewrite the lines of the one file of a zip whose name ends in ``filename``."""
    with zipfile.ZipFile(archive) as source:
        members = {name: source.read(name) for name in source.namelist()}
    (member,) = (name for name in members if name.endswith(filename))
    lines = edit(members[member].decode().splitlines())
    members[member] = ("\n".join(lines) + "\n").encode()
    with zipfile.ZipFile(archive, "w") as target:
        for name, content in members.items():
            target.writestr(name, content)


def write_parcel_zip(path: Path, rows: list[dict[str, object]], *, crs: bool = True) -> Path:
    """Write a zipped parcel shapefile in EPSG:2278, which is what BCAD's layer is in.

    A row's parcel is a small square around its ``longitude`` and ``latitude``, or its ``shape``:
    a geometry in longitude and latitude, or None for a row without one. ``plane_shape`` gives the
    geometry in EPSG:2278 itself, so in exact feet. Rows with ``x_coord`` and ``y_coord`` give the
    layer BCAD's coordinate columns. ``crs=False`` leaves out the ``.prj``.
    """
    import geopandas as gpd
    from shapely.geometry import Point, box

    def parcel(row: dict[str, object]):
        if "plane_shape" in row:
            return row["plane_shape"]
        if "shape" in row:
            return gpd.GeoSeries([row["shape"]], crs=4326).to_crs(2278).iloc[0]
        centre = Point(row.get("longitude", -95.43), row.get("latitude", 29.17))
        x, y = gpd.GeoSeries([centre], crs=4326).to_crs(2278).iloc[0].coords[0]
        return box(x - 25, y - 25, x + 25, y + 25)

    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        data = {
            "prop_id": [row["prop_id"] for row in rows],
            "situs_disp": [row.get("situs", "100 MAIN ST") for row in rows],
            "state_cd": [row.get("state_cd", "A1") for row in rows],
            "file_as_na": [row.get("owner", "TARGET OWNER") for row in rows],
            "prop_type_": [row.get("prop_type", "R") for row in rows],
            "simple_geo": [row.get("geo", "GEOTEST") for row in rows],
            "legal_desc": [row.get("legal", "LOT 1") for row in rows],
        }
        if any("x_coord" in row for row in rows):
            data["X_COORD"] = [row.get("x_coord") for row in rows]
            data["Y_COORD"] = [row.get("y_coord") for row in rows]
        gdf = gpd.GeoDataFrame(
            data, geometry=[parcel(row) for row in rows], crs=2278 if crs else None
        )
        shape = folder / "PARCELS_W_OWNER.shp"
        gdf.to_file(shape)
        with zipfile.ZipFile(path, "w") as archive:
            for source in sorted(folder.iterdir()):
                archive.write(source, source.name)
    return path


def write_xlsx_bytes(rows: list[list[object]]) -> bytes:
    def col(index: int) -> str:
        result = ""
        index += 1
        while index:
            index, rem = divmod(index - 1, 26)
            result = chr(ord("A") + rem) + result
        return result

    def cell(row_index: int, col_index: int, value: object) -> str:
        ref = f"{col(col_index)}{row_index + 1}"
        if value is None:
            return ""
        if isinstance(value, (int, float)):
            return f'<c r="{ref}"><v>{value}</v></c>'
        return f'<c r="{ref}" t="inlineStr"><is><t>{escape(str(value))}</t></is></c>'

    sheet_rows = "".join(
        f'<row r="{i + 1}">' + "".join(cell(i, j, v) for j, v in enumerate(row)) + "</row>"
        for i, row in enumerate(rows)
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        f"<sheetData>{sheet_rows}</sheetData></worksheet>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Entities" sheetId="1" r:id="rId1"/></sheets></workbook>'
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/></Relationships>'
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        archive.writestr("xl/workbook.xml", workbook)
        archive.writestr("xl/_rels/workbook.xml.rels", rels)
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
    return out.getvalue()

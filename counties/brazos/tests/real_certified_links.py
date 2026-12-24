"""Every ``.zip`` link on BCAD's certified-data page, read from the live page on 2026-12-23.

Each entry is a link's text and address, in page order. Keep their spelling: 2019 says
``CERTIFED``, and 2020, 2021 and 2024 say ``CERTIFICATION``.
"""

from __future__ import annotations

UPLOADS = "https://brazoscad.org/wp-content/uploads"

#: The layout of the export files. It holds spreadsheets and PDFs, and no export.
LAYOUT_2026 = (
    "File Layout Reference – Updated 7.2026",
    f"{UPLOADS}/2026/08/2026-Export-Layout-as-of-7.-2026.zip",
)

#: The certified export of each year.
CERTIFIED_LINKS = {
    2026: (
        "Download 2026 Certified Data",
        f"{UPLOADS}/2026/08/2026-CERTIFIED-ROLL-TOTALS-ALL-ENTITIES.zip",
    ),
    2025: ("Download 2025 Certified Data", f"{UPLOADS}/2025/08/2025-CERTIFIED-EXPORT.zip"),
    2024: ("Download 2024 Certified Data", f"{UPLOADS}/2024/08/2024-CERTIFICATION-EXPORT.zip"),
    2023: ("Download 2023 Certified Data", f"{UPLOADS}/2023/08/2023-CERTIFIED-EXPORT.zip"),
    2022: ("Download 2022 Certified Data", f"{UPLOADS}/2023/08/2022-CERTIFIED-DATA-DOWNLOAD.zip"),
    2021: ("Download 2021 Certified Data", f"{UPLOADS}/2023/08/2021-CERTIFICATION-EXPORT.zip"),
    2020: ("Download 2020 Certified Data", f"{UPLOADS}/2023/08/2020-CERTIFICATION-EXPORTS-1.zip"),
    2019: (
        "Download 2019 Certified Data",
        f"{UPLOADS}/2023/08/2019-CERTIFED-APPRAISAL-EXPORT-1.zip",
    ),
    2018: ("Download 2018 Certified Data", f"{UPLOADS}/2023/08/2018-Certified-All-Detail.zip"),
    2017: ("Download 2017 Certified Data", f"{UPLOADS}/2023/08/2017-Certified-Export.zip"),
    2016: ("Download 2016 Certified Data", f"{UPLOADS}/2023/08/Brazos-2016-Certified-Export.zip"),
}

#: The whole page, which lists the 2026 layout before the 2026 export.
PAGE_LINKS = [LAYOUT_2026, *CERTIFIED_LINKS.values()]

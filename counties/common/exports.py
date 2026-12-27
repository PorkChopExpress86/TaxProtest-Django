"""CSV and PDF rendering shared by every county's protest report."""

from __future__ import annotations

import csv
import io
import textwrap
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from django.http import HttpResponse

from counties.common.analysis import (
    ComparableShortfall,
    ProtestCompRow,
    ProtestEvidenceDossier,
)
from counties.common.cap_explanation import CapExplanation
from counties.common.contracts import Column, CountyProfile, Subject
from counties.common.tax_impact import TaxImpactResult

#: Leading characters a spreadsheet would evaluate as a formula.
CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

#: Minimum non-space characters in a text filter before a bulk export is allowed.
EXPORT_MIN_TEXT_FILTER_LENGTH = 3

#: Hard ceiling on rows in a search-results export.
EXPORT_CSV_MAX_ROWS = 50_000

#: Records that a search-results export holds in memory at once, with all that belongs to them.
EXPORT_CSV_PART_ROWS = 2_000


@dataclass(frozen=True)
class ExportDocument:
    """Neutral container for rendered reports and exports."""

    filename: str
    content_type: str
    payload: bytes

    def to_response(self) -> HttpResponse:
        response = HttpResponse(self.payload, content_type=self.content_type)
        safe = self.filename.replace('"', "").replace("\\", "").replace("\r", "").replace("\n", "")
        response["Content-Disposition"] = f'attachment; filename="{safe}"'
        return response


def csv_safe_text(value: Any) -> str:
    """Neutralise spreadsheet formula injection in exported free text."""
    text = str(value or "")
    if text.startswith(CSV_FORMULA_PREFIXES):
        return f"'{text}"
    return text


def has_meaningful_export_filter(profile: CountyProfile, params: Mapping[str, str]) -> bool:
    """Guard bulk exports behind a filter narrow enough to be a real search."""
    if profile.export_zip_filter:
        zip_code = str(params.get(profile.export_zip_filter, "")).strip()
        # Text after a whole ZIP, as in a ZIP+4, only narrows the search.
        if len(zip_code) >= 5 and zip_code[:5].isdigit():
            return True

    for name in profile.export_text_filters:
        value = params.get(name, "")
        if len("".join(str(value).split())) >= EXPORT_MIN_TEXT_FILTER_LENGTH:
            return True

    return False


def render_search_csv(
    columns: Sequence[Column],
    rows: Iterable[Mapping[str, Any]],
    filename: str = "property_search.csv",
) -> ExportDocument:
    """Render search results table to an ExportDocument using the county's column set."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([column.label for column in columns])

    numeric_formats = {"currency", "sqft", "acres", "ppsf", "number"}
    for row in rows:
        record = []
        for column in columns:
            value = row.get(column.key)
            if value is None or value == "":
                record.append("")
            elif column.format in numeric_formats:
                record.append(value)
            else:
                record.append(csv_safe_text(value))
        writer.writerow(record)

    return ExportDocument(
        filename=filename,
        content_type="text/csv",
        payload=buffer.getvalue().encode("utf-8"),
    )


def _build_protest_csv_doc(
    subject: Subject,
    comp_rows: Sequence[ProtestCompRow],
    tax_impact: TaxImpactResult,
    history_warning: str = "",
    comparable_shortfall: ComparableShortfall | None = None,
    cap_explanation: CapExplanation | None = None,
) -> ExportDocument:
    buffer = io.StringIO()
    writer = csv.writer(buffer)

    header = [
        "address",
        "similarity_score",
        "similarity_label",
        "living_area_sqft",
        "bedrooms",
        "bathrooms",
        "year_built",
        "quality_code",
        "condition_code",
        "assessed_value",
        "value_per_sqft",
        "delta_vs_subject_per_sqft",
        "score_breakdown",
    ]
    header += [
        "tax_year_used",
        "tax_impact_completeness",
        "current_tax_owed",
        "median_tax_owed",
        "estimated_tax_savings",
        "tax_impact_warnings",
        "property_source_year",
        "assessment_history_availability",
        "comparable_shortfall",
        "cap_explanation",
    ]
    writer.writerow(header)
    shortfall_text = comparable_shortfall.message if comparable_shortfall else ""

    for entry in comp_rows:
        comp = entry.comp
        ppsf = entry.value_per_sqft
        delta = entry.delta
        row = [
            csv_safe_text(comp.address),
            f"{comp.similarity_score:.1f}",
            comp.match_label,
            f"{comp.living_area:.0f}" if comp.living_area else "",
            comp.bedrooms if comp.bedrooms is not None else "",
            f"{float(comp.bathrooms):.1f}" if comp.bathrooms else "",
            comp.year_built or "",
            csv_safe_text(comp.quality_code) if comp.quality_code else "",
            csv_safe_text(comp.condition_code) if comp.condition_code else "",
            f"{float(comp.assessed_value):.2f}" if comp.assessed_value else "",
            f"{ppsf:.2f}" if ppsf is not None else "",
            f"{delta:.2f}" if delta is not None else "",
            entry.breakdown_summary,
        ]
        row += [
            tax_impact.tax_year or "",
            tax_impact.completeness,
            f"{float(tax_impact.current_tax_owed):.2f}" if tax_impact.may_show_totals else "",
            f"{float(tax_impact.median_tax_owed):.2f}" if tax_impact.may_show_totals else "",
            f"{float(tax_impact.estimated_savings):.2f}" if tax_impact.may_show_totals else "",
            " | ".join(tax_impact.warnings),
            subject.tax_year or "Not recorded",
            csv_safe_text(history_warning),
            shortfall_text,
            cap_explanation.text if cap_explanation else "",
        ]
        writer.writerow(row)
    if not comp_rows and comparable_shortfall:
        # One notice-only row, so a file with no comparables still states the shortfall.
        writer.writerow(
            [shortfall_text if name == "comparable_shortfall" else "" for name in header]
        )

    safe_key = str(subject.key).replace('"', "").replace("\\", "")
    return ExportDocument(
        filename=f"protest_analysis_{safe_key}.csv",
        content_type="text/csv",
        payload=buffer.getvalue().encode("utf-8"),
    )


def render_protest_csv(dossier: ProtestEvidenceDossier) -> ExportDocument:
    """Render a completed protest evidence dossier to a CSV ExportDocument."""
    return _build_protest_csv_doc(
        subject=dossier.subject,
        comp_rows=dossier.comp_rows,
        tax_impact=dossier.tax_impact,
        history_warning=dossier.history_notice,
        comparable_shortfall=dossier.comparable_shortfall,
        cap_explanation=dossier.cap_explanation,
    )


# --------------------------------------------------------------------------- PDF


def _pdf_escape(text: Any) -> str:
    return str(text or "").replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


PDF_LINES_PER_PAGE = 38

#: Characters per line for a notice the PDF has to break itself: ``simple_pdf`` does not wrap.
PDF_NOTICE_WIDTH = 80

#: Points from the left margin, where ``simple_pdf`` starts a line, to a right margin as wide.
PDF_TEXT_WIDTH = 468

#: Each character's advance in the PDF's Helvetica, in thousandths of the font size (Adobe's
#: published metrics). A character not listed counts as the widest.
_HELVETICA_WIDTHS = {
    character: width
    for width, characters in (
        (222, "'`ijl"),
        (260, "|"),
        (278, " !,./:;I[\\]ft"),
        (333, "()-r"),
        (334, "{}"),
        (355, '"'),
        (389, "*"),
        (469, "^"),
        (500, "Jckvsxyz"),
        (556, "#$0123456789?L_abdeghnopqu"),
        (584, "+<=>~"),
        (611, "FTZ"),
        (667, "&ABEKPSVXY"),
        (722, "CDHNRUw"),
        (778, "GOQ"),
        (833, "Mm"),
        (889, "%"),
        (944, "W"),
        (1015, "@"),
    )
    for character in characters
}

#: The most comparables the evidence PDF lists, so the report stays about one page. The
#: renderer owns this layout policy; when the dossier holds more, the PDF says so.
PDF_COMPARABLE_CAP = 10


def simple_pdf(lines: Sequence[str], lines_per_page: int = PDF_LINES_PER_PAGE) -> bytes:
    """A minimal paginated PDF of left-aligned Helvetica text.

    Hand-rolled rather than pulled from a rendering library: the evidence report
    is a flat list of lines, and this keeps the image free of a native toolchain.
    Automatically chunks lines into pages to prevent vertical boundary overflow.
    """
    raw_lines = list(lines)
    if not raw_lines:
        pages_lines = [[]]
    else:
        pages_lines = [
            raw_lines[i : i + lines_per_page] for i in range(0, len(raw_lines), lines_per_page)
        ]

    page_count = len(pages_lines)
    objects: list[bytes] = []

    # Object 1: Catalog
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")

    # Object 2: Pages tree (kids are objects 4, 6, 8, ...)
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(page_count))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {page_count} >>".encode("ascii"))

    # Object 3: Helvetica font definition
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")

    # Objects for each page: Page object followed by Content stream object
    for i, page_lines in enumerate(pages_lines):
        content_obj_id = 4 + 2 * i + 1
        page_obj = (
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_obj_id} 0 R >>"
        ).encode("ascii")
        objects.append(page_obj)

        text_commands = ["BT", "/F1 12 Tf", "72 760 Td"]
        for line_index, line in enumerate(page_lines):
            if line_index:
                text_commands.append("0 -18 Td")
            text_commands.append(f"({_pdf_escape(line)}) Tj")
        text_commands.append("ET")
        stream = "\n".join(text_commands).encode("latin-1", errors="replace")

        stream_obj = (
            f"<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream"
        )
        objects.append(stream_obj)

    output = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for number, payload in enumerate(objects, start=1):
        offsets.append(len(output))
        output.extend(f"{number} 0 obj\n".encode("ascii"))
        output.extend(payload)
        output.extend(b"\nendobj\n")
    xref_offset = len(output)
    output.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    output.extend(b"0000000000 65535 f \n")
    for offset in offsets[1:]:
        output.extend(f"{offset:010d} 00000 n \n".encode("ascii"))
    output.extend(
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    return bytes(output)


def _pdf_text_width(line: str) -> float:
    """How many points wide ``simple_pdf`` prints ``line``, at its font size of 12."""
    return sum(_HELVETICA_WIDTHS.get(character, 1015) for character in line) * 12 / 1000


def _notice_lines(text: str) -> list[str]:
    """``text`` broken into lines that stay inside the page.

    ``PDF_NOTICE_WIDTH`` characters of a sentence fit, but as many capitals, as in a list of
    taxing units, do not. Such a notice breaks sooner.
    """
    width = PDF_NOTICE_WIDTH
    lines = textwrap.wrap(text, width)
    while any(_pdf_text_width(line) > PDF_TEXT_WIDTH for line in lines):
        width -= 1
        lines = textwrap.wrap(text, width)
    return lines


def _history_heading(profile: CountyProfile) -> str:
    """The history section's heading, with the county's note on what its first value is."""
    note = profile.history_value_note
    kind = profile.history_value_kind.lower()
    return f"Assessment History ({kind} value is {note})" if note else "Assessment History"


def _value_and_change(kind: str, value: Any, change: Any) -> str:
    value_text = f"${float(value):,.0f}" if value else "-"
    change_text = f"{change}%" if change is not None else "-"
    return f"{kind} {value_text}, YoY {change_text}"


def _history_year_lines(profile: CountyProfile, row: Mapping[str, Any]) -> list[str]:
    """One history year: its two values and cap status, or why it has no record."""
    year = row["tax_year"]
    coverage_status = row.get("coverage_status")
    if coverage_status == "not_yet_assessed":
        return [f"{year}: Not yet assessed"]
    if coverage_status == "unavailable":
        reason = f": {row['coverage_reason']}" if row.get("coverage_reason") else ""
        return textwrap.wrap(
            f"{year}: Unavailable{reason}", PDF_NOTICE_WIDTH, subsequent_indent="    "
        )

    # "Value" is left off both kinds, to keep a year on one line.
    first = _value_and_change(
        profile.history_value_kind, row.get("assessed_value"), row.get("increase_percent")
    )
    capped = _value_and_change(
        "Capped", row.get("capped_value"), row.get("capped_increase_percent")
    )
    cap_text = row["cap_status"]["label"] if row.get("cap_status") else "-"
    return [f"{year}: {first}, {capped}, {cap_text}"]


def _build_protest_pdf_doc(
    profile: CountyProfile,
    subject: Subject,
    comp_rows: Sequence[ProtestCompRow],
    history_rows: Sequence[Mapping[str, Any]],
    tax_impact: TaxImpactResult,
    comparable_count: int,
    tax_totals_notice: str,
    comparable_shortfall: ComparableShortfall | None = None,
    history_notice: str = "",
    cap_explanation: CapExplanation | None = None,
) -> ExportDocument:
    assessed = subject.assessed_value
    lines = [
        f"{profile.display_name} Property Tax Protest Evidence Report",
        f"{profile.key_label}: {subject.key}",
        f"Property: {subject.address_line}",
        f"Assessed Value: ${float(assessed):,.0f}" if assessed else "Assessed Value: unavailable",
    ]
    if subject.living_area:
        lines.append(f"Living Area: {float(subject.living_area):,.0f} sqft")
        if subject.value_per_sqft is not None:
            lines.append(f"Subject Value/Sqft: ${subject.value_per_sqft:,.2f}")
    lines.append(f"Property Source Year: {subject.tax_year or 'Not recorded'}")
    if history_notice:
        lines.extend(_notice_lines(history_notice))

    if history_rows:
        lines.append("")
        lines.append(_history_heading(profile))
        for row in history_rows:
            lines.extend(_history_year_lines(profile, row))

    if comp_rows or comparable_shortfall:
        lines.append("")
        lines.append("Comparable Evidence")
        if comparable_shortfall:
            lines.extend([comparable_shortfall.headline, comparable_shortfall.guidance])
        if comparable_count > PDF_COMPARABLE_CAP:
            lines.append(
                f"Showing the {PDF_COMPARABLE_CAP} closest of {comparable_count} comparables"
            )
        for entry in comp_rows[:PDF_COMPARABLE_CAP]:
            comp = entry.comp
            ppsf = entry.value_per_sqft
            ppsf_text = f", ${ppsf:,.2f}/sqft" if ppsf is not None else ""
            lines.append(f"{comp.address}: score {float(comp.similarity_score):.1f}{ppsf_text}")

    lines.extend(
        [
            "",
            "Tax Impact (Estimated)",
            f"Tax Year Used: {tax_impact.tax_year or '-'} ({tax_impact.completeness})",
        ]
    )
    if tax_impact.may_show_totals:
        lines.extend(
            [
                f"Current Taxes Owed: ${float(tax_impact.current_tax_owed):,.2f}",
                f"Median-Scenario Taxes Owed: ${float(tax_impact.median_tax_owed):,.2f}",
                f"Estimated Annual Savings: ${float(tax_impact.estimated_savings):,.2f}",
            ]
        )
    else:
        lines.extend(_notice_lines(tax_totals_notice))
    if cap_explanation:
        lines.extend(_notice_lines(cap_explanation.text))
    if tax_impact.warnings:
        lines.extend(_notice_lines(f"Warnings: {' | '.join(tax_impact.warnings)}"))

    pdf_bytes = simple_pdf(lines)
    safe_key = str(subject.key).replace('"', "").replace("\\", "")
    return ExportDocument(
        filename=f"protest_analysis_{safe_key}.pdf",
        content_type="application/pdf",
        payload=pdf_bytes,
    )


def render_protest_pdf(
    profile: CountyProfile,
    dossier: ProtestEvidenceDossier,
) -> ExportDocument:
    """Render a completed protest evidence dossier to a PDF ExportDocument."""
    return _build_protest_pdf_doc(
        profile=profile,
        subject=dossier.subject,
        comp_rows=dossier.comp_rows,
        history_rows=dossier.history,
        tax_impact=dossier.tax_impact,
        comparable_count=dossier.comparable_count,
        tax_totals_notice=dossier.tax_totals_notice,
        comparable_shortfall=dossier.comparable_shortfall,
        history_notice=dossier.history_notice,
        cap_explanation=dossier.cap_explanation,
    )

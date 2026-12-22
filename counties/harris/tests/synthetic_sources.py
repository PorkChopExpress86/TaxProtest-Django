"""Synthetic HCAD source files for Harris import tests (ADR-0017)."""

from __future__ import annotations

from pathlib import Path

from counties.harris.source_catalog import REAL_ACCT_MEMBER_PATH


def write_synthetic_real_acct(root: str | Path, count: int) -> Path:
    """Write ``count`` residential accounts as the catalog's property member under ``extracted``."""
    source = Path(root) / "extracted" / REAL_ACCT_MEMBER_PATH
    source.parent.mkdir(parents=True, exist_ok=True)
    lines = ["acct\tsite_addr_1\tsite_addr_3\tstate_class\ttot_appr_val"]
    for i in range(count):
        acct = f"P{i:07d}"
        lines.append(f"{acct}\t{i} MAIN ST\t77001\tA1\t{250000 + (i % 50000)}")
    source.write_text("\n".join(lines) + "\n", encoding="latin-1")
    return source

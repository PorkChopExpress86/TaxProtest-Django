"""Shorten a candidate's stored evidence for an operator's page; the evidence itself never changes.

Coverage names every property a candidate gains, loses or excludes, so a whole county's evidence
runs to tens of megabytes (#321).
"""

import json
from collections import Counter
from collections.abc import Mapping
from itertools import islice
from typing import Any

SAMPLE_SIZE = 10
"""How many properties or exclusion reasons an outcome shows."""

ENTRY_LIMIT = 100
"""How many entries of any other list or mapping are shown."""


def evidence_summary(evidence: Mapping[str, Any]) -> dict[str, Any]:
    """Return what the page shows: the coverage decision's reasons, its counts, and the rest."""
    coverage = evidence.get("coverage") or {}
    return {
        "hard_failures": coverage.get("hard_failures", []),
        "review_reasons": coverage.get("review_reasons", []),
        "outcomes": [
            _outcome(name, outcome) for name, outcome in coverage.get("outcomes", {}).items()
        ],
        "other": json.dumps(
            _abridged({key: value for key, value in evidence.items() if key != "coverage"}),
            indent=2,
            ensure_ascii=False,
        ),
    }


def _outcome(name: str, outcome: Mapping[str, Any]) -> dict[str, Any]:
    excluded = outcome["exclusion_reasons"]
    reasons = Counter("; ".join(reasons) for reasons in excluded.values())
    shown = reasons.most_common(SAMPLE_SIZE)
    return {
        "name": name,
        "supported": outcome["supported"],
        "unavailable_reason": outcome["unavailable_reason"],
        "prior_ready": outcome["prior_ready"],
        "total_ready": outcome["total_ready"],
        "added": outcome["additions"],
        "added_sample": outcome["added_identities"][:SAMPLE_SIZE],
        "lost": outcome["unexplained_loss"],
        "lost_sample": outcome["lost_identities"][:SAMPLE_SIZE],
        "excluded": len(excluded),
        "exclusion_reasons": shown,
        "more_reasons": len(reasons) - len(shown),
    }


def _abridged(value: Any) -> Any:
    """Copy ``value``, replacing the entries past the limit in each list or mapping by a count."""
    if isinstance(value, Mapping):
        shown = {key: _abridged(entry) for key, entry in islice(value.items(), ENTRY_LIMIT)}
        if len(value) > ENTRY_LIMIT:
            shown["…"] = f"{len(value) - ENTRY_LIMIT:,} more"
        return shown
    if isinstance(value, list):
        entries = [_abridged(entry) for entry in value[:ENTRY_LIMIT]]
        if len(value) > ENTRY_LIMIT:
            entries.append(f"… {len(value) - ENTRY_LIMIT:,} more")
        return entries
    return value

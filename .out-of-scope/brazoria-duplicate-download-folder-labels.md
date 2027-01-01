# Failing on duplicate BCAD download folder labels

`download_links` in `counties/brazoria/portal.py` stores pCloud folder links in a dictionary keyed by
their cleaned label (`links[label] = _absolute_address(...)`). If two pCloud links on BCAD's downloads
page ever share the same cleaned label, the second silently overwrites the first.

## Why this is out of scope

No duplicate labels have been observed on BCAD's downloads page. `download_links` was checked by reading
only during triage of #667, and BCAD's published folders each carry a distinct label. Adding duplicate-key
rejection and error-handling paths for a condition that does not occur on the live site adds code for no
observed failure.

What would change this decision: BCAD publishing two pCloud folder links with the same cleaned label, or a
refactor of `download_links` that already needs to track multiple links per label.

## Prior requests

- #711: "Two BCAD download folders with one label: the first is dropped without a word"

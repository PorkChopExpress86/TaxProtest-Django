---
status: accepted
---

# Import preview validates retained source files

For both counties, a validated import preview must fully validate the exact
retained source files intended for application without publishing database
changes. This requires more acquisition and validation work than source
discovery, but gives operators evidence tied to the intended inputs; it does not
prove that later database publication will succeed.

Implementation status, December 2026: Harris preview runs source validation and
writes no data. The Brazos property-import dry run retains the selected CAD files
and runs the full CAD preflight on them, and inspects the GIS source when the
request includes it.

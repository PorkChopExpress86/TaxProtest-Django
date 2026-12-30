---
status: accepted
---

# Similarity math is shared; pair scoring stays county-owned

Harris and Brazos carried identical copies of the pure similarity helpers, the
tuning curves, score assembly, label bands, and the nearest-properties distance
query, while an unused shared module claimed they lived once. Issue #9 kept the
county similarity engines separate because they were coupled to county models;
its own principle is to reuse what is model-agnostic, and the pure math is.

The pure math lives once in common code and both counties use it. The tuning
curves are shared named constants; a county that needs different tuning defines
its own constant and justifies the difference under ADR-0003. Each county keeps
its own factor list, weights, quality semantics, candidate pre-filters, and pair
scorer. Brazos pair scoring is pure: it reads facts loaded in bulk with a fixed
number of queries and never queries per pair. Brazos improvement facts are
never keyed by `imp_id` alone, because `imp_id` repeats across properties.

The refactor is score-neutral, proved by golden results captured first. Known
behaviour differences stay as they are and each needs its own approved change:
Brazos building-free scoring when neither property has a characteristics row,
eligibility filtering after truncation, the Harris living-area window and
half-building rule versus Brazos, and two Harris primary-building rules. Those
county differences are recorded as unclassified rather than source-justified.

**Amended 2026-12-26 (#477):** the two Harris primary-building rules are no longer a difference.
Since ff9bb84 the subject and the candidates both use the account's active building with the lowest
id. That commit was a performance change without the approval asked for above; the decision on #477
accepts its rule. The other differences in the list stay.

**Amended 2026-12-28 (#558):** the Harris living-area window and the living-area score use the total
area of all the home's buildings (`PropertyRecord.building_area`), for the subject and the candidates,
because HCAD's value covers all of them. The first active building's heated area stands in when there
is no total. The other building facts still come from the first building (#477). The window itself
stays a county difference.

A home without matches still gets comparables, on the comparables page only. When the search finds
no comparable at the page's minimum score, the page shows the three closest matches, says so, and gives
no recommendation and no percentile, whatever they score: this is common code, for both counties. Harris
looks for them inside the window, and outside it only when the window holds no home at all. The protest
report uses neither, because a home of twice the size can
score above its minimum of 70.

**Amended 2026-12-28 (#580, #601):** eligibility filtering after truncation is no longer a county
difference. The comparables lookups of Brazos and Brazoria drop the homes that are not
comparable-ready or not in the subject's comparison mode first, and only then cut the list to the
maximum number of results. A lookup returns fewer only when the search found fewer such homes. Which homes the
search reaches (`NEARBY_PROPERTIES_CAP`) and how they score stay as they are.

A shared scoring engine driven by per-county factor sets was rejected for now:
with two counties it would move county grade and condition semantics into common
code. Revisit it when a third county arrives or a second factor-level divergence
appears. Similarity results stay dictionaries.

**Amended 2026-12-29 (#619):** the third county has arrived. Brazoria has a scorer of its own,
`counties/brazoria/similarity.py`, with the weights of Brazos. A shared scoring engine stays rejected,
because the counties still differ in where their facts come from and in when a pair is compared as land
only ([SIMILARITY.md](../guides/SIMILARITY.md#3-building-free-scoring)).

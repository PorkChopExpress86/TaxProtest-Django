# TaxProtest-Django

TaxProtest-Django analyzes Texas property-tax protests across county-owned ETL
paths and a shared web surface for Harris, Brazos and Brazoria counties.

## Deployment

**Deployment-complete revision**:
The Git revision whose deployment plan finished successfully. A safe `SKIP`
plan can make a revision deployment-complete without a rebuild.
_Avoid_: deployed HEAD, running revision

**Target revision**:
The fetched `origin/main` revision evaluated by a deployment plan.
_Avoid_: remote HEAD, checkout revision

## Harris row translation

**Translated row**:
The result of interpreting one Harris HCAD source record, which `hcad_fast`
produces. It has an explicit loadable, skipped, or invalid status.
_Avoid_: COPY row, transformed dictionary

**Lossless read**:
A source cell the Harris translator reads without truncating, defaulting,
nulling or dropping it, and that fits its database column. Harris source
validation fails an import with any non-blank cell that is not a lossless read.
_Avoid_: valid numeric, parseable value

**Harris import plan**:
The explicit selection of property, building, and GIS stages for one Harris
refresh, including the completeness expectations appropriate to that selection.
_Avoid_: scope string, flag combination

**Harris completeness check**:
The Harris rule that judges whether a property dataset is complete enough for the stages a Harris import plan selected: residential-only rows, active buildings, room counts, coordinates and readiness, each within its tolerance. It judges whichever dataset it is pointed at, a candidate during an import or the published data when an operator runs it. A failure blocks the candidate and cannot be approved in review.
_Avoid_: data validation, integrity check, contract validation

**Within-tolerance gap**:
A completeness shortfall the Harris completeness check reports and records as evidence that does not block the import, because it is inside its tolerance. A gap past its tolerance is a completeness failure.
_Avoid_: completeness warning, soft failure

**HCAD source catalog**:
The authoritative identity, acquisition and extracted-layout facts for HCAD
source archives used by Harris imports: each source's catalog id, archive,
extract-directory name and declared members, relative to any root a caller
holds. A source with no catalog id is rejected.
_Avoid_: per-caller archive manifest, hard-coded source alias, per-caller
directory name

**HCAD source reading**:
The one interpretation of an extracted HCAD tabular source for an import: which
declared catalog members feed which dataset, and the Translated rows each yields.
It also gives the building facts (room counts, story heights and conditions), read once.
Source validation and the staged load both consume the same reading.
_Avoid_: source walker, file discovery, schema resolver

**HCAD source check**:
A scheduled comparison of HCAD's posted property file with the published one. It
warns the operator when HCAD's is newer, or when HCAD has posted the next year's
files, and loads nothing.
_Avoid_: refresh, import, source validation

## Brazos annual refresh

**Annual refresh**:
The complete current-year Brazos property snapshot: a year-matched certified
CAD rebuild followed by GIS enrichment, available only after both persistence
stages commit. It keeps the positions that an Address-point enrichment gave to
homes whose address is unchanged and that have no parcel in the new layer.
_Avoid_: CAD load, GIS load, partial refresh

**BCAD source check**:
A scheduled comparison of the certified export and GIS archive that BCAD offers
with the published ones, and of BCAD's adopted tax rates for the published year
with the stored ones. It warns the operator when BCAD offers another file, one of
a newer year or other rates, and loads nothing.
_Avoid_: refresh, import, source validation

**Coordinate enrichment**:
A non-annual update that adds only parcel coordinates to an existing CAD year
from an earlier BCAD certified GIS release, retaining the actual source year.
It may advance readiness only for an active Partial property import with older
coordinate provenance; it never reclassifies an import, substitutes for an
Annual refresh, or supplies tax impact.
_Avoid_: GIS refresh, annual refresh, current-year snapshot

**Coordinate enrichment outcome**:
The observed result of one Coordinate enrichment request: analyzed, applied,
or rejected with its measured evidence.
_Avoid_: Annual refresh status, GIS stage metric, silent dry run

**Coordinate enrichment audit**:
A durable county-owned record of one applied Coordinate enrichment, including
safe coverage evidence and the update count. An analysis or a rejection leaves
its evidence on the Import operation only.
_Avoid_: source archive, coordinate cache, command log

**Address-point enrichment**:
A non-annual update that adds coordinates to the active property snapshot's
year, for the properties that own a residential improvement and have no
coordinates, from Brazos County's 911 address points and then from the US Census
geocoder, unless the request leaves the geocoder out. A property that it places
and that has no living area also gets the
one in the certified export. It records the source of every coordinate it
writes; it never creates an Annual refresh and never supplies tax impact. A later
import with parcel data keeps its positions, and one without loses them.
_Avoid_: Coordinate enrichment, GIS refresh, geocoding

**Address-point enrichment outcome**:
The observed result of one Address-point enrichment request: analyzed, applied,
or rejected with its measured evidence. A check of the accuracy, on homes that
have a parcel, places none and is no such outcome.
_Avoid_: Coordinate enrichment outcome, Annual refresh status, silent dry run

**Address-point enrichment audit**:
A durable county-owned record of one applied Address-point enrichment, with its
measured evidence and its update count. An analysis or a rejection leaves its
evidence on the Import operation only.
_Avoid_: Coordinate enrichment audit, source archive, command log

**Coordinate source**:
Which of three sources gave a Brazos property its position. BCAD's certified parcel
layer gives a point inside the property's parcel. The county's 911 address points
give the site point of its address. The US Census geocoder gives a place on the
street, worked out from the house number without the unit, so the units of one
building share it. The parcel layer's position replaces the other two, and the
geocoder is asked only about what the address points do not place. A position that
a later import keeps also keeps its source and source year.
_Avoid_: coordinate quality, geocode for a parcel or an address point

## Shared protest analysis

**Protest evidence dossier**:
The complete, source-backed package of comparable properties, equity math,
tax impact estimates, and assessment-history availability notices required for
an ARB hearing on one subject property. Every printed surface (report page,
CSV, PDF) states the comparable count or truncation, tax completeness with its
warnings, assessment-history availability, any assessment history difference, the
cap explanation (whether a win at the comparable median would lower the taxable
value for this year, and if not why), and any comparable shortfall, except that
the CSV for a report with no comparables is a single notice-only row that states
the count and shortfall only.
_Avoid_: report context, view data, protest tuple

**Assessment history gap**:
A year in the five ending with the property's source year that has no assessed
value and that the assessment-history availability notice names. A missing year
after the earliest assessed one is always a gap. An older one is a gap only when
the county recorded its coverage as unavailable, so years that may predate the
property, such as before new construction, are not called gaps.
_Avoid_: blank history year, missing history

**Assessment history difference**:
A report year for which the assessment history and the published property record
both hold a value and the two are not equal. It does not show which of them is
newer or right. The two are loaded separately, so a report states the difference
and sends the reader to the appraisal district. The operator's history check is
wider: it also counts a value that only one side holds, so it says that the two
do not match.
_Avoid_: stale history, outdated history, assessment history gap, year mismatch

**Comparable shortfall**:
A Protest evidence dossier for a report-ready property that finds fewer than
three comparables at the chosen minimum score. The dossier states the shortfall
and points to lowering the minimum score, or says that the score is already at
its lowest, instead of presenting a thin estimate as complete.
_Avoid_: not report-ready, empty report, one-comparable estimate

**Value basis**:
Whether a county's assessed value, on the property, its comparables and its
assessment history, is market value or already after any cap: market for Harris,
capped for Brazos and Brazoria. Each county states it once.
_Avoid_: taxed basis, assessed value as one meaning for every county

**Capped value**:
A year's value after any cap and before exemptions, shown beside the cap status
in the assessment history. The value basis says where it is: the appraised value
for Harris, and the assessed value for Brazos and Brazoria, whose appraised value
is before any cap. A year without one shows a dash, never market value.
_Avoid_: taxable value, appraised value for every county

**Harris cap flag**:
HCAD's mark that a cap holds a year's value below market. It does not name the
cap.
_Avoid_: homestead flag, cap type

## County ETL parity

**Outcome readiness**:
The source-backed eligibility of a county property for a specific shared
tax-protest outcome. Qualified data may support search, comparables, or equity
reports while tax impact remains unavailable with explicit missing-capability
reasons; an incomplete dollar calculation is never complete tax impact.
_Avoid_: import success, all-or-nothing readiness

**Qualified replacement**:
A replacement property dataset that has passed the source and outcome-readiness
checks required for publication. Until it qualifies, the previous qualified
dataset remains available to shared reads, except when a First load starts over
(ADR-0030).
_Avoid_: partially committed replacement, latest loaded rows

**Validated import preview**:
Full source validation of the exact retained files intended for application,
without publishing database changes. Database publication remains untested.
_Avoid_: source discovery, successful apply, publication guarantee

**Coverage exception**:
An explicitly reviewed authorization to publish an otherwise qualified property
replacement despite an unexplained material drop in outcome-ready coverage.
_Avoid_: successful validation, silent override

**Recovery import**:
An explicitly requested reimport of retained sources to restore a prior dataset,
subject to the ordinary source, readiness, coverage, and publication rules. Each
file is checked against the year it was imported as, because a dataset can hold
stages of different years.
_Avoid_: snapshot toggle, validation bypass, one-click rollback

**Source-aware ETL parity**:
A county's equivalent safe delivery of a shared tax-protest outcome using only
verified source semantics, with unsupported data reported explicitly.
_Avoid_: schema parity, field parity, feature parity

**Import operation**:
One audited county import request run under the county writer reservation, with
a single classified status. Every county data mutation happens inside one; a
failure after its publication commits is a warning, never a failed import.
_Avoid_: job, task, run

**First load**:
The loading of everything that a county still lacks, until its homes, map data,
exemptions, tax rates and assessment history are published (ADR-0030 says what it
can end without). Each county has its own, and it is completed once. It can take several Import operations and several
starts of the containers.
_Avoid_: first import, initial import, setup, seeding

**First import**:
A property import that runs while no published home of its county is ready for any
outcome. There can be several, for example when one fails. It can be a step of a
First load, but is not another word for it.
_Avoid_: first load, initial load

**Cut-off step**:
A step of a First load that was stopped from outside while it ran, by a restart, a
kill or a power loss. A county whose First load began from empty can then start
over; one that already had published homes only repeats the step (ADR-0030). A step that ended by itself with an
error is a failed step, after which the county keeps what it has.
_Avoid_: failed import, crashed import, incomplete import

**Import disposition**:
What a finished Import operation did to its county's published data, read from
the operation's own classified status: published, already applied, held for an
operator, or failed, and whether the import was incomplete. A preview, which
writes nothing, is previewed. Derived, never stored.
_Avoid_: outcome, import success, result status, workflow state

**Candidate state**:
The persisted position of a candidate in the Candidate lifecycle: preparing,
prepared, awaiting review, blocked, approved, rejected, published, or
superseded. It is a separate vocabulary from an Import operation's status.
_Avoid_: candidate status, workflow state, import status

**Candidate transition**:
A move of a candidate from one Candidate state to another. Only the Candidate
lifecycle makes one, and it sets the state, the timestamp that belongs to it,
and for a retired state the drop of the staged schema, together in one
transaction.
_Avoid_: status update, state change, manual toggle

**Retired candidate**:
A blocked, rejected, published or superseded candidate. It can no longer be
approved or published, so it has no staged schema. A blocked one can still be
rejected, which is how an operator releases its retained sources.
_Avoid_: dead candidate, closed candidate, archived candidate

**Held candidate**:
A prepared, awaiting-review, or blocked candidate that an Import operation left
unpublished for an operator; published data is unchanged. An import whose
comparison with the published homes needs a review (ADR-0010) is held, so
holding is an expected result, not a failure.
_Avoid_: failed import, stuck import, pending import

**Incomplete import**:
A best-effort Harris import that loaded some sources but not others. Its
candidate is held as blocked and nothing is published. It is not a Partial
property import.
_Avoid_: partial success, partial publication

**Candidate lifecycle**:
The shared preparation, qualification, review, publication, and recovery of a
county property candidate inside an Import operation. It asks each county only
through its registered county candidate port and never interprets county sources.
After a publication it also stores what the county's history check says, if the
County registration has one.
_Avoid_: import framework, shared ETL, cross-county importer

**County registration**:
The one declaration a county makes so shared Import operation code can reach
the county facts it cannot derive: its county candidate port, writer
reservation identity, warning source, and managed source locations. It may also
give a history check: a reader that says after a publication whether the
published values match the county's assessment history, and that cannot change or
stop the publication. It declares facts and readers only, never sources, parsing,
readiness, or a runner. An unregistered county is rejected before any Import
operation is recorded.
_Avoid_: county config, county plugin, ETL registry

**Candidate staging**:
The county-neutral database isolation mechanism that provisions a temporary
PostgreSQL candidate schema, mirrors production table definitions, names, grants
and sequences, and facilitates atomic publication cutover, which exchanges
county-owned tables whole (ADR-0025). A load that replaces every staged row,
or the certified roll of one tax year, writes before the secondary indexes exist
and builds them last (ADR-0027). The
schema lives only while its candidate can still be reviewed or published: the
lifecycle drops it once the candidate is published, superseded, rejected, or
blocked.
_Avoid_: ETL framework, cross-county staging, table swap script

**Brazos property import**:
The county-owned operation that prepares and classifies a requested Brazos
property snapshot without changing the annual-refresh source contract. Its GIS
source is year-matched; older GIS belongs only to Coordinate enrichment.
_Avoid_: ETL command, shared county importer, CAD loader

**Preflight-qualified CAD stage**:
A certified CAD source with the complete expected PACS file set, matching
source year, and verified layout and key integrity. Every whole number in it is
plain digits, and every number that the import stores fits its column. Only this
source may publish a detailed Brazos property snapshot.
_Avoid_: parseable archive, partial CAD archive, best-effort load

**PACS file description**:
The single statement of one certified PACS file: its name, fixed-width layout,
required fields and identity key. CAD inspection (which enforces preflight
rules) and persistence both read it, as does the assessment-history import for
the entity-information file, and the descriptions together are the complete
expected PACS file set.
_Avoid_: ingest spec, preflight spec, layout table

**Partial property import**:
A preflight-qualified Brazos CAD snapshot published without year-matched
certified GIS, with its missing capabilities explicit. It becomes the active
snapshot for outcomes it is ready for; it is not an Annual refresh or failure.
_Avoid_: annual refresh, failed CAD load, current GIS snapshot

**Brazos property import outcome**:
The classification of a property import: completed after CAD and year-matched
GIS commit, partial after qualified CAD commits without that GIS, or failed
when no active snapshot changes. Cleanup warnings do not change the outcome.
_Avoid_: Annual refresh status, CAD stage metric, cleanup failure

**Brazos active snapshot**:
The one detailed Brazos property snapshot durably published by a completed or
partial preflight-qualified import; every shared read uses it and never falls
back to older detailed facts. Only that import's publication transaction may
supersede it, except that a First load that starts over deletes it (ADR-0030).
Otherwise its outcome and source-year provenance remain immutable for audit.
_Avoid_: raw archive history, latest row, all-year read model, manual toggle

**Brazos readiness**:
The measured, source-backed eligibility of an active Brazos property record,
using its snapshot’s source facts, for a specific shared tax-protest outcome:
search-ready needs identity plus owner or address, and an account type other
than mineral or personal property; comparable-ready needs coordinates and
sufficient property facts; report-ready adds assessed value
and living area; tax-impact-ready adds matching-year exemptions and rates.
_Avoid_: data ready, residential flag, annual refresh

**Brazos readiness projection**:
The immutable county-owned read result for an active snapshot: per-property
capabilities and reasons, coordinate provenance, and the fixed history view.
Shared search, comparable, report, and tax reads consume it rather than choosing
years or eligibility independently. The subject read takes the account in the
active snapshot's year and judges no readiness. Coverage qualification and the
web surface apply the same rule, so both give the same answer.
_Avoid_: view-specific year selection, duplicated readiness query

**Comparable-ready**:
An active Brazos property with provenance-bearing coordinates and either
positive living area plus two independent comparison facts, or positive land
area for the land-only mode. Both subject and candidate qualify in the same
mode.
_Avoid_: location-only record, similarity score cutoff, residential flag

**Report-ready**:
An active comparable-ready Brazos property with positive assessed value and
living area in a snapshot holding at least three other same-mode
comparable-ready properties with those values, judged from source facts with no
distance or similarity score. It promises that enough equity evidence exists,
not how many comparables a dossier finds at a chosen minimum score.
_Avoid_: report template render, one-comparable estimate, tax impact,
similarity score cutoff, search result count

**Tax-impact-ready**:
An active report-ready Brazos property with matching-year jurisdiction and
exemption rows plus an adopted rate for every applicable levying unit. Its tax
impact never borrows another year or presents a partial dollar total.
_Avoid_: newest costable year, partial tax total, equity result

**Non-levying unit**:
A taxing unit on a county's jurisdiction rows that levies no ad valorem tax, such
as a tax increment reinvestment zone or the appraisal district. It needs no
adopted rate and adds no tax. Only the county's evidence-backed list makes a unit
non-levying (ADR-0019).
_Avoid_: zero-rate unit, unit whose rate is missing

**Partial unit**:
A taxing unit that covers only part of a property, so its base is a share of the whole
property's value. Tax impact takes the same share of a target value for it.
_Avoid_: partial tax impact, unit whose exemptions lower its base

**Brazos historical coverage**:
The durable county-owned record of assessment-history years that independently
pass or fail entity-information preflight, with availability and a failure
category per source year. The failure category is stored operator vocabulary;
users read its coverage reason instead. An unavailable older year does not
prevent qualified history or the active detailed snapshot. A year's
assessment-history rows exist only while its coverage is available: a later import
that rejects the year's source makes it unavailable and removes those rows, and
a failure to obtain the source leaves an available year as it was.
_Avoid_: all-or-nothing history batch, active property snapshot

**Brazos history view**:
A fixed five-year window ending with the active snapshot year, where every year
is shown as available, unavailable with its coverage reason, or not yet
assessed. A coverage reason is a plain-language sentence, never the stored
failure category, and a category without a sentence reads as unverified. It
never silently substitutes a shorter run of latest records.
_Avoid_: latest five rows, collapsed history gap

**Harris readiness**:
The source-backed eligibility of a published Harris record for a shared outcome:
search-ready is residential and data-ready; comparable-ready adds coordinates;
report-ready adds positive assessed value and living area within a qualifying
pool of at least three comparables plus the subject; tax-impact-ready adds
matching-year jurisdiction and exemption rows for the published source year and
an adopted rate for every applicable levying unit. Tax-impact-ready does not
promise tax totals: the report still withholds them when the tax rows are for
another property value than the published one.
_Avoid_: has location, data-ready flag alone, published year recorded

**Harris readiness projection**:
The county-owned rule that judges one Harris record's facts against dataset
facts. Coverage qualification applies it to every record; the Harris web surface
applies it to one property with bounded queries, so both give the same answer.
_Avoid_: view-specific capability check, second readiness query

## Brazoria County intake

**Brazoria parcel-layer as-of provenance**:
The retrieval date and source identity recorded for BCAD's monthly current parcel
layer, which is not a tax-year-certified GIS archive. It qualifies location and
class evidence without claiming year-matched certified GIS.
_Avoid_: certified GIS year, rolling value year

**Brazoria annual refresh**:
A qualified Brazoria certified-roll replacement combined with the current parcel
layer's location evidence. It always combines the two: the Partial property import
is a separate, explicit request. Its certified property values and building facts
come only from the roll.
_Avoid_: GIS refresh, annual GIS match

## Operational risk verification

**Structural layout verification**:
The automated pure-stream assertion of PDF page objects, line-count chunking,
and coordinate boundaries without running a headless browser or rasterizing pixels.
_Avoid_: visual screenshot test, headless browser render, pixel diff

**Synthetic candidate stress**:
A high-volume synthetic record dataset used in CI to test chunking and outcome
qualification without depending on multi-gigabyte external downloads.
_Avoid_: full production download test, manual smoke run, mock-only test

**Deployment readiness verification**:
The automated pre- and post-deployment validation of unapplied database migrations,
database connectivity, the presence of a fixed list of core tables, Celery beat task
schedule bindings, and collected static files before or after applying a deployment plan.
_Avoid_: container ping, basic SELECT 1, manual deploy check

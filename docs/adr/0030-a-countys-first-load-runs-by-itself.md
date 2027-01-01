---
status: accepted
---

# A county's first load runs by itself, and starts over when it is cut off

Decided on 2026-12-31. When the containers start, each county without data loads everything it
needs: homes, map data, exemptions, tax rates and five years of assessment history. It downloads and
publishes them, and no person approves or checks anything. This is not built yet: issue #690
specifies it. Until it is released, a start loads only the Harris homes, buildings and map data,
before the site answers, and every other step is a command that someone has to know.

**When it ends.** A first load belongs to one county, and ends when all of these are published. A
history year that the source does not offer, or a rate that is not adopted or posted yet, is noted
and does not keep it open. Map data that is not offered yet does keep it open, and so does a history
year whose file is damaged or refused. After the end, only the ordinary rules apply, and nothing
here ever runs for that county again.

**Cut off, or failed.** The two are treated differently on purpose:

- When a running step is *cut off* (a restart, a kill, a power loss), the next start removes that
  county's data and begins again, unless every part turns out to be there. A clean restart was
  chosen over resuming, because it needs no judgement about what a half-finished load left behind.
  The price is accepted: homes that the site already showed disappear until they are loaded again.
  This is an exception to ADR-0008: the county's published candidate becomes superseded although no
  other one replaces it.
- When a step *fails*, or its data is not offered yet, the county keeps what was published. The step
  is tried three times, an hour apart, and again at the next start.

**What is never removed.** The removal applies only to a county that the first load itself began
from empty and has not finished, or that has no published homes when its first load begins. In the
second case it removes what earlier imports left: rates, history, downloaded files, and the staged
data of waiting or approved candidates, which become rejected without a person. A county that has
any published home when its first load begins, ready for an outcome or not, keeps everything and gets
only its missing parts.
Other counties, user accounts and the audit of operations always stay. When the records do not show
which case applies, nothing is removed.

**The stopped import.** While a county's first load is unfinished or about to begin, the runner may
release that county's writer by itself, with the same proof that the operator action needs
(ADR-0011).

**No approval, and no weaker checks.** Data that the county did not have is published. An import
that loses more than 1% of the homes that were ready for an outcome, or that fails a source check,
is a failed step (ADR-0010 names two losses that are only recorded): it is not published, and nobody
is asked to approve it. ADR-0010, as amended there, applies once the first load has ended. It also
applies while an operator has turned the automatic load off, which is the way out when a part never
arrives.

**Which year.** The newest year for which the source offers both homes and map data. Rates follow
that year, and history covers the five years that end with it. When no year has both, the homes are
published for search alone and the map data follows. For a first load this replaces the explicit
request of ADR-0015.

**The site stays up.** The load runs outside the web server, one county at a time. The reason when
this was decided was memory: on 2026-12-29 one Brazoria import alone needed more than 5 GB.
**Amended 2027-01-01 (#718 to #725):** the process of that import now peaks at 1.1 GiB. The decision
is unchanged. A deploy waits up to 10 minutes for a running load, then stops with nothing changed
and has to be run again. The hour between two tries does not count as running.

**Brazos homes without a parcel** are placed from the state's address points only. The US Census
geocoder receives home addresses, so asking it stays an explicit command.

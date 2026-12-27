# Harris source validation that stops at a load's row limit

Harris source validation always inspects and translates the whole retained
property file. It does not shorten its reading to match the row limit of a
single-file real-account load, and its stored counts are not adjusted to the
rows the load actually wrote.

## Why this is out of scope

Validation and the load answer different questions.

Validation answers "is this retained source sound?". ADR-0009 defines a
Validated import preview as full source validation of the exact retained
files, and ADR-0013 keeps those files so the evidence can be checked against
them later. The retained file is the whole file whether or not the load that
follows is limited. A validation that stopped after N rows would be stored
evidence vouching for only part of a file that is retained in full.

The row limit was a write option. It existed on one operator command, described
there as being for testing, until #397 removed both. It told the staged load to
stop early. It said nothing about which bytes were acquired, retained or trusted.

The resulting difference was real: for a limited load, validation's per-dataset
counts and its residential account map described the whole file, while the
load's counts described the first N rows. Stored evidence explains it. A
candidate from before #397 can hold the limit and append options in its
request, and Harris recovery reads them to refuse automatic recovery for an
append or limited publication.

Making validation respect the limit would also change stored validation
evidence for limited loads, which ADR-0024 treats as a contract, in order to
serve a testing option.

What would change this decision: the row limit becoming a routine production
feature whose partial result is published and relied on. At that point what
validation vouches for would need its own design, not a truncated read.

## Related

- A check that validation's files and counts equal what the staged load loaded
  applies to unlimited loads only.
- The raw layout inspection and its separate numeric rules are gone: validation
  uses the translator's own rules (ADR-0028).

## Prior requests

- #181: "Harris source validation ignores the row limit of a single-file real-account load"

# Writing a ticket

These rules add to the brief format of a triage skill, and win where the two differ: a brief here names
files and symbols, also when the skill says to leave file paths out.

A ticket an agent will implement, or the agent brief that triage adds to one, is read cold, so it carries:

- **Where**: the files and symbols it touches (file and symbol, never line numbers).
- **Checked premises**: every claim about today's code, read from the code before publishing:
  which message fires, which callers reach a branch, how a helper handles errors. A ticket that
  keeps a branch names a caller that reaches it. (#179 assumed a validation message that does not
  exist, and kept a warning only its unit test reaches.) Operator advice, such as a workaround or a
  release note, is a premise too: run its exact command sequence first. `scripts/throwaway-stack` runs
  `docker compose` commands away from the live stack; name it in the ticket in place of steps that isolate
  one. For what an import command needs, reuses, replaces and publishes, start from
  [the import facts](../guides/import-facts/README.md). (A note drafted for #232 called `--skip-extract` safe after one normal import; that sequence deleted
  rows, #254.) Run it for every import that reads the same files. (#429's way out left the assessment history on older values.)
- **What a new refusal refuses**: when the ticket makes code stop at a state that it let pass, find
  everything that writes that state and run a valid case of each. Tests that pass show only the cases they
  have. (#417's brief stopped a recovery when two files shared a place and said that no import records two
  such files. A parcel layer with a `.zip` among its files does, and 1,626 passing tests did not show it.)
- **Every hit accounted for**: for each "no longer refers to X", search for X and say what
  happens to each hit. (#258 asked to remove `_copy_value` and to leave alone the GIS step
  that uses it.)
- **An observation point per criterion**: the real interface each acceptance criterion is read
  through. (#176 asked for per-dataset load counts at an entry point whose result reports totals.)
- **A characterization net that can go red**: the fixture's required cases, or the breakages its
  tests must catch, and a run on the base commit before it merges.
- **Scoped "unchanged" rules**: which tests must pass unchanged (the entry-point contract tests).
  Unit tests of the module being reshaped take mechanical signature edits; otherwise the code
  keeps dead parameters to fit them. When the ticket removes or reorders behaviour, find the
  tests that assert the old behaviour and list each by name with its new expectation; they are
  exempt. (#234 froze the `publish()` contract tests, but three tests required the scan it
  removed.)
- **Plural and failure cases**: for anything read once or shared, what happens with several
  matching files and on a read failure.
- **Doc edits as target meaning**: the sentence's intended meaning after the edit, so a
  surrounding clause cannot be left contradicting it.

Before you post an agent brief, have a reader that did not write it read this file, then try to disprove
each claim of the draft against `origin/main`, running its operator advice.

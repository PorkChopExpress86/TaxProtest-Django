# Reading every value of `.env` as Compose does

`scripts/env_setup.py` reads a few values of `.env` otherwise than Docker Compose:

| Written | Compose reads | The script reads |
|---|---|---|
| `K="a\"b"` | `a"b` | `a\` |
| `K=${NOTE}x`, with `NOTE=n` | `nx` | `${NOTE}x` |
| a quoted value over several lines | the whole value | each line on its own, so a line in it that looks like `KEY=value` counts as a key |

## Why this is out of scope

Only an unusual `.env` has such a value where it matters: in `POSTGRES_USER`, `POSTGRES_DB` or a
generated key, or in a value over several lines that holds a line like `POSTGRES_PASSWORD=...`. The
generated secrets have none of these characters, and `.env.example` has no such value.

The harm is small. On 2026-12-27, with made-up values and Compose 5.8.1, the first two on a throwaway
stack with a real Postgres and the third with a fake stack:

- A rotation with `POSTGRES_USER="a\"b"` stops, because the role `a\` does not exist, and leaves `.env`
  as it was.
- So does a rotation of a password over several lines, because Compose cannot read the new file. The
  script asks Compose about that file before it changes anything.
- A line `POSTGRES_PASSWORD=change-me` inside another value gets a new password, and so does the real
  one. The database and `.env` still agree, but nobody asked for the change.

Reading these values means copying Compose's rules for quotes, escapes and `$` into a script that has
only the standard library.

What would change this decision: a real `.env` that needs such a value, or a case in which the script
reports success and the services can then not log in. #514 had one such case, a password with a
character like U+2028 in it, and that one is fixed.

## Prior requests

- #514: "env_setup.py reads escapes and values over several lines in .env otherwise than Compose"
- #495: its brief left these values out.

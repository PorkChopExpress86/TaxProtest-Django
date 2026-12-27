# Reading every value of `.env` as Compose does

`scripts/env_setup.py` reads a few values of `.env` otherwise than Docker Compose:

| Written | Compose reads | The script reads |
|---|---|---|
| `K="a\"b"` | `a"b` | `a\` |
| `K=${NOTE}x`, with `NOTE=n` | `nx` | `${NOTE}x` |
| a quoted value over several lines | the whole value | each line on its own, so a line in it that looks like `KEY=value` counts as a key |
| `K=a<U+001D>` or `K=<U+2029>a` | the character too | `a` |

## Why this is out of scope

Only an unusual `.env` has such a value where it matters: in `POSTGRES_USER`, `POSTGRES_DB` or a
generated key, or in a value over several lines that holds a line like `POSTGRES_PASSWORD=...`. The
generated secrets have none of these characters, and `.env.example` has no such value.

The harm is small. On 2026-12-27, with made-up values and Compose 5.8.1, on throwaway stacks with a real
Postgres unless a line says otherwise:

- When the script misreads `POSTGRES_USER`, in any way in the table, a rotation acts on the role with the
  misread name. Without such a role it stops and leaves `.env` as it was. With one that can log in, that
  role gets the new password, the script reports success, and the services can no longer log in. This is
  accepted, because it needs both such a value and a second role of that name. (For `"a\"b"`, only the
  case without such a role was tried.)
- A rotation of a password over several lines usually stops, because Compose cannot read the new file, and
  the script asks Compose about that file before it changes anything. When each later line of the old
  password looks like `KEY=value`, the rotation goes through (from reading the code). The database and
  `.env` then agree, and those lines stay in `.env`.
- A line `POSTGRES_PASSWORD=change-me` inside another value gets a new password, and so does the real
  one (tried with a fake stack). The database and `.env` still agree, but nobody asked for the change.

Reading these values means copying Compose's rules for quotes, escapes and `$` into a script that has
only the standard library.

What would change this decision: a real `.env` that needs such a value, or another case, without
such a second role, in which the script reports success and the services can then not log in. #514 had one, a password with a character
like U+2028 inside it, and that one is fixed.

## Prior requests

- #514: "env_setup.py reads escapes and values over several lines in .env otherwise than Compose"
- #495: its brief left these values out.

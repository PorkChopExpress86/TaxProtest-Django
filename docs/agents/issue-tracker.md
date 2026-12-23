# Issue tracker: GitHub

Issues and specs for this repo live as GitHub issues. Use the `gh` CLI for all operations.

## Conventions

- **Create an issue**: `gh issue create --title "..." --body "..."`. Use a heredoc for multi-line bodies.
- **Read an issue**: `gh issue view <number> --json number,title,state,body,labels,assignees,comments --jq '{number, title, state, body, labels: [.labels[].name], assignees: [.assignees[].login], comments: [.comments[].body]}'`. Plain `--comments` prints only the comments, so on an issue with none it prints nothing at all.
- **List issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'` with appropriate `--label` and `--state` filters.
- **Comment on an issue**: `gh issue comment <number> --body "..."`
- **Apply / remove labels**: `gh issue edit <number> --add-label "..."` / `--remove-label "..."`
- **Close**: `gh issue close <number> --comment "..."`

Infer the repo from `git remote -v` — `gh` does this automatically when run inside a clone.

## Starting work on an issue

Check the state first. If the issue is closed, name the pull request that closed it
(`gh issue view <n> --json closedByPullRequestsReferences`) and ask which issue was meant.

Then check the labels. If the issue is neither `ready-for-agent` nor a `wayfinder:` ticket, say
so and ask whether to build it as it is or wait for the user to run `/triage <n>`, before exploring
the code or asking design questions. If told to build it, remove `needs-triage` when you start.

Then look for work already started on it:

```bash
git fetch origin
gh pr list --state open --search "<n> in:body"
git branch -a --list "*<n>*"
```

If either finds a branch or pull request, ask the user before starting. When you start, create a
worktree with a branch named `issue-<n>-<topic>` from `origin/main`
([Creating a worktree](../guides/WORKTREES.md#creating-a-worktree)), and edit and commit only there:
the main checkout can be production. When a skill says to commit to the current branch, commit to
that `issue-<n>-<topic>` branch. Then assign the issue (`gh issue edit <n> --add-assignee @me`) and
comment the branch name on it, so the next agent finds the work from the issue.

## After your pull request merges

A brief is read cold, so a sentence your change made false misleads the agent that builds it.
Search the open issues for what you changed
(`gh issue list --state open --search "<command, task or message>"`), and read the ones your own
issue names. On each one with a sentence that is now false, comment the sentence and what is true
instead, with your pull request. Done when each issue you found is either still right or has the
comment.

## Pull requests as a triage surface

**PRs as a request surface: no.** _(Set to `yes` if this repo treats external PRs as feature requests; `/triage` reads this flag.)_

When set to `yes`, PRs run through the same labels and states as issues, using the `gh pr` equivalents:

- **Read a PR**: `gh pr view <number> --json number,title,body,labels,comments` and `gh pr diff <number>` for the diff.
- **List external PRs for triage**: `gh pr list --state open --json number,title,body,labels,author,authorAssociation,comments` then keep only `authorAssociation` of `CONTRIBUTOR`, `FIRST_TIME_CONTRIBUTOR`, or `NONE` (drop `OWNER`/`MEMBER`/`COLLABORATOR`).
- **Comment / label / close**: `gh pr comment`, `gh pr edit --add-label`/`--remove-label`, `gh pr close`.

GitHub shares one number space across issues and PRs, so a bare `#42` may be either — resolve with `gh pr view 42` and fall back to `gh issue view 42`.

## When a skill says "publish to the issue tracker"

Create a GitHub issue. A ticket an agent will implement is read cold, so it carries:

- **Where**: the files and symbols it touches (file and symbol, never line numbers).
- **Checked premises**: every claim about today's code, read from the code before publishing:
  which message fires, which callers reach a branch, how a helper handles errors. A ticket that
  keeps a branch names a caller that reaches it. (#179 assumed a validation message that does not
  exist, and kept a warning only its unit test reaches.) Operator advice, such as a workaround or a
  release note, is a premise too: run its exact command sequence first. (A note drafted
  for #232 called `--skip-extract` safe after one normal import; that sequence deleted rows, #254.)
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

## When a skill says "fetch the relevant ticket"

Run the **Read an issue** command above.

## Wayfinding operations

Used by `/wayfinder`. The **map** is a single issue with **child** issues as tickets.

- **Map**: a single issue labelled `wayfinder:map`, holding the Notes / Decisions-so-far / Fog body. `gh issue create --label wayfinder:map`.
- **Child ticket**: an issue linked to the map as a GitHub sub-issue (`gh api` on the sub-issues endpoint). Where sub-issues aren't enabled, add the child to a task list in the map body and put `Part of #<map>` at the top of the child body. Labels: `wayfinder:<type>` (`research`/`prototype`/`grilling`/`task`). Once claimed, the ticket is assigned to the driving dev.
- **Blocking**: GitHub's **native issue dependencies** — the canonical, UI-visible representation. Add an edge with `gh api --method POST repos/<owner>/<repo>/issues/<child>/dependencies/blocked_by -F issue_id=<blocker-db-id>`, where `<blocker-db-id>` is the blocker's numeric **database id** (`gh api repos/<owner>/<repo>/issues/<n> --jq .id`, _not_ the `#number` or `node_id`). GitHub reports `issue_dependencies_summary.blocked_by` (open blockers only — the live gate). Where dependencies aren't available, fall back to a `Blocked by: #<n>, #<n>` line at the top of the child body. A ticket is unblocked when every blocker is closed.
- **Frontier query**: list the map's open children (`gh issue list --state open`, scoped to the map's sub-issues / task list), drop any with an open blocker (`issue_dependencies_summary.blocked_by > 0`, or an open issue in the `Blocked by` line) or an assignee; first in map order wins.
- **Claim**: `gh issue edit <n> --add-assignee @me` — the session's first write.
- **Resolve**: `gh issue comment <n> --body "<answer>"`, then `gh issue close <n>`, then append a context pointer (gist + link) to the map's Decisions-so-far.

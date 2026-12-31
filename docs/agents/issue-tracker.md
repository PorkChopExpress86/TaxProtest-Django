# Issue tracker: GitHub

Issues and specs for this repo live as GitHub issues. Use the `gh` CLI for all operations.

## Conventions

- **Create an issue**: `gh issue create --title "..." --body "..."`. Use a heredoc for multi-line bodies.
- **Read an issue**: `gh issue view <number> --json number,title,state,body,labels,assignees,comments --jq '{number, title, state, body, labels: [.labels[].name], assignees: [.assignees[].login], comments: [.comments[].body]}'`. Plain `--comments` prints only the comments, so on an issue with none it prints nothing at all.
- **List issues**: `gh issue list --state open --json number,title,body,labels,comments --jq '[.[] | {number, title, body, labels: [.labels[].name], comments: [.comments[].body]}]'` with appropriate `--label` and `--state` filters.
- **Make an issue a sub-issue of a parent**: `gh issue create --parent <parent> ...`, or `gh issue edit <parent> --add-sub-issue <child>` afterwards. Both need `gh` 2.94 or later.
- **Comment on an issue**: `gh issue comment <number> --body "..."`
- **Apply / remove labels**: `gh issue edit <number> --add-label "..."` / `--remove-label "..."`
- **Close**: `gh issue close <number> --comment "..."`

Infer the repo from `git remote -v` — `gh` does this automatically when run inside a clone.

## Starting work on an issue

[Building an issue](building-an-issue.md) has the whole path, from the claim to the deploy.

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
gh issue list --state open --search "<n> in:body,comments"
```

If you find a branch or pull request, ask the user before starting. Do the same when an open issue
blocks this one (`gh api repos/{owner}/{repo}/issues/<n>/dependencies/blocked_by`). Read the other open
issues that `gh issue list` finds, with their comments: one can ask to be built together with yours. When it
does, is `ready-for-agent` and is free, build them on one branch, `issue-<n>-<n>-<topic>`.

When you start,
create a worktree with a branch named `issue-<n>-<topic>` from `origin/main`
([Creating a worktree](../guides/WORKTREES.md#creating-a-worktree)), and edit and commit only there:
the main checkout can be production. When a skill says to commit to the current branch, commit to
that `issue-<n>-<topic>` branch. Then assign the issue (`gh issue edit <n> --add-assignee @me`) and
comment the branch name on it, so the next agent finds the work from the issue.

`scripts/ticket claim <n>... <topic>` does these steps from the worktree on. It takes only open,
unassigned `ready-for-agent` issues that no `issue-` branch names, alone or with others, and that no other
open issue blocks. Several issues share one branch, `issue-<n>-<n>-<topic>`. When someone is assigned or
an open issue blocks it, ask the user before starting, as for an existing branch. For any other issue that
you are to build, do the steps by hand, and go on with step 2 of
[Building an issue](building-an-issue.md).

`claim` prints each open issue that mentions yours. Read them, with their comments, before you build: one can
ask to be built together with yours, and yours need not say so. When it does, is `ready-for-agent` and is
free, undo the claim from the main checkout with `scripts/worktree-done <name>` and, for each issue that you
claimed, `gh issue edit <n> --remove-assignee @me`. Then claim them all in one call.

## After your pull request merges

A brief is read cold, so a sentence your change made false misleads the agent that builds it.
Search the open issues once the deploy is confirmed, because a brief can be posted while it runs
(`gh issue list --state open --search "<command, task or message>"`). Read each issue that it finds or
that your own issue names, with its comments, because one of them can be the brief. On each one with a
sentence that is now false, comment the sentence and what is true instead, with your pull request. Done when each issue you found is either still right or has the
comment.

## When a skill says "fetch the relevant ticket"

Run the **Read an issue** command above.

## Pull requests as a triage surface

**PRs as a request surface: no.** _(Set to `yes` if this repo treats external PRs as feature requests; `/triage` reads this flag.)_ When it
is `yes`, triage them as [External pull requests](triage-labels.md#external-pull-requests) says.

## When a skill says "publish to the issue tracker"

Create a GitHub issue. If an agent will implement it, first read
[Writing a ticket](writing-a-ticket.md): it lists what the ticket must carry.

For a set of tickets under one parent, write each as a file and run `scripts/ticket publish <parent> <folder>`;
the script's header has the format. It makes the sub-issues, sets what blocks them, and labels them last.

## When you triage

Before you write an agent brief, read [Writing a ticket](writing-a-ticket.md). A brief is a ticket: the
agent that builds it has nothing else.

- **Which code:** `git fetch`, then read and run `origin/main` in a detached worktree. The main checkout
  can be behind it. When you are done, first run `verify.sh down` and `scripts/throwaway-stack remove` there
  for whichever of the two you started, then `git worktree remove`, which does not check for them.
  `scripts/worktree-done` refuses a detached worktree.
- **A claim "from reading only":** reproduce it through the path that the user takes, such as a real task
  or page, and not by calling a library's helper. Calling Celery's helpers seemed to confirm #461, and a
  real worker disproved it. The `verify` skill runs the pages with a real Celery worker, and
  `scripts/throwaway-stack` shows what the containers do as they start and what they log.
- **What is live:** take each county's published year, and how many tax rates it has for each year, from
  `scripts/production-status`, not from an older issue or comment.
- **An order:** when an issue must wait for another one, add GitHub's dependency before you label it
  `ready-for-agent`, as [Wayfinding](wayfinding.md) shows under "Blocking". `scripts/ticket claim` reads the
  dependency, not the brief's text.
- **Built together:** when a brief asks for issues to be built on one branch, comment that on each of them.
  The agent that claims one of them starts from that one.
- **What the brief leaves out:** give each fault that you reproduced or read and that the brief puts out of
  scope [a place of its own](#faults-that-a-change-leaves).

## Faults that a change leaves

A fault that is named only in a closed issue or a merged pull request is lost. So before that issue closes,
each fault that a brief, a build or a review found and left is in one of two places:

- **An issue**, labelled `needs-triage`, with how it was found: reproduced, or from reading only. Search the
  open and closed issues first.
- **`.out-of-scope/`**, when the user decides against fixing it, also when it is a bug. The file gives the
  reason, as the others there do. If the fault has an issue, comment the decision there and replace its state
  label with `wontfix`, but leave it open: the pull request that adds the file closes it, with `Closes #<n>`.

## Wayfinding operations

Before you run `/wayfinder`, or work on an issue with a `wayfinder:` label, read
[Wayfinding](wayfinding.md): maps, child tickets, blocking, and how to claim and resolve one.

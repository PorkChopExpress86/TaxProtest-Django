# Building an issue

For the agent that takes a `ready-for-agent` issue to production, and for the subagents that build for
it. `scripts/ticket` does the mechanical steps; its header lists them.

1. **Claim:** `scripts/ticket claim <issue>... <topic>`, with every issue that the branch will close, once
   [Starting work on an issue](issue-tracker.md#starting-work-on-an-issue) finds nothing in the way.
2. **Build** in the worktree it prints, by the rules below.
3. **Review** with the workflow `review-branch`, and fix what its skeptics confirm. Review each fix
   with `base` set to the last reviewed commit, before `main` is merged in. When a fix changes only
   comments, docstrings or documents, add `textOnly: true`: one reviewer reads the text in place of three.
   Add it to the first review too when the whole branch changes nothing else: two reviewers then do it.
4. **Push:** first put what you leave unfixed
   [where it is found again](issue-tracker.md#faults-that-a-change-leaves), because the merge closes the
   issue. Then `scripts/ticket push <worktree>`. When it stops at a conflict, review the resolution too.
   Once the branch is pushed, open the pull request with `gh pr create`. Its body has `Closes #<n>` for
   each issue, then the sections of the skill `mattpocock-skills:pr`. Where you do not have that skill,
   write "Summary", "Evidence" (before and after) and "Merge Danger" (what a fault would reach, and whether
   a revert undoes it). Add `--attach '<file>#<what it shows>'` for each screenshot that the brief asks for.
   The repository is public, so attach only pictures of a `verify` instance that holds only made-up homes;
   those of the live site and its admin pages can show real owners, and stay on the host.
5. **Merge and confirm**, when the user has approved merging: run this in the background:
   `cd <main checkout> && scripts/ticket land <pr> <worktree>`. Without the `cd`, the shell around it stays
   in the worktree that it was started in, which cannot be removed until `land` ends. `land` pushes, merges
   and confirms, and starts over when `main` moved meanwhile. When the branch changes stored import evidence
   (ADR-0024), add `--no-candidates <county>[,<county>...]` with every county whose evidence changes. `land`
   then stops before the merge when a candidate of such a county waits, and the operator has to decide about
   that candidate. It does not stop at a `prepared` one: prepare it again after the release. On another
   computer than the deployment host, the script asks production through `scripts/production-status`, which
   takes about a minute.
6. **Tidy:** [After your pull request merges](issue-tracker.md#after-your-pull-request-merges), then
   `scripts/worktree-done`.

## Rules for the builder

- Work only in the issue's worktree, and call its own `scripts/dc` and `verify.sh` by full path. A
  subagent leaves pushing and GitHub to the agent that started it.
- The agent brief replaces the issue text, and a later correction replaces what it corrects. Check its
  claims against today's code before you rely on them.
- Work test-first: see each new test fail before the change, and break each new check with
  `scripts/mutants.py`.
- Use the `verify` skill when a page or an import command changes, and run `verify.sh down` at the end.
  Put what it showed in the `notes` of `review-branch` and under "Evidence" in the pull request. When you
  leave the run out, say so there, with the reason.
- When the change alters what an import command needs, reuses, replaces or publishes, correct
  [its facts](../guides/import-facts/README.md) on the same branch.
- Finish with the focused tests, `scripts/dc guards`, `scripts/dc fmt` and `scripts/dc check`. Read
  their results, then commit.
- Stop and report when the issue needs a decision that its text does not make, when its text is wrong
  in a way that changes what to build, or when it would delete or rewrite live data in a way that it
  does not spell out.

Report the commits; for each acceptance criterion the test, that it failed before, and what a real run
showed; what was wrong or undecided in the brief; older bugs you reproduced; whether stored import
evidence changes (ADR-0024); and what you did not check.

## Several builds at once

Give each issue its own worktree and subagent, up to four. Each keeps to the functions and guide
paragraphs that its issue names, and stops or removes only what it started. Merge and deploy one at a
time. A timeout on a busy machine is repeated alone before it counts as a failure.

# A faster `test_deploy.sh` in Git Bash on Windows

`scripts/tests/test_deploy.sh` took 1023 seconds (17 minutes) in Git Bash, on a computer with 6 CPUs that other
work kept busy. It passed. On Linux, with `scripts/dc shell-tests`, it took 21 seconds.

## Why this is out of scope

The repository owner decided on 2027-01-02 that this test does not have to run in Git Bash.

`scripts/deploy.sh`, which it tests, runs only on the Linux server: `.github/workflows/deploy.yml` starts it there.
A run in Git Bash shows nothing that matters for a deploy. CI runs the test on Linux for every push, and
`scripts/dc shell-tests test_deploy.sh` runs it on Linux from Windows too.

`docs/guides/WORKTREES.md`, "On Windows", names it as the one exception among the shell tests.

What would change this decision: a use of `scripts/deploy.sh` on a Windows computer.

## Prior requests

- #781: "test_deploy.sh takes 17 minutes in Git Bash on Windows"

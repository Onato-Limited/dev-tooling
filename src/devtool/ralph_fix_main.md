`main` is red: its required check `{check}` failed ({run}), and PR #{pr} turned it red. The loop takes no issue until `main` is green again, and that PR's issues are already back in Todo, so its work will be done again.

You are in a detached worktree of `origin/main`.

1. Read the failing run's log (`gh run view <run> --log-failed`) and PR #{pr}'s diff, to see why the check fails.
2. When the fix is one or two obvious lines, such as a missed import or a typo, fix it forward instead: a branch from `origin/main`, the fix, its test if one is missing, and a PR titled `fix: …`.
3. Otherwise revert it: find the PR's squash commit on `main` (`gh pr view {pr} --json mergeCommit`), and on a branch from `origin/main` run `git revert --no-edit <commit>`. Open the PR as the project's CLAUDE.md says, titled `Revert "<the PR's title>"`, with a body naming the failing check, its run and PR #{pr}. Don't fix anything else in it.
4. Run the project's checks before you push, as the CLAUDE.md lists them. A revert whose checks fail needs the owner: say why and stop.
5. Turn on auto-merge for the PR (`gh pr merge <n> --auto --squash`).

End with `PR: #<n>`, the PR you opened, on a line of its own. If you could open none, end with `NEEDS_HUMAN: <why>`.

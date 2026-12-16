
## Your PRs

Stay with each PR you open until it merges or needs the owner; nobody else answers its review.
Wait for its checks and the review (`gh pr checks <n> --watch`). Fix what they report with new
commits, never force pushes, and give a PR up after three failed rounds. Fix every hard finding,
reply on its thread saying what changed, then resolve it. Fix a judgement finding when that's
cheap; otherwise reply that you won't and why, then resolve it. After resolving threads, re-run
the PR's latest `review-threads` run (`gh run rerun <run-id>`), as resolving a thread starts no
run. When only `size` or `codeowners` fails, request the owner's review
(`gh pr edit <n> --add-reviewer {approver}`) and leave the PR to them. A PR you give up on or
leave to the owner goes in `NEEDS_HUMAN:` with why. End with a `PR: #<n>` line for each PR you
opened, merged or not.

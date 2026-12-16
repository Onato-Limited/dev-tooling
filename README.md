# dev-tooling

Shared CI policy checks, PR review and Ralph loop tooling for Onato Limited projects.

## Use

```sh
uvx --from git+https://github.com/Onato-Limited/dev-tooling@v2 devtool --version
```

Pin `@v2`: it moves to each `v2.x.y` release and never to a breaking one. Each release's notes
are on the [Releases](https://github.com/Onato-Limited/dev-tooling/releases) page; watch the repo
for releases to hear about new checks and inputs. `@v1` stays where it is and gets no more
releases; see [Moving from v1](#moving-from-v1).

### Moving from v1

v2 asks for approval with GitHub's own tools, reviews and `CODEOWNERS`, instead of labels.

- **`size`:** an oversized PR passes on an approving review from `approver`, not the
  `size-approved` label. GitHub doesn't let anyone approve their own PR.
- **Triggers:** the caller runs on `pull_request_review` (`submitted`, `dismissed`) instead of
  the `labeled` and `unlabeled` types, as in the [example](#pr-policy-checks).
- **Permissions:** the policy job needs `contents: read` and `pull-requests: read`; drop
  `issues: read`.
- **`review-paths`** is gone. Put its patterns in `.github/CODEOWNERS` with their owners: an
  approving review from one of a file's owners passes `codeowners`, not the `review-approved`
  label. Where `main` can be protected, turn on "Require review from Code Owners"; where it
  can't, list `policy / codeowners` in `.github/required-checks`. A `CODEOWNERS` line with no
  owners stands in for a `!` pattern. If `.github/required-checks` lists `policy / review-paths`,
  remove it in a PR of its own while still on `@v1`, then move the caller to `@v2`. Otherwise
  merge-when-green waits for that check forever, and the [main audit](#main-audit), which reads
  the list as it was before the push, flags the merge that moves you.
- **The Ralph loop:** a session requests your review instead of asking for a label, and the loop
  takes the PR back when you approve it. `plan-approved` is still a label.
- **Your own `.ralph/PROMPT.md`**, if you have one, needs the same change. When `size` fails, it has
  the session request `{approver}`'s review and stop with `NEEDS_HUMAN: PR #<n> needs your approval:
  …`. The loop watches only that stop, so with a v1 prompt the issue stays in In review after you
  approve. It also has the resumed session re-run the `size` or `codeowners` run that failed before
  the approval, which a protected `main` needs. See [Ralph loop](#ralph-loop), and the loop's own
  prompt for the wording.

## PR policy checks

Call the reusable workflow from a workflow on `pull_request`. Each check is its own job, shown on
the PR as `<your job> / <check>` (here `policy / size`); list those names as required checks.

```yaml
on:
  pull_request:
    # edited re-runs pr-shape when the title or body is fixed.
    types: [opened, synchronize, reopened, edited]
  # A review re-runs size and codeowners, which approving reviews pass.
  pull_request_review:
    types: [submitted, dismissed]
jobs:
  policy:
    uses: Onato-Limited/dev-tooling/.github/workflows/pr-policy.yml@v2
    permissions:
      contents: read
      pull-requests: read
    with:
      approver: <login>
```

| Check | What fails it | Inputs and files |
|---|---|---|
| `size` | More than `limit` changed lines, unless `approver`'s latest review approves the PR | `limit` (400), `approver`; `.github/pr-size-exclude` (gitignore-style paths not counted, and left out of the Claude review's diff, so list only vendored or generated files there) |
| `protected-paths` | Changing, moving or deleting a file that matches a pattern, or adding one | `protected-paths`: gitignore-style patterns, one per line (none by default, so it passes); `protected-paths-allow-additions` (false): when true, a PR may add files that match, for a folder that grows but whose files never change |
| `codeowners` | Changing, moving or deleting a file that `CODEOWNERS` gives owners, until one of its owners approves the PR or [the owner gate](#asking-the-owner-only-when-a-change-could-weaken-a-check) passes it | `.github/CODEOWNERS`, `CODEOWNERS` or `docs/CODEOWNERS`, and `.github/owner-gate`, read from the base branch (none, so it passes); the `CLAUDE_CODE_OAUTH_TOKEN` secret for the gate |
| `required-checks` | A name in `.github/required-checks` that no job reports on a PR, or a missing file | `.github/required-checks`: one check name per line, `#` comments |
| `secrets` | gitleaks finding a possible secret in the PR's commits (redacted; each finding with its fingerprint and the fix) | `.gitleaks.toml` (extra rules) and `.gitleaksignore` (fingerprints of false positives), read from your repo root |
| `pr-shape` | A title that isn't a conventional commit or `Structural: …`; a body that closes no issue (`Closes #12`, or any GitHub closing keyword); added lines matching `concurrency-pattern` without a `## Concurrency notes` section; a PR opened by `approver`, who can't then approve it, unless it has the `opened-by-owner` label; a title longer than `max-title-length`, with its count. Renaming the PR re-runs it, if the caller runs on `pull_request: edited` | `max-title-length` (characters, 0 by default, so that rule is off), `concurrency-pattern` (a regex, none by default, so that rule is off), `concurrency-paths` (gitignore-style, one per line, default all files), `approver` (none by default, so that rule is off) |

A PR opened under `approver`'s own login fails `pr-shape`, since GitHub won't let them approve it.
Open it with [`devtool pr create`](#opening-a-pr-as-the-projects-app) instead, so the project's app
is its author. If you mean to open one yourself, add the `opened-by-owner` label and re-run the
check. The labels are read when the check runs, not from the PR's event.

An oversized PR is a warning you can accept: approve the PR, as `approver`, in GitHub's review UI.
The review starts a run whose `size` passes, but where `main` is protected the earlier
`pull_request` run's failed `size` keeps blocking the merge: re-run that failed job too (Re-run
failed jobs, or `gh run rerun <run-id> --failed`), or have
[approval-rerun](#re-running-them-after-an-approval) do it. The same goes for `codeowners`. With
merge-when-green the approval alone is enough. Where `main` is protected, turn on "Dismiss stale
pull request approvals when new commits are pushed", so a later push needs a fresh approval. GitHub
doesn't let you approve your own PR, so an oversized PR you opened yourself is split, or merged by
an admin. A PR of yours that changes files you own needs another owner's approval, or an admin's
merge. A merge past a red check makes the [main audit](#main-audit) open a `policy-violation` issue;
close it with a comment saying why.

### Running size and codeowners on their own

Every review, a reply to a thread included, re-runs every job above, and GitHub bills each job as
at least a minute. Only `size` and `codeowners` read reviews, so a private repo can run those two
from `pr-approval.yml`, on reviews too, and the rest on `pull_request` only:

```yaml
# .github/workflows/approval.yml
# The name is what merge-when-green's workflow_run lists.
name: approval
on:
  pull_request:
    types: [opened, synchronize, reopened]
  pull_request_review:
    types: [submitted, dismissed]
jobs:
  approval:
    uses: Onato-Limited/dev-tooling/.github/workflows/pr-approval.yml@v2
    permissions:
      contents: read
      pull-requests: read
    with:
      approver: <login>
```

In the same PR:
- `pr.yml` drops `pull_request_review` and passes `approval-checks: false`, which skips its
  `size` and `codeowners` jobs;
- `.github/required-checks`, and `main`'s required status checks if it's protected, swap
  `policy / size` and `policy / codeowners` for `approval / size` and `approval / codeowners`;
- merge-when-green's `workflow_run` lists `approval`, the workflow's `name:`, beside your other
  workflows.

A skipped check counts as passing, so `required-checks` fails while the list still names a check
whose job `approval-checks: false` turns off, and says which check to list instead. From v2.4.0 it
does the same for any job an input turns off: one its caller sets false; one it doesn't set,
whose default is false; or one the called workflow doesn't declare, which is always empty. From
v2.79.0, an input its caller sets from an expression counts as off too, since it may be false
when the workflow runs. From v2.83.0, a called workflow that passes one of its own inputs on as
just `${{ inputs.<name> }}` passes on the value its caller gave, or else that input's default, and
a check it turns off names the file that set it.

`approval.yml` leaves out `edited`, which would re-run both jobs on every title or body edit.
GitHub also sends `edited` when a PR's base branch changes, so after a retarget push a commit:
`size` and `codeowners` were judged against the old base. Re-running them doesn't help, because a
re-run replays the original event, old base included.

`required-checks` reads your workflows the way GitHub names checks: a job's `name:`, or its id; a
job that calls a workflow reports `<job> / <called job>` for each called job, fetching the called
workflow at its ref when it is in another repo. Jobs in workflows that don't run on `pull_request`
don't count. Matrix jobs and names with `${{ }}` are matched loosely, and the output lists them.

A multi-line input is a YAML block scalar:

```yaml
    with:
      protected-paths: |
        legacy/
        /config/production.yml
```

On GitHub, a PR's checks read their inputs from the PR's own copy of the calling workflow;
`devtool local-ci` reads them from the base branch. So a PR that adds a `protected-paths`
pattern is held to it on GitHub, where its own new files then fail, and not by local-ci.

`protected-paths` is for files no PR may change. For files a PR may change once someone has
looked, use GitHub's `CODEOWNERS`, which also requests the owners' reviews. The last line that
matches a file decides its owners, and a line with no owners leaves its files unowned. So
`CODEOWNERS` can name what needs a review, or, starting from `*`, what may merge without one:

```
* @you
/src/features/
/tests/
```

Where `main` can be protected, turn on "Require review from Code Owners", and keep it on unless
the repo [posts the gate's verdict as an app](#posting-the-gates-verdict-where-a-pr-cant). Where it
can't, list `policy / codeowners` in `.github/required-checks`. The check alone doesn't stop a PR
that changes a workflow: GitHub runs a PR's checks from the PR's own workflow files, and required
checks match by name, so such a PR can report a passing `policy / codeowners` of its own.
The check counts an approving review from any one of a file's owners, as GitHub does. It reads
`CODEOWNERS` from the base branch, so a PR can't drop its own owners. It can't tell who is in a
team or behind an email, so it fails on files only those own.

### Asking the owner only when a change could weaken a check

Some files are owned only so that a change which weakens a check gets a person's eyes. List
those in `.github/owner-gate` on the base branch, one pattern per line in `CODEOWNERS` syntax.
`policy / codeowners` then passes a PR without an owner's approval when every unapproved owned
file it changes is listed there, and an assessor finds nothing in their diff that weakens or
bypasses a check or gate:

```
# Owned files the assessor may judge
/.github/workflows/
/scripts/ci/
```

- Any other owned file still needs its owner, and no model runs.
- Some files always need their owner, even when the gate file lists them:
  - `.github/owner-gate` itself
  - `.github/required-checks`
  - `CODEOWNERS`
  - `.github/review-model`
  - `REVIEW.md` and the files it includes
  - every workflow that calls `pr-policy.yml`, `pr-approval.yml`, `claude-review.yml`, `review-threads.yml` or `owner-gate.yml`, as the base or the PR has it
- The assessor is a fresh `claude -p` with no tools, started outside the PR's checkout. It reads
  only the owned files' diff, never the PR's title or body. Its model and fallback come from the
  base branch's `.github/review-model`.
- It can only refuse. An error, a timeout, no token or an unreadable answer each mean an owner
  must approve, and the check says which one happened. An owner's approval passes the check as
  before.
- The check's outcome, with the assessor's reason, also goes to the job's step summary.
- Pass the token, as you do for the review: `secrets: { CLAUDE_CODE_OAUTH_TOKEN: ... }`, to
  `pr-policy.yml` or `pr-approval.yml`, or `secrets: inherit` from a repo in dev-tooling's
  organization. Claude
  Code is installed only when the base has a `.github/owner-gate`.

### Posting the gate's verdict where a PR can't

`policy / codeowners` runs in the PR's own workflow, and GitHub matches required checks by name
only. So a PR that changes a workflow can post a passing check of that name itself. Until a repo
uses `owner-gate.yml`, keep "Require review from Code Owners" on: the gate's pass doesn't replace
an owner's approval there. It only tells you which PRs the assessor found nothing in.

`owner-gate.yml` runs the gate from the base branch and posts its verdict as a check named
`owner-gate`, as a GitHub App of its own. The app's key is kept in an environment that only the
default branch's runs can enter, so a PR's workflows can't post as the app. The ruleset then
requires `owner-gate` from that app only.

Once per account or organization:

1. Create a GitHub App with no webhook and these repository permissions: Checks: write,
   Contents: read, Pull requests: read. One app serves every repo.
2. Generate its private key.
3. Never use the app the agents work as: agents can reach its key.

Once on your Mac, store the key in the login keychain with no trusted apps, so that macOS asks
you before every read, and delete the downloaded file:

```sh
security add-generic-password -U -s devtool-owner-gate -a <app-id> -T "" -w "$(base64 -i key.pem)"
```

For each repo:

1. Install the app on the repo.
2. Run `devtool owner-gate-setup --repo <owner/name>`, and allow the keychain's prompt. It creates
   an environment named `owner-gate` whose only deployment branch is the default branch, and sets
   its secrets `OWNER_GATE_APP_ID` and `OWNER_GATE_APP_KEY`. Environment secrets can't be shared
   between repos, so each repo gets its own copy. It refuses if the environment lets any other
   branch deploy.
3. Add the caller:

   ```yaml
   # .github/workflows/owner-gate.yml
   name: owner-gate
   on:
     pull_request_target:
       types: [opened, synchronize, reopened, ready_for_review]
     workflow_run:
       workflows: [approval-rerun]
       types: [completed]
   jobs:
     owner-gate:
       uses: Onato-Limited/dev-tooling/.github/workflows/owner-gate.yml@v2
       secrets:
         CLAUDE_CODE_OAUTH_TOKEN: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
       permissions:
         contents: read
         pull-requests: read
   ```

   `secrets: inherit` works only for a caller in the same organization or enterprise as
   dev-tooling. A repo elsewhere, a personal account's among them, that uses it fails to start
   (`startup_failure`, with no job run and no check posted), so pass the token by name. The app's
   ID and key aren't passed: the job reads them from the `owner-gate` environment, which only
   the default branch's runs can reach.

   That works only in dev-tooling's own organization. A reusable workflow called from a repo
   another owner holds, a personal account's among them, doesn't get that repo's environment
   secrets, so the app's ID reads as empty. There, run the gate's steps as an action, from a job
   of the repo's own that enters the environment and passes its secrets in:

   ```yaml
   # .github/workflows/owner-gate.yml, in a repo another owner holds
   name: owner-gate
   on:
     pull_request_target:
       types: [opened, synchronize, reopened, ready_for_review]
     workflow_run:
       workflows: [approval-rerun]
       types: [completed]
   jobs:
     gate:
       if: >-
         github.event_name == 'pull_request_target' ||
         (github.event_name == 'workflow_run' &&
           github.event.workflow_run.event == 'pull_request_review' &&
           github.event.workflow_run.pull_requests[0] != null)
       runs-on: ubuntu-latest
       environment: owner-gate
       timeout-minutes: 30
       concurrency:
         group: owner-gate-${{ github.event.pull_request.number || github.event.workflow_run.pull_requests[0].number }}
         cancel-in-progress: false
       permissions:
         contents: read
         pull-requests: read
       steps:
         - uses: Onato-Limited/dev-tooling/.github/actions/owner-gate@v2
           with:
             app-id: ${{ secrets.OWNER_GATE_APP_ID }}
             app-key: ${{ secrets.OWNER_GATE_APP_KEY }}
             claude-code-oauth-token: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
   ```

   GitHub blocks `pull_request_target` on a public repo until its Actions policy allows it, and
   until then each run fails to start. The failed run's annotation links to GitHub's instructions
   for allowing it.

   The `workflow_run` trigger judges the PR again after each review, through
   [approval-rerun](#re-running-them-after-an-approval), so add that workflow too. Add
   `dismissed` to its review types, so a dismissed approval is judged again as well.
4. In `main`'s ruleset:
   - require the status check `owner-gate`, with its source set to the app, not "any source";
   - remove `policy / codeowners` from the required checks, and from `.github/required-checks`;
   - keep the agents' app off the bypass list;
   - only then turn off "Require review from Code Owners".

The job checks out only the default branch and dev-tooling, and fetches the PR's commits as data;
nothing from the PR runs. Only a PR into the default branch is judged: a check run belongs to a
commit, so a pass judged by another branch's rules could stand for the same commit in a PR into
`main`. The assessor runs before the app's token is made. If the job fails
before it posts anything, no `owner-gate` check exists for the head, so the PR can't merge. A new
push is a new commit, so an earlier verdict never carries over. A PR's runs go one at a time,
so the newest verdict is posted last. A run that fails after an earlier one passed leaves that pass
in place, so re-run a failed `owner-gate` job before trusting the check.

The Ralph loop asks for your review only when a check fails. A PR the gate passes doesn't wait
for you.

### Re-running them after an approval

Where `main` is protected, an approval passes `size` and `codeowners` in the review's own run, but
the PR's failed `pull_request` run of them still blocks the merge until it is re-run.
`approval-rerun.yml` re-runs those failed jobs when someone approves:

```yaml
# .github/workflows/approval-rerun.yml
name: approval-rerun
on:
  pull_request_review:
    types: [submitted]
jobs:
  approval-rerun:
    uses: Onato-Limited/dev-tooling/.github/workflows/approval-rerun.yml@v2
    permissions:
      actions: write
      contents: read
```

It is a workflow of its own because it needs `actions: write`: a caller that doesn't grant that
would fail to start any workflow whose job asks for it. A review that isn't an approval, or one on
a fork's PR, starts no job. For each of the PR head's `pull_request` runs with a failed job whose
check name ends in `/ size` or `/ codeowners`, it re-runs that run's failed jobs, as `gh run rerun
<run-id> --failed` does, since GitHub takes one re-run of a run at a time. A run still going is
skipped, and named. Don't list it in `.github/required-checks`.

The Ralph loop does the same for a PR it stopped for your approval, in a repo without
`approval-rerun.yml`: five minutes after the approval, if only `size` and `codeowners` are still
red, it re-runs those runs once, and merges the PR when they pass. If GitHub refuses the re-run,
the issue goes back to Todo, and its resumed session says what the app lacks.

## Claude review

Reviews a PR with Claude Code against your repo's rules, leaves inline comments and a summary
comment, and fails unless Claude approves. Shown on the PR as `<your job> / review`.

```yaml
on:
  pull_request:
    # edited: the review reads the PR body, so a body written after the push needs a fresh review.
    types: [opened, synchronize, reopened, edited]
jobs:
  claude:
    uses: Onato-Limited/dev-tooling/.github/workflows/claude-review.yml@v2
    permissions:
      contents: read
      pull-requests: write
      issues: read
      id-token: write
    secrets:
      CLAUDE_CODE_OAUTH_TOKEN: ${{ secrets.CLAUDE_CODE_OAUTH_TOKEN }}
    with:
      effort: high
```

The review reads the PR's diff from a file made before it starts, `git diff <base>...<the PR's head>`,
since GitHub won't serve the diff of a PR of more than 300 files. Files the base branch's
`.github/pr-size-exclude` matches are left out of it and only listed, as vendored or generated.

The rules come from the PR's **base branch**, so a PR can't loosen the rules it is reviewed
against: `standards` (required), `CLAUDE.md`, `spec` and `REVIEW.md` when present, and any file
`REVIEW.md` includes with a line that is only `@<path>`. Agent skills under `.claude/skills/`
come from the base branch too: the prompt lists each `SKILL.md` with its `description`, and the
review reads the skills that match the PR's files and treats code that goes against one as a
Standards finding. A skill a PR adds guides reviews only once it has merged. The review makes a
Standards pass over
the diff and PR body, and a Spec pass against the issue the PR closes and the spec. Every inline
finding starts with a label, `[Standards]` or `[Spec]` then `hard:` or `judgement:`. Hard is for
what is wrong: a bug, a broken rule, a claim in the PR body the diff contradicts. A hard finding
must be fixed, and the review requests changes only when it leaves one. A judgement finding, such
as wording or clarity, can be fixed, or declined with a reply saying why, which needs no push.
Either way the thread is then resolved. If your rules define a format for findings, the
review uses it after the label.
Beside your rules, the Standards pass refuses six test shapes in any language: a test that
can't fail, one that tests its own fakes, a name that claims more than the assertions check, a
test that repeats another, assertions pinned to the implementation, and a loose substring check
where the whole output is known. A test that can't fail is hard; the others are judgement calls.
Each review is given its earlier findings on the PR and the replies to them. It doesn't raise
again a finding that was answered, taken or left with a reason, unless the diff as it stands still
has what either pass calls hard.

A review that is sure to say the same is skipped, as when a PR is only brought up to date with
`main`. The summary comment ends with a hidden marker of its verdict and a hash of the diff against
the merge base, the PR's title and body, and the rules, with the head commit it judged. When the
newest marker is an approval of the same hash, the next run doesn't call the model, and the check
passes with `Review: skipped`, naming the commit whose approval stands.
Any change to those, including one a merge from `main` brings into the diff, or a last verdict of
REQUEST_CHANGES, runs the full review, and so does a diff that touches `.github/`. The risks
taken: a merge can change what the diff means without changing its text; and a workflow that
anyone who can push a branch adds, in this PR's history or another's, can post a forged marker.
That is no new trust: such a workflow can already post a passing `claude / review` check, or read
the review's token.

| Input | Default | |
|---|---|---|
| `model` | the action's | Model the review runs on; the summary comment names the model that ran |
| `fallback-model` | none | Model that reviews when `model` gives no verdict, e.g. because its usage is used up. A verdict from `model`, REQUEST_CHANGES included, stands. `local-ci` falls back the same way |
| `effort` | `high` | `low`, `medium`, `high`, `xhigh` or `max` |
| `standards` | `CODING_STANDARDS.md` | The check fails, naming the file, when the base branch has none |
| `spec` | `SPEC.md` | Skipped when the base branch has none |
| `allowed-bots` | none | Comma-separated bot logins whose PRs are reviewed too, usually the Ralph loop's app slug (no `[bot]`): without it, the action fails every PR a bot opens |

The models can live in `.github/review-model` on the base branch instead, so changing them never
touches the calling workflow, which a PR can't change and still get a review. One `name=value` per
line, `#` starting a comment:

```
model=claude-opus-5-5
fallback-model=claude-sonnet-5-5
```

A `model` or `fallback-model` input that is set wins over the file's line. The file is read from the
base branch, like the standards, so a PR can't choose its own reviewer. A key the file doesn't know,
or a line that isn't `name=value`, fails the check saying which line. `local-ci` and
`devtool review --local` read it the same way. When a PR does change the calling workflow, the
check says so: Claude didn't run because the PR edits the workflow that starts the review.

Before the first review:
- Install the [Claude GitHub App](https://github.com/apps/claude) on the repo, and set the
  `CLAUDE_CODE_OAUTH_TOKEN` secret (`claude setup-token` makes one).
- Merge the calling workflow to the default branch on its own. The action runs only when the
  caller is identical to the default branch's copy, so a PR that adds or changes it gets no
  review and fails the check. Such a PR needs a person to merge it, past the failed check;
  merge-when-green never will. The same goes for a later change to the caller, such as adding
  `allowed-bots`. That merge is past a red check, so the [main audit](#main-audit) opens a
  `policy-violation` issue; close it with a comment saying why.

Fork PRs are skipped, since they must never get the token, and a skipped job counts as passing,
so give them a person's review instead.

### Before the first push

`devtool review --local` runs the same review on your branch before it has a PR, and prints the
findings, hard ones first. It posts nothing and counts for nothing; the PR's own review still
decides. It exits 1 when the review asks for changes.
A [Ralph](#ralph-loop) session runs it before the push that opens its PR, with the devtool
running the loop.

```bash
uvx --from git+https://github.com/Onato-Limited/dev-tooling@v2 devtool review --local \
  [--base origin/main] [--title "feat: …"] [--body-file pr.md]
```

The title defaults to the last commit's subject. The reviewer is kept apart from the author:
- a fresh `claude -p`, started in an empty directory, with no session persistence, no auto memory
  and no MCP servers or settings but the machine's own;
- it reads HEAD's commit from a temporary worktree, never your working directory;
- the model, effort and rule files are the base branch's, from its call to `claude-review.yml`,
  so the branch under review can't change them.

It needs `claude` on the PATH, `gh` signed in, and a base that has the review job and the
standards file. When one is missing, it says which and how to fix it.

## Review threads

Fails while the PR has an unresolved review thread, outdated ones included, and lists each one.
Every thread blocks until it's resolved, a judgement finding that has been answered included. A
hard finding also blocks once resolved until a commit follows it: only a thread whose first line
is labelled `[…] judgement:` can be resolved by a reply alone. A comment without that label, a
person's included, counts as hard. It
needs no secret and runs no Claude. Shown on the PR as `<your job> / threads`.

Call it from its own workflow, not the Claude review's: review events there would create skipped
review runs, and a skipped run counts as passing.

```yaml
on:
  pull_request:
  # Not pull_request_review_comment: a reply fires pull_request_review too, so it would only
  # start a second billed run.
  pull_request_review:
jobs:
  review-threads:
    uses: Onato-Limited/dev-tooling/.github/workflows/review-threads.yml@v2
    permissions:
      contents: read
      pull-requests: read
```

A push, a review or a reply re-runs it, and a newer run on the same PR cancels an older one.
Resolving a thread starts no run, so a run that failed while a thread was open stays red until
it's re-run (`gh run rerun <run-id>`) or the next push runs it again. The Ralph loop's sessions
re-run it after resolving threads.

Make it a required check, in branch protection and in `.github/required-checks`, alongside
"Require conversation resolution before merging". Conversation resolution only asks that every
thread is resolved. This check also blocks a hard finding resolved with no commit after it,
whether a reply or a person resolved it. An edit to the PR body after the finding counts as a
commit, since a finding about the body is fixed there. Where `main` can't be protected, merge-when-green reads
the threads itself each time it runs, by the same rule.

## Merge when green

For repos without auto-merge (private repos on GitHub Free). It squash-merges a PR labelled
`merge-when-green` once all of these hold:
- every check in the default branch's `.github/required-checks` is green on the head;
- no review thread blocks it, as review-threads decides;
- the PR has a `## Retro notes` comment, when `require-retro-notes` is on;
- the branch is up to date with its base. If it's behind, the workflow updates the branch and
  merges on a later run, once the checks pass again.

The commit's title is `<PR title> (#n)` and its message is the PR body.

The merge is made by a GitHub App you own, not `GITHUB_TOKEN`, so it starts your `main`
workflows. Give the app read and write access to Contents, Pull requests and Workflows, and read
access to Checks and Commit statuses. It needs Workflows to merge a PR that changes
`.github/workflows`. Install the app on the repo, and keep its private key in an Actions secret.

Every run checks all labelled PRs, so it can be triggered by anything that might make a PR ready.
GitHub bills each job that starts as at least a minute, so the job doesn't start for an event that
can't make a labelled PR mergeable:
- an event on a PR without the label, or adding some other label to one;
- a comment on an issue;
- a `workflow_run` that didn't succeed, or ran for no PR other than for a push to the default
  branch (a fork, or a scheduled or manual run).

Every other event starts it, `status` and `push` included. A successful run for a push to the
default branch starts it too, so after one PR merges, the PRs left behind `main` are updated then, not at the
next scheduled run.

```yaml
on:
  pull_request:
    types: [labeled, synchronize, ready_for_review]
  pull_request_review:
  issue_comment:
    types: [created, edited]
  workflow_run:
    # Your workflows that report the required checks.
    workflows: [ci, policy]
    types: [completed]
  # Resolving a thread starts no run, so this catches it, and anything else that was missed.
  # Every scheduled run is billed, so it runs hourly; every 15 minutes costs 96 minutes a day.
  schedule:
    - cron: "0 * * * *"
jobs:
  merge-when-green:
    uses: Onato-Limited/dev-tooling/.github/workflows/merge-when-green.yml@v2
    permissions:
      contents: read
    secrets:
      app-private-key: ${{ secrets.MY_APP_PRIVATE_KEY }}
    with:
      app-id: "123456"
      require-retro-notes: true
```

A PR that isn't ready is left alone. The log gives one line per PR saying what it is waiting
for, and a waiting PR doesn't fail the run. A run fails only when GitHub refuses a call, and the
log says which PR and why.

## Main audit

For repos where `main` can't be protected. On every push to the default branch (`main` below) it
checks each pushed commit against the policy. Pushes to any other branch or tag are skipped, so
the default branch is the one to name in `branches:`. The checks:
- the push wasn't forced;
- the commit came from a merged PR;
- that PR was squash-merged (no merge commit, no rebase);
- every check in `.github/required-checks` was green on the PR's head. The list is read as it
  was before the push, so a push can't drop the check it fails. In a repo whose `.ralph/config`
  names an `app_slug`, also read from before the push, a check the app's newest
  `## Checks run locally` comment at that head shows passed counts as green: that's how
  `devtool local-ci --merge` merges while Actions can't run.

GitHub lists at most 250 of a push's commits. A longer push is itself reported, and the listed
commits are still checked. A push that creates `main` has nothing before it to check against,
so its run fails, saying so, and opens no issue.

A failure opens a `policy-violation` issue assigned to `assignee`, and GitHub emails them. That
matters when the push came from a bot. While that issue is open, later failures are added to it
as comments. Each entry gives the rule, the commit, what was found, the fix and the run link. The
run fails too, so the push shows a red X on `main`. Close the issue once it's dealt with.

This only checks how commits got onto `main`. Run your full check set on `main` as well, on push
and nightly.

```yaml
on:
  push:
    branches: [main]
jobs:
  main-audit:
    uses: Onato-Limited/dev-tooling/.github/workflows/main-audit.yml@v2
    permissions:
      contents: read
      pull-requests: read
      checks: read
      statuses: read
      issues: write
    with:
      assignee: your-login
```

## Main alarm

The main audit checks how commits reached `main`, not whether `main` still builds. The main alarm
watches the workflows you name, and when one of their runs on the default branch ends in
`failure` or `timed_out` it opens a `policy-violation` issue assigned to `assignee`. That covers a
push, a schedule or a manual dispatch. While that issue is open, later failures are added to it
as comments. Each entry gives the workflow, the commit and the run link. The Ralph loop stops on
that issue as it does on the main audit's.

It skips runs on other branches, runs for a `pull_request` or `pull_request_target` event, and
runs from forks, even on a branch called `main`. Its own run fails only when GitHub refuses a call.

A later green run doesn't close the issue, since the main audit uses the same issue. Close it
with a comment saying why once `main` is fixed.

```yaml
on:
  workflow_run:
    workflows: [build]
    types: [completed]
jobs:
  main-alarm:
    uses: Onato-Limited/dev-tooling/.github/workflows/main-alarm.yml@v2
    permissions:
      contents: read
      issues: write
    with:
      assignee: your-login
```

`workflows:` takes the watched workflows' `name:`s. GitHub only starts a `workflow_run` workflow
from the copy on the default branch, so it does nothing until it's merged.

## Blame ignore list

`blame-ignore-revs.yml` keeps `.git-blame-ignore-revs` listing the squash commits on the default
branch whose title starts with `prefix` (`Structural:` by default), so `git blame` skips them.
Run it on a schedule, not as a check: a merge never waits on the list.
Give it the app's `client-id`. `app-id` still works in its place; give one, not both.

```yaml
on:
  schedule:
    - cron: "17 3 * * *"
  workflow_dispatch:
jobs:
  blame-ignore-revs:
    uses: Onato-Limited/dev-tooling/.github/workflows/blame-ignore-revs.yml@v2
    with:
      client-id: Iv23liEXAMPLE
    secrets:
      app-private-key: ${{ secrets.APP_PRIVATE_KEY }}
```

Each missing commit is appended as `# <title>` and its full SHA, oldest first. When none is
missing, it does nothing. Otherwise it force-pushes `devtool/blame-ignore-revs` from the default
branch with the new entries. It opens a PR titled `chore: list structural commits in
.git-blame-ignore-revs`, with auto-merge on. If that PR is already open, it rewrites the PR's
body to list every commit. If the open PR already holds the list, it pushes nothing, since a
push restarts the PR's checks. The PR closes a tracking issue, "Keep .git-blame-ignore-revs up to date", which it
opens, or reuses while one is open, so it passes `pr-shape`. It acts as the app throughout: the
app needs read and write access to contents, pull requests and issues. Add `allowed-bots:
<app_slug>` to your [Claude review](#claude-review) caller, as for any PR the app opens.
`devtool blame-ignore-revs` without `--publish` only updates the file, to run by hand.

### A failed scheduled run

A scheduled run that fails tells nobody. Add `run-failed.yml` as a job after the one that may
fail, and a failed scheduled run opens an issue titled `<workflow>: a scheduled run failed` with the
run's link. While that issue is open, each later failure adds a comment to it. A manual run's
failure opens nothing.

```yaml
jobs:
  blame-ignore-revs:
    uses: Onato-Limited/dev-tooling/.github/workflows/blame-ignore-revs.yml@v2
    with:
      client-id: Iv23liEXAMPLE
    secrets:
      app-private-key: ${{ secrets.APP_PRIVATE_KEY }}
  run-failed:
    needs: blame-ignore-revs
    if: failure() && github.event_name == 'schedule'
    permissions:
      contents: read
      issues: write
    uses: Onato-Limited/dev-tooling/.github/workflows/run-failed.yml@v2
```

It posts with the run's own `GITHUB_TOKEN`, so it still reports when the app's token is what
failed. The permissions go on the caller's job, as a reusable workflow can't ask for more than its
caller grants. It works after any scheduled job, not only this one.

## Mutation testing

`mutation-test.yml` runs your project's `make mutation-test`, which checks that the tests would
catch a bug: it changes the code in small ways (mutants) and fails when the tests still pass.

```yaml
on:
  pull_request:
  schedule:
    - cron: "23 2 * * 0"
  workflow_dispatch:
jobs:
  mutation-test:
    uses: Onato-Limited/dev-tooling/.github/workflows/mutation-test.yml@v2
    permissions:
      contents: read
      issues: write           # the issue a failed whole-project run opens
    with:
      runs-on: macos-latest   # default ubuntu-latest
      timeout-minutes: 120    # default 60
      setup: make bootstrap   # the default: installs what the target needs
```

On a PR it runs `make mutation-test BASE=origin/<base>`, so only what the PR changed is mutated.
Any other run passes no `BASE` and mutates everything, which can take hours, so run it on a
schedule. A failure there opens one issue labelled `mutation-test`, or comments on the one that
is open, and a later passing run closes it. Add the job's name to `.github/required-checks` only
if a PR's run is quick enough to wait for.

**The target's contract.**

- With `BASE=<ref>`, mutate only what changed since the branch left `<ref>`; without it, mutate
  everything.
- Exit non-zero when a mutant survives, after printing each survivor's file and change.
- Pass when the change has nothing to mutate.

For example:

```make
# Python, with mutmut: dev-tooling's own target
mutation-test:
	uv run devtool mutation-test $(if $(BASE),--base $(BASE))

# Rust, with cargo-mutants, which exits non-zero when a mutant is missed
mutation-test:
	$(if $(BASE),git diff $(BASE)...HEAD > mutants.diff && cargo mutants --in-diff mutants.diff,cargo mutants)
```

For Swift, [Muter](https://github.com/muter-mutation-testing/muter) takes the changed files with
`--files-to-mutate`. Its docs don't say that it exits non-zero when a mutant survives, so the
target reads its Stryker-format report and fails on each `Survived` or `NoCoverage` mutant:

```make
mutation-test:
	scripts/mutation-test.sh $(BASE)
```

```sh
#!/bin/sh
# make mutation-test with Muter: $1 is the base ref, or nothing to mutate everything.
set -e
if [ -n "$1" ]; then
  files=$(git diff --name-only --diff-filter=AM "$1"...HEAD -- '*.swift' | paste -sd, -)
  if [ -z "$files" ]; then echo "No Swift file changed since $1, so nothing to mutate."; exit 0; fi
  set -- --files-to-mutate "$files"
fi
muter run --format stryker --output muter-report.json "$@"
jq -r '.files | to_entries[] | .key as $file | .value.mutants[]
  | select(.status == "Survived" or .status == "NoCoverage")
  | "\($file):\(.location.start.line): \(.mutatorName) \(.status)"' muter-report.json > survivors.txt
cat survivors.txt
test ! -s survivors.txt
```

`devtool mutation-test` is the Python runner: it maps the diff to mutmut's names for the changed
functions (see [Develop](#develop)).

[Local CI](#local-ci) runs a required mutation-test check itself: `make mutation-test` with
`BASE` set to the PR's base, in the PR's tree, on your machine's toolchain (`setup` isn't run).

## Local CI

When Actions can't run a PR's checks, for example because a private repo's minutes are used up,
`devtool local-ci` runs them on your machine, as CI would, and posts the results on the PR:

```sh
uvx --from git+https://github.com/Onato-Limited/dev-tooling@v2 devtool local-ci 154
```

It needs git 2.41 or newer, to read `.gitattributes` from the PR's base: Apple's git, from Xcode,
is older, so install one such as Homebrew's and put it first on `PATH`. Self-hosted runners need
the same.

Run it from your checkout of the project. It fetches the PR, checks out its head in a temporary
worktree, and runs each check in the base's `.github/required-checks`, in order. `review-threads`
runs last. It then posts a `## Checks run locally` comment on the PR, as the project's app, with
a row per check and the head it ran at. Those results are the ones that count: GitHub still shows
the jobs that couldn't start as failed. A failed check's whole log is kept under
`~/.cache/devtool/local-ci/<pr>/`, and its path is printed. A failed review also keeps its
run's messages and output there, in a `review-…` folder its log names.

- `devtool local-ci` with no PR checks the current branch before it is pushed. It runs, against
  `origin`'s default branch, every check that doesn't need a PR: `claude / review`,
  `review-threads` and `pr-shape` are listed as skipped. A `size` or `codeowners` check that only
  an approval would pass says `needs approval` and doesn't fail the run. It runs the branch as
  committed, so it refuses to run while the checkout has uncommitted changes, and names them.
  It posts nothing, so it needs no app key. The log of a failed check, or one that needs
  approval, is kept under `~/.cache/devtool/local-ci/<branch>/`.
- `devtool local-ci <pr>` runs the checks and posts the results.
- `devtool local-ci <pr> --merge` also merges the PR if every check passed, as
  [merge when green](#merge-when-green) would, with the local results in place of the check runs.
  Before running any check, it lists everything else that would keep the PR waiting (no label, a
  draft, blocking review threads, no `## Retro notes` comment when required, conflicts) and stops
  if there is any, so one run names them all. The Ralph loop's own runs don't stop early: they
  post the results, so a blocked head gets only the merge step later. A PR behind its base has
  its branch updated, then its checks run again on the new head and it merges, in the same run.
  It stops after 3 updates if the base keeps moving, or if GitHub hasn't moved the head after a
  minute. After the merge it [audits](#main-audit) the merge commit. A clean audit is posted on the
  commit as the app's `## Audit run locally` comment, and a violation raises the
  [alarm](#main-alarm).
- `devtool local-ci --audit <sha>` audits a commit on main that a PR merged as some other way,
  such as the merge button. It runs the same audit as `--merge`, using the results the app posted
  at the PR's merged head. A head with no results, a failed check, or a check the base doesn't
  require is not audited.
- `devtool local-ci --plan [--base <ref>]` prints what each required check would run, read at
  `<ref>` (`origin/HEAD` by default), and runs nothing.

**What it runs.** A check from one of dev-tooling's workflows (pr-policy, pr-approval, the Claude
review, review-threads) runs the same devtool command its job runs, with the inputs your call
passes. One from mutation-test runs your `make mutation-test`, with `BASE` set to the PR's base.
The review runs `claude -p` locally on your sign-in, with the call's `model`, falling back
to `fallback-model` as the workflow does. Every other required check runs only what
`.github/local-ci.toml` on the base branch gives it, one shell command each:

```toml
[checks]
"build" = "make build"
"ci / test" = "make test"
```

A required check with no command there reports `not run: no local command`, and the PR can't
merge, so list each of your own checks. A shell check runs in the PR's tree with your
environment, less any GitHub token, plus:

| Variable | Value |
|---|---|
| `LOCAL_CI_PR` | the PR's number, unset for a branch |
| `LOCAL_CI_TITLE` | its title, unset for a branch |
| `LOCAL_CI_BASE` | the base as `origin/<base>`, so `git diff "$LOCAL_CI_BASE"...HEAD` lists the PR's changes |
| `LOCAL_CI_HEAD` | the head SHA being checked |

**Who it runs.** The PR's code runs on your machine as you, so local-ci runs only PRs by you or
by the project's app (`app_slug` in the base's `.ralph/config`). It posts as the app, so it needs
the app's `.ralph/config` keys, as [opening a PR as the app](#opening-a-pr-as-the-projects-app)
does.

**One version.** The devtool you run must be the major version your workflows call dev-tooling
at, or local-ci refuses to start and names the calls that differ. Run it from `@v2` with
`uvx`, as above.

The [Ralph loop](#ralph-loop) runs local-ci itself with `--local-ci`.

## Ralph loop

`devtool ralph` works through a milestone's issues unattended, one fresh Claude session per
issue, until the milestone is done or something needs you. Run it from the project's checkout:

```sh
uvx --from git+https://github.com/Onato-Limited/dev-tooling@v2 devtool ralph --milestone 12
```

- `--milestone N` is the parent issue; its sub-issues are the milestone.
- `--dry-run` prints the issue it would take next, and changes nothing.
- `--max-iterations N` caps the sessions it starts (3 by default); `0` means no cap.
- `--local-ci` is for when Actions can't run, e.g. a private repo's minutes are used up. Each
  session then runs `devtool local-ci <pr>` itself, with the loop's devtool, and fixes what it
  reports, review threads included, as it would CI's. If a PR's head still fails locally once
  its session has ended, its issue goes back to Todo and a resumed session fixes it; if that
  session leaves the same head failing, the issue goes to In review for you. The loop runs `local-ci --merge` itself, one PR at a time, on each PR it waits on whose head
  has no local results yet. A head that passed but hasn't merged (open threads, missing retro
  notes) gets only the merge step again, with the results already posted, every 10 minutes. A
  failed head of a PR no issue holds waits for a fix. A PR's failure streak counts its failed `local-ci` runs (the
  app's `## Checks run locally` comments, one per head), not its check runs, which all fail.
  Whatever the flag, the start gate counts a merge commit with the app's `## Audit run locally`
  comment, from `local-ci --merge`, as audited. With the flag, a merge you made on GitHub, whose
  audit run Actions refused, doesn't stop the loop. It runs `local-ci --audit` on each such
  merge back to main's newest real audit result, oldest first, and starts if they were all
  audited. The first one it can't audit stops it, before any newer one, so the gate still holds.

A sub-issue of the milestone with no status on the board, such as one a session split off, is
moved to Todo, so it is taken; a drafted one still waits for `plan-approved`.

Each pass takes the lowest-numbered open Todo issue with no open blocker, moves it to In
progress, and starts `claude` in a worktree of its own on `<prefix>/<issue>-ralph`. The session
opens a PR, and the loop arranges its merge, keeps it up to date with `main` where `main`'s rules
require that, and waits for it.
A PR is brought up to date only when a ruleset or branch protection on the
default branch requires branches to be up to date before merging, read once a run; elsewhere a
PR behind `main` merges as it is, and each update would only re-run its CI. The issue stays In
progress while it waits. In review means you're needed: an issue moves there,
and you're told, only when the session says `NEEDS_HUMAN:` or opens no
PR, or when its PR has had changes requested 3 times, has failed CI 3 runs in a row, can't be
brought up to date with `main` (a conflict, or `update_hook` failed), or was sent back to its
session and came back unchanged. Your review is then requested on each of the issue's open PRs,
so everything that needs you is in your review requests.

Before it takes a new issue, the loop looks at each PR it waits on whose session has ended. One
that only its session can move on goes back to it. That covers a PR that conflicts with `main`, a
failed check other than `size`, `codeowners` or `owner-gate`, and an open review thread once its
checks have settled. Any red check counts, required or not: a session is asked to fix whatever CI
reports, and the loop merges an approved PR only once every check passes. Its issue moves to Todo, with a comment saying why, and is taken ahead of any other, so
the resumed session fixes the PR before any new issue starts. The loop logs this as `PR #130
conflicts with main; resuming #18`. If the PR's head is unchanged after that session, the issue
goes to In review for you. A PR waiting only on CI is left to wait. One failing only what your
approval passes waits too, and the first time the loop sees it, it requests your review, writes
why in the brief and tells you. After 5 merged PRs, and before it
stops, an improver session reviews them if the project has `.ralph/IMPROVE.md`. The loop
arranges the merge of each PR the improver opens and waits for it. When an improver PR fails
only `size` or `codeowners`, which pass only on your approval, the loop watches it for your
approval instead, as it does a session's PR: it requests your review, writes why in its brief and
tells you. Once you approve and its checks pass, the loop merges it. If the wait runs out first,
the stop lists it under "Still without your approval".

A session Claude's usage limit cuts off doesn't need you. Its issue stays In progress, the loop
prints when the limit resets and starts nothing before then, and the same issue runs again in its
worktree, told to carry on from what the worktree holds.
With `fallback_model` set (see [`.ralph/config`](#ralphconfig)), the loop carries on with the
fallback at once instead, and waits only if that is cut off too.

Nor does a job GitHub cancelled before any step ran, as when no runner picked it up. When a PR
the loop waits on has one on its head commit, the loop re-runs that run's failed jobs
(`gh run rerun <id> --failed`) and keeps waiting, logging each try with the jobs, as in `PR #12:
ci-ios in run 900 was cancelled before any step ran; re-running it (2/5)`. It tries up to 5 times
a run; a sixth such cancellation is a failure, as any other is, and the loop says so once with
GitHub's annotation (e.g. `The job was not acquired by Runner of type hosted even after multiple
attempts`). No session is spent on these re-runs. A run on
`main`'s newest commit with such a job is re-run the same way each time the loop reads `main`'s
checks. Past the cap there it gives up on the run, since a cancelled run doesn't hold `main` red.

A session whose PR can only pass `size` or `codeowners` on your approval requests your review,
says why in its [brief](#the-brief), and stops with `NEEDS_HUMAN: PR #<n>
needs your approval: …`. It requests the review for `codeowners` too, since GitHub requests code
owners' reviews on private repos only on paid plans. The loop watches that PR while it runs. Once
you approve it in GitHub's review UI, the loop waits for the approval's re-runs (see [Re-running
them after an approval](#re-running-them-after-an-approval)): it gives a red check five minutes to
start again. If every check then passes and no review thread is open, the loop brings the PR up to
date with `main` if it's behind and merges it, with no resumed session; the issue stays In
progress. Otherwise the loop moves the issue back to Todo, and a resumed session finishes the PR.
If the loop has stopped before you approve, its stop
message lists the PR; move the issue back to Todo yourself.

To ask a question, or answer the one a PR stopped on, comment on the PR. While an issue is In
review, the loop watches each of its PRs for a comment from you made since the PR's
[brief](#the-brief) was last edited. On one, it moves the issue back to Todo, and the resumed
session answers in a PR comment, makes the change you asked for, or both, then updates the brief;
you're told again if it still needs you. Only your comments on the PR itself count, not replies
on review threads, nor a comment one of your own Claude sessions posted for you under the
`> 🤖 Agent comment` marker. Each comment resumes one session: as the loop moves the issue back,
it sets each of the issue's briefs' why to `Nothing yet.`, which leaves your comment older than
the brief, and a session that then stops without a why gets its stop's reason written in. If you
commented while that session ran, the loop writes nothing and doesn't ping you: the edit would
bury your comment, and the next pass resumes the session for it instead. The
loop waits an hour for your answer, as it does for an approval, and its stop message lists the
PR. A comment you make while the loop is stopped is picked up when it next starts: each pass, it
checks every In review issue's open PRs, whichever run stopped them, but waits only on this
run's. A PR with no brief was never stopped for you, so your comments there never move its issue:
an In review issue you're working on by hand stays yours.

A PR that stopped only because of its checks needs nothing more from you once they pass. That
covers a session that stopped with `needs a re-run of <check>`, because GitHub refused the app the
re-run, and CI that failed three runs in a row. The loop marks such a brief with
`<!-- devtool:until-green -->` on its second line, and a later pass, even in a later run, moves
the issue back to Todo once every check on the PR has passed and GitHub isn't blocking it on an
older failed run. So re-running the run yourself is enough. Any other stop still waits for your
comment or approval. In local mode the checks are local runs, so the mark isn't used.

The loop stops, and says why, when nothing is left to take, at the iteration cap, or when its
PRs still haven't merged, been approved, or had your answer, after it has waited an hour.
A `gh` call that fails with an HTTP 5xx, or on the network (a timeout, a reset or refused
connection, a DNS lookup, a TLS handshake or a cut-off response), is retried after 30 s, 1, 2, 4
and 8 minutes, with a line printed for each retry; the loop stops only if the fifth retry fails too, and says it gave
up after 5 retries. Any other `gh` error, and any failure to mint the app's token, stops it at
once.
It won't start while `main`'s latest `audit_check` run is red or a `policy-violation` issue is
open (see [Main audit](#main-audit)); that stop reads `Ralph loop stopped: NEEDS_HUMAN: …`.
Before it takes each issue, and once it runs out of issues, it reads `main`'s required checks
from `.github/required-checks`. If one's newest run on `main`'s latest commits failed or timed
out, it takes no more issues and starts no improver. A cancelled run doesn't count, so the run
before it decides. A newest run Actions refused before any step means Actions no longer checks
`main` (`--local-ci` checks each PR instead), so an older red run doesn't hold.

The PR to blame for a red check is the one that merged the oldest commit of its red streak, back
to its last green run. There is none when main's last 20 commits show no green run of it, when
that commit came from no PR, or when a commit between it and the green run has no run of the
check (none, refused or cancelled), since either could have broken it.

With a PR to blame, the loop first reopens each issue that PR closed, moves it to Todo, and
comments there why, so a revert can never leave the issue closed. Then a fix-main session, in a
detached worktree of `main` with the packaged `ralph_fix_main.md` prompt, reverts the PR as a PR of
its own with auto-merge on, or fixes it forward when the fix is one or two obvious lines. The loop
messages you which PR reverts it, and waits for that PR to merge and for `main`'s checks to run on
it, for up to an hour each, even when no issue is left to take. Each blamed PR gets one fix-main
session a run, and the stop summary lists them under "Reverted or fixed forward".

The session that takes a reverted issue again gets the issue's latest revert comment in its
prompt, after `Reverted:`. It starts from the reverted work, on a branch cut from the new `main`.
An issue is tried again only once. If the PR that closed it is blamed again, the loop still
reverts that PR, but leaves the issue closed and stops with
`NEEDS_HUMAN: #<n> was reverted twice: <check>`.

A reverted issue is never left closed. Every pass, the loop checks each closed issue in the
milestone whose close it hasn't checked yet, so a close is checked once and an issue closed again is
checked again. An issue the loop reverted counts as redone only when a PR merged after the revert
note closed it, and the revert PR itself doesn't count. Otherwise the loop reopens the issue and
moves it back to Todo. That covers an issue closed by a person, by the revert PR, or by an older PR.

The loop stops with `NEEDS_HUMAN: main is red: …` when there is no PR to blame, when the
fix-main session needs you or opens no PR, when its PR doesn't merge within the hour, or when
`main` is still red an hour after it merged. Its open PRs still get their hour to merge first.
The stop names each red check, its run, and the PR it blames with the issues that PR closed, or
says there is no PR to blame. Revert or fix the PR that broke `main`, then start the loop again.

After every pass the loop removes the worktree and branch of each closed issue, however its PR
merged: by you, by auto-merge while the loop was stopped, or in another run. It keeps the
worktree of an issue it moved to In review this run, for you to look at. Whenever it removes a
worktree, one with changes or one a process is working in (an IDE's service, a shell) stays: the
loop says so once, lists it under `Worktrees left in place` with why, and tries again next pass.

While it runs, the loop prints a line to its terminal for each step, starting with the time:
its start (how many issues are left, and the next), each session's start (the issue's title,
its log and its worktree), each PR opened and merged (with the minutes since its session
started), each board move it makes and why (`#7 → Todo (PR #12 was approved, but policy / size
failed)`), each PR it brings up to date with `main` or stops waiting on, the improver's proposals
and needs, a usage-limit wait (with the time it carries on), each retry of a failed `gh` call,
and every stop, with the same text you're sent. They're plain lines, so they read the same piped
or through `tee`. `--dry-run` prints only the next issue.

Every message to you starts `Ralph loop`. A `notify` command that should only page for what
needs you can match `needs you`, `NEEDS_HUMAN:`, `needs your decision` and `can't start`; every
stop starts `Ralph loop stopped:` or `Ralph loop can't`.

### What it runs as

- **You**, through `gh`: reading and moving the board, labels and comments. A GitHub App can't
  move cards on a user-owned project. Your login is the only one whose `plan-approved` label or
  approving review counts for the loop.
- **The project's GitHub App**, in each session: commits, pushes and PRs, authored as
  `<app_slug>[bot]`. The bot's user ID, for its commit email, isn't configured: each run, a dry run
  included, looks it up with `gh api users/<app_slug>[bot]`, so a wrong `app_slug` stops the loop
  there. Give the app read and write access to Contents, Pull requests, Issues and Actions, and read
  access to Checks. Actions lets a resumed session re-run a `size` or `codeowners` job that failed
  before your approval, which a protected `main` needs. It also needs Workflows if a session may
  change `.github/workflows`: GitHub refuses the app's push of a commit that does. Pushing `main`'s
  merge to a PR's branch needs no Workflows, even when `main`'s new commits change a workflow.
  Install the app on the repo, and keep its private key in your login keychain under the app's slug:
  `security add-generic-password -s <app_slug> -a private-key -w "$(cat <key>.pem)"`. A real run
  mints a token before taking an issue, so a missing key stops it at once. Add `allowed-bots:
  <app_slug>` to your [Claude review](#claude-review) caller too: the review action refuses a PR a
  bot opened unless that bot is listed, so without it every loop PR's `review` check fails.

Branches use the repo's git identity as their prefix: `git config github.user`, or else your
email's name without GitHub's `NNN+`.

### The board

A GitHub project with a Status field whose options are Todo, In progress, In review, Done and
Attended. The loop never takes an Attended issue, so put the ones you work yourself there. Turn
on the project's built-in workflows Item closed, Pull request merged and Auto-add to project;
the loop won't start without them. Turn off Pull request linked to issue: it moves an issue to
In review as its PR opens. If it stays on, the loop moves the issue back to In progress.

An issue labelled `draft` is proposed, not planned. Once you add `plan-approved` to the
milestone, the loop removes `draft` and moves each draft to Todo, leaving Attended ones where
they are.

### `.ralph/config`

One `name=value` per line. A line starting with `#` is a comment; a `#` later in a line is part
of the value.

Settings for one machine go in `.ralph/config.local`, in the same form, read on top of
`.ralph/config`: a key there wins. Keep it out of git, with `.gitignore` or, to leave the repo
unchanged, `.git/info/exclude`. It is the place for `inbox_url`, which names your machine on your
private network and shouldn't be committed, and for `session_path` or `notify` when they differ
from machine to machine. The loop, `devtool pr create` and `devtool inbox` all read it.

| Key | |
|---|---|
| `app_id`, `installation_id`, `app_slug` | The GitHub App, and the installation on this repo. Required. |
| `board_owner`, `board_number` | The project: its owner (a user or an organization) and the number from its URL. Required. |
| `merge_mode` | `auto` turns on auto-merge for each PR; `label` adds `merge-when-green` (see [Merge when green](#merge-when-green)). Required. |
| `review_check` | The review's check name, `claude / review` by default. |
| `audit_check` | The main audit's check name, `main-audit / audit` by default. |
| `notify` | A command run with each message to you as its last argument. Every message is printed too. |
| `cleanup_list`, `cleanup_prune` | Set both or neither. The first prints the issue numbers that have a device of their own (a simulator, say), one per line; the second, given an issue, removes its device. The loop prunes each closed issue's device after every pass. |
| `update_hook` | A shell command run as the bot after `main` is merged into a PR's branch. It runs in a fresh worktree, `<checkout>-update-<pr>`, with a detached `HEAD` at `origin/<branch>`, so it holds nothing a session built or installed and has no current branch. The worktree is removed afterwards, and `session_path` isn't on its `PATH`. The hook may resolve conflicts and commit; it must commit whatever it changes, or stage it during a conflicted merge. The update fails if the hook exits non-zero, or leaves a conflict or anything `git status` lists, untracked files included. |
| `session_path` | Directories put first on the session's `PATH`, separated by `:`. A leading `~/` (or `~` alone) is your home directory, and other entries that aren't absolute are from the checkout, `~name/…` included. |
| `inbox_url` | Usually in `config.local`. Where you reach [`devtool inbox`](#the-inbox), such as `https://<machine>.<tailnet>.ts.net`. When set, a message that needs you links to the PR's page there, `<inbox_url>/<owner>/<repo>/pull/<n>`, instead of its brief. The brief is still written. |
| `model` | The model every session runs on (issue sessions, resumed ones and the improver), passed as `claude --model`. Unset, sessions use your default model. |
| `fallback_model` | One model, or several separated by commas, passed as `claude --fallback-model`: Claude Code turns to them when `model` is busy or unavailable. A usage limit is covered as well: when one cuts a session off, the loop carries that session straight on with the first fallback as its model, the rest as its fallbacks, and starts every session that way until the limit resets, then goes back to `model`. If the fallback is cut off too, the loop waits for the reset as it does without one. |

`notify` and the cleanup commands run in the checkout.

### The brief

Each session keeps one comment on its PR for you to decide from, without reading the diff. Its
first line is `<!-- devtool:brief -->`, and its sections are `## Why this needs you` (`Nothing
yet.` until something does), `## Summary`, `## Changes`, `## Risk` (the session's own view,
with a link to the review's verdict) and `## Use cases`. The
session edits that comment after each push and when it stops for you, so there is only ever
one. When the loop itself moves an issue to In review, with no session running to say why, it
writes its reason into `## Why this needs you` on each of the issue's open PRs, and gives a PR
that has no brief one holding that section alone. The loop's message to you links to the
brief, or to its comment on the issue when there is no PR. Only a comment from the app's bot or
from you counts as the brief. A project with its own `.ralph/PROMPT.md` gets briefs once that
prompt asks for them, with that marker and those headings.

### Prompts

`.ralph/PROMPT.md` is what each session is told, with `{issue}`, `{branch}` and `{approver}`
(your login) filled in, and `{test_shapes}` as the list of test shapes the CI review refuses.
Without one the loop uses its own, which reads the project's `CLAUDE.md` and lists those shapes. Either way the
session's last message must end with a `PR: #<number>` line once it has a PR, and a
`NEEDS_HUMAN: <reason>` line when it stops for you.

`.ralph/IMPROVE.md` is the improver's prompt, with `{prs}` filled in (`PRs #60, #61`). It
ends with a `PR: #<number>` line for each PR it opens and a `PROPOSED: #<number>` line for
each issue it proposes. The loop labels each proposal `proposal`, and its message to you links to
the proposal's page in [`devtool inbox`](#the-inbox), or to the issue if `inbox_url` isn't set.
Once you approve it there (your `plan-approved`, which nobody has taken off since), the loop's next
pass makes it a sub-issue of the milestone, takes off `proposal`, and moves it to Todo. devtool adds its own instructions to
the end: the improver stays with each PR it opens through its checks and review, fixing findings
and resolving threads as an issue session does, and asks for your review when only `size` or
`codeowners` fails.

Each session's output is in `.ralph/logs/`. [`devtool inbox`](#the-inbox) follows it as it is
written.

## Opening a PR as the project's app

GitHub won't let a PR's author approve it. So when you open PRs and approve them, your sessions
should open them as the project's GitHub App:

```sh
devtool pr create --title "feat: …" --body-file body.md
```

It runs `gh pr create` with your arguments and a fresh installation token for the app, so the PR's
author is `app/<app_slug>`, and you can approve it. The token goes to that one call only: commits
and pushes keep your git identity, so push the branch first. It reads `app_id`, `installation_id`
and `app_slug` from `.ralph/config` at the repo's root. Those are the same keys, the same app and
the same keychain key as the [Ralph loop](#what-it-runs-as) uses, and none of the loop's other keys
are needed. The app needs read and write access to Pull requests. Add `allowed-bots: <app_slug>`
to your [Claude review](#claude-review) caller too: the review action refuses a PR a bot opened
unless that bot is listed, so without it the PR's `review` check fails.

## The inbox

A page to decide a PR from, served from your own machine:

```sh
devtool inbox [<checkout> ...] [--port 8377] [--host <name>]
```

Give it the checkout of each repo whose Ralph loop it serves, or run it with none from inside one
checkout to serve just that one. Each checkout needs its `.ralph/config`, and its repo is the one
`gh` names there. Then open `http://127.0.0.1:8377/`: under each repo's name, it lists the open PRs
whose brief says they need you, each with why. A repo with none waiting isn't shown, and one
GitHub refused shows what GitHub said, while the others still list. A brief whose `## Why this needs you` is
`Nothing yet.` isn't listed, and one without that section is, so it isn't missed. Nor is a PR
whose checks are still running: nothing can be decided until they finish, and the loop rewrites
the brief then. Its page still opens from a direct link. The list reads the 100 most recently
updated open PRs, and each one's first 100 comments.

A PR's page, `/<owner>/<repo>/pull/<n>`, shows the PR's [brief](#the-brief) as plain text, its
checks' states, each linked to its run, an **Approve** button and a text field. Approve posts your approving review; the field posts a PR comment, which the
[Ralph loop](#ralph-loop) hands to a resumed session. Both go through `gh`, so they are yours,
exactly as if made on GitHub, and the page holds nothing itself: every view but a loop's is read
from GitHub.
Each page links back to the list.

Below the PRs, the list shows each open issue labelled `proposal` that you haven't approved yet:
an issue the improver proposed. Its page, `/<owner>/<repo>/issues/<n>`, shows the issue and its
comments, with **Approve**, **Decline** and a text field. Approve adds `plan-approved` as you.
Decline closes it as not planned. The
field posts an issue comment. A proposed PR's number goes to its PR page.
It reads each repo's app slug from that checkout's `.ralph/config`, since only the app's bot's
comment, or yours, counts as the brief.

**Running loops.** Last, the list shows each Ralph loop running from the checkouts it serves, with
its latest session and when that last wrote. A loop's page, `/<owner>/<repo>/loop/<milestone>`,
follows the session: Claude's text and its tool calls, from the last 200 lines of the log on, with
new ones added every 2 seconds. When the loop starts its next session, the page moves to that log.
It is read from `.ralph/logs/` in the checkout, where a running loop holds a lock on
`loop-<milestone>.lock`; a loop started before devtool did that isn't listed until it restarts.
Two loops run from one checkout share its logs, so both pages show the newest.

**Who can reach it.** It listens on `127.0.0.1` only, and has no login of its own: whoever can
reach the page can approve as you, and read what your loops' sessions say and run. It answers only under a name it knows, which stops another
site from reaching it through your browser: `localhost`, `127.0.0.1`, and each name you pass
with `--host`.

To use it from your phone, publish it on a private network that only you are on, never on a
public address or a network you share. With Tailscale, that is two steps, because
`tailscale serve` passes on the name your phone asked for:

```sh
devtool inbox ~/code/app ~/code/site --host <machine>.<tailnet>.ts.net
tailscale serve 8377
```

Then open `https://<machine>.<tailnet>.ts.net/` on your phone. If the page says it isn't served
under that name, start it again with that name as `--host`. Set `inbox_url` in each loop's
`.ralph/config.local` to that one address, and the loop's message links to the PR's page instead
of its brief. `config.local` is never committed, so your private network's name stays out of the
repo.

## Develop

```sh
make bootstrap
make test lint coverage
make mutation-test BASE=origin/main
```

`make mutation-test` runs [mutmut](https://github.com/boxed/mutmut) through `devtool
mutation-test`. With `BASE`, it mutates only the functions holding a line changed since the branch
left that ref, committed or not: module-level functions and the methods of module-level classes,
with a nested function counted as part of the one holding it. A new or renamed module counts as
changed throughout. Without `BASE` it mutates every function, which takes hours. It fails when a
mutant survives or no test runs its code, after `mutmut show` prints each one's change. Changed
functions that give mutmut nothing to mutate (an f-string alone, a decorated function) pass.

See `CLAUDE.md` for the workflow and `CODING_STANDARDS.md` for the rules.

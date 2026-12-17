"""Ralph loop: works through a milestone's issues, one fresh session per issue."""

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Protocol

from devtool import brief
from devtool.gh import GitHubError
from devtool.main_audit import LOCAL_AUDIT
from devtool.ralph_answers import Answers
from devtool.ralph_approvals import Approvals
from devtool.ralph_local_runs import LocalRuns
from devtool.ralph_red_main import RedMain

TODO, IN_PROGRESS, IN_REVIEW, DONE = "Todo", "In progress", "In review", "Done"
NO_STATUS = "No status"  # on the milestone, but given no status on the board
# The owner works these issues themselves; the loop never takes one.
ATTENDED = "Attended"
STUCK_AFTER = 3
IMPROVE_AFTER = 5  # merged PRs between improver passes
POLL_SECONDS = 60
# A PR's checks on its newest commit.
CHECKS_PENDING, CHECKS_PASSED, CHECKS_FAILED = "pending", "passed", "failed"
# The prompt's form for a re-run GitHub refused the app.
RERUN = re.compile(r"PR #(\d+) needs a re-run of ")
MERGE_TIMEOUT = 3600
# How often a green head that hasn't merged gets local-ci's merge step again.
LOCAL_MERGE_EVERY = 600
# How long an approved PR's red checks are given to start their re-runs, which the
# approval's own workflow run starts, before the loop counts them as red.
RERUN_GRACE = 300
# GitHub cancels a job no runner took, hosted macOS ones most often, so it may take a few tries.
UNSTARTED_RERUNS = 5
# The shape the session prompt gives a stop that waits on the owner's approving review.
APPROVAL_STOP = re.compile(r"PR #(\d+) needs your approval:")
# The checks that pass only on a person's approving review.
APPROVAL_CHECKS = ("size", "codeowners", "owner-gate")
# The board only stays true while these GitHub Projects built-in workflows move the cards.
REQUIRED_WORKFLOWS = (
    "Item closed",
    "Pull request merged",
    "Auto-add to project",
)


@dataclass(frozen=True)
class Issue:
    number: int
    status: str
    is_open: bool = True
    open_blockers: tuple[int, ...] = ()
    draft: bool = False  # proposed for the milestone; waits for the owner's plan-approved
    # A proposal no one ruled on: waits for its own plan-approved, not the milestone's.
    unruled: bool = False
    title: str = ""
    reverted: str = ""  # its latest revert note, for the session that tries it again
    closed_at: str = ""  # when it was last closed, if it was


@dataclass(frozen=True)
class Unstarted:
    """A workflow run whose jobs GitHub cancelled before any step: no runner took them."""

    run: int
    jobs: tuple[str, ...] = ()
    note: str = ""  # GitHub's annotation on one of them, e.g. "…not acquired by Runner…"


@dataclass(frozen=True)
class PullRequest:
    number: int
    merged: bool = False
    changes_requested: int = 0
    ci_failure_streak: int = 0
    has_retro_notes: bool = True
    behind: bool = False
    conflicted: bool = False  # GitHub can't merge it into its base without a person
    branch: str = ""
    unresolved_threads: int = 0
    blocked_with_checks_passing: bool = False  # every check passed, yet GitHub won't merge it
    checks: str = CHECKS_PASSED
    failed_checks: tuple[str, ...] = ()  # the head's failed checks, by name, sorted
    never_started: tuple[Unstarted, ...] = ()  # head runs with a job cancelled before any step
    approval_runs: tuple[int, ...] = ()  # head runs whose size or codeowners job failed
    head: str = ""
    local_passed: bool | None = None  # the app's local-ci results at the head; None if none yet


@dataclass(frozen=True)
class AgentPR:
    """An open PR the agent app opened, as GitHub's mergeStateStatus and its head's newest check
    runs show it."""

    number: int
    head: str
    state: str  # CLEAN, BLOCKED, DIRTY, …
    merge_arranged: bool = False  # auto-merge on, or the merge label in label mode
    turned_off: bool = False  # its merge was arranged once, and then turned off
    owner_turned_off: bool = False  # the owner turned its auto-merge off last
    pending: bool = False
    failed: bool = False
    cancelled_runs: tuple[int, ...] = ()  # the workflow runs of its required checks' cancelled runs
    issue: int | None = None  # the loop issue whose branch it is on
    unresolved_threads: int = 0


@dataclass(frozen=True)
class Outcome:
    pr: int | None
    needs_human: str | None = None
    also: tuple[int, ...] = ()  # other PRs the session opened, such as a checkpoint's fixes
    limit_resets: float | None = None  # when the usage limit that cut the session off resets


@dataclass(frozen=True)
class Improvement:
    """What an improver session did: fix PRs it opened, and what it left to the owner."""

    prs: tuple[int, ...] = ()
    proposals: tuple[int, ...] = ()
    needs_human: str | None = None
    left_in_place: str | None = None  # why its worktree could not be removed


RED_MAIN = "NEEDS_HUMAN: main is red"
REVERT_NOTE = "Back in Todo: main's"  # how the loop's comment on a reverted issue starts


class Unreadable(GitHubError):
    """GitHub kept failing to answer a PR's query, through every retry."""

    def __init__(self, pr: int, error: GitHubError):
        super().__init__(str(error), error.said)
        self.pr = pr


@dataclass(frozen=True)
class RedCheck:
    """A required check that is red on main, its newest run, and the PR whose merge turned it
    red with the issues that PR closed. `pr` is None when main's latest commits don't show it."""

    name: str
    url: str
    pr: int | None
    issues: tuple[int, ...] = ()

    def __str__(self) -> str:
        if self.pr is None:
            return f"`{self.name}` ({self.url}), with no PR to blame"
        closes = f" (closes {', '.join(f'#{n}' for n in self.issues)})" if self.issues else ""
        return f"`{self.name}` ({self.url}), turned red by PR #{self.pr}{closes}"


class ReadsBoard(Protocol):
    def board_workflows(self) -> dict[str, bool]: ...
    def milestone_issues(self, milestone: int) -> list[Issue]: ...


class GitHub(ReadsBoard, Protocol):
    def pull_request(self, number: int) -> PullRequest: ...
    def has_open_pr(self, issue: int) -> bool: ...  # one closes it or is on its branch
    def issue_prs(self, issue: int) -> tuple[int, ...]: ...  # those open PRs, by number
    def is_open(self, issue: int) -> bool: ...
    def set_status(self, issue: int, status: str) -> None: ...
    def reopen(self, issue: int) -> None: ...

    def revert_notes(self, issue: int) -> list[str]:
        """The loop's revert notes on the issue, oldest first."""
        ...

    def left_closed_after_revert(self, issue: int) -> bool:
        """Whether the loop reverted the issue's work and it is closed, but not by a PR
        merged since."""
        ...

    def comment(self, issue: int, body: str) -> str: ...  # the comment's URL
    def plan_approved(self, parent: int) -> bool: ...  # the owner added plan-approved last
    # Out of the milestone (`linked`: it is a sub-issue) and labelled for the owner; where
    # they decide it.
    def propose(self, issue: int, milestone: int, linked: bool) -> str: ...
    def approved_proposals(self) -> list[int]: ...  # proposals the owner approved
    # A sub-issue, unless `linked` says it is one already, and no longer proposed.
    def adopt(self, issue: int, milestone: int, linked: bool) -> None: ...
    def approved(self, pr: int) -> bool: ...  # the owner's latest deciding review approves
    def rerun_failed(self, run: int) -> None: ...  # a workflow run's failed and cancelled jobs
    def undraft(self, issue: int) -> None: ...
    def arrange_merge(self, pr: int) -> None: ...  # per the project's merge mode
    def request_review(self, pr: int) -> None: ...  # the approver's
    # Puts why the owner is needed in the PR's brief, making one if need be; the brief's URL.
    def explain(
        self, pr: int, reason: str, *, overwrite: bool, until_green: bool = False
    ) -> str: ...

    def until_green(self, pr: int) -> bool: ...
    # The owner's newest comment on the PR since its brief was last edited, by its ID.
    def owner_comment(self, pr: int) -> int | None: ...
    def failed_audit(self) -> str | None: ...  # main's latest audit run's URL, if it is red
    def requires_up_to_date(self) -> bool: ...  # whether a PR must be up to date to merge
    def red_checks(self) -> list[RedCheck]: ...  # main's red required checks

    def main_never_started(self) -> tuple[Unstarted, ...]: ...  # main's head, the same
    def unaudited_merges(self) -> list[str]: ...  # those Actions refused, oldest first
    def policy_violations(self) -> list[int]: ...  # the open policy-violation issues
    def agent_prs(self) -> list[AgentPR]: ...  # the open PRs the agent app opened


class Session(Protocol):
    # `while_running` is called every POLL_SECONDS until the session ends.
    def work(self, issue: Issue, while_running: Callable[[], None]) -> Outcome: ...
    def remove(self, issue: int) -> str | None: ...  # what failed, if the worktree stays
    def worktrees(self) -> list[int]: ...  # the issues with a worktree of the loop's
    def in_use(self, issue: int) -> str | None: ...  # what is working in its worktree, if any
    def update(self, pr: PullRequest) -> str | None: ...  # merges main in; what failed
    def improve(self, prs: tuple[int, ...], while_running: Callable[[], None]) -> Improvement: ...
    # Reverts the PR `check` blames, as a PR of its own, or fixes it forward.
    def fix_main(self, check: RedCheck, while_running: Callable[[], None]) -> Improvement: ...


class Devices(Protocol):
    def issues(self) -> list[int]: ...  # the issues with a device of their own
    def prune(self, issue: int) -> str | None: ...  # why it stays, if it does


def branch_name(prefix: str, issue: int) -> str:
    """The branch an issue's sessions work on, and the loop looks for its PR on."""
    return f"{prefix}/{issue}-ralph"


def next_issue(issues: list[Issue]) -> Issue | None:
    """The lowest-numbered open Todo issue with no open blocker that isn't a draft or an unruled
    proposal. One with no board status counts as Todo, as the loop moves it there. Only those are
    taken, so an Attended issue never is."""
    ready = [
        i
        for i in issues
        if i.is_open
        and i.status in (TODO, NO_STATUS)
        and not (i.open_blockers or i.draft or i.unruled)
    ]
    return min(ready, key=lambda i: i.number, default=None)


def stuck_reason(outcome: Outcome, pr: PullRequest | None) -> str | None:
    if outcome.needs_human:
        return f"needs a human: {outcome.needs_human}"
    if pr is None:
        return "no PR opened"
    if pr.changes_requested >= STUCK_AFTER:
        return f"PR #{pr.number}: the review requested changes {pr.changes_requested} times"
    if pr.ci_failure_streak >= STUCK_AFTER:
        return f"PR #{pr.number}: CI failed on {pr.ci_failure_streak} runs in a row"
    return None


def until_green(outcome: Outcome, pr: PullRequest | None) -> int | None:
    """The PR whose checks passing is all the stop needs: one with a re-run the app may not
    start, or whose CI kept failing. None when the stop needs the owner otherwise."""
    if outcome.needs_human is not None:
        rerun = RERUN.match(outcome.needs_human)
        return int(rerun[1]) if rerun else None
    if pr is not None and pr.changes_requested < STUCK_AFTER:  # stuck_reason's own order
        return pr.number
    return None


def only_approval_fails(pr: PullRequest) -> bool:
    """Every failed check is one only a person's approving review passes."""
    return bool(pr.failed_checks) and all(map(is_approval_check, pr.failed_checks))


def needs_session(pr: PullRequest, local: bool) -> str | None:
    """What only the PR's session can fix: a conflict with main, a failed check other than one
    an approval passes (not while a never-started run may still pass it), or an open review
    thread once the checks have settled, as a review still running may add more. In local mode
    a failed head is sent back by its local run, not by its checks."""
    if pr.conflicted:
        return f"PR #{pr.number} conflicts with main"
    failed = [name for name in pr.failed_checks if not is_approval_check(name)]
    if failed and not local and not pr.never_started:
        return f"PR #{pr.number}'s {', '.join(failed)} failed"
    if (count := pr.unresolved_threads) and pr.checks != CHECKS_PENDING:
        return f"PR #{pr.number} has {count} unresolved review thread" + "s" * (count != 1)
    return None


def is_approval_check(name: str) -> bool:
    return name.rpartition("/")[2].strip() in APPROVAL_CHECKS


def trouble(pr: AgentPR) -> str | None:
    """What only a session or the owner can fix on an agent PR."""
    found = [
        why
        for why, holds in (
            ("conflicts with its base", pr.state == "DIRTY"),
            ("has a failed check", pr.failed),
            ("has unresolved review threads", pr.unresolved_threads > 0),
        )
        if holds
    ]
    return " and ".join(found) or None


def not_green(pr: PullRequest) -> bool:
    """Red checks, or green ones GitHub still blocks on: the approving review's own passing run
    of a check hides that check's earlier failed run, which keeps blocking the merge."""
    return pr.checks == CHECKS_FAILED or pr.blocked_with_checks_passing


def describe(issue: Issue) -> str:
    blocked = ", ".join(f"#{b}" for b in issue.open_blockers)
    draft = ", draft" if issue.draft else ", proposal" if issue.unruled else ""
    return f"- #{issue.number} {issue.status}{draft}" + (
        f", blocked by {blocked}" if blocked else ""
    )


def workflows_off(github: ReadsBoard) -> list[str]:
    workflows = github.board_workflows()
    return [name for name in REQUIRED_WORKFLOWS if not workflows.get(name)]


def dry_run(milestone: int, github: ReadsBoard) -> str:
    """What the loop would take next, read from GitHub without changing anything."""
    lines = []
    if off := workflows_off(github):
        lines.append(
            f"Board workflows are off: {', '.join(off)}. "
            "Turn them on in the project's Workflows settings."
        )
    issues = github.milestone_issues(milestone)
    issue = next_issue(issues)
    if issue is None:
        lines += ["Nothing to take. Open:", *map(describe, [i for i in issues if i.is_open])]
    else:
        lines.append(f"Next: #{issue.number}")
    return "\n".join(lines)


def run(
    milestone: int,
    github: GitHub,
    session: Session,
    notify: Callable[[str], None],
    clock: Callable[[], float],
    sleep: Callable[[float], None],
    max_iterations: int,
    *,
    improves: bool,
    devices: Devices,
    say: Callable[[str], None] = lambda _: None,
    local_ci: Callable[[int, bool], None] | None = None,
    local_audit: Callable[[str], bool] | None = None,
) -> str:
    loop = _Loop(
        milestone,
        github,
        session,
        notify,
        clock,
        sleep,
        max_iterations,
        improves,
        devices,
        say,
        local_ci=local_ci,
        local_audit=local_audit,
    )
    message = loop.run()
    notify(message)
    say(message)
    return message


@dataclass(frozen=True)
class Stop:
    """Why the loop stops; no headline means it ran out of issues it can take."""

    headline: str | None = None


def joined(*reasons: str | None) -> Stop:
    """A stop for every reason that holds, in order."""
    return Stop("; ".join(r for r in reasons if r))


@dataclass
class _Loop:
    milestone: int
    github: GitHub
    session: Session
    notify: Callable[[str], None]
    clock: Callable[[], float]
    sleep: Callable[[float], None]
    max_iterations: int
    improves: bool  # the project has an improver prompt
    devices: Devices
    say: Callable[[str], None]  # a progress line for the terminal
    left_running: dict[int, str] = field(default_factory=dict)  # issue → why its device stayed
    iterations: int = 0
    merged: list[int] = field(default_factory=list)  # since the last improver pass
    improvements: list[Improvement] = field(default_factory=list)
    opened: list[int] = field(default_factory=list)
    # This run's open PRs → each one's issue, or None for a session's other PRs.
    pending: dict[int, int | None] = field(default_factory=dict)
    approvals: Approvals = field(default_factory=Approvals)
    answers: Answers = field(default_factory=Answers)
    stuck: dict[int, str] = field(default_factory=dict)
    fixed: list[int] = field(default_factory=list)
    left_in_place: dict[int, str] = field(default_factory=dict)  # issue → why its worktree stayed
    errors_while_running: list[str] = field(default_factory=list)
    not_brought_up_to_date: list[str] = field(default_factory=list)  # PRs no issue holds
    held_by_threads: list[str] = field(default_factory=list)  # PRs no issue holds, too
    review_requests_failed: list[str] = field(default_factory=list)
    unreadable: set[int] = field(default_factory=set)  # PRs set aside: GitHub can't read them
    set_aside_unowned: list[str] = field(default_factory=list)  # why, for those no issue holds
    improver_prs: set[int] = field(default_factory=set)
    rerun: set[int] = field(default_factory=set)  # workflow runs re-run after an approval
    unstarted_reruns: Counter[int] = field(default_factory=Counter)  # by workflow run
    sent_back: dict[int, str] = field(default_factory=dict)  # PR → the head it was sent back at
    approval_asked: set[int] = field(default_factory=set)  # waited-on PRs the owner was told of
    left_to_checks: dict[int, str] = field(default_factory=dict)  # PR → the head said to wait
    resuming: set[int] = field(default_factory=set)  # issues sent back, taken before any other
    waiting_since: float | None = None
    # `local-ci --merge` on a PR, in-process: (PR, merge step only). None outside local mode.
    local_ci: Callable[[int, bool], None] | None = None
    # `local-ci --audit` on a commit of main, in-process. None outside local mode.
    local_audit: Callable[[str], bool] | None = None  # True if it posted the audit
    local_runs: LocalRuns = field(default_factory=LocalRuns)
    started_at: dict[int, float] = field(default_factory=dict)  # issue → its session's start
    red: RedMain = field(default_factory=RedMain)
    closes_checked: dict[int, str] = field(default_factory=dict)  # issue → close it was checked at
    # Agent PR → the head its cancelled runs were re-run at, and those runs.
    agent_reran: dict[int, tuple[str, tuple[int, ...]]] = field(default_factory=dict)
    agent_told: set[str] = field(default_factory=set)  # what the owner was told of agent PRs

    def run(self) -> str:
        if off := workflows_off(self.github):
            return (
                f"Ralph loop stopped: board workflows are off: {', '.join(off)}. "
                "Turn them on in the project's Workflows settings."
            )
        if hold := self.audit_hold():
            return f"Ralph loop stopped: NEEDS_HUMAN: {hold}."
        self.approve_drafts()
        issues, issue = self.read_board()
        self.say_start(issues, issue)
        while True:
            try:
                stop = self.step(issue)
            except Unreadable as error:
                stop = self.set_aside(error)
            self.prune_devices()
            self.prune_worktrees()
            if stop is not None:
                return self.stop_message(stop.headline)
            _, issue = self.read_board()

    def read_board(self) -> tuple[list[Issue], Issue | None]:
        """The milestone's issues, with the board brought in line, and the next one to take."""
        issues = self.github.milestone_issues(self.milestone)
        if approved := self.github.approved_proposals():
            # One a pass linked but couldn't unlabel is listed again: it is only unlabelled.
            linked = {i.number for i in issues}
            for proposal in approved:
                self.github.adopt(proposal, self.milestone, proposal in linked)
                self.say(
                    f"#{proposal}: you approved the improver's proposal; it joins #{self.milestone}"
                )
            issues = self.github.milestone_issues(self.milestone)
        issues = self.reopen_reverted(issues)
        self.move_closed_to_done(issues)
        issues = self.take_up_unplaced(self.release_in_review(issues))
        in_review = {i.number for i in issues if i.is_open and i.status == IN_REVIEW}
        self.answers.keep_in_review(in_review)
        # Those an earlier run left there too: the owner may have answered while it was stopped.
        self.answers.watch({pr: n for n in sorted(in_review) for pr in self.github.issue_prs(n)})
        return issues, self.next_open(issues)

    def done_in(self, issue: int) -> str:
        minutes = int(self.clock() - self.started_at[issue]) // 60
        return f"#{issue} done, {minutes} min"

    def say_start(self, issues: list[Issue], issue: Issue | None) -> None:
        left = sum(i.is_open for i in issues)
        count = f"{left} issue{'' if left == 1 else 's'} to go"
        after = f"next #{issue.number}" if issue else "none to take now"
        self.say(f"Ralph loop on #{self.milestone}: {count}, {after}")

    def audit_hold(self) -> str | None:
        """Why `main` can't be trusted: it took a push that bypassed the policy."""
        holds = []
        url = self.github.failed_audit()
        stuck = None
        if url and self.local_audit and (merges := self.github.unaudited_merges()):
            # Oldest first, stopping at one it can't audit: the gate reads main's newest audit,
            # so a newer one audited would hide it.
            stuck = next((sha for sha in merges if not self.local_audit(sha)), None)
            url = self.github.failed_audit()
        if stuck is not None:
            holds.append(
                f"`local-ci --audit` couldn't audit {stuck[:7]}, a merge Actions couldn't audit "
                f"either. Audit it by hand, then post the app's `{LOCAL_AUDIT}` comment on it; "
                "the next start audits the newer merges"
            )
        elif url:
            # Most violations fail the same way on a re-run; a newer green run is what lifts it.
            holds.append(
                f"main's latest audit failed: {url}. The loop starts again once main's newest "
                "audit run is green (the next merged PR's, or a re-run of this one)"
            )
        if violations := self.github.policy_violations():
            named = ", ".join(f"#{n}" for n in violations)
            holds.append(f"policy-violation issue {named} is open. Close it once it's dealt with")
        return "; ".join(holds) or None

    def prune_devices(self) -> None:
        """Each issue's device goes once the issue is closed, here or by hand."""
        for issue in self.devices.issues():
            if self.github.is_open(issue):
                continue
            if failed := self.devices.prune(issue):
                self.left_running[issue] = failed  # tried again next pass
            else:
                self.left_running.pop(issue, None)

    def prune_worktrees(self) -> None:
        """Each closed issue's worktree goes, however its PR merged: by the owner, by auto-merge
        while the loop was stopped, or in a run not waiting on it."""
        # A pending PR's worktree goes when the loop sees it merge; a stuck one is the owner's.
        kept = {*self.pending.values(), *self.stuck}
        for issue in self.session.worktrees():
            if issue not in kept and not self.github.is_open(issue):
                self.remove_worktree(issue)

    def approve_drafts(self) -> None:
        """Once the plan is approved, drafts go to Todo; one the owner holds in Attended stays."""
        drafts = [i for i in self.github.milestone_issues(self.milestone) if i.draft and i.is_open]
        if not drafts or not self.github.plan_approved(self.milestone):
            return
        for draft in drafts:
            self.github.undraft(draft.number)
            if draft.status != ATTENDED:
                self.move(draft.number, TODO, "plan approved")

    def step(self, issue: Issue | None) -> Stop | None:
        taken = self.take_back_answered() | self.take_back_green() | self.take_back_approved()
        if taken | self.send_back_failed() | self.send_back_stuck():
            return None  # the issue is Todo again; the next pass reads the board afresh
        self.refresh_pending()
        # With no issue left, main is still read while a merged fix's checks may be running.
        halt = self.halt() if issue is not None or self.red.owes_attention() else None
        if issue is None or halt:
            return self.wind_down(halt)
        if self.improves and len(self.merged) >= IMPROVE_AFTER:
            self.improve()
            return None
        self.look_after_agent_prs()
        self.work(self.retried(issue))
        return None

    def look_after_agent_prs(self) -> None:
        """Before a new issue, every open PR the agent app opened: its cancelled runs re-run, its
        auto-merge back on, and what only the owner can fix told to them once. One the loop holds
        (it waits on it, its issue waits In review, or its issue is resumed next) is the loop's to
        send back; a `-ralph` branch alone doesn't hold it, as an earlier run's PR is on one."""
        held = {*self.pending, *self.answers.candidates()}
        for pr in self.github.agent_prs():
            self.rerun_cancelled(pr)
            self.rearm_merge(pr)
            mine = pr.number in held or pr.issue in self.resuming
            if not mine and (why := trouble(pr)):
                self.tell_once(f"PR #{pr.number} {why}, and no loop issue holds it; it needs you")

    def rerun_cancelled(self, pr: AgentPR) -> None:
        """A PR GitHub blocks with every check finished and none failed: a cancelled run beside
        a newer pass can hold it, so its cancelled runs are re-run, once per head."""
        if pr.state != "BLOCKED" or pr.pending or pr.failed:
            return
        done = self.agent_reran.get(pr.number)
        if done is not None and done[0] == pr.head:
            self.tell_once(
                f"PR #{pr.number} is still blocked with no check failed after the loop re-ran "
                f"its cancelled runs {', '.join(map(str, done[1]))}; it needs you"
            )
            return
        if not pr.cancelled_runs:
            return
        named = ", ".join(map(str, pr.cancelled_runs))
        self.say(f"PR #{pr.number} is blocked by its cancelled runs {named}; re-running them")
        try:
            for run in pr.cancelled_runs:
                self.github.rerun_failed(run)
        except GitHubError as error:  # e.g. its other jobs still run: tried again next pass
            self.say(f"PR #{pr.number}: run {run} can't be re-run yet: {error}")
            return
        self.agent_reran[pr.number] = (pr.head, pr.cancelled_runs)

    def rearm_merge(self, pr: AgentPR) -> None:
        """A ready PR whose auto-merge was turned off gets it back, unless the owner turned it off.
        One whose merge was never arranged is left alone: the loop hands some to the owner on
        purpose, and arranging their merge could merge them before the owner answers."""
        if pr.state != "CLEAN" or pr.merge_arranged or not pr.turned_off:
            return
        if pr.owner_turned_off:
            self.tell_once(
                f"PR #{pr.number} is ready to merge, but you turned its auto-merge off; merge it "
                "or turn auto-merge back on"
            )
            return
        try:
            self.github.arrange_merge(pr.number)
        except GitHubError as error:  # e.g. it changed since it was read: tried again next pass
            self.say(f"PR #{pr.number}: its auto-merge can't be turned back on yet: {error}")
            return
        self.say(f"PR #{pr.number} was ready with auto-merge off; the loop turned it back on")

    def tell_once(self, text: str) -> None:
        if text not in self.agent_told:
            self.agent_told.add(text)
            self.tell(text)

    def wind_down(self, halt: str | None) -> Stop | None:
        """No issue is left, or the loop halts: main red is fixed first, then the open PRs need
        merging before the loop stops, with every reason that holds; or, all merged, improves."""
        red = halt is not None and halt.startswith(RED_MAIN)  # main green comes first
        if (halt is None or red) and self.fix_red_main():
            return None  # its PRs need merging, and main's checks re-reading
        stop = self.wait_for_merges(Stop(halt))
        # The wait ran out with PRs still open, rather than ending with each merged.
        pending = stop is not None and stop != Stop(halt)
        if red and stop is not None and self.settling():
            self.sleep(POLL_SECONDS)  # main's checks on a merged fix may still be running
            return None
        if self.red.any_still_red():  # name the fix main stayed red after
            halt = self.halt()
            stop = stop if stop is None or pending else Stop(halt)
        if stop is None:
            return None
        if red and pending:
            return joined(halt, stop.headline)
        # main may have turned red since `halt` was read, or it wasn't read.
        if not red and (found := self.red_main()):
            return joined(found, stop.headline) if pending else joined(halt, found)
        if not pending and self.merged and self.improves and not red:
            self.improve()
            return None  # its PRs need merging before the loop stops
        return stop

    def improve(self) -> None:
        self.waiting_since = None  # its PRs get their own hour, as a session's do
        prs, self.merged = tuple(self.merged), []
        improvement = self.session.improve(prs, self.update_behind_pending)
        self.improvements.append(improvement)
        self.improver_prs.update(improvement.prs)
        unread: dict[int, Unreadable] = {}
        for number in improvement.prs:
            if (pr := self.read(number, unread)) is None:
                self.set_aside(unread[number])
            elif not pr.merged:
                self.wait_on(number, None)
        if improvement.proposals:
            linked = {i.number for i in self.github.milestone_issues(self.milestone)}
        for proposal in improvement.proposals:
            url = self.github.propose(proposal, self.milestone, proposal in linked)
            self.tell(f"the improver proposes #{proposal}; it needs your decision: {url}")
        if improvement.needs_human:
            self.tell(f"the improver needs you: {improvement.needs_human}")

    def tell(self, text: str) -> None:
        self.say(text)
        self.notify(f"Ralph loop: {text}.")

    def reopen_reverted(self, issues: list[Issue]) -> list[Issue]:
        """A reverted issue someone closed again, or a PR that didn't redo its work, is open
        and in Todo again. Each close is checked once, since a check reads the issue's comments:
        an issue closed again is checked again."""
        fresh = [
            i for i in issues if not i.is_open and self.closes_checked.get(i.number) != i.closed_at
        ]
        self.closes_checked.update((i.number, i.closed_at) for i in fresh)
        left = {i.number for i in fresh if self.github.left_closed_after_revert(i.number)}
        for number in sorted(left):
            self.github.reopen(number)
            self.move(number, TODO, "reverted, then closed with no PR that redid it")
        return [replace(i, is_open=True, status=TODO) if i.number in left else i for i in issues]

    def retried(self, issue: Issue) -> Issue:
        """The issue, with its latest revert note if the loop reverted its work before."""
        notes = self.github.revert_notes(issue.number)
        return replace(issue, reverted=notes[-1]) if notes else issue

    def halt(self) -> str | None:
        if twice := self.red.twice_halt():
            return twice
        if self.max_iterations and self.iterations == self.max_iterations:
            return f"iteration cap ({self.max_iterations}) reached"
        return self.red_main()

    def red_main(self) -> str | None:
        self.rerun_unstarted(
            "main",
            self.github.main_never_started(),
            "giving up on it, as a cancelled run doesn't hold main red",
        )
        if not (checks := self.github.red_checks()):
            self.red.green()
            return None
        stopped = self.red.why_stopped()
        return (
            f"{RED_MAIN}: {', '.join(map(str, checks))}. The loop takes no issue until main's "
            "newest push run of each required check is green: revert or fix the PR that broke "
            "it" + "".join(f"; {why}" for why in stopped)
        )

    def fix_red_main(self) -> bool:
        """Whether a fix-main session ran for a PR main's red checks blame, one PR a pass. Its
        issues are reopened and back in Todo before it starts, so its revert can't leave them
        closed."""
        unfixed = (c for c in self.github.red_checks() if c.pr and not self.red.is_fixing(c.pr))
        if (check := next(unfixed, None)) is None:
            return False
        pr = check.pr
        twice = [n for n in check.issues if self.github.revert_notes(n)]  # the owner decides
        self.red.reverted_twice(tuple(twice), check.name)
        check = replace(check, issues=tuple(n for n in check.issues if n not in twice))
        for issue in check.issues:
            self.github.reopen(issue)
            self.move(issue, TODO, f"PR #{pr} turned main red")
            why = f"main's `{check.name}` failed ({check.url}) after PR #{pr} merged"
            self.github.comment(issue, f"Back in Todo: {why}, and the loop is reverting PR #{pr}.")
        fix = self.session.fix_main(check, self.update_behind_pending)
        self.red.fixing(pr, fix.prs)
        if fix.needs_human or not fix.prs:
            why = fix.needs_human or "it opened no PR"
            self.tell(self.red.needs(f"the fix-main session for PR #{pr} needs you: {why}"))
            return True
        self.waiting_since = None  # its PRs get their own hour, as a session's do
        for number in fix.prs:
            if not self.github.pull_request(number).merged:
                self.wait_on(number, None)
        fixes = ", ".join(f"PR #{n}" for n in fix.prs)
        said = f"main's `{check.name}` is red since PR #{pr}: {fixes} reverts or fixes it"
        reverted = f"PR #{pr} by {fixes}"
        if check.issues:
            back = ", ".join(f"#{n}" for n in check.issues)
            said += f", and {back} {'is' if len(check.issues) == 1 else 'are'} back in Todo"
            reverted += f" ({back} back in Todo)"
        self.tell(said)
        self.red.reverted_by(reverted)
        # False would only reach the same wait for its PRs through this pass, not the next.
        return True  # pragma: no mutate

    def settling(self) -> bool:
        """Whether a fix PR merged within the hour, so main's checks on it may not have run;
        one main is still red an hour after goes to `still_red`."""
        for number in self.red.unseen_fixes():
            if self.github.pull_request(number).merged:
                self.red.fix_merged(number, self.clock())
        return self.red.settle(self.clock(), MERGE_TIMEOUT)

    def refresh_pending(self) -> None:
        if self.local_ci is not None:  # a run can merge a PR or move its head, so read after
            for number in list(self.pending):
                self.run_locally(self.local_ci, self.github.pull_request(number))
        prs = [self.github.pull_request(n) for n in self.pending]
        for pr in prs:
            if not pr.merged:
                self.rerun_never_started(pr)
            if not pr.merged and self.needs_approval(pr):
                self.hand_over(pr)
                continue
            if not pr.merged:
                continue
            if pr.number in self.opened:  # the improver's own PRs aren't reviewed again
                self.merged.append(pr.number)
            if (issue := self.pending.pop(pr.number)) is not None:
                self.say(f"PR #{pr.number} merged ({self.done_in(issue)})")
                self.remove_worktree(issue)
        self.update_behind([pr for pr in prs if pr.number in self.pending])
        self.drop_held(prs)

    def run_locally(self, local_ci: Callable[[int, bool], None], pr: PullRequest) -> None:
        """In local mode, a head with no local results gets one full `local-ci --merge`; a
        green head that hasn't merged gets only the merge step again, now and then. A failed
        head waits for a fix. Each runs to the end before the next, so builds never overlap."""
        if pr.merged or pr.local_passed is False:
            return
        full = pr.local_passed is None
        if not self.local_runs.due(pr.number, pr.head, full, self.clock(), LOCAL_MERGE_EVERY):
            return
        if pr.local_passed is None:
            self.say(f"PR #{pr.number}: running local-ci at {pr.head[:7]}")
        local_ci(pr.number, bool(pr.local_passed))
        # A full run tries the merge too.
        self.local_runs.ran(pr.number, pr.head, self.clock())

    def send_back_failed(self) -> bool:
        """In local mode, a PR whose head failed locally has no session left to fix it, as one
        waiting for CI had: its issue goes back to Todo, and a resumed session fixes the PR. One
        no issue holds waits. Whether any went back."""
        sent = False
        held = [n for n, issue in self.pending.items() if issue is not None]
        for pr in map(self.github.pull_request, held if self.local_ci else []):
            if pr.merged or pr.local_passed is not False:
                continue
            sent = True
            at = pr.head[:7]
            if self.local_runs.was_sent_back(pr.number, pr.head):  # its session pushed nothing new
                why = "the session it was sent back to pushed no fix"
                reason = f"PR #{pr.number}'s local run still fails at {at}, and {why}"
                self.needs_owner(self.pending.pop(pr.number), reason, (pr.number,))
                continue
            self.local_runs.send_back(pr.number, pr.head)
            issue = self.pending.pop(pr.number)
            self.move(
                issue, TODO, f"PR #{pr.number}'s local run failed at {at}; a session fixes it"
            )
        return sent

    def send_back_stuck(self) -> bool:
        """A waited-on PR only its session can move on goes back to it: its issue goes to Todo,
        and the next pass resumes the session before any new issue, as `next_open` takes a
        sent-back issue ahead of any other. One sent back before whose head hasn't moved is the
        owner's. Whether any went back."""
        sent = False
        held = [n for n, issue in self.pending.items() if issue is not None]
        for pr in map(self.github.pull_request, held):
            if not pr.merged and only_approval_fails(pr):
                self.ask_approval_once(pr)
            if pr.merged:
                continue
            if (why := needs_session(pr, self.local_ci is not None)) is None:
                self.say_left_to_checks(pr)
                continue
            sent = True
            issue = self.pending.pop(pr.number)
            if self.sent_back.get(pr.number) == pr.head:
                reason = f"{why}, and the session it was sent back to pushed nothing new"
                self.needs_owner(issue, reason, (pr.number,))
                continue
            self.sent_back[pr.number] = pr.head
            self.say(f"{why}; resuming #{issue}")
            self.resuming.add(issue)
            why = f"{why}; a resumed session fixes it"
            self.move(issue, TODO, why)
            # A resumed session reads the issue's comments to learn why.
            self.github.comment(issue, f"Moved back to Todo by the Ralph loop: {why}.")
        return sent

    def say_left_to_checks(self, pr: PullRequest) -> None:
        """Says once a head that a waited-on PR is left to its running checks."""
        if pr.checks == CHECKS_PENDING and self.left_to_checks.get(pr.number) != pr.head:
            self.left_to_checks[pr.number] = pr.head
            self.say(f"PR #{pr.number} waits on its checks at {pr.head[:7]}; left to them")

    def ask_approval_once(self, pr: PullRequest) -> None:
        """A waited-on PR whose session ended with its checks running, which then failed only
        what an approval passes: it goes on waiting, and the owner is asked once."""
        if pr.number in self.approval_asked:
            return
        self.approval_asked.add(pr.number)
        reason = (
            f"PR #{pr.number} fails {', '.join(pr.failed_checks)}, which only your approval passes"
        )
        self.ask_for_review((pr.number,))
        url = self.github.explain(pr.number, reason, overwrite=True)
        self.say(reason)
        self.notify(f"Ralph loop: {reason}.\n{url}")

    def needs_approval(self, pr: PullRequest) -> bool:
        """An improver PR only the owner's approval can pass, not yet handed over: once approved
        and back on the pending merges, a run still red from before is waited out there."""
        handed = self.approvals.is_handed_over(pr.number)
        return pr.number in self.improver_prs and not handed and only_approval_fails(pr)

    def hand_over(self, pr: PullRequest) -> None:
        """An improver PR only the owner's approval can pass waits for it, as a session's does."""
        del self.pending[pr.number]
        checks = ", ".join(pr.failed_checks)
        reason = f"the improver's PR fails {checks}, which only your approval passes"
        self.ask_for_review((pr.number,))
        url = self.github.explain(pr.number, reason, overwrite=True)
        self.approvals.hand_over(pr.number)
        self.say(f"improver PR #{pr.number} needs your approval: {reason}")
        self.notify(f"Ralph loop: improver PR #{pr.number} needs your approval: {reason}.\n{url}")

    def take_back_approved(self) -> bool:
        """A PR that got the approval it stopped for is merged by the loop once its checks pass
        and no thread is open. Otherwise its issue goes back to Todo, so a resumed session
        finishes the PR."""
        taken = False
        for pr, issue in self.approvals.waiting():
            if issue is None:
                self.take_back_improver(pr)
                continue
            if not self.github.is_open(issue):  # merged or closed by the owner meanwhile
                self.approvals.drop(pr)
                continue
            if not self.github.approved(pr):
                continue
            state = self.github.pull_request(pr)
            if self.reruns_running(state):
                continue
            self.approvals.approved(pr)
            if (why_not := self.merge_approved(state, issue)) is None:
                continue
            self.approvals.taken_back(pr)
            self.answers.forget_issue(issue)
            self.stuck.pop(issue, None)
            self.move(issue, TODO, f"PR #{pr} was approved, but {why_not}")
            self.github.comment(
                issue, f"Moved back to Todo by the Ralph loop: PR #{pr} was approved."
            )
            taken = True
        return taken

    def take_back_improver(self, pr: int) -> None:
        """Once approved and its re-runs done, the improver PR is a pending merge again."""
        state = self.github.pull_request(pr)
        if state.merged:
            self.approvals.drop(pr)
            return
        if not self.github.approved(pr) or self.reruns_running(state):
            return
        self.approvals.approved(pr)
        self.wait_on(pr, None)

    def take_back_answered(self) -> bool:
        """A PR the owner has commented on since it stopped for them: its issue goes back to
        Todo, so a resumed session reads the comment and answers or changes the PR. Its briefs'
        why becomes `Nothing yet.`, which leaves the comment older than the brief: a later run
        doesn't resume for it again, while one made during the session still counts. The issue
        is in Todo before any brief changes: a brief reset that then fails would otherwise leave
        the comment older than the brief in an In review issue, and never resumed for."""
        taken = False
        candidates = self.answers.candidates()
        for pr, issue in candidates.items():
            comment = self.github.owner_comment(pr)
            if comment is None or not self.answers.first_time(comment):
                continue
            self.resume(issue, f"you commented on PR #{pr}", candidates)
            taken = True
        return taken

    def take_back_green(self) -> bool:
        """A PR stopped only until its checks pass, once they do and GitHub blocks it on no
        older run: its issue goes back to Todo, as for the owner's comment. That resets the
        issue's briefs, so each is read afresh: no issue goes back twice."""
        taken = False
        candidates = self.answers.candidates()
        for pr, issue in candidates.items():
            if not self.github.until_green(pr):
                continue
            state = self.github.pull_request(pr)
            if state.checks != CHECKS_PASSED or state.blocked_with_checks_passing:
                continue
            self.resume(issue, f"PR #{pr}'s checks pass now", candidates)
            taken = True
        return taken

    def resume(self, issue: int, why: str, prs: dict[int, int]) -> None:
        """The issue goes back to Todo for a resumed session, and its PRs' briefs (of `prs`)
        stop asking for the owner."""
        self.answers.forget_issue(issue)
        self.stuck.pop(issue, None)
        self.move(issue, TODO, why)
        self.github.comment(issue, f"Moved back to Todo by the Ralph loop: {why}.")
        for each in [p for p, i in prs.items() if i == issue]:
            self.github.explain(each, brief.NOTHING_YET, overwrite=True)

    def rerun_never_started(self, pr: PullRequest) -> bool:
        return self.rerun_unstarted(f"PR #{pr.number}", pr.never_started, "it counts as failed")

    def rerun_unstarted(self, where: str, runs: tuple[Unstarted, ...], past_cap: str) -> bool:
        """Re-runs, up to UNSTARTED_RERUNS times each, a run whose job was cancelled before any
        step: no runner took it. Whether one was started; past the cap it counts as a failure,
        said once as `past_cap` with GitHub's annotation."""
        started = False
        for unstarted in runs:
            run = unstarted.run
            tries = self.unstarted_reruns[run] + 1
            jobs = f"{', '.join(unstarted.jobs)} in run {run}"
            if tries > UNSTARTED_RERUNS:
                if tries == UNSTARTED_RERUNS + 1:
                    self.unstarted_reruns[run] = tries
                    self.say(
                        f"{where}: {jobs} was cancelled before any step ran after "
                        f"{UNSTARTED_RERUNS} re-runs; {past_cap}"
                        + (f": {unstarted.note}" if unstarted.note else "")
                    )
                continue
            self.say(
                f"{where}: {jobs} was cancelled before any step ran; "
                f"re-running it ({tries}/{UNSTARTED_RERUNS})"
            )
            try:
                self.github.rerun_failed(run)
            except GitHubError as error:  # e.g. its other jobs still run: tried again next pass
                self.say(f"{where}: run {run} can't be re-run yet: {error}")
                continue
            self.unstarted_reruns[run] = tries
            started = True
        return started

    def reruns_running(self, pr: PullRequest) -> bool:
        """Whether the approval's re-runs may still turn the PR's checks green."""
        if self.rerun_never_started(pr) or pr.checks == CHECKS_PENDING:
            return True
        if not_green(pr):
            first = self.approvals.red_since(pr.number, self.clock())
            return self.clock() - first < RERUN_GRACE or self.rerun_approval_runs(pr)
        return False

    def rerun_approval_runs(self, pr: PullRequest) -> bool:
        """Re-runs, once each, the runs whose size or codeowners job failed before the approval,
        when nothing else is red, as approval-rerun.yml does where a repo has it. Whether one
        was started, so the grace starts again; a refused one is left to a resumed session."""
        if not only_approval_fails(pr):
            return False
        started = False
        for run in [r for r in pr.approval_runs if r not in self.rerun]:
            try:
                self.github.rerun_failed(run)
            except GitHubError as error:
                self.say(f"PR #{pr.number}: run {run} can't be re-run: {error}")
                continue
            self.say(f"PR #{pr.number}: re-running run {run}, which failed before your approval")
            self.rerun.add(run)
            started = True
        if started:
            self.approvals.red_again(pr.number, self.clock())
        return started

    def merge_approved(self, pr: PullRequest, issue: int) -> str | None:
        """Takes over the approved PR's merge, with no resumed session; or says why it can't, and
        a resumed session resolves that."""
        if pr.failed_checks:
            return f"{', '.join(pr.failed_checks)} failed"
        if not_green(pr):
            return "its checks don't pass"
        if pr.unresolved_threads:
            return "a review thread is open"
        if pr.behind and self.github.requires_up_to_date():
            if failed := self.session.update(pr):
                return f"it can't be brought up to date with main: {failed}"
            self.say(f"PR #{pr.number} brought up to date with main")
        self.stuck.pop(issue, None)
        self.answers.forget_issue(issue)
        self.github.comment(
            issue,
            f"PR #{pr.number} was approved and its checks pass: the Ralph loop is merging it.",
        )
        self.wait_on(pr.number, issue, f"PR #{pr.number} was approved and its checks pass")
        return None

    def drop_held(self, prs: list[PullRequest]) -> None:
        """Stop waiting for a green PR an unresolved review thread blocks: it never merges."""
        for pr in prs:
            held = pr.blocked_with_checks_passing and pr.unresolved_threads
            if held and pr.number in self.pending:  # not merged, nor dropped for another reason
                count = pr.unresolved_threads
                threads = f"{count} unresolved review thread" + ("" if count == 1 else "s")
                reason = f"PR #{pr.number} is held by {threads}"
                self.stop_waiting(pr.number, reason, self.held_by_threads)

    def update_behind(self, prs: list[PullRequest]) -> None:
        for pr in prs:
            # Each update re-runs the PR's CI; where main doesn't require it, a PR behind merges.
            if pr.merged or not pr.behind or not self.github.requires_up_to_date():
                continue
            if failed := self.session.update(pr):
                reason = f"PR #{pr.number} can't be brought up to date with main: {failed}"
                self.stop_waiting(pr.number, reason, self.not_brought_up_to_date)
            else:
                self.say(f"PR #{pr.number} brought up to date with main")

    def set_aside(self, error: Unreadable, issue: int | None = None) -> Stop | None:
        """A PR GitHub keeps failing to read is the owner's, and the loop goes on without it.
        Read again after that, as a red-main fix the loop still watches is, the loop stops
        rather than set it aside on every pass."""
        reason = f"PR #{error.pr} can't be read: {error}"
        if error.pr in self.unreadable:
            return Stop(reason)
        self.unreadable.add(error.pr)
        approving = dict(self.approvals.waiting())
        if error.pr in approving:
            self.approvals.drop(error.pr)
        # Its brief is rewritten with no until-green mark, so it isn't read again for that.
        holders = (
            self.pending.pop(error.pr, None),
            approving.get(error.pr),
            self.answers.candidates().get(error.pr),
            issue,
        )
        issue = next((n for n in holders if n is not None), None)
        if issue is not None:
            self.needs_owner(issue, reason, (error.pr,))
            return None
        self.set_aside_unowned.append(reason)
        self.say(reason)
        self.notify(f"Ralph loop: {reason}.")
        return None

    def stop_waiting(self, pr: int, reason: str, unowned: list[str]) -> None:
        """Drops a pending PR; its issue goes to In review, or `unowned` lists a PR without one."""
        issue = self.pending.pop(pr)
        if issue is None:
            unowned.append(reason)
            self.say(reason)
            self.notify(f"Ralph loop: {reason}.")
            self.ask_for_review((pr,))
            return
        self.needs_owner(issue, reason, (pr,))

    def needs_owner(
        self,
        issue: int,
        reason: str,
        prs: tuple[int, ...],
        *,
        by_session: bool = False,
        until_green: int | None = None,
    ) -> None:
        """Puts the issue in In review, and its open PRs in the owner's review requests. Each
        PR's brief says why; a session that stopped itself has already written that. When the
        owner has already commented, during the session, nothing is written or sent: an edit
        would leave the comment older than the brief, and so unheard. The next pass takes the
        issue back for it."""
        self.stuck[issue] = reason
        self.ask_for_review(prs)
        self.move(issue, IN_REVIEW, reason)
        url = self.github.comment(issue, f"Moved to In review by the Ralph loop: {reason}.")
        self.answers.ask(prs, issue)
        if any(self.github.owner_comment(pr) is not None for pr in prs):
            return
        briefs = [
            self.github.explain(pr, reason, overwrite=not by_session, until_green=pr == until_green)
            for pr in prs
        ]
        url = briefs[0] if briefs else url
        self.notify(f"Ralph loop: #{issue} needs you (moved to In review): {reason}.\n{url}")

    def move(self, issue: int, status: str, why: str | None = None) -> None:
        self.github.set_status(issue, status)
        self.say(f"#{issue} → {status}" + (f" ({why})" if why else ""))

    def ask_for_review(self, prs: tuple[int, ...]) -> None:
        for pr in prs:
            try:
                self.github.request_review(pr)
            except GitHubError as error:
                self.review_requests_failed.append(f"PR #{pr}: {error}")

    def update_behind_pending(self) -> None:
        """While a session runs: a GitHub error is reported at the end, not raised into it."""
        try:
            self.update_behind([self.github.pull_request(n) for n in self.pending])
        except GitHubError as error:
            self.errors_while_running.append(str(error))

    def wait_on(self, pr: int, issue: int | None, why: str | None = None) -> None:
        """`why` says the move to In progress, for an issue that wasn't there already."""
        if why is not None and issue is not None:
            self.move(issue, IN_PROGRESS, why)
        elif issue is not None:
            # In review is kept for the owner. The board's "Pull request linked to issue"
            # workflow, if it is on, has moved the issue there as the PR opened. Set before the
            # merge is arranged: auto-merge on a green PR merges at once, and the board then
            # moves the issue to Done, which this must not overwrite.
            self.github.set_status(issue, IN_PROGRESS)
        self.github.arrange_merge(pr)
        self.pending[pr] = issue

    def remove_worktree(self, issue: int) -> bool:
        """Whether the issue's worktree and branch are gone; what kept them is said once and listed
        at the stop, and the next pass tries again."""
        failed = self.session.in_use(issue) or self.session.remove(issue)
        if failed:
            if self.left_in_place.get(issue) != failed:
                self.say(f"Left #{issue}'s worktree in place: {failed}")
            self.left_in_place[issue] = failed
            return False
        self.left_in_place.pop(issue, None)
        return True

    def move_closed_to_done(self, issues: list[Issue]) -> None:
        for closed in [i for i in issues if not i.is_open and i.status != DONE]:
            self.done(closed)

    def done(self, closed: Issue) -> Issue:
        self.move(closed.number, DONE)
        self.fixed.append(closed.number)
        return replace(closed, is_open=False, status=DONE)

    def next_open(self, issues: list[Issue]) -> Issue | None:
        """The next issue to take, asked live: the milestone read can show an issue just closed
        as still open, and a session on a closed issue is wasted. One sent back to its session
        comes first, so its PR is fixed before a new issue starts."""
        while (
            issue := next_issue([i for i in issues if i.number in self.resuming])
            or next_issue(issues)
        ) and not self.github.is_open(issue.number):
            issues = [self.done(i) if i == issue else i for i in issues]
        return issue

    def release_in_review(self, issues: list[Issue]) -> list[Issue]:
        """Moves back to Todo each In-review or In-progress issue nothing holds; the ones stuck
        this run stay. An In-progress one keeps its worktree and branch: its session ended without
        a PR (a crash, an outage), and the next session on it picks up what it left there."""
        released = []
        for issue in issues:
            if not self.nothing_holds(issue):
                pass
            elif not self.github.is_open(issue.number):  # closed since the milestone was read
                issue = self.done(issue)
            elif issue.status == IN_PROGRESS or self.remove_worktree(issue.number):
                self.move(issue.number, TODO, "nothing holds it any more")
                self.github.comment(
                    issue.number, "Moved back to Todo by the Ralph loop: nothing holds it any more."
                )
                issue = replace(issue, status=TODO)
            released.append(issue)
        return released

    def take_up_unplaced(self, issues: list[Issue]) -> list[Issue]:
        """An open sub-issue with no board status, such as one a session split off, is moved to
        Todo, so it is taken. A draft waits for the owner's plan-approved, as before."""
        placed = []
        for issue in issues:
            if issue.is_open and issue.status == NO_STATUS and not issue.draft:
                self.move(issue.number, TODO, "a milestone sub-issue with no board status")
                issue = replace(issue, status=TODO)
            placed.append(issue)
        return placed

    def nothing_holds(self, issue: Issue) -> bool:
        return (
            issue.is_open
            and issue.status in (IN_REVIEW, IN_PROGRESS)
            and not issue.open_blockers
            and issue.number not in self.stuck
            and issue.number not in self.pending.values()
            and not self.github.has_open_pr(issue.number)
        )

    def wait_for_merges(self, stop: Stop) -> Stop | None:
        """`stop` once this run's PRs have merged; until then wait, as one may unblock an issue."""
        if not self.pending and not self.approvals.any_waiting() and not self.answers.any_asked():
            return stop
        if self.waiting_since is None:
            self.waiting_since = self.clock()
        if self.clock() - self.waiting_since >= MERGE_TIMEOUT:
            approved = {pr for pr, _ in self.approvals.waiting() if self.github.approved(pr)}
            told = self.approvals.run_out(approved)
            self.answers.run_out(told)
            if not self.pending:
                return stop
            prs = ", ".join(f"PR #{n}" for n in self.pending)
            return Stop(f"auto-merge still pending after {MERGE_TIMEOUT // 60} minutes: {prs}")
        self.sleep(POLL_SECONDS)
        return None

    def work(self, issue: Issue) -> None:
        self.waiting_since = None
        self.approvals.forget_issue(issue.number)
        self.answers.forget_issue(issue.number)
        self.iterations += 1
        self.resuming.discard(issue.number)
        self.started_at[issue.number] = self.clock()
        self.move(issue.number, IN_PROGRESS)
        outcome = self.session.work(issue, self.update_behind_pending)
        while outcome.limit_resets is not None:  # it stays In progress; no session starts before
            at = datetime.fromtimestamp(outcome.limit_resets)
            cut = f"#{issue.number} was cut off by the usage limit"
            self.say(f"{cut}; it carries on at {at:%H:%M}")
            self.sleep(max(0.0, outcome.limit_resets - self.clock()))
            if not self.github.is_open(issue.number):  # the owner closed it during the wait
                self.done(issue)
                return
            outcome = self.session.work(issue, self.update_behind_pending)
        self.take_outcome(issue, outcome)

    def read(self, number: int, unread: dict[int, Unreadable]) -> PullRequest | None:
        """The PR, or None with why in `unread` when GitHub can't read it, so the rest of an
        outcome is still taken. One already set aside is raised: the pass ends for it."""
        try:
            return self.github.pull_request(number)
        except Unreadable as error:
            if error.pr in self.unreadable:
                raise
            unread[number] = error
            return None

    def take_outcome(self, issue: Issue, outcome: Outcome) -> None:
        unread: dict[int, Unreadable] = {}
        pr = self.read(outcome.pr, unread) if outcome.pr is not None else None
        if outcome.pr is not None:
            self.say(f"#{issue.number} opened PR #{outcome.pr}")
            self.opened.append(outcome.pr)
        self.opened += outcome.also
        also = {n: self.read(n, unread) for n in outcome.also}
        if outcome.pr in unread and outcome.needs_human is None:
            self.set_aside(unread.pop(outcome.pr), issue.number)  # In review, not In progress
        elif reason := stuck_reason(outcome, pr):
            self.unreadable.update(unread)  # the owner has them all
            own = (outcome.pr,) if outcome.pr in unread or (pr and not pr.merged) else ()
            others = tuple(n for n, other in also.items() if other is None or not other.merged)
            # its PRs, and any others, are the owner's
            by_session = outcome.needs_human is not None
            self.needs_owner(
                issue.number,
                reason,
                own + others,
                by_session=by_session,
                # Local mode's checks are local runs, which a session fixes.
                until_green=None if self.local_ci else until_green(outcome, pr),
            )
            self.await_approval(issue.number, outcome)
            return
        merged_others = []
        for number, other in also.items():
            if other is None:
                self.set_aside(unread[number])  # its own PR is still waited on
            elif other.merged:
                merged_others.append(number)
            else:
                self.wait_on(number, None)
        # No PR here means it was set aside above: with none opened, stuck_reason gave a reason.
        if pr is not None and pr.merged:
            self.say(f"PR #{pr.number} merged ({self.done_in(issue.number)})")
            self.merged.append(pr.number)
            self.remove_worktree(issue.number)
        elif pr is not None:
            self.wait_on(pr.number, issue.number)
        self.merged += merged_others

    def await_approval(self, issue: int, outcome: Outcome) -> None:
        """A stop asking the owner to approve the session's own PR: the loop watches for it."""
        stop = outcome.needs_human and APPROVAL_STOP.match(outcome.needs_human)
        if not stop or int(stop[1]) != outcome.pr:
            return
        # A stop while the approval that took it back still stands means the loop and the check
        # disagree. Once a push has dismissed that approval, the PR needs a fresh one.
        if not self.approvals.was_taken_back(outcome.pr) or not self.github.approved(outcome.pr):
            self.approvals.wait(outcome.pr, issue)

    def stop_message(self, headline: str | None) -> str:
        still_open = [i for i in self.github.milestone_issues(self.milestone) if i.is_open]
        if headline is None and still_open and all(i.draft or i.unruled for i in still_open):
            drafts = f"drafts wait for the owner's plan-approved label on #{self.milestone}"
            if not any(i.unruled for i in still_open):
                headline = drafts
            elif not any(i.draft for i in still_open):
                headline = "proposals wait for the owner's plan-approved label on each"
            else:
                headline = f"{drafts}, and proposals on each"
        elif headline is None:
            headline = "nothing left to take" if still_open else "milestone complete"
        lines = [f"Ralph loop stopped: {headline}."]
        if still_open:
            lines += ["Open:", *map(describe, still_open)]
        if self.stuck:
            lines += ["Moved to In review:", *(f"- #{n}: {r}" for n, r in self.stuck.items())]
        readable = [n for n in self.opened if n not in self.unreadable]
        no_notes = [n for n in readable if not self.github.pull_request(n).has_retro_notes]
        if no_notes:
            lines.append("Missing retro notes: " + ", ".join(f"PR #{n}" for n in no_notes))
        lines += self.red.reverted_lines()
        if self.fixed:
            moved = ", ".join(f"#{n}" for n in self.fixed)
            lines.append(f"Moved to Done (closed, but the board had not moved them): {moved}")
        if self.left_in_place:
            lines += [
                "Worktrees left in place:",
                *(f"- #{n}: {r}" for n, r in self.left_in_place.items()),
            ]
        if self.left_running:
            lines += [
                "Devices left running:",
                *(f"- #{n}: {r}" for n, r in self.left_running.items()),
            ]
        if self.errors_while_running:
            lines += [
                "GitHub errors while a session ran:",
                *(f"- {e}" for e in self.errors_while_running),
            ]
        if self.not_brought_up_to_date:
            lines += ["Not brought up to date:", *(f"- {r}" for r in self.not_brought_up_to_date)]
        if self.held_by_threads:
            lines += ["Held by review threads:", *(f"- {r}" for r in self.held_by_threads)]
        if self.set_aside_unowned:
            lines += [
                "Couldn't be read, so set aside:",
                *(f"- {r}" for r in self.set_aside_unowned),
            ]
        if self.review_requests_failed:
            lines += [
                "Your review couldn't be requested:",
                *(f"- {r}" for r in self.review_requests_failed),
            ]
        lines += self.approvals.unapproved_lines()
        lines += self.answers.unanswered_lines()
        lines += self.approvals.unsettled_lines()
        return "\n".join(lines + self.improver_lines())

    def improver_lines(self) -> list[str]:
        prs = [n for i in self.improvements for n in i.prs]
        proposals = [n for i in self.improvements for n in i.proposals]
        lines = ["Improver PRs: " + ", ".join(f"PR #{n}" for n in prs)] if prs else []
        if proposals:
            lines.append("Improver proposals: " + ", ".join(f"#{n}" for n in proposals))
        lines += [
            f"Improver needs you: {i.needs_human}" for i in self.improvements if i.needs_human
        ]
        lines += [
            f"Improver worktree left in place: {i.left_in_place}"
            for i in self.improvements
            if i.left_in_place
        ]
        return lines

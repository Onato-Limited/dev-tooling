"""Fakes for the Ralph loop's tests: GitHub, a session and a clock, held in memory."""

from dataclasses import replace

from devtool.brief import NOTHING_YET
from devtool.gh import GitHubError
from devtool.ralph import (
    NO_STATUS,
    REQUIRED_WORKFLOWS,
    REVERT_NOTE,
    Improvement,
    Issue,
    PullRequest,
    Unreadable,
)


class FakeGitHub:
    """Issues by number; each issue's open blockers are worked out from `blocked_by` on read."""

    def __init__(self, issues, blocked_by=None):
        self.issues = {issue.number: issue for issue in issues}
        self.blocked_by = blocked_by or {}
        self.moves = []
        self.comments = []
        self.workflows = {name: True for name in REQUIRED_WORKFLOWS}
        self.prs = {}
        self.notes = {}  # issue → revert notes from before the run
        self.left_closed = set()  # reverted issues closed since with no PR that redid them
        self.closed_checked = []  # each issue asked about, in order
        self.open_prs = set()  # issues an open PR closes or works on
        self.updates = []  # PRs brought up to date with main, in order
        self.up_to_date_required = True  # main's rules make a PR be up to date to merge
        self.pr_fails = []  # errors the next PR reads raise, one each
        self.unreadable = set()  # PRs whose query GitHub keeps failing to answer
        self.arranged = []  # PRs whose merge the loop arranged, in order
        self.plan_is_approved = False  # the owner's plan-approved label on the milestone's parent
        self.undrafted = []
        self.plan_asked = 0
        self.audit_failed = None  # the URL of main's latest audit run, if it is red
        self.red = []  # main's red required checks
        self.main_unstarted = ()  # runs on main's newest commit with a job never started
        self.reopened = []
        self.unaudited = []  # main's merges whose audit runs Actions refused, oldest first
        self.violations = []  # open policy-violation issues
        self.reviewed = set()  # PRs the owner has approved by review
        self.review_asks = []
        self.owner_comments = {}  # PR → the owner's newest comment since its brief
        self.explained = []  # (PR, reason, whether the loop wrote it) for each brief given a why
        self.whys = {}  # PR → its brief's why; one not listed has a why its session wrote
        self.green_marks = set()  # PRs whose brief needs the owner only until checks pass
        self.prs_of = {}  # issue → the open PRs that close it or are on its branch
        self.review_requested = []  # PRs the owner's review was requested on, in order
        self.review_request_fails = {}  # PR → why requesting the owner's review failed
        self.closed_since_read = set()  # issues closed after the milestone was read: stale there
        self.live_checks = []  # issues whose live state was asked, in order
        self.explain_fails = {}  # PR → why writing its brief's why failed
        self.reran = []  # workflow runs whose failed jobs were re-run, in order
        self.proposed = []  # improver proposals labelled for the owner, in order
        self.approved_proposals_ = []  # proposals the owner approved, not yet in the milestone
        self.adopted = []  # (proposal, milestone) for each taken in
        self.proposed_linked = []  # whether each proposal was in the milestone
        self.rerun_refusals = []  # errors the next re-runs raise, one each
        self.agent_prs_ = []  # the open PRs the agent app opened
        self.arrange_refusals = []  # errors the next merges arranged raise, one each

    def agent_prs(self):
        return list(self.agent_prs_)

    def rerun_failed(self, run):
        if self.rerun_refusals:
            raise GitHubError(self.rerun_refusals.pop(0))
        self.reran.append(run)

    def board_workflows(self):
        return self.workflows

    def milestone_issues(self, milestone):
        assert milestone == 2
        is_open = [n for n, issue in self.issues.items() if issue.is_open]
        return [
            replace(
                issue, open_blockers=tuple(b for b in self.blocked_by.get(n, ()) if b in is_open)
            )
            for n, issue in sorted(self.issues.items())
        ]

    def pull_request(self, number):
        if self.pr_fails:
            raise GitHubError(self.pr_fails.pop(0))
        if number in self.unreadable:
            said = "HTTP 502: Bad Gateway"
            raise Unreadable(number, GitHubError(f"gh api graphql: {said}", said))
        return self.prs[number]

    def arrange_merge(self, pr):
        if self.arrange_refusals:
            raise GitHubError(self.arrange_refusals.pop(0))
        self.arranged.append(pr)

    def has_open_pr(self, issue):
        return issue in self.open_prs

    def is_open(self, issue):
        self.live_checks.append(issue)
        return self.issues[issue].is_open and issue not in self.closed_since_read

    def failed_audit(self):
        return self.audit_failed

    def unaudited_merges(self):
        return self.unaudited

    def policy_violations(self):
        return self.violations

    def requires_up_to_date(self):
        return self.up_to_date_required

    def red_checks(self):
        return list(self.red)

    def main_never_started(self):
        return self.main_unstarted

    def propose(self, issue, milestone, linked):
        assert milestone == 2
        self.proposed.append(issue)
        self.proposed_linked.append(linked)
        if linked:  # out of the milestone until the owner approves it
            self.issues.pop(issue)
        return f"https://inbox.test/o/r/issues/{issue}"

    def approved_proposals(self):
        return list(self.approved_proposals_)

    def adopt(self, issue, milestone, linked):
        self.approved_proposals_.remove(issue)
        self.adopted.append((issue, milestone, linked))
        self.issues.setdefault(issue, Issue(issue, NO_STATUS))

    def plan_approved(self, parent):
        assert parent == 2
        self.plan_asked += 1
        return self.plan_is_approved

    def approved(self, pr):
        self.review_asks.append(pr)
        return pr in self.reviewed

    def undraft(self, issue):
        self.undrafted.append(issue)
        self.issues[issue] = replace(self.issues[issue], draft=False)

    def set_status(self, issue, status):
        self.moves.append((issue, status))
        self.issues[issue] = replace(self.issues[issue], status=status)

    def revert_notes(self, issue):
        posted = [body for n, body in self.comments if n == issue and body.startswith(REVERT_NOTE)]
        return [*self.notes.get(issue, ()), *posted]

    def left_closed_after_revert(self, issue):
        self.closed_checked.append(issue)
        return issue in self.left_closed

    def reopen(self, issue):
        self.reopened.append(issue)
        self.issues[issue] = replace(self.issues[issue], is_open=True)

    def comment(self, issue, body):
        self.comments.append((issue, body))
        return f"https://github.com/owner/repo/issues/{issue}#issuecomment-1"

    def explain(self, pr, reason, *, overwrite, until_green=False):
        if failed := self.explain_fails.get(pr):
            raise GitHubError(failed)
        self.explained.append((pr, reason, overwrite))
        if overwrite or self.whys.get(pr) == NOTHING_YET:
            self.whys[pr] = reason
            self.owner_comments.pop(pr, None)  # the brief is now newer than the comment
        if until_green:
            self.green_marks.add(pr)
        else:  # as the adapter does, even to a brief whose why it keeps
            self.green_marks.discard(pr)
        return f"https://github.com/owner/repo/pull/{pr}#issuecomment-9"

    def until_green(self, pr):
        return pr in self.green_marks and self.whys.get(pr) != NOTHING_YET

    def issue_prs(self, issue):
        return self.prs_of.get(issue, ())

    def owner_comment(self, pr):
        return self.owner_comments.get(pr)

    def request_review(self, pr):
        if failed := self.review_request_fails.get(pr):
            raise GitHubError(failed)
        self.review_requested.append(pr)

    def merge(self, issue, pr):
        self.issues[issue] = replace(self.issues[issue], is_open=False, status="Done")
        self.prs[pr] = replace(self.prs[pr], merged=True)


class FakeSession:
    """Each issue's session opens `pr` and, unless `pending`, has it merged at once."""

    def __init__(self, github, runs):
        self.github = github
        self.runs = runs
        self.worked = []
        self.status_at_start = []
        self.removed = []
        self.removal_fails = {}  # issue → what failed
        self.trees = []  # the issues with a worktree, from an earlier run or this one
        self.busy = {}  # issue → what is working in its worktree
        self.while_running = {}  # issue → what happens on GitHub while its session runs
        self.update_fails = {}  # PR → why it couldn't be brought up to date
        # issue → the PRs updated by the time its session ended; "improve" → one list per run
        self.updates_at_end = {}
        self.improved = []  # (the PRs it was given, how many issues had been worked by then)
        self.improvement = Improvement()
        self.improver_merges = True  # whether the improver's PRs merge at once
        self.improver_pr = {}  # the rest of each improver PR's state, such as its failed checks
        # (the check, what had been reopened, moved and commented by then) per fix-main run
        self.fixed_main = []
        self.fix = Improvement(prs=(70,))
        self.fix_merges = True  # whether the fix-main PR merges at once
        self.fix_unmerged = ()  # fix-main PRs that stay open even so
        self.given = []  # each issue a session was given, as given
        self.fix_pr = {}  # the rest of the fix-main PR's state, such as its failed checks
        self.red_after_fix = []  # main's red checks once the fix-main PR merges

    def remove(self, issue):
        self.removed.append(issue)
        if failed := self.removal_fails.get(issue):
            return failed
        self.trees = [n for n in self.trees if n != issue]
        return None

    def worktrees(self):
        return list(self.trees)

    def in_use(self, issue):
        return self.busy.get(issue)

    def update(self, pr):
        if failed := self.update_fails.get(pr.number):
            return failed
        self.github.updates.append(pr.number)
        self.github.prs[pr.number] = replace(pr, behind=False)
        return None

    def improve(self, prs, while_running):
        self.improved.append((prs, len(self.worked)))
        self.while_running.pop("improve", lambda: None)()
        while_running()
        self.updates_at_end.setdefault("improve", []).append(list(self.github.updates))
        for number in self.improvement.prs:
            self.github.prs[number] = PullRequest(
                number=number, merged=self.improver_merges, **self.improver_pr
            )
        return self.improvement

    def fix_main(self, check, while_running):
        gh = self.github
        self.fixed_main.append((check, list(gh.reopened), list(gh.moves), list(gh.comments)))
        while_running()
        for number in self.fix.prs:
            merges = self.fix_merges and number not in self.fix_unmerged
            gh.prs[number] = PullRequest(number=number, merged=merges, **self.fix_pr)
            if merges:
                gh.red = list(self.red_after_fix)
        return self.fix

    def work(self, issue, while_running):
        self.worked.append(issue.number)
        self.given.append(issue)
        if issue.number not in self.trees:  # a session leaves its worktree, as the real one does
            self.trees.append(issue.number)
        self.status_at_start.append(self.github.issues[issue.number].status)
        self.while_running.get(issue.number, lambda: None)()
        while_running()
        self.updates_at_end[issue.number] = list(self.github.updates)
        run = self.runs[issue.number]
        # A list is one run per session on the issue, in order.
        outcome, pr, pending = run.pop(0) if isinstance(run, list) else run
        if pr is not None:
            self.github.prs[pr.number] = pr
            if not pending:
                self.github.merge(issue.number, pr.number)
        return outcome


class Clock:
    def __init__(self):
        self.now = 0.0
        self.sleeps = []
        self.on_sleep = lambda: None

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds
        self.on_sleep()


class FakeDevices:
    """Issues with a device of their own; a prune in `fails` leaves it and says why."""

    def __init__(self, issues=(), fails=None):
        self.held = list(issues)
        self.fails = fails or {}
        self.fails_once = {}  # issue → why its first prune fails; a later one works
        self.pruned = []

    def issues(self):
        return list(self.held)

    def prune(self, issue):
        if failed := self.fails.get(issue) or self.fails_once.pop(issue, None):
            return failed
        self.pruned.append(issue)
        self.held.remove(issue)
        return None

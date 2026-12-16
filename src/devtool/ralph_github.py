"""The Ralph loop's GitHub, through `gh`: the board, a milestone's issues and PRs."""

import json
import re
from collections.abc import Iterator

from devtool import brief, main_audit
from devtool.gates import approved_by, approved_by_review, load_patterns
from devtool.gh import PASSING, GitHubError, Run
from devtool.local_ci import RESULTS_HEADING
from devtool.merge_decision import FAILURE, GREEN, RETRO_HEADING, SUCCESS
from devtool.merge_decision import LABEL as MERGE_WHEN_GREEN
from devtool.ralph import (
    CHECKS_FAILED,
    CHECKS_PASSED,
    CHECKS_PENDING,
    NO_STATUS,
    REVERT_NOTE,
    AgentPR,
    Issue,
    PullRequest,
    RedCheck,
    Unreadable,
    Unstarted,
    branch_name,
    is_approval_check,
)

DRAFT, PLAN_APPROVED = "draft", "plan-approved"
PROPOSAL = "proposal"  # an improver proposal, waiting for the owner in `devtool inbox`
RETRO_PROPOSAL = "retro-proposal"  # a caller's own retro proposal; also waits for plan-approved
AGENT_MARKER = "> 🤖 Agent comment — written by Claude Code"


MILESTONE_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) {
      subIssues(first: 100) {
        nodes {
          number
          title
          state
          closedAt
          labels(first: 20) { nodes { name } }
          blockedBy(first: 20) { nodes { number state } }
          projectItems(first: 5) {
            nodes {
              project { number owner { ... on User { login } ... on Organization { login } } }
              fieldValueByName(name: "Status") {
                ... on ProjectV2ItemFieldSingleSelectValue { name }
              }
            }
          }
        }
      }
    }
  }
}
"""

# repositoryOwner takes a user or an organization; both are ProjectV2Owners.
WORKFLOWS_QUERY = """
query($owner: String!, $project: Int!) {
  repositoryOwner(login: $owner) {
    ... on ProjectV2Owner {
      projectV2(number: $project) { workflows(first: 20) { nodes { name enabled } } }
    }
  }
}
"""


PULL_REQUEST_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      merged
      mergeStateStatus
      headRefName
      headRefOid
      reviewThreads(first: 100) { nodes { isResolved } }
      comments(last: 100) { nodes { author { __typename login } body } }
      commits(last: 100) {
        nodes {
          commit {
            statusCheckRollup {
              contexts(first: 100) { nodes { ... on CheckRun { name conclusion startedAt } } }
            }
          }
        }
      }
      # Step counts on every run of 100 commits take GitHub past its timeout (HTTP 502).
      headCommit: commits(last: 1) {
        nodes {
          commit {
            statusCheckRollup {
              contexts(first: 100) { nodes { ... on CheckRun {
                name conclusion startedAt
                steps(first: 1) { totalCount }
                checkSuite { workflowRun { databaseId } }
                annotations(first: 1) { nodes { message } }
              } } }
            }
          }
        }
      }
    }
  }
}
"""


STATUS_LOOKUP_QUERY = """
query($board_owner: String!, $owner: String!, $repo: String!, $number: Int!, $project: Int!) {
  repositoryOwner(login: $board_owner) {
    ... on ProjectV2Owner {
      projectV2(number: $project) {
        id
        field(name: "Status") { ... on ProjectV2SingleSelectField { id options { id name } } }
      }
    }
  }
  repository(owner: $owner, name: $repo) {
    issue(number: $number) {
      id
      projectItems(first: 20) {
        nodes {
          id
          project { number owner { ... on User { login } ... on Organization { login } } }
        }
      }
    }
  }
}
"""

SET_STATUS_MUTATION = """
mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) {
  updateProjectV2ItemFieldValue(input: {
    projectId: $project, itemId: $item, fieldId: $field,
    value: { singleSelectOptionId: $option }
  }) { projectV2Item { id } }
}
"""

ADD_ITEM_MUTATION = """
mutation($project: ID!, $content: ID!) {
  addProjectV2ItemById(input: { projectId: $project, contentId: $content }) { item { id } }
}
"""

MAIN_AUDIT_QUERY = """
query($owner: String!, $repo: String!) {
  repository(owner: $owner, name: $repo) {
    defaultBranchRef { target { ... on Commit { history(first: 20) { nodes {
      oid
      statusCheckRollup { contexts(first: 100) { nodes {
        ... on CheckRun { name conclusion startedAt detailsUrl steps(first: 1) { totalCount } }
      } } }
      comments(last: 20) { nodes { author { __typename login } body createdAt } }
      associatedPullRequests(first: 1) { nodes {
        number closingIssuesReferences(first: 10) { nodes { number } }
      } }
    } } } } }
  }
}
"""

MAIN_HEAD_QUERY = """
query($owner: String!, $repo: String!) {
  repository(owner: $owner, name: $repo) {
    defaultBranchRef { target { ... on Commit { history(first: 1) { nodes {
      statusCheckRollup { contexts(first: 100) { nodes { ... on CheckRun {
        name conclusion startedAt
        steps(first: 1) { totalCount }
        checkSuite { workflowRun { databaseId } }
        annotations(first: 1) { nodes { message } }
      } } } }
    } } } } }
  }
}
"""

CLOSED_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) {
      state
      timelineItems(last: 1, itemTypes: [CLOSED_EVENT]) {
        nodes { ... on ClosedEvent { closer { ... on PullRequest { mergedAt title } } } }
      }
    }
  }
}
"""

OPEN_PRS_QUERY = """
query($owner: String!, $repo: String!, $number: Int!, $branch: String!) {
  repository(owner: $owner, name: $repo) {
    issue(number: $number) {
      closedByPullRequestsReferences(first: 20, includeClosedPrs: false) {
        nodes { number state }
      }
    }
    pullRequests(headRefName: $branch, states: OPEN, first: 20) { nodes { number } }
  }
}
"""

# The last check runs of each open PR's head: the newest per check is all that counts.
AGENT_PRS_QUERY = """
query($owner: String!, $repo: String!) {
  repository(owner: $owner, name: $repo) {
    pullRequests(states: OPEN, first: 100, orderBy: { field: CREATED_AT, direction: DESC }) {
      nodes {
      number headRefName headRefOid mergeStateStatus
      reviewThreads(first: 100) { nodes { isResolved } }
      author { __typename login }
      autoMergeRequest { enabledAt }
      labels(first: 20) { nodes { name } }
      timelineItems(last: 20, itemTypes: [AUTO_MERGE_DISABLED_EVENT, UNLABELED_EVENT]) {
        nodes {
          ... on AutoMergeDisabledEvent { actor { login } }
          ... on UnlabeledEvent { actor { login } label { name } }
        }
      }
      commits(last: 1) { nodes { commit { statusCheckRollup { contexts(first: 100) { nodes {
        ... on CheckRun { name conclusion startedAt checkSuite { workflowRun { databaseId } } }
      } } } } } }
    } }
  }
}
"""


class GitHubAdapter:
    """`repo` is `owner/name`; the board is the project `board_number` of `board_owner`, a user
    or an organization that need not own the repo."""

    def __init__(
        self,
        repo: str,
        board_owner: str,
        board_number: int,
        review_check: str,
        run: Run,
        *,
        branch_prefix: str,
        approver: str,
        bot: str,
        merge_mode: str,
        audit_check: str,
        inbox_url: str | None = None,
        local_ci: bool = False,
        publish: Run | None = None,
    ):
        """`run` is the owner's login, which reads and moves the board; `publish` posts what the
        loop writes as the app, so the owner's name stays on what they wrote themselves."""
        self.owner, self.repo = repo.split("/")
        self.publish = publish or run
        self.inbox_url = inbox_url
        self.board_owner = board_owner
        self.board_number = board_number
        self.review_check = review_check
        self.run = run
        self.branch_prefix = branch_prefix
        self.approver = approver
        self.bot = bot
        self.merge_mode = merge_mode
        self.audit_check = audit_check
        self.local_ci = local_ci
        self.up_to_date: bool | None = None

    def board_workflows(self) -> dict[str, bool]:
        data = self._graphql(WORKFLOWS_QUERY, owner=self.board_owner, project=self.board_number)
        if data["repositoryOwner"] is None:  # an unknown login is null, not an error
            raise GitHubError(
                f"GitHub has no user or organization {self.board_owner}. Set board_owner in "
                f".ralph/config to the login that owns project {self.board_number}."
            )
        nodes = data["repositoryOwner"]["projectV2"]["workflows"]["nodes"]
        return {node["name"]: node["enabled"] for node in nodes}

    def milestone_issues(self, milestone: int) -> list[Issue]:
        data = self._graphql(MILESTONE_QUERY, owner=self.owner, repo=self.repo, number=milestone)
        return [self._issue(node) for node in data["repository"]["issue"]["subIssues"]["nodes"]]

    def _issue(self, node: dict) -> Issue:
        labels = {label["name"] for label in node["labels"]["nodes"]}
        return Issue(
            number=node["number"],
            status=self._status(node["projectItems"]["nodes"]),
            is_open=node["state"] == "OPEN",
            open_blockers=tuple(
                b["number"] for b in node["blockedBy"]["nodes"] if b["state"] == "OPEN"
            ),
            draft=DRAFT in labels,
            unruled=bool(labels & {PROPOSAL, RETRO_PROPOSAL}) and PLAN_APPROVED not in labels,
            title=node["title"],
            closed_at=node["closedAt"] or "",
        )

    def _status(self, items: list[dict]) -> str:
        for item in items:
            if self._on_board(item["project"]) and item["fieldValueByName"]:
                return item["fieldValueByName"]["name"]
        return NO_STATUS

    def _on_board(self, project: dict) -> bool:
        """Project numbers are per owner, so both must match; logins match in any case."""
        return (
            project["number"] == self.board_number
            and project["owner"]["login"].casefold() == self.board_owner.casefold()
        )

    def pull_request(self, number: int) -> PullRequest:
        try:
            data = self._graphql(
                PULL_REQUEST_QUERY, owner=self.owner, repo=self.repo, number=number
            )
        except GitHubError as error:
            if PASSING.search(error.said):  # still failing after the runner's retries
                raise Unreadable(number, error) from error
            raise
        pr = data["repository"]["pullRequest"]
        commits = [check_runs(node["commit"]) for node in pr["commits"]["nodes"]]
        local = self.local_runs(pr["comments"]["nodes"])
        review = self.review_check
        ci = [ci_conclusion(runs, review) for runs in commits if set(runs) - {review}]
        return PullRequest(
            number=number,
            merged=pr["merged"],
            changes_requested=(
                self.local_reviews(local)
                if self.local_ci
                else sum(runs.get(review) == FAILURE for runs in commits)
            ),
            ci_failure_streak=(
                self.local_streak(local) if self.local_ci else trailing_failures(ci)
            ),
            head=pr["headRefOid"],
            local_passed=(
                all(result == "pass" for _, result in local[pr["headRefOid"]])
                if self.local_ci and pr["headRefOid"] in local
                else None
            ),
            has_retro_notes=any(
                line.strip() == RETRO_HEADING
                for comment in pr["comments"]["nodes"]
                for line in comment["body"].splitlines()
            ),
            behind=pr["mergeStateStatus"] == "BEHIND",
            conflicted=pr["mergeStateStatus"] == "DIRTY",
            branch=pr["headRefName"],
            unresolved_threads=sum(
                not thread["isResolved"] for thread in pr["reviewThreads"]["nodes"]
            ),
            blocked_with_checks_passing=pr["mergeStateStatus"] == "BLOCKED"
            and all_passed(commits[-1]),
            checks=checks_state(commits[-1]),
            failed_checks=tuple(sorted(n for n, c in commits[-1].items() if c == FAILURE)),
            never_started=never_started(pr["headCommit"]["nodes"][-1]["commit"]),
            approval_runs=approval_runs(pr["headCommit"]["nodes"][-1]["commit"]),
        )

    def rerun_failed(self, run: int) -> None:
        self.run(["run", "rerun", str(run), "--failed", "--repo", self._repo()], None)

    def has_open_pr(self, issue: int) -> bool:
        return bool(self.issue_prs(issue))

    def issue_prs(self, issue: int) -> tuple[int, ...]:
        """`includeClosedPrs: false` still lists merged PRs, so their state is checked here."""
        data = self._graphql(
            OPEN_PRS_QUERY,
            owner=self.owner,
            repo=self.repo,
            number=issue,
            branch=branch_name(self.branch_prefix, issue),
        )["repository"]
        closing = data["issue"]["closedByPullRequestsReferences"]["nodes"]
        numbers = {pr["number"] for pr in closing if pr["state"] == "OPEN"}
        numbers |= {pr["number"] for pr in data["pullRequests"]["nodes"]}
        return tuple(sorted(numbers))

    def is_open(self, issue: int) -> bool:
        args = [
            "issue",
            "view",
            str(issue),
            "-R",
            self._repo(),
            "--json",
            "state",
            "--jq",
            ".state",
        ]
        return self.run(args, None).strip() == "OPEN"

    def set_status(self, issue: int, status: str) -> None:
        data = self._graphql(
            STATUS_LOOKUP_QUERY,
            board_owner=self.board_owner,
            owner=self.owner,
            repo=self.repo,
            number=issue,
            project=self.board_number,
        )
        board = data["repositoryOwner"]["projectV2"]
        field = board["field"]
        option = next((o["id"] for o in field["options"] if o["name"] == status), None)
        if option is None:
            raise GitHubError(
                f"project {self.board_number} of {self.board_owner} has no Status option "
                f"{status!r}. Add it to the board's Status field."
            )
        content = data["repository"]["issue"]
        items = content["projectItems"]["nodes"]
        item = next((i["id"] for i in items if self._on_board(i["project"])), None)
        if item is None:
            added = self._graphql(ADD_ITEM_MUTATION, project=board["id"], content=content["id"])
            item = added["addProjectV2ItemById"]["item"]["id"]
        self._graphql(
            SET_STATUS_MUTATION, project=board["id"], item=item, field=field["id"], option=option
        )

    def reopen(self, issue: int) -> None:
        self.run(["issue", "reopen", str(issue), "-R", self._repo()], None)

    def comment(self, issue: int, body: str) -> str:
        args = ["issue", "comment", str(issue), "-R", self._repo(), "--body-file", "-"]
        return self.publish(args, f"{AGENT_MARKER}\n\n{body}").strip()

    def revert_notes(self, issue: int) -> list[str]:
        """Only the bot's or the owner's count: anyone can comment on a public repo's issue."""
        texts = (
            c["body"].removeprefix(f"{AGENT_MARKER}\n\n")
            for c in self._each(f"issues/{issue}/comments")
            if brief.by(c, self.bot, self.approver)
        )
        return [text for text in texts if text.startswith(REVERT_NOTE)]

    def left_closed_after_revert(self, issue: int) -> bool:
        noted = [
            c["created_at"]
            for c in self._each(f"issues/{issue}/comments")
            if brief.by(c, self.bot, self.approver)
            and c["body"].removeprefix(f"{AGENT_MARKER}\n\n").startswith(REVERT_NOTE)
        ]
        if not noted:
            return False
        data = self._graphql(CLOSED_QUERY, owner=self.owner, repo=self.repo, number=issue)
        found = data["repository"]["issue"]
        if found["state"] == "OPEN":
            return False
        closer = found["timelineItems"]["nodes"][-1]["closer"] or {}
        merged = closer.get("mergedAt")
        # A revert merges after the note too, but it takes the work away rather than redoing it.
        redone = merged and later(merged, max(noted)) and not closer["title"].startswith('Revert "')
        return not redone

    def explain(self, pr: int, reason: str, *, overwrite: bool, until_green: bool = False) -> str:
        """Writes `reason` into the PR's brief, and gives what the owner opens to decide: the
        PR's page in `devtool inbox` if `inbox_url` is set, else the brief. Without `overwrite`,
        a why the session wrote is kept, but not `Nothing yet.`: the owner is needed now.
        `until_green` marks the brief as needing the owner only until the PR's checks pass;
        without it, a kept brief's mark is taken off."""
        comments = self._each(f"issues/{pr}/comments")
        found = brief.find(comments, self.bot, self.approver)
        # Only a comment's author can edit it, so a brief the owner posted stays theirs.
        post = self.publish if found is None or brief.by(found, self.bot) else self.run
        if found is None:
            args = ["api", f"repos/{self._repo()}/issues/{pr}/comments"]
            body = brief.with_why(None, reason)
        else:
            args = ["api", "-X", "PATCH", f"repos/{self._repo()}/issues/comments/{found['id']}"]
            if overwrite or not brief.needs_owner(found["body"]):
                body = brief.with_why(found["body"], reason)
            elif until_green != brief.has_mark(found["body"]):
                body = found["body"]
            else:
                return self._page(pr) or found["html_url"]
        body = brief.marked(body, until_green)
        url = post([*args, "-F", "body=@-", "--jq", ".html_url"], body).strip()
        return self._page(pr) or url

    def until_green(self, pr: int) -> bool:
        """Whether the PR's brief needs the owner only until its checks pass."""
        found = brief.find(self._each(f"issues/{pr}/comments"), self.bot, self.approver)
        return found is not None and brief.until_green(found["body"])

    def _page(self, pr: int) -> str | None:
        return self.inbox_url and f"{self.inbox_url.removesuffix('/')}/{self._repo()}/pull/{pr}"

    def _is_brief(self, comment: dict) -> bool:
        """Anyone can comment on a public repo's PR, so only the bot's or the owner's counts."""
        return brief.is_brief(comment, self.bot, self.approver)

    def owner_comment(self, pr: int) -> int | None:
        """A comment under the agent marker was posted for the owner by a Claude session of
        theirs, not written by them: Ralph's own sessions comment as the bot. A PR without a
        brief was never stopped for the owner, so their comments there are left alone."""
        comments = self._each(f"issues/{pr}/comments")
        edited = max((c["updated_at"] for c in comments if self._is_brief(c)), default=None)
        if edited is None:
            return None
        said = [
            c["id"]
            for c in comments
            if brief.by(c, self.approver)
            and not self._is_brief(c)
            and AGENT_MARKER not in c["body"]
            and later(c["updated_at"], edited)
        ]
        return said[-1] if said else None

    def plan_approved(self, parent: int) -> bool:
        """Only the login running the loop approves: a bot or a collaborator adding it doesn't."""
        return approved_by(self._each(f"issues/{parent}/events"), PLAN_APPROVED, self.approver)

    def propose(self, issue: int, milestone: int, linked: bool) -> str:
        """Takes the issue out of the milestone, as a caller's improver may have put it there,
        and labels it for the owner, as the app; gives its page in `devtool inbox` if `inbox_url`
        is set, else the issue. It joins the milestone once approved (`adopt`). The label goes on
        last, so a failure before it is retried."""
        if linked:
            node = self.run(["api", f"repos/{self._repo()}/issues/{issue}", "--jq", ".id"])
            path = f"repos/{self._repo()}/issues/{milestone}/sub_issue"
            self.run(["api", "-X", "DELETE", path, "-F", f"sub_issue_id={node.strip()}"])
        self.run(["issue", "edit", str(issue), "-R", self._repo(), "--remove-milestone"])
        label = ["label", "create", PROPOSAL, "-R", self._repo(), "--force", "--color", "5319e7"]
        label += ["--description", "An improver proposal, waiting for the owner's decision"]
        self.publish(label)
        self.publish(["issue", "edit", str(issue), "-R", self._repo(), "--add-label", PROPOSAL])
        if self.inbox_url:
            return f"{self.inbox_url.removesuffix('/')}/{self._repo()}/issues/{issue}"
        return f"https://github.com/{self._repo()}/issues/{issue}"

    def approved_proposals(self) -> list[int]:
        """Open proposals the owner added plan-approved to, and nobody took off since."""
        listed = self._each(f"issues?labels={PROPOSAL},{PLAN_APPROVED}&state=open&per_page=100")
        return [
            issue["number"]
            for issue in listed
            if "pull_request" not in issue
            and approved_by(
                self._each(f"issues/{issue['number']}/events"), PLAN_APPROVED, self.approver
            )
        ]

    def adopt(self, issue: int, milestone: int, linked: bool) -> None:
        """A sub-issue of the milestone's issue, unless `linked` says it is one already, in that
        issue's GitHub milestone if it has one, and no longer proposed. The label comes off last,
        so a failure before it is retried."""
        if not linked:
            node = self.run(["api", f"repos/{self._repo()}/issues/{issue}", "--jq", ".id"])
            path = f"repos/{self._repo()}/issues/{milestone}/sub_issues"
            self.run(["api", "-X", "POST", path, "-F", f"sub_issue_id={node.strip()}"])
        parent = f"repos/{self._repo()}/issues/{milestone}"
        if number := self.run(["api", parent, "--jq", ".milestone.number // empty"]).strip():
            path = f"repos/{self._repo()}/issues/{issue}"
            self.run(["api", "-X", "PATCH", path, "-F", f"milestone={number}"])
        self.run(["issue", "edit", str(issue), "-R", self._repo(), "--remove-label", PROPOSAL])

    def approved(self, pr: int) -> bool:
        return approved_by_review(self._each(f"pulls/{pr}/reviews"), self.approver)

    def _each(self, path: str) -> list[dict]:
        """Every item of a paginated list under the repo."""
        args = ["api", "--paginate", f"repos/{self._repo()}/{path}", "--jq", ".[]"]
        return [json.loads(line) for line in self.run(args, None).splitlines()]

    def undraft(self, issue: int) -> None:
        self.run(["issue", "edit", str(issue), "-R", self._repo(), "--remove-label", DRAFT], None)

    def arrange_merge(self, pr: int) -> None:
        if self.merge_mode == "label":
            args = ["pr", "edit", str(pr), "-R", self._repo(), "--add-label", MERGE_WHEN_GREEN]
        else:
            args = ["pr", "merge", str(pr), "-R", self._repo(), "--auto", "--squash"]
        self.run(args, None)

    def request_review(self, pr: int) -> None:
        args = ["pr", "edit", str(pr), "-R", self._repo(), "--add-reviewer", self.approver]
        self.run(args, None)

    def failed_audit(self) -> str | None:
        """The newest completed audit run on main's latest commits, by its URL if it failed. A
        repo without one (its main is protected instead) has nothing to fail. A skipped run
        audited nothing: a tag pushed at main's head can add one after a red run. The app's
        `## Audit run locally` commit comment, from `local-ci --merge`, is a green result: only
        the app's counts, since PR code never gets its token. Beside it, a run refused before
        any step (Actions out of minutes) audited nothing."""
        found = self.deciding_audit()
        if found is None or found[1] is None:
            return None
        run = found[1]
        return None if run["conclusion"] in GREEN else run["detailsUrl"]

    def unaudited_merges(self) -> list[str]:
        """main's commits, oldest first, back to its newest real audit result, whose audit runs
        Actions all refused before any step: `local-ci --audit` can audit them. A run that got
        as far as a step stands, or will once it finishes, and so does the app's comment."""
        found = []
        for commit, run in self.audit_results():
            if run is None or run["conclusion"] in GREEN:
                break
            nodes = commit["statusCheckRollup"]["contexts"]["nodes"]
            runs = [n for n in nodes if n.get("name") == self.audit_check]
            if any(run["steps"]["totalCount"] for run in runs):
                break
            found.append(commit["oid"])
        return found[::-1]

    def deciding_audit(self) -> tuple[dict, dict | None] | None:
        """main's newest commit with an audit result, and the run that decides it: None when
        the app's local audit does."""
        return next(self.audit_results(), None)

    def audit_results(self) -> Iterator[tuple[dict, dict | None]]:
        """main's commits that have an audit result, newest first, each with the run that
        decides it: None when the app's local audit does."""
        data = self._graphql(MAIN_AUDIT_QUERY, owner=self.owner, repo=self.repo)
        for commit in data["repository"]["defaultBranchRef"]["target"]["history"]["nodes"]:
            rollup = commit["statusCheckRollup"]
            nodes = rollup["contexts"]["nodes"] if rollup else []
            runs = [n for n in nodes if n.get("name") == self.audit_check]
            done = [run for run in runs if run["conclusion"] not in UNDECIDED]
            local = [c["createdAt"] for c in commit["comments"]["nodes"] if self.audited_here(c)]
            if local:
                done = [run for run in done if run["steps"]["totalCount"]]
            newest = max(done, key=lambda run: run["startedAt"], default=None)
            if local and (newest is None or later(max(local), newest["startedAt"])):
                yield commit, None
            elif newest:
                yield commit, newest

    def by_app(self, comment: dict, heading: str) -> bool:
        """The app's comment under `heading`. GraphQL names a bot without REST's `[bot]`, so a
        user can hold the same login: only a Bot's counts."""
        author = comment.get("author") or {}
        mine = author.get("login") in (self.bot, self.bot.removesuffix("[bot]"))
        return author.get("__typename") == "Bot" and mine and comment["body"].startswith(heading)

    def audited_here(self, comment: dict) -> bool:
        return self.by_app(comment, main_audit.LOCAL_AUDIT)

    def local_runs(self, comments: list[dict]) -> dict[str, list[tuple[str, str]]]:
        """Each head's checks as local-ci last ran them there: the app's `## Checks run
        locally` comments, the newest for each head, heads in the order last run."""
        runs: dict[str, list[tuple[str, str]]] = {}
        for comment in comments:
            if not self.by_app(comment, RESULTS_HEADING):
                continue
            head = re.search(r" at ([0-9a-f]{40}),", comment["body"])
            rows = re.findall(r"^\| (.+?) \| (.+?) \|$", comment["body"], re.M)
            key = head.group(1) if head else comment["body"]
            runs.pop(key, None)
            runs[key] = [(name, result) for name, result in rows if name != "Check"]
        return runs

    def local_reviews(self, runs: dict[str, list[tuple[str, str]]]) -> int:
        """The heads whose local review asked for changes. While Actions can't run, GitHub's
        review job fails on every push, so its runs can't be counted."""
        return sum(
            any(name == self.review_check and result == "fail" for name, result in rows)
            for rows in runs.values()
        )

    def local_streak(self, runs: dict[str, list[tuple[str, str]]]) -> int:
        """The trailing failed local runs. While Actions can't run, every check run fails, so
        those can't be counted. The review's row counts as a change request, not CI."""
        failed = [
            any(result != "pass" for name, result in rows if name != self.review_check)
            for rows in runs.values()
        ]
        return trailing_failures([FAILURE if f else SUCCESS for f in failed])

    def required_checks(self) -> list[str] | None:
        """The checks .github/required-checks names on main; None for a repo without one."""
        path = f"repos/{self._repo()}/contents/.github/required-checks"
        try:
            listed = self.run(["api", path, "-H", "Accept: application/vnd.github.raw"])
        except GitHubError as error:
            if "HTTP 404" in str(error):
                return None
            raise
        return load_patterns(listed)

    def red_checks(self) -> list[RedCheck]:
        """main's required checks whose newest completed run on its latest commits failed. A
        repo without .github/required-checks requires none."""
        if (required := self.required_checks()) is None:
            return []
        data = self._graphql(MAIN_AUDIT_QUERY, owner=self.owner, repo=self.repo)
        commits = data["repository"]["defaultBranchRef"]["target"]["history"]["nodes"]
        deciding: list[dict[str, dict]] = []  # each commit's newest completed run, by check
        for commit in commits:
            rollup = commit["statusCheckRollup"]
            runs = [n for n in (rollup["contexts"]["nodes"] if rollup else []) if n]
            # A cancelled run checked nothing, so the run before it decides.
            done = sorted(
                (run for run in runs if run["conclusion"] in RED | GREEN),
                key=lambda run: run["startedAt"],
                reverse=True,
            )
            deciding.append({})
            for run in done:
                deciding[-1].setdefault(run["name"], run)
        red = []
        for name in required:
            newest = next((runs[name] for runs in deciding if name in runs), None)
            # A run Actions refused before any step means it no longer checks main (under
            # --local-ci each PR is checked locally), so an older red run doesn't hold.
            if newest and newest["conclusion"] in RED and newest["steps"]["totalCount"]:
                pr, issues = blame(name, commits, deciding)
                red.append(RedCheck(name, newest["detailsUrl"], pr, issues))
        return red

    def requires_up_to_date(self) -> bool:
        """Whether the default branch makes a PR be up to date with it to merge, by a ruleset or
        by branch protection. Read once a run."""
        if self.up_to_date is None:
            repo = self._repo()
            base = self.run(["api", f"repos/{repo}", "--jq", ".default_branch"]).strip()
            rules = json.loads(self.run(["api", f"repos/{repo}/rules/branches/{base}"]))
            self.up_to_date = any(
                rule["type"] == "required_status_checks"
                and rule["parameters"]["strict_required_status_checks_policy"]
                for rule in rules
            )
            if not self.up_to_date:
                path = f"repos/{repo}/branches/{base}/protection/required_status_checks"
                try:
                    strict = self.run(["api", path, "--jq", ".strict"])
                except GitHubError as error:
                    if "HTTP 404" not in str(error):  # not protected, or no checks required
                        raise
                else:
                    self.up_to_date = strict.strip() == "true"
        return self.up_to_date

    def main_never_started(self) -> tuple[Unstarted, ...]:
        """The workflow runs on main's newest commit with a job cancelled before any step."""
        data = self._graphql(MAIN_HEAD_QUERY, owner=self.owner, repo=self.repo)
        return never_started(
            data["repository"]["defaultBranchRef"]["target"]["history"]["nodes"][0]
        )

    def policy_violations(self) -> list[int]:
        args = ["issue", "list", "-R", self._repo(), "--label", main_audit.LABEL]
        args += ["--state", "open", "--json", "number", "--jq", ".[].number"]
        return [int(n) for n in self.run(args, None).split()]

    def agent_prs(self) -> list[AgentPR]:
        """The open PRs the agent app opened. GraphQL names a bot without REST's `[bot]`, so a
        user can hold the same login: only a Bot's count."""
        required = self.required_checks() or []
        data = self._graphql(AGENT_PRS_QUERY, owner=self.owner, repo=self.repo)
        nodes = data["repository"]["pullRequests"]["nodes"]
        mine = (self.bot, self.bot.removesuffix("[bot]"))
        # A deleted account's PR has no author.
        bots = ((pr, pr["author"] or {}) for pr in nodes)
        return [
            self._agent_pr(pr, required)
            for pr, author in bots
            if author.get("__typename") == "Bot" and author.get("login") in mine
        ]

    def _agent_pr(self, pr: dict, required: list[str]) -> AgentPR:
        runs = newest_runs(pr["commits"]["nodes"][-1]["commit"]).values()
        # How the merge mode turns a merge off: auto-merge disabled, or the label removed.
        label = MERGE_WHEN_GREEN if self.merge_mode == "label" else None
        disabled = [
            event
            for event in pr["timelineItems"]["nodes"]
            if (event["label"]["name"] if "label" in event else None) == label
        ]
        labelled = any(label["name"] == MERGE_WHEN_GREEN for label in pr["labels"]["nodes"])
        branch = re.fullmatch(rf"{re.escape(self.branch_prefix)}/(\d+)-ralph", pr["headRefName"])
        return AgentPR(
            pr["number"],
            head=pr["headRefOid"],
            issue=int(branch[1]) if branch else None,
            unresolved_threads=sum(not t["isResolved"] for t in pr["reviewThreads"]["nodes"]),
            state=pr["mergeStateStatus"],
            merge_arranged=(
                labelled if self.merge_mode == "label" else pr["autoMergeRequest"] is not None
            ),
            turned_off=bool(disabled),
            owner_turned_off=bool(disabled)
            and (disabled[-1]["actor"] or {}).get("login") == self.approver,
            pending=not runs or any(run["conclusion"] is None for run in runs),
            failed=any(run["conclusion"] in RED for run in runs),
            # A set: several required checks are often jobs of one workflow run.
            cancelled_runs=tuple(
                sorted(
                    {
                        run["checkSuite"]["workflowRun"]["databaseId"]
                        for run in runs
                        if run["conclusion"] == "CANCELLED"
                        and run["name"] in required
                        and run["checkSuite"]["workflowRun"]
                    }
                )
            ),
        )

    def _repo(self) -> str:
        return f"{self.owner}/{self.repo}"

    def _graphql(self, query: str, **variables: object) -> dict:
        args = ["api", "graphql", "-f", f"query={query}"]
        for name, value in variables.items():
            # -F would send a login such as 2048 as a number; only ints go typed.
            args += ["-F" if isinstance(value, int) else "-f", f"{name}={value}"]
        return json.loads(self.run(args, None))["data"]


UNDECIDED = {None, "SKIPPED"}
RED = {"FAILURE", "TIMED_OUT"}


def newest_runs(commit: dict) -> dict[str, dict]:
    """Each check's newest run; a commit pushed with others may have no runs (a null rollup).
    GitHub lists a re-run check's runs in no time order, and a queued run has no start yet,
    which makes it the newest."""
    rollup = commit["statusCheckRollup"]
    nodes = rollup["contexts"]["nodes"] if rollup else []
    runs = sorted((run for run in nodes if "name" in run), key=started)
    return {run["name"]: run for run in runs}


def started(run: dict) -> str:
    return run["startedAt"] or QUEUED


# A queued run's start: "~" sorts after any timestamp, and so does any string mutmut puts here.
QUEUED = "~"  # pragma: no mutate


def later(one: str, other: str) -> bool:
    """Whether GitHub timestamp `one` is after `other`."""
    # >= would differ only for two timestamps in the same second.
    return one > other  # pragma: no mutate


def check_runs(commit: dict) -> dict[str, str]:
    """Each check's newest conclusion."""
    return {name: run["conclusion"] for name, run in newest_runs(commit).items()}


def never_started(commit: dict) -> tuple[Unstarted, ...]:
    """The workflow runs with a job whose newest check run was cancelled before any step ran:
    no runner took it, so nothing failed. Not a run that also holds a real failure or
    cancellation: `gh run rerun --failed` would re-run that too, as after a fail-fast matrix."""
    unstarted: dict[int, list[dict]] = {}
    failed = set()
    for run in newest_runs(commit).values():
        if not run["checkSuite"]["workflowRun"]:
            continue
        number = run["checkSuite"]["workflowRun"]["databaseId"]
        if run["conclusion"] == "CANCELLED" and run["steps"]["totalCount"] == 0:
            unstarted.setdefault(number, []).append(run)
        elif run["conclusion"] in ("CANCELLED", FAILURE):
            failed.add(number)
    return tuple(
        Unstarted(
            number,
            tuple(sorted(run["name"] for run in jobs)),
            next((a["message"] for run in jobs for a in run["annotations"]["nodes"]), ""),
        )
        for number, jobs in sorted(unstarted.items())
        if number not in failed
    )


def approval_runs(commit: dict) -> tuple[int, ...]:
    """The workflow runs whose size or codeowners job failed, which only an approval passes."""
    return tuple(
        sorted(
            {
                run["checkSuite"]["workflowRun"]["databaseId"]
                for name, run in newest_runs(commit).items()
                if run["conclusion"] == FAILURE
                and is_approval_check(name)
                and run["checkSuite"]["workflowRun"]
            }
        )
    )


def all_passed(runs: dict[str, str]) -> bool:
    """Whether a commit has check runs and each one's newest run passed (or was skipped)."""
    return bool(runs) and all(conclusion in GREEN for conclusion in runs.values())


def checks_state(runs: dict[str, str]) -> str:
    """A commit's checks: pending while any runs, or none has started; then passed or failed."""
    if not runs or None in runs.values():
        return CHECKS_PENDING
    return CHECKS_PASSED if all_passed(runs) else CHECKS_FAILED


def trailing_failures(conclusions: list[str]) -> int:
    streak = 0
    for conclusion in reversed(conclusions):
        if conclusion != FAILURE:
            break
        streak += 1
    return streak


def ci_conclusion(runs: dict[str, str], review: str) -> str:
    """A commit's CI: failed when any check but the review failed."""
    others = [conclusion for name, conclusion in runs.items() if name != review]
    return FAILURE if FAILURE in others else SUCCESS


def blame(name: str, commits: list[dict], deciding: list[dict[str, dict]]) -> tuple:
    """The PR that merged the oldest commit of `name`'s red streak, and the issues it closed: the
    streak runs back, over commits with no run or a refused one, to a green run. With no green
    run in `commits`, the streak may be older, so there is no PR to blame. Nor is there when an
    unchecked commit sits between the oldest red one and the green: either could have broken it."""
    streak = []  # the red commits and their places, newest first; the newest counted run is red
    for i, commit in enumerate(commits):
        run = deciding[i].get(name)
        if run is None or not run["steps"]["totalCount"]:
            continue
        if run["conclusion"] in GREEN:
            place, oldest = streak[-1]
            prs = oldest["associatedPullRequests"]["nodes"]
            # Any commit between the oldest red one and this green one went unchecked.
            if i > place + 1 or not prs:
                return None, ()
            closes = prs[0]["closingIssuesReferences"]["nodes"]
            return prs[0]["number"], tuple(issue["number"] for issue in closes)
        streak.append((i, commit))
    return None, ()

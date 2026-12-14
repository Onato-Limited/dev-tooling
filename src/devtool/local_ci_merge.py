"""local-ci's merge of a PR whose checks it ran: whether it can, and doing it."""

import contextlib
from collections.abc import Callable
from dataclasses import replace

from devtool import main_audit, merge_when_green
from devtool.local_ci import PASS, retro_required
from devtool.local_ci_audit import audit_merge
from devtool.local_ci_forge import Forge, PullRequest
from devtool.merge_decision import (
    FAILURE,
    SUCCESS,
    UpdateBranch,
    Wait,
    merge_blockers,
    merge_decision,
)
from devtool.merge_when_green import GitHubError
from devtool.review_threads import QueryError

WAIT_STEP, WAIT_STEPS = 5, 12  # GitHub makes an update's merge commit in a few seconds


def merge_green(
    pr: PullRequest, results: list[tuple[str, str]], forge: Forge, base: str
) -> int | UpdateBranch:
    """Merges the PR as merge-when-green would, with the local results in place of the check
    runs, which hold failures for the jobs that couldn't start."""
    seen = forge.merge_view(pr.repo, pr.number)
    if seen.head_sha != pr.head:
        print(
            f"PR #{pr.number} is at {seen.head_sha[:7]} now, not {pr.head[:7]}, where the checks "
            "ran. Run local-ci again on the new head."
        )
        return 1
    local = {name: SUCCESS if result == PASS else FAILURE for name, result in results}
    required = [name for name, _ in results]
    decision = merge_decision(
        replace(seen, checks=seen.checks | local), required, retro_required(base)
    )
    if isinstance(decision, Wait):
        print(f"PR #{pr.number} waits: {decision.reason}")
        return 1
    if isinstance(decision, UpdateBranch):
        forge.update_branch(pr.repo, pr.number, decision.sha)
        return decision
    merged_as = forge.merge(pr.repo, pr.number, decision.title, decision.body, decision.sha)
    print(f"PR #{pr.number} merged: {decision.title}")
    try:
        return audit_merge(pr, local, forge, merged_as)
    except (GitHubError, QueryError) as error:
        print(
            f"PR #{pr.number} merged as {merged_as}, but its audit couldn't be recorded: {error}\n"
            "  The app's token needs read and write access to Contents (the commit comment) and "
            f"Issues (the alarm) here. Until that commit has the app's `{main_audit.LOCAL_AUDIT}` "
            "comment, the Ralph loop won't start: audit it by hand, then post that comment as "
            "the app."
        )
        return 1


def mergeable(pr: PullRequest, forge: Forge, base: str) -> bool:
    """Whether nothing but its checks keeps the PR from merging, so a run doesn't spend its
    checks on a PR that would wait. Each thing that does is listed."""
    try:
        blockers = merge_blockers(forge.merge_view(pr.repo, pr.number), retro_required(base))
    except (GitHubError, QueryError) as error:
        print(
            f"Can't read PR #{pr.number}'s merge state, so no check is run: {error}\n"
            "The `gh` login running local-ci needs to read the PR. Run it again once it can."
        )
        return False
    if blockers:
        print(f"PR #{pr.number} can't merge, so no check is run:")
        print("".join(f"- {blocker}\n" for blocker in blockers), end="")
        print(
            f"Fix each, then run local-ci --merge again. `devtool local-ci {pr.number}` without "
            "--merge runs the checks, and its review-threads log names each blocking thread."
        )
    return not blockers


def merge_step(
    pr: PullRequest, results: list[tuple[str, str]], forge: Forge, base: str
) -> int | UpdateBranch:
    try:
        return merge_green(pr, results, forge, base)
    except (GitHubError, QueryError) as error:
        print(
            f"PR #{pr.number}'s checks ran and their results are posted, but GitHub refused the "
            f"merge: {error}\n{merge_when_green.REFUSED_FIX}\nRun local-ci --merge again."
        )
        return 1


def moved_head(pr: PullRequest, forge: Forge, sleep: Callable[[float], None]) -> str | None:
    """The PR's head once GitHub has moved it off the one the checks ran on, if it does in time."""
    for _ in range(WAIT_STEPS):
        sleep(WAIT_STEP)
        with contextlib.suppress(GitHubError, QueryError):
            if (head := forge.merge_view(pr.repo, pr.number).head_sha) != pr.head:
                return head
    return None

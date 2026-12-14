"""local-ci's audit of a merge it made, standing for main-audit when Actions can't run."""

import platform
from importlib.metadata import version

from devtool import main_audit
from devtool.local_ci_forge import LOCAL_CI, Forge, PullRequest


def audit_merge(
    pr: PullRequest,
    local: dict[str, str],
    forge: Forge,
    sha: str,
    found_by: str = "",
    earlier: str | None = None,
) -> int:
    """Audits the merge as main-audit would, which can't run when Actions can't. `earlier` is
    the commit before `sha` when the same PR's commits put it there. A clean audit is posted on
    the commit, where the Ralph loop reads it; a violation raises the alarm."""
    merged = main_audit.MergedPR(pr.number, sha, local)
    before = [main_audit.Commit(earlier, 1, merged)] if earlier else []
    commits = [*before, main_audit.Commit(sha, forge.parents(pr.repo, sha), merged)]
    violations = main_audit.commit_violations(commits, list(local))  # a merge forces no push
    if violations:
        alarm = main_audit.report(
            violations, f"{found_by or f'{LOCAL_CI} --merge'} of PR #{pr.number}"
        )
        print(f"PR #{pr.number}: the audit run locally found:\n{alarm}")
        forge.raise_alarm(pr.repo, alarm)
        return 1
    machine = f"{platform.system()} {platform.machine()}"
    forge.commit_comment(
        pr.repo,
        sha,
        f"{main_audit.LOCAL_AUDIT}\n\nPR #{pr.number} merged as {sha} by squash, at "
        f"{pr.head}, with every required check green when run locally: {', '.join(local)}."
        f"\n\nOn {machine}, with devtool {version(__package__)}. It stands for main-audit, which "
        "couldn't run.\n",
    )
    return 0

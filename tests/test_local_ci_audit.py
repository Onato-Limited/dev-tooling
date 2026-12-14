from devtool.local_ci_audit import audit_merge
from devtool.local_ci_forge import PullRequest

PR = PullRequest(7, "o/r", "5ca1ab1e", "main", "someone", "feat: a change", "Closes #3")
SHA = "c0ffee00"


class AuditForge:
    """GitHub as the audit uses it: a commit's parents, and where the audit and alarm go."""

    def __init__(self, parents=1):
        self.merge_parents = parents
        self.commit_comments, self.alarms = [], []

    def parents(self, repository, sha):
        return self.merge_parents

    def commit_comment(self, repository, sha, body):
        self.commit_comments.append((repository, sha, body))

    def raise_alarm(self, repository, alarm):
        self.alarms.append((repository, alarm))


def test_a_merge_whose_checks_all_passed_posts_the_audit_on_its_commit():
    forge = AuditForge()

    assert audit_merge(PR, {"build": "SUCCESS", "lint": "SUCCESS"}, forge, SHA) == 0

    [(repository, sha, body)] = forge.commit_comments
    assert (repository, sha, forge.alarms) == ("o/r", SHA, [])
    assert body.startswith(
        f"## Audit run locally\n\nPR #7 merged as {SHA} by squash, at 5ca1ab1e, with every "
        "required check green when run locally: build, lint.\n\nOn "
    )


def test_a_merge_with_a_failed_check_names_it_and_posts_no_audit(capsys):
    forge = AuditForge()

    assert audit_merge(PR, {"build": "SUCCESS", "lint": "FAILURE"}, forge, SHA) == 1

    alarm = (
        f"- **PRs merge only with every required check green** ({SHA}): #7 merged with lint "
        "(failure). Fix what those checks found in a new PR, and wait for green before merging."
        "\n\nRun: devtool local-ci --merge of PR #7\n"
    )
    assert (forge.alarms, forge.commit_comments) == ([("o/r", alarm)], [])
    assert capsys.readouterr().out == f"PR #7: the audit run locally found:\n{alarm}\n"

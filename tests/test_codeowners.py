import io
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from devtool.codeowners import main, owners_of, rules, run_claude


def run(tmp_path, changed, codeowners, *reviews, author="onato-agent[bot]"):
    owners = tmp_path / "CODEOWNERS"
    if codeowners is not None:
        owners.write_text(codeowners)
    given = tmp_path / "reviews.json"
    given.write_text(json.dumps([{"user": {"login": who}, "state": st} for who, st in reviews]))
    argv = ["--codeowners", str(owners), "--reviews", str(given), "--author", author]
    return main(argv, stdin=io.StringIO(changed))


def test_an_owned_file_without_an_owners_approval_fails_listing_it_and_its_owners(tmp_path, capsys):
    code = run(tmp_path, "db/m.sql\nsrc/a.py\n", "# schema\n/db/ @onato @alice\n")

    assert code == 1
    assert capsys.readouterr().out == (
        "Owned files without an approving review from one of their owners:\n"
        "  db/m.sql  (@onato, @alice)\n"
        "Ask one of each file's owners to approve the PR.\n"
    )


def test_it_passes_once_any_one_of_a_files_owners_approves(tmp_path, capsys):
    code = run(tmp_path, "db/m.sql\n", "/db/ @onato @alice\n", ("Alice", "APPROVED"))

    assert code == 0
    assert capsys.readouterr().out == (
        "Owned files, each approved by one of its owners:\n  db/m.sql  (@onato, @alice)\n"
    )


def test_the_last_matching_line_wins_and_a_line_with_no_owners_leaves_files_unowned(
    tmp_path, capsys
):
    owners = "* @onato\n/docs/\n/docs/security/ @alice\n"

    assert run(tmp_path, "docs/a.md\n", owners) == 0
    assert capsys.readouterr().out == "No owned files changed.\n"
    assert run(tmp_path, "docs/security/b.md\nREADME.md\n", owners) == 1
    out = capsys.readouterr().out
    assert "  docs/security/b.md  (@alice)\n" in out and "  README.md  (@onato)\n" in out


def test_a_moved_or_deleted_owned_file_counts(tmp_path, capsys):
    repo = tmp_path / "repo"
    (repo / "db").mkdir(parents=True)
    (repo / "db" / "moved.sql").write_text("select 1;\n")
    (repo / "db" / "gone.sql").write_text("select 2;\n")
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]
    for args in (
        ["init", "-q", "-b", "main"],
        ["add", "-A"],
        ["commit", "-q", "-m", "base"],
        ["mv", "db/moved.sql", "moved.sql"],
        ["rm", "-q", "db/gone.sql"],
        ["commit", "-q", "-m", "pr"],
    ):
        subprocess.run([*git, *args], cwd=repo, check=True, capture_output=True)
    changed = subprocess.run(
        ["git", "diff", "--name-only", "--no-renames", "HEAD~1...HEAD"],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout

    assert run(tmp_path, changed, "/db/ @onato\n") == 1
    out = capsys.readouterr().out
    assert "  db/moved.sql  (@onato)\n" in out and "  db/gone.sql  (@onato)\n" in out


def test_a_team_or_email_owner_is_named_as_one_this_check_cant_verify(tmp_path, capsys):
    owners = "/db/ @org/dba\n/ops/ ops@example.com\n"

    code = run(tmp_path, "db/m.sql\nops/run.sh\n", owners, ("onato", "APPROVED"))

    assert code == 1
    assert capsys.readouterr().out == (
        "Owned files without an approving review from one of their owners:\n"
        "  db/m.sql  (@org/dba)\n"
        "  ops/run.sh  (ops@example.com)\n"
        "Ask one of each file's owners to approve the PR.\n"
        "This check can't tell who is in a team or behind an email: @org/dba, ops@example.com. "
        'Name people instead, or protect the branch with "Require review from Code Owners".\n'
    )


def test_the_author_cannot_be_the_owner_who_approves(tmp_path, capsys):
    code = run(tmp_path, "db/m.sql\n", "/db/ @onato\n", ("onato", "APPROVED"), author="onato")

    assert code == 1
    assert capsys.readouterr().out.endswith(
        "GitHub doesn't let onato approve their own PR, so another owner approves it, or an "
        "admin merges it.\n"
    )


def test_with_no_codeowners_file_it_passes(tmp_path, capsys):
    code = run(tmp_path, "db/m.sql\n", None)

    assert code == 0
    assert capsys.readouterr().out == "No CODEOWNERS file on the base branch.\n"


def test_pr_policy_reads_codeowners_from_the_base_branch_and_passes_it_with_the_reviews():
    workflow = yaml.safe_load(Path(".github/workflows/pr-policy.yml").read_text())
    job = workflow["jobs"]["codeowners"]
    steps = {s.get("name"): s for s in job["steps"]}
    read = steps["Read CODEOWNERS from the base branch"]
    check = steps["Check code owners' approvals"]
    command = " ".join(check["run"].split())

    assert 'git show "origin/$BASE_REF:$path"' in read["run"]
    assert all(p in read["run"] for p in (".github/CODEOWNERS", "CODEOWNERS", "docs/CODEOWNERS"))
    assert (
        'gh api --paginate "repos/$REPO/pulls/$PR/reviews"' in steps["Read the PR's reviews"]["run"]
    )
    assert (
        'git --attr-source="origin/$BASE_REF" -c core.quotePath=false diff -z --name-only '
        '--no-renames "origin/$BASE_REF...HEAD"' in command
    )
    assert '--codeowners "$RUNNER_TEMP/CODEOWNERS"' in command
    assert '--reviews "$RUNNER_TEMP/reviews.json"' in command
    assert '--author "$AUTHOR"' in command
    assert check["env"]["AUTHOR"] == "${{ github.event.pull_request.user.login }}"
    assert job["permissions"] == {"contents": "read", "pull-requests": "read"}


def test_review_paths_is_gone_from_the_workflow():
    workflow = yaml.safe_load(Path(".github/workflows/pr-policy.yml").read_text())

    assert "review-paths" not in workflow["jobs"]
    assert "review-paths" not in workflow[True]["workflow_call"]["inputs"]


def test_a_review_from_a_deleted_account_is_read_without_counting(tmp_path):
    owners = tmp_path / "CODEOWNERS"
    owners.write_text("/db/ @onato\n")
    given = tmp_path / "reviews.json"
    given.write_text(json.dumps([{"user": None, "state": "APPROVED"}]))

    code = main(
        ["--codeowners", str(owners), "--reviews", str(given)], stdin=io.StringIO("db/m.sql\n")
    )

    assert code == 1


@pytest.mark.parametrize(
    ("codeowners", "path", "owners"),
    [
        ("/db @a\n", "db/m.sql", ["@a"]),
        ("src/db @a\n", "src/db/m.sql", ["@a"]),
        ("src/db @a\n", "lib/src/db/m.sql", []),
        ("/apps/ @a\n/apps/github @b\n", "apps/github/x.py", ["@b"]),
        ("/apps/ @a\n/apps/github\n", "apps/github/x.py", []),
        ("/apps/ @a\n/apps/github\n", "apps/web/x.py", ["@a"]),
        ("**/logs @a\n", "build/logs/x.txt", ["@a"]),
        ("logs @a\n", "build/logs/x.txt", ["@a"]),
        ("docs/* @a\n", "docs/b.md", ["@a"]),
        ("docs/* @a\n", "docs/sub/b.md", []),
        ("/packages/app-* @a\n", "packages/app-web/x.py", ["@a"]),
        ("/packages/app-* @a\n", "packages/app-web", ["@a"]),
        ("*.d @a\n", "conf.d/x.conf", ["@a"]),
        ("/docs/ @a\ndocs/* @b\n", "docs/sub/b.md", ["@a"]),
        ("*.js @a\n", "src/deep/x.js", ["@a"]),
        ("*.js @a\n", "src/x.jsx", []),
        ("/build/logs/ @a\n", "build/logs/x/y.log", ["@a"]),
        ("/build/logs/ @a\n", "src/build/logs/y.log", []),
        ("apps/**/test @a\n", "apps/web/unit/test/x.py", ["@a"]),
        ("apps/**/test @a\n", "apps/test/x.py", ["@a"]),
        ("docs/**/*.md @a\n", "docs/a.md", ["@a"]),
        ("/src/**/migrations/ @a\n", "src/migrations/001.sql", ["@a"]),
        ("/my\\ docs/ @a\n", "my docs/x.md", ["@a"]),
        ("* @a\n", "deep/er/x.py", ["@a"]),
    ],
)
def test_patterns_match_as_github_reads_codeowners(codeowners, path, owners):
    assert owners_of(path, rules(codeowners)) == owners


GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@t"]


def repo_with(tmp_path, monkeypatch, base, head):
    """A repo whose `main` has the base files and whose HEAD changes them to the head files."""
    repo = tmp_path / "repo"
    repo.mkdir()
    monkeypatch.chdir(repo)

    def write(files):
        for path, text in files.items():
            (repo / path).parent.mkdir(parents=True, exist_ok=True)
            (repo / path).write_text(text)

    write(base)
    for args in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "base"]):
        subprocess.run([*GIT, *args], check=True, capture_output=True)
    subprocess.run([*GIT, "switch", "-q", "-c", "pr"], check=True, capture_output=True)
    write(head)
    for args in (["add", "-A"], ["commit", "-q", "-m", "pr"]):
        subprocess.run([*GIT, *args], check=True, capture_output=True)
    return repo


class Assessor:
    def __init__(self, verdict="low-risk", reason="It adds a lint step.", failures=0):
        self.verdict, self.reason, self.failures = verdict, reason, failures
        self.prompts = []
        self.argvs = []

    def __call__(self, argv, prompt, timeout):
        self.argvs.append(argv)
        self.prompts.append(prompt)
        if len(self.argvs) <= self.failures:
            return subprocess.CompletedProcess(argv, 1, "", "overloaded")
        answer = {"verdict": self.verdict, "reason": self.reason}
        return subprocess.CompletedProcess(argv, 0, json.dumps({"structured_output": answer}), "")


CI = ".github/workflows/ci.yml"
OWNERS = "/.github/ @onato\n/db/ @onato\n"
TIER = "# the assessor may judge these\n/.github/workflows/\n"


def gated(
    tmp_path,
    monkeypatch,
    changed,
    *reviews,
    base=None,
    head=None,
    assessor=None,
    extra=(),
    owned=OWNERS,
):
    base = {CI: "jobs: {}\n", ".github/owner-gate": TIER, **(base or {})}
    repo_with(tmp_path, monkeypatch, base, head or {CI: "jobs: {lint: {}}\n"})
    claude = assessor or Assessor()
    monkeypatch.setattr("devtool.codeowners.run_claude", claude)
    owners = tmp_path / "CODEOWNERS"
    owners.write_text(owned)
    given = tmp_path / "reviews.json"
    given.write_text(json.dumps([{"user": {"login": w}, "state": s} for w, s in reviews]))
    argv = ["--codeowners", str(owners), "--reviews", str(given), "--author", "onato-agent[bot]"]
    code = main([*argv, "--base", "main", *extra], stdin=io.StringIO(changed))
    return code, claude


def test_an_assessable_change_the_assessor_finds_low_risk_passes_with_its_reason(
    tmp_path, monkeypatch, capsys
):
    code, claude = gated(tmp_path, monkeypatch, f"{CI}\n")

    assert code == 0
    assert capsys.readouterr().out == (
        "Owned files the assessor may judge, changed without an owner's approval:\n"
        f"  {CI}  (@onato)\n"
        "The assessor found nothing that weakens a check: It adds a lint step.\n"
    )
    assert len(claude.prompts) == 1


def test_the_assessor_reads_only_the_owned_files_diff(tmp_path, monkeypatch):
    head = {CI: "jobs: {lint: {}}\n", "src/app.py": "print('unowned')\n"}

    _, claude = gated(tmp_path, monkeypatch, f"{CI}\nsrc/app.py\n", head=head)

    assert "+jobs: {lint: {}}" in claude.prompts[0]
    assert "unowned" not in claude.prompts[0]


def test_the_model_and_then_the_fallback_reach_the_assessor(tmp_path, monkeypatch):
    extra = ["--model", "big", "--fallback-model", "small"]

    _, claude = gated(tmp_path, monkeypatch, f"{CI}\n", assessor=Assessor(failures=1), extra=extra)

    assert [argv[argv.index("--model") + 1] for argv in claude.argvs] == ["big", "small"]


def test_a_needs_owner_verdict_fails_naming_the_files_and_the_reason(tmp_path, monkeypatch, capsys):
    assessor = Assessor("needs-owner", "It adds continue-on-error to the test job.")

    code, _ = gated(tmp_path, monkeypatch, f"{CI}\n", assessor=assessor)

    assert code == 1
    assert capsys.readouterr().out == (
        "Owned files without an approving review from one of their owners:\n"
        f"  {CI}  (@onato)\n"
        "The assessor says an owner must approve: It adds continue-on-error to the test job.\n"
        "Ask one of each file's owners to approve the PR.\n"
    )


def test_an_owner_only_file_fails_without_starting_the_assessor(tmp_path, monkeypatch, capsys):
    head = {CI: "jobs: {lint: {}}\n", "db/m.sql": "select 1;\n"}

    code, claude = gated(tmp_path, monkeypatch, f"{CI}\ndb/m.sql\n", head=head)

    assert code == 1
    assert claude.prompts == []
    assert capsys.readouterr().out == (
        "Owned files without an approving review from one of their owners:\n"
        f"  {CI}  (@onato)\n"
        "  db/m.sql  (@onato)\n"
        "Owner-only files changed, so the assessor didn't run: db/m.sql\n"
        "Ask one of each file's owners to approve the PR.\n"
    )


def test_a_workflow_that_calls_the_policy_workflow_is_owner_only_though_the_tier_lists_it(
    tmp_path, monkeypatch, capsys
):
    pr = ".github/workflows/pr.yml"
    head = {pr: "jobs:\n  policy:\n    uses: o/r/.github/workflows/pr-policy.yml@v2\n"}

    code, claude = gated(tmp_path, monkeypatch, f"{pr}\n", head=head)

    assert code == 1
    assert claude.prompts == []
    assert capsys.readouterr().out == (
        "Owned files without an approving review from one of their owners:\n"
        f"  {pr}  (@onato)\n"
        f"Owner-only files changed, so the assessor didn't run: {pr}\n"
        "Ask one of each file's owners to approve the PR.\n"
    )


def test_a_workflow_that_called_the_policy_workflow_on_the_base_stays_owner_only(
    tmp_path, monkeypatch
):
    pr = ".github/workflows/pr.yml"
    base = {pr: "    uses: o/r/.github/workflows/claude-review.yml@v2\n"}

    code, claude = gated(tmp_path, monkeypatch, f"{pr}\n", base=base, head={pr: "jobs: {}\n"})

    assert code == 1
    assert claude.prompts == []


def test_the_tier_file_comes_from_the_base_not_the_head(tmp_path, monkeypatch):
    head = {CI: "jobs: {lint: {}}\n", ".github/owner-gate": "/.github/\n/db/\n", "db/m.sql": "x\n"}

    code, claude = gated(tmp_path, monkeypatch, f"{CI}\ndb/m.sql\n", head=head)

    assert code == 1
    assert claude.prompts == []


def test_without_a_tier_file_on_the_base_no_assessor_runs(tmp_path, monkeypatch, capsys):
    repo_with(tmp_path, monkeypatch, {CI: "jobs: {}\n"}, {CI: "jobs: {lint: {}}\n"})
    claude = Assessor()
    monkeypatch.setattr("devtool.codeowners.run_claude", claude)
    owners = tmp_path / "CODEOWNERS"
    owners.write_text(OWNERS)
    given = tmp_path / "reviews.json"
    given.write_text("[]")
    argv = ["--codeowners", str(owners), "--reviews", str(given), "--base", "main"]

    assert main(argv, stdin=io.StringIO(f"{CI}\n")) == 1
    assert claude.prompts == []
    assert capsys.readouterr().out == (
        "Owned files without an approving review from one of their owners:\n"
        f"  {CI}  (@onato)\n"
        "Ask one of each file's owners to approve the PR.\n"
    )


def test_an_owners_approval_passes_without_starting_the_assessor(tmp_path, monkeypatch):
    code, claude = gated(tmp_path, monkeypatch, f"{CI}\n", ("onato", "APPROVED"))

    assert code == 0
    assert claude.prompts == []


def test_the_assessor_gets_its_prompt_on_stdin():
    done = run_claude(["cat"], "the prompt", 5)

    assert (done.returncode, done.stdout) == (0, "the prompt")


def test_without_model_flags_the_assessor_runs_on_the_base_review_model(tmp_path, monkeypatch):
    base = {".github/review-model": "model=big\nfallback-model=small\n"}

    _, claude = gated(tmp_path, monkeypatch, f"{CI}\n", base=base)

    assert claude.argvs[0][claude.argvs[0].index("--model") + 1] == "big"


def test_without_model_flags_the_assessor_falls_back_to_the_base_fallback_model(
    tmp_path, monkeypatch
):
    base = {".github/review-model": "model=big\nfallback-model=small\n"}

    _, claude = gated(tmp_path, monkeypatch, f"{CI}\n", base=base, assessor=Assessor(failures=1))

    assert claude.argvs[1][claude.argvs[1].index("--model") + 1] == "small"


def test_an_unreadable_review_model_file_needs_the_owner_and_names_the_line(
    tmp_path, monkeypatch, capsys
):
    base = {".github/review-model": "modle=big\n"}

    code, claude = gated(tmp_path, monkeypatch, f"{CI}\n", base=base)

    assert code == 1
    assert claude.prompts == []
    assert "has an unknown key, modle, on line 1" in capsys.readouterr().out


def test_the_assessor_starts_in_an_empty_directory_not_the_prs_checkout(tmp_path, monkeypatch):
    (tmp_path / ".claude").mkdir()
    (tmp_path / ".claude" / "settings.local.json").write_text("{}")
    monkeypatch.chdir(tmp_path)

    done = run_claude(["sh", "-c", "pwd; ls -A"], "", 5)

    where, *listed = done.stdout.splitlines()
    assert Path(where).resolve() != tmp_path.resolve()
    assert listed == []


def test_a_file_the_base_review_md_includes_is_owner_only_and_the_heads_includes_dont_count(
    tmp_path, monkeypatch, capsys
):
    rules = ".github/workflows/rules.md"
    base = {"REVIEW.md": f"@{rules}\n", rules: "Rule 1.\n"}
    head = {rules: "Rule 2.\n", "REVIEW.md": f"@{rules}\n@{CI}\n"}

    code, claude = gated(tmp_path, monkeypatch, f"{rules}\n", base=base, head=head)

    assert code == 1
    assert claude.prompts == []
    assert capsys.readouterr().out == (
        "Owned files without an approving review from one of their owners:\n"
        f"  {rules}  (@onato)\n"
        f"Owner-only files changed, so the assessor didn't run: {rules}\n"
        "Ask one of each file's owners to approve the PR.\n"
    )

    (tmp_path / "2").mkdir()
    code, claude = gated(tmp_path / "2", monkeypatch, f"{CI}\n", base=base, head=head)

    assert code == 0
    assert len(claude.prompts) == 1


def test_the_outcome_goes_to_the_step_summary_too(tmp_path, monkeypatch, capsys):
    summary = tmp_path / "summary.md"
    summary.write_text("earlier step\n")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))

    code, _ = gated(tmp_path, monkeypatch, f"{CI}\n")

    out = capsys.readouterr().out
    assert code == 0
    assert out.endswith("The assessor found nothing that weakens a check: It adds a lint step.\n")
    assert summary.read_text() == "earlier step\n```\n" + out + "```\n"


def gate_at_main(tmp_path, monkeypatch, head):
    """The PR's commit is `pr`, but the checkout is back on main, as a base-only run has it."""
    repo_with(tmp_path, monkeypatch, {CI: "jobs: {}\n", ".github/owner-gate": TIER}, head)
    subprocess.run([*GIT, "switch", "-q", "main"], check=True, capture_output=True)
    claude = Assessor()
    monkeypatch.setattr("devtool.codeowners.run_claude", claude)
    owners = tmp_path / "CODEOWNERS"
    owners.write_text(OWNERS)
    given = tmp_path / "reviews.json"
    given.write_text("[]")
    argv = ["--codeowners", str(owners), "--reviews", str(given), "--base", "main"]
    return [*argv, "--head", "pr"], claude


def test_with_head_given_the_prs_workflows_come_from_that_commit_not_the_checkout(
    tmp_path, monkeypatch, capsys
):
    pr = ".github/workflows/pr.yml"
    head = {pr: "jobs:\n  policy:\n    uses: o/r/.github/workflows/pr-policy.yml@v2\n"}
    argv, claude = gate_at_main(tmp_path, monkeypatch, head)

    code = main(argv, stdin=io.StringIO(f"{pr}\n"))

    assert code == 1
    assert claude.prompts == []
    assert capsys.readouterr().out == (
        "Owned files without an approving review from one of their owners:\n"
        f"  {pr}  (@onato)\n"
        f"Owner-only files changed, so the assessor didn't run: {pr}\n"
        "Ask one of each file's owners to approve the PR.\n"
    )


def test_with_head_given_the_assessor_reads_the_diff_up_to_that_commit(tmp_path, monkeypatch):
    argv, claude = gate_at_main(tmp_path, monkeypatch, {CI: "x: 1\n"})

    assert main(argv, stdin=io.StringIO(f"{CI}\n")) == 0
    assert "+x: 1" in claude.prompts[0]


def test_a_workflow_that_calls_the_owner_gate_workflow_is_owner_only(tmp_path, monkeypatch):
    gate = ".github/workflows/owner-gate.yml"
    head = {gate: "jobs:\n  gate:\n    uses: o/r/.github/workflows/owner-gate.yml@v2\n"}

    code, claude = gated(tmp_path, monkeypatch, f"{gate}\n", head=head)

    assert code == 1
    assert claude.prompts == []


def test_with_a_verdict_file_a_pass_and_a_fail_are_written_there_and_both_exit_0(
    tmp_path, monkeypatch, capsys
):
    passed = tmp_path / "passed.json"
    failed = tmp_path / "failed.json"
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()

    first, _ = gated(tmp_path / "a", monkeypatch, f"{CI}\n", extra=["--verdict", str(passed)])
    said = capsys.readouterr().out
    no = Assessor("needs-owner", "It drops the lint job.")
    second, _ = gated(
        tmp_path / "b", monkeypatch, f"{CI}\n", assessor=no, extra=["--verdict", str(failed)]
    )

    assert (first, second) == (0, 0)
    assert json.loads(passed.read_text()) == {"conclusion": "success", "summary": said}
    written = json.loads(failed.read_text())
    assert written["conclusion"] == "failure"
    assert written["summary"] == (
        "Owned files without an approving review from one of their owners:\n"
        f"  {CI}  (@onato)\n"
        "The assessor says an owner must approve: It drops the lint job.\n"
        "Ask one of each file's owners to approve the PR.\n"
    )


def test_every_owner_only_file_is_named(tmp_path, monkeypatch, capsys):
    pr, gate = ".github/workflows/pr.yml", ".github/owner-gate"
    head = {pr: "    uses: o/r/.github/workflows/pr-policy.yml@v2\n", gate: TIER + "/db/\n"}

    gated(tmp_path, monkeypatch, f"{gate}\n{pr}\n", head=head)

    assert capsys.readouterr().out == (
        "Owned files without an approving review from one of their owners:\n"
        f"  {gate}  (@onato)\n"
        f"  {pr}  (@onato)\n"
        f"Owner-only files changed, so the assessor didn't run: {gate}, {pr}\n"
        "Ask one of each file's owners to approve the PR.\n"
    )


def test_only_workflow_files_can_make_a_file_owner_only(tmp_path, monkeypatch):
    doc = "docs/ci.md"
    tier = TIER + "/docs/\n"
    base = {".github/owner-gate": tier, doc: "old\n"}
    head = {doc: "    uses: o/r/.github/workflows/pr-policy.yml@v2\n"}
    owned = OWNERS + "/docs/ @onato\n"

    code, claude = gated(tmp_path, monkeypatch, f"{doc}\n", base=base, head=head, owned=owned)

    assert (code, len(claude.prompts)) == (0, 1)


def test_the_diff_reads_attributes_from_the_base_so_a_pr_cant_hide_its_lines(tmp_path, monkeypatch):
    head = {CI: "x: 1\n", ".gitattributes": "*.yml binary\n"}

    _, claude = gated(tmp_path, monkeypatch, f"{CI}\n", head=head)

    assert "+x: 1" in claude.prompts[0]


def test_the_diff_names_a_file_as_it_is_spelt(tmp_path, monkeypatch):
    cafe = ".github/workflows/café.yml"

    _, claude = gated(tmp_path, monkeypatch, f"{cafe}\n", head={cafe: "x: 1\n"})

    assert f"b/{cafe}" in claude.prompts[0]


def test_each_approved_owned_file_is_listed_on_its_own_line(tmp_path, monkeypatch, capsys):
    other = ".github/workflows/other.yml"
    head = {CI: "x: 1\n", other: "y: 2\n"}

    gated(tmp_path, monkeypatch, f"{CI}\n{other}\n", ("onato", "APPROVED"), head=head)

    assert capsys.readouterr().out == (
        f"Owned files, each approved by one of its owners:\n  {CI}  (@onato)\n  {other}  (@onato)\n"
    )

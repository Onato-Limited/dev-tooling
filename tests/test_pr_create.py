import io
import json
import subprocess
import urllib.error

import pytest

from devtool import pr_create

CONFIG = "app_id=12\ninstallation_id=34\napp_slug=the-app\n"
KEY = "-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n"


class FakeRun:
    """`security`, `openssl` and `gh` as `devtool pr create` runs them; each call is kept."""

    def __init__(self, key=KEY, gh_exit=0, openssl_says=None):
        self.key, self.gh_exit, self.openssl_says = key, gh_exit, openssl_says
        self.calls = []

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        if args[0] == "security":
            if self.key is None:
                return subprocess.CompletedProcess(args, 44, "", "not found")
            return subprocess.CompletedProcess(args, 0, self.key.encode().hex() + "\n", "")
        if args[0] == "openssl":
            if self.openssl_says:
                raise subprocess.CalledProcessError(1, args, b"", self.openssl_says.encode())
            return subprocess.CompletedProcess(args, 0, b"signature", b"")
        assert args[:3] == ["gh", "pr", "create"]
        return subprocess.CompletedProcess(args, self.gh_exit)


class FakeGitHub:
    """GitHub's token endpoint: hands out `ghs_app`, or fails with `error`."""

    def __init__(self, error=None):
        self.error = error
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        if self.error:
            raise self.error
        return io.BytesIO(json.dumps({"token": "ghs_app"}).encode())


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".ralph").mkdir()
    (tmp_path / ".ralph" / "config").write_text(CONFIG)
    return tmp_path


def create(repo, argv, run, github=None, environ=None):
    return pr_create.main(
        ["create", *argv],
        run=run,
        urlopen=github or FakeGitHub(),
        environ=environ if environ is not None else {"PATH": "/bin"},
        root=repo,
    )


def test_gh_pr_create_runs_with_the_apps_token_and_the_arguments_given(repo):
    run, github = FakeRun(), FakeGitHub()

    assert create(repo, ["--title", "feat: x", "--body-file", "b.md"], run, github) == 0

    gh = [call for call in run.calls if call[0][0] == "gh"]
    assert [args for args, _ in gh] == [
        ["gh", "pr", "create", "--title", "feat: x", "--body-file", "b.md"]
    ]
    assert gh[0][1]["env"] == {"PATH": "/bin", "GH_TOKEN": "ghs_app"}
    assert github.requests[0].full_url == (
        "https://api.github.com/app/installations/34/access_tokens"
    )


def test_the_token_reaches_only_the_gh_call(repo):
    run, environ = FakeRun(), {"PATH": "/bin", "GH_TOKEN": "the owner's"}

    create(repo, ["--fill"], run, environ=environ)

    assert environ == {"PATH": "/bin", "GH_TOKEN": "the owner's"}
    with_token = [args[0] for args, kwargs in run.calls if "ghs_app" in str(kwargs)]
    assert with_token == ["gh"]


def test_with_no_environment_given_gh_inherits_the_real_one_and_the_apps_token(repo, monkeypatch):
    monkeypatch.setenv("DEVTOOL_TEST_INHERITED", "yes")
    run = FakeRun()

    pr_create.main(["create", "--fill"], run=run, urlopen=FakeGitHub(), root=repo)

    env = next(kwargs["env"] for args, kwargs in run.calls if args[0] == "gh")
    assert env["DEVTOOL_TEST_INHERITED"] == "yes"
    assert env["GH_TOKEN"] == "ghs_app"


def test_gh_failing_fails_the_command(repo):
    assert create(repo, ["--fill"], FakeRun(gh_exit=1)) == 1


def test_a_missing_keychain_key_says_how_to_add_it_and_opens_nothing(repo, capsys):
    run = FakeRun(key=None)

    assert create(repo, ["--fill"], run) == 1

    assert capsys.readouterr().out.startswith(
        "devtool pr create can't start: no private key for the the-app GitHub App in the login "
        "keychain (service the-app, account private-key). Add it with: security "
        "add-generic-password -s the-app -a private-key -w"
    )
    assert [args[0] for args, _ in run.calls] == ["security"]


def test_a_token_github_refuses_says_what_to_check_and_opens_nothing(repo, capsys):
    refused = urllib.error.HTTPError("u", 401, "Unauthorized", {}, None)
    run = FakeRun()

    assert create(repo, ["--fill"], run, github=FakeGitHub(error=refused)) == 1

    assert capsys.readouterr().out.startswith(
        "devtool pr create can't get a GitHub token: POST /app/installations/34/access_tokens: "
        "HTTP 401 Unauthorized."
    )
    assert "gh" not in [args[0] for args, _ in run.calls]


def test_a_config_without_the_apps_keys_names_them(repo, capsys):
    (repo / ".ralph" / "config").write_text("app_id=12\n")

    assert create(repo, ["--fill"], FakeRun()) == 1

    assert capsys.readouterr().out == (
        f"devtool pr create can't start: {repo}/.ralph/config is missing installation_id, "
        "app_slug. Add each as a name=value line.\n"
    )


def test_the_apps_keys_are_read_through_config_local(repo):
    (repo / ".ralph" / "config").write_text("app_id=12\ninstallation_id=34\n")
    (repo / ".ralph" / "config.local").write_text("app_slug=local-app\n")

    assert pr_create.app_settings(repo / ".ralph" / "config")["app_slug"] == "local-app"


def test_a_repo_without_ralph_config_says_what_to_add(tmp_path, capsys):
    assert create(tmp_path, ["--fill"], FakeRun()) == 1

    assert capsys.readouterr().out == (
        f"devtool pr create can't start: {tmp_path}/.ralph/config is missing. Add it with the "
        "project's GitHub App, one name=value per line: app_id, installation_id, app_slug.\n"
    )


def test_anything_but_create_is_refused(repo, capsys):
    with pytest.raises(SystemExit) as exit_:
        pr_create.main(["merge", "7"], run=FakeRun(), root=repo)

    assert exit_.value.code == 2
    assert "invalid choice: 'merge'" in capsys.readouterr().err


def test_the_repo_is_found_from_git_when_no_root_is_given(repo, monkeypatch):
    monkeypatch.chdir(repo)
    subprocess.run(["git", "init", "-q"], check=True)
    run = FakeRun()

    pr_create.main(["create", "--fill"], run=run, urlopen=FakeGitHub(), environ={})

    assert run.calls[-1][0] == ["gh", "pr", "create", "--fill"]


def test_a_config_line_that_isnt_name_value_names_this_command(repo, capsys):
    (repo / ".ralph" / "config").write_text(CONFIG + "nonsense\n")

    assert create(repo, ["--fill"], FakeRun()) == 1

    assert capsys.readouterr().out.startswith(
        f"devtool pr create can't start: line 4 of {repo}/.ralph/config is 'nonsense'."
    )


def test_a_key_openssl_cant_sign_with_names_this_command(repo, capsys):
    run = FakeRun(openssl_says="unable to load key")

    assert create(repo, ["--fill"], run) == 1

    assert capsys.readouterr().out.startswith(
        "devtool pr create can't sign the app's token request: openssl: unable to load key."
    )
    assert "gh" not in [args[0] for args, _ in run.calls]


def test_github_out_of_reach_names_this_command_and_says_to_try_again(repo, capsys):
    unreachable = urllib.error.URLError("no route to host")

    assert create(repo, ["--fill"], FakeRun(), github=FakeGitHub(error=unreachable)) == 1

    out = capsys.readouterr().out
    assert out.startswith(
        "devtool pr create can't get a GitHub token: POST /app/installations/34/access_tokens "
        "didn't reach GitHub:"
    )
    assert out.endswith("Check the network connection, then try again.\n")


def test_outside_a_git_repo_it_says_where_to_run_it(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    assert pr_create.main(["create", "--fill"], run=FakeRun(), urlopen=FakeGitHub()) == 1

    assert capsys.readouterr().out == (
        f"devtool pr create can't start: {tmp_path} isn't in a git repo. Run it from inside "
        "the repo's checkout.\n"
    )

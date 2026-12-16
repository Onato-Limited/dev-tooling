import io
import json
import subprocess

import pytest
from test_ralph_github import FakeGh

from devtool import inbox_command
from devtool.gh import GitHubError
from devtool.inbox import Check, Listed, Proposal, Pull, Response
from devtool.inbox_command import GhGitHub, handler, server
from devtool.ralph_runs import running

BRIEF = "<!-- devtool:brief -->\n## Why this needs you\nNothing yet.\n"
URL = "https://github.com/owner/repo/pull/40"
VIEW = json.dumps({"title": "Sessions per device", "url": URL, "statusCheckRollup": []})
COMMENTS = ["api", "--paginate", "repos/owner/repo/issues/40/comments", "--jq", ".[]"]


def said(login, body=BRIEF):
    return json.dumps({"id": 1, "body": body, "user": {"login": login}}) + "\n"


def at(gh):
    """The same `gh` whichever checkout it runs in."""
    return lambda checkout: gh


def github(gh):
    return GhGitHub("owner/repo", gh, bot="the-app[bot]", owner="the-owner")


def test_a_prs_title_url_and_brief_are_read_through_gh():
    gh = FakeGh(VIEW, said("a-stranger", BRIEF + "Not this one.") + said("the-app[bot]"))

    assert github(gh).pull(40) == Pull("Sessions per device", URL, BRIEF)
    assert gh.calls == [
        (["pr", "view", "40", "-R", "owner/repo", "--json", "title,url,statusCheckRollup"], None),
        (COMMENTS, None),
    ]


def test_a_pr_whose_only_marker_comment_is_a_strangers_has_no_brief():
    gh = FakeGh(VIEW, said("a-stranger"))

    assert github(gh).pull(40).brief is None


def test_the_owners_marker_comment_is_a_brief():
    gh = FakeGh(VIEW, said("the-owner"))

    assert github(gh).pull(40).brief == BRIEF


def test_a_prs_checks_are_read_from_its_status_rollup():
    rollup = [
        {"__typename": "CheckRun", "name": "lint", "status": "COMPLETED",
         "conclusion": "SUCCESS", "detailsUrl": "https://ci.example/1"},
        {"__typename": "CheckRun", "name": "claude / review", "status": "IN_PROGRESS",
         "conclusion": "", "detailsUrl": "https://ci.example/2"},
        {"__typename": "StatusContext", "context": "deploy", "state": "PENDING",
         "targetUrl": None},
    ]  # fmt: skip
    view = json.dumps({"title": "T", "url": URL, "statusCheckRollup": rollup})
    gh = FakeGh(view, said("the-app[bot]"))

    assert github(gh).pull(40).checks == (
        Check("lint", "success", "https://ci.example/1"),
        Check("claude / review", "in_progress", "https://ci.example/2"),
        Check("deploy", "pending", ""),
    )
    assert gh.calls[0][0][-1] == "title,url,statusCheckRollup"


def ran(name, conclusion, started, url):
    return {"__typename": "CheckRun", "name": name, "status": "COMPLETED",
            "conclusion": conclusion, "startedAt": started, "detailsUrl": url}  # fmt: skip


def checks_of(rollup):
    view = json.dumps({"title": "T", "url": URL, "statusCheckRollup": rollup})
    return github(FakeGh(view, said("the-app[bot]"))).pull(40).checks


def test_a_check_that_ran_twice_is_listed_once_at_the_run_that_started_last():
    rollup = [
        ran("threads", "FAILURE", "2026-12-05T11:00:01Z", "https://ci.example/old"),
        ran("lint", "SUCCESS", "2026-12-05T10:00:00Z", "https://ci.example/lint"),
        ran("threads", "SUCCESS", "2026-12-05T19:25:08Z", "https://ci.example/new"),
        ran("threads", "SUCCESS", "2026-12-05T10:58:48Z", "https://ci.example/older"),
    ]

    assert checks_of(rollup) == (
        Check("threads", "success", "https://ci.example/new"),
        Check("lint", "success", "https://ci.example/lint"),
    )


def test_a_status_with_no_start_time_loses_to_a_run_of_the_same_name_that_has_one():
    status = {"__typename": "StatusContext", "context": "deploy", "state": "FAILURE",
              "targetUrl": "https://ci.example/status"}  # fmt: skip
    rollup = [ran("deploy", "SUCCESS", "2026-12-05T10:00:00Z", "https://ci.example/run"), status]

    assert checks_of(rollup) == (Check("deploy", "success", "https://ci.example/run"),)


def test_among_entries_with_no_start_time_the_later_listed_wins():
    status = {"__typename": "StatusContext", "context": "deploy", "targetUrl": None}  # fmt: skip
    rollup = [{**status, "state": "FAILURE"}, {**status, "state": "SUCCESS"}]

    assert checks_of(rollup) == (Check("deploy", "success", ""),)


def node(number, *comments, rollup=None):
    found = {
        "number": number,
        "title": f"PR {number}",
        "comments": {"nodes": [{"body": body, "author": author} for author, body in comments]},
    }
    head = {"statusCheckRollup": {"contexts": {"nodes": rollup}} if rollup is not None else None}
    return found | {"commits": {"nodes": [{"commit": head}]}}


BOT = {"__typename": "Bot", "login": "the-app"}
OWNER = {"__typename": "User", "login": "the-owner"}
STRANGER = {"__typename": "User", "login": "a-stranger"}


def test_open_prs_and_their_briefs_come_from_one_graphql_call():
    nodes = [
        node(40, (STRANGER, "Hi"), (BOT, BRIEF)),
        node(41, (OWNER, BRIEF + "Mine.")),
        node(42, (STRANGER, BRIEF), (None, BRIEF)),
        node(43),
    ]
    gh = FakeGh(json.dumps(nodes))

    assert github(gh).open_pulls() == [
        Listed(40, "PR 40", BRIEF),
        Listed(41, "PR 41", BRIEF + "Mine."),
        Listed(42, "PR 42", None),
        Listed(43, "PR 43", None),
    ]
    (args, stdin), = gh.calls  # fmt: skip
    assert stdin is None
    assert args == [
        "api", "graphql", "-f", f"query={inbox_command.OPEN_PULLS}", "-f", "owner=owner",
        "-f", "name=repo", "--jq", ".data.repository.pullRequests.nodes",
    ]  # fmt: skip
    query = args[3]
    assert "pullRequests(states: OPEN, first: 100, " in query
    assert "comments(first: 100)" in query


def test_approve_and_comment_go_through_gh_as_the_owner():
    gh = FakeGh("", "")

    github(gh).approve(40)
    github(gh).comment(40, "Use Postgres.")

    assert gh.calls == [
        (["pr", "review", "40", "-R", "owner/repo", "--approve"], None),
        (["pr", "comment", "40", "-R", "owner/repo", "--body-file", "-"], "Use Postgres."),
    ]


class FakeInbox:
    def __init__(self):
        self.gets = []
        self.posts = []

    def get(self, path, query):
        self.gets.append((path, query))
        return Response(200, "<p>Zażółć</p>")

    def post(self, path, form):
        self.posts.append((path, form))
        return Response(303, location=path)


class FakeSocket:
    """A connection that has already sent `request`; what the handler answers is in `sent`."""

    def __init__(self, request):
        self.request = request
        self.sent = b""

    def makefile(self, mode, *args):
        return io.BytesIO(self.request)

    def sendall(self, data):
        self.sent += data


def ask(inbox, request, hosts=()):
    socket = FakeSocket(request.encode(errors="surrogateescape"))
    handler(inbox, hosts)(socket, ("127.0.0.1", 50000), None)
    head, _, body = socket.sent.partition(b"\r\n\r\n")
    return head.decode().split("\r\n"), body.decode()


def test_a_get_reaches_the_page_and_its_answer_comes_back_as_utf8_html():
    inbox = FakeInbox()

    head, body = ask(
        inbox, "GET /owner/repo/pull/40?from=telegram HTTP/1.1\r\nHost: localhost:8377\r\n\r\n"
    )

    assert inbox.gets == [("/owner/repo/pull/40", {"from": "telegram"})]
    assert head[0].endswith(" 200 OK")
    assert "Content-Type: text/html; charset=utf-8" in head
    assert "Content-Length: 17" in head
    assert body == "<p>Zażółć</p>"


def test_a_query_is_decoded_and_the_last_of_a_repeated_field_counts():
    inbox = FakeInbox()

    ask(inbox, "GET /said?log=a&log=%C3%A9+b?&offset= HTTP/1.1\r\nHost: localhost\r\n\r\n")

    assert inbox.gets == [("/said", {"log": "é b?", "offset": ""})]


def post(body, host="127.0.0.1:8377", length=None):
    length = len(body.encode()) if length is None else length
    return (
        f"POST /owner/repo/pull/40 HTTP/1.1\r\nHost: {host}\r\n"
        f"Content-Type: application/x-www-form-urlencoded\r\nContent-Length: {length}\r\n\r\n{body}"
    )


def test_a_form_post_reaches_the_page_and_its_redirect_comes_back():
    inbox = FakeInbox()

    head, body = ask(inbox, post("token=t&action=&comment=Use+Postgres%21+%C5%BB&comment=last"))

    assert inbox.posts == [("/owner/repo/pull/40", {"token": "t", "action": "", "comment": "last"})]
    assert head[0].endswith(" 303 See Other")
    assert "Location: /owner/repo/pull/40" in head
    assert body == ""


def test_only_the_stated_length_of_a_form_is_read_and_bad_utf8_does_not_stop_it():
    inbox = FakeInbox()

    ask(inbox, post("comment=\udcff!", length=9))

    assert inbox.posts == [("/owner/repo/pull/40", {"comment": "\ufffd"})]


def test_a_form_field_is_decoded_as_utf8():
    inbox = FakeInbox()

    ask(inbox, post("comment=Use+Postgres%21+%C5%BB"))

    assert inbox.posts[0][1] == {"comment": "Use Postgres! Ż"}


def test_a_form_fields_unescaped_text_is_read_as_utf8():
    inbox = FakeInbox()

    ask(inbox, post("comment=Zażółć"))

    assert inbox.posts[0][1] == {"comment": "Zażółć"}


@pytest.mark.parametrize("host", ["evil.example", "evil.example:8377", "localhost.evil.example"])
def test_a_request_for_another_host_is_refused_so_a_rebound_name_cant_reach_the_page(host):
    inbox = FakeInbox()

    get = ask(inbox, f"GET /owner/repo/pull/40 HTTP/1.1\r\nHost: {host}\r\n\r\n")
    posted = ask(inbox, post("token=t&action=approve", host=host))

    for head, body in (get, posted):
        assert head[0].endswith(" 403 Forbidden")
        assert "--host" in body
    assert (inbox.gets, inbox.posts) == ([], [])


def test_a_request_with_no_host_is_refused():
    inbox = FakeInbox()

    head, _ = ask(inbox, "GET /owner/repo/pull/40 HTTP/1.0\r\n\r\n")

    assert head[0].endswith(" 403 Forbidden")
    assert inbox.gets == []


@pytest.mark.parametrize("name", ["Mac.Tail1234.ts.net", "mac.tail1234.ts.net:8443"])
def test_a_host_named_with_host_is_served_whatever_its_case_or_port(name):
    inbox = FakeInbox()

    head, _ = ask(
        inbox, "GET /owner/repo/pull/40 HTTP/1.1\r\nHost: mac.tail1234.TS.net:443\r\n\r\n",
        hosts=(name,),
    )  # fmt: skip

    assert head[0].endswith(" 200 OK")


NO_LENGTH = "POST /owner/repo/pull/40 HTTP/1.1\r\nHost: localhost\r\n\r\ntoken=t&comment=x"
TOO_LONG = [post("token=t&comment=x", length=n) for n in (65537, "9" * 5000, "abc", "-1")]


@pytest.mark.parametrize(
    "request_", [*TOO_LONG, NO_LENGTH], ids=["65537", "5000-digits", "abc", "-1", "none"]
)
def test_a_post_too_long_or_of_no_stated_length_is_refused_unread(request_):
    inbox = FakeInbox()

    head, body = ask(inbox, request_)

    assert head[0].endswith(" 413 Content Too Large") or head[0].endswith(
        " 413 Request Entity Too Large"
    )
    assert "too long" in body
    assert inbox.posts == []


def test_a_post_of_exactly_64_kib_is_read():
    inbox = FakeInbox()

    ask(inbox, post("comment=" + "x" * (65536 - len("comment="))))

    assert len(inbox.posts[0][1]["comment"]) == 65536 - len("comment=")


def test_the_server_binds_localhost_on_the_port_given():
    with server(FakeInbox(), 0, ()) as first:
        host, port = first.server_address
    with server(FakeInbox(), port, ()) as second:
        assert second.server_address == ("127.0.0.1", port)
    assert host == "127.0.0.1"


CONFIG = "app_id=1\ninstallation_id=2\napp_slug=the-app\n"


@pytest.fixture
def repo(tmp_path):
    (tmp_path / ".ralph").mkdir()
    (tmp_path / ".ralph" / "config").write_text(CONFIG)
    return tmp_path


def test_the_command_serves_the_repos_page_through_gh_and_says_where(repo, capsys):
    gh = FakeGh("owner/repo\n", "The-Owner\n", VIEW, said("the-app[bot]"))
    answers = []

    def one_request(serving):
        socket = FakeSocket(b"GET /owner/repo/pull/40 HTTP/1.1\r\nHost: localhost\r\n\r\n")
        serving.RequestHandlerClass(socket, ("127.0.0.1", 50000), serving)
        answers.append((serving.server_address[0], socket.sent.decode()))

    assert inbox_command.main(["--port", "0"], gh_at=at(gh), root=repo, serve=one_request) == 0

    bound, answer = answers[0]
    assert bound == "127.0.0.1"
    assert "<h1>Sessions per device</h1>" in answer and "<h2>Why this needs you</h2>" in answer
    assert gh.calls[:2] == [
        (["repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"], None),
        (["api", "user", "--jq", ".login"], None),
    ]
    out = capsys.readouterr().out
    assert "devtool inbox: a PR's page is http://127.0.0.1:" in out
    assert out.rstrip().endswith("/owner/repo/pull/<number>")


def test_each_checkouts_running_loop_is_served_as_json_from_its_own_logs(tmp_path):
    first, second = checkout(tmp_path, "a", "the-app"), checkout(tmp_path, "b", "other-app")
    ghs = {first: FakeGh("owner/repo\n", "the-owner\n"), second: FakeGh("owner/other\n")}
    event = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Hi"}]}}
    answers = []

    def one_request(serving):
        socket = FakeSocket(b"GET /owner/other/loop/7/said HTTP/1.1\r\nHost: localhost\r\n\r\n")
        serving.RequestHandlerClass(socket, ("127.0.0.1", 50000), serving)
        answers.append(socket.sent.decode().partition("\r\n\r\n"))

    with running(second, 7):
        log = second / ".ralph" / "logs" / "20261216-160434-715.log"
        log.write_text(json.dumps(event) + "\n")
        argv = ["--port", "0", str(first), str(second)]
        assert inbox_command.main(argv, gh_at=ghs.get, serve=one_request) == 0

    [(head, _, body)] = answers
    assert "Content-Type: application/json\r\n" in head
    answer = json.loads(body)
    assert (answer["log"], answer["entries"], answer["running"]) == (log.name, ["💬 Hi"], True)


ANSWERED = BRIEF.replace("Nothing", "A")


def checkout(tmp_path, name, slug):
    (tmp_path / name / ".ralph").mkdir(parents=True)
    (tmp_path / name / ".ralph" / "config").write_text(CONFIG.replace("the-app", slug))
    return tmp_path / name


def test_each_checkout_given_is_served_with_its_own_repo_and_app(tmp_path, capsys):
    first, second = checkout(tmp_path, "a", "the-app"), checkout(tmp_path, "b", "other-app")
    ghs = {
        first: FakeGh("owner/repo\n", "the-owner\n"),
        second: FakeGh("owner/other\n", VIEW, said("other-app[bot]", ANSWERED)),
    }
    answers = []

    def one_request(serving):
        socket = FakeSocket(b"GET /owner/other/pull/40 HTTP/1.1\r\nHost: localhost\r\n\r\n")
        serving.RequestHandlerClass(socket, ("127.0.0.1", 50000), serving)
        answers.append(socket.sent.decode())

    code = inbox_command.main(
        ["--port", "0", str(first), str(second)], gh_at=ghs.get, serve=one_request
    )

    assert code == 0
    assert "<pre>A yet.</pre>" in answers[0]  # the brief by other-app[bot], read in b
    assert ghs[second].calls[1][0][:3] == ["pr", "view", "40"]
    out = capsys.readouterr().out
    assert "/owner/repo/pull/<number>" in out and "/owner/other/pull/<number>" in out


def test_the_apps_slug_may_come_from_config_local(tmp_path):
    served = checkout(tmp_path, "a", "the-app")
    config = (served / ".ralph" / "config").read_text()
    (served / ".ralph" / "config").write_text(config.replace("app_slug=the-app\n", ""))
    (served / ".ralph" / "config.local").write_text("app_slug=local-app\n")
    gh = FakeGh("owner/repo\n", "the-owner\n", VIEW, said("local-app[bot]", ANSWERED))
    answers = []

    def one_request(serving):
        socket = FakeSocket(b"GET /owner/repo/pull/40 HTTP/1.1\r\nHost: localhost\r\n\r\n")
        serving.RequestHandlerClass(socket, ("127.0.0.1", 50000), serving)
        answers.append(socket.sent.decode())

    assert inbox_command.main(["--port", "0", str(served)], gh_at=at(gh), serve=one_request) == 0
    assert "<pre>A yet.</pre>" in answers[0]  # the brief by local-app[bot]


def test_a_checkout_given_without_ralph_config_stops_it_naming_that_checkout(tmp_path, capsys):
    first = checkout(tmp_path, "a", "the-app")
    (tmp_path / "b").mkdir()

    code = inbox_command.main(
        [str(first), str(tmp_path / "b")], gh_at=at(FakeGh("owner/repo\n")), serve=None
    )

    assert code == 1
    assert f"{tmp_path / 'b' / '.ralph' / 'config'} is missing" in capsys.readouterr().out


def test_without_a_gh_given_each_checkouts_gh_runs_in_that_checkout(tmp_path, monkeypatch):
    first, second = checkout(tmp_path, "a", "the-app"), checkout(tmp_path, "b", "other-app")
    ran = []
    names = {first: "owner/repo\n", second: "owner/other\n"}

    def run(args, *, cwd, **kwargs):
        ran.append((args[1:3], cwd))
        out = names[cwd] if args[1:3] == ["repo", "view"] else "the-owner\n"
        return subprocess.CompletedProcess(args, 0, out, "")

    monkeypatch.setattr(inbox_command.subprocess, "run", run)

    assert inbox_command.main(["--port", "0", str(first), str(second)], serve=lambda _: None) == 0
    assert ran == [
        (["repo", "view"], first),
        (["repo", "view"], second),
        (["api", "user"], first),
    ]


def test_each_start_makes_a_new_token(repo):
    tokens = []

    def read_token(serving):
        socket = FakeSocket(b"GET /owner/repo/pull/40 HTTP/1.1\r\nHost: localhost\r\n\r\n")
        serving.RequestHandlerClass(socket, ("127.0.0.1", 50000), serving)
        tokens.append(socket.sent.decode().split('name="token" value="')[1].split('"')[0])

    for _ in range(2):
        gh = FakeGh("owner/repo\n", "the-owner\n", VIEW, said("the-app[bot]"))
        inbox_command.main(["--port", "0"], gh_at=at(gh), root=repo, serve=read_token)

    assert tokens[0] != tokens[1] and len(tokens[0]) == 43  # 32 random bytes


def test_without_ralph_config_it_says_what_to_add(tmp_path, capsys):
    assert inbox_command.main([], gh_at=at(FakeGh()), root=tmp_path, serve=None) == 1

    out = capsys.readouterr().out
    assert out.startswith("devtool inbox can't start:") and ".ralph/config is missing" in out


def test_a_gh_that_cant_name_the_repo_stops_it_with_ghs_error(repo, capsys):
    gh = FakeGh(GitHubError("gh repo view: not logged in"))

    assert inbox_command.main([], gh_at=at(gh), root=repo, serve=None) == 1

    assert capsys.readouterr().out == "devtool inbox can't start: gh repo view: not logged in\n"


def test_a_missing_gh_is_named_and_not_blamed_on_the_port(repo, capsys):
    gh = FakeGh(FileNotFoundError(2, "No such file or directory", "gh"))

    assert inbox_command.main([], gh_at=at(gh), root=repo, serve=None) == 1

    out = capsys.readouterr().out
    assert out.startswith("devtool inbox can't start:") and "'gh'" in out
    assert "port" not in out


@pytest.mark.parametrize("port", ["70000", "-1"])
def test_a_port_out_of_range_is_refused_before_anything_runs(repo, port, capsys):
    gh = FakeGh()

    with pytest.raises(SystemExit):
        inbox_command.main(["--port", port], gh_at=at(gh), root=repo, serve=None)

    assert "0 to 65535" in capsys.readouterr().err
    assert gh.calls == []


def test_outside_a_git_repo_it_says_where_to_run_it(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)

    assert inbox_command.main([], gh_at=at(FakeGh()), serve=None) == 1

    out = capsys.readouterr().out
    assert out.startswith("devtool inbox can't start:") and "isn't in a git repo" in out


def test_the_cli_knows_the_command():
    from devtool.cli import COMMANDS

    assert COMMANDS["inbox"] is inbox_command


def test_a_port_already_in_use_says_to_pass_another(repo, capsys):
    with server(FakeInbox(), 0, ()) as taken:
        port = taken.server_address[1]
        gh = FakeGh("owner/repo\n", "the-owner\n")

        assert inbox_command.main(["--port", str(port)], gh_at=at(gh), root=repo, serve=None) == 1

    out = capsys.readouterr().out
    assert out.startswith(f"devtool inbox can't start: port {port} can't be used (")
    assert out.endswith("Pass --port <other>.\n")


def test_serving_ends_quietly_on_ctrl_c():
    class Interrupted:
        def serve_forever(self):
            raise KeyboardInterrupt

    try:
        inbox_command.forever(Interrupted())
    except KeyboardInterrupt:  # caught, or it would stop pytest itself rather than fail the test
        pytest.fail("Ctrl-C escaped forever()")


def test_open_prs_carry_the_newest_run_of_each_of_their_heads_checks():
    running = {**ran("ci-ios", None, "2026-12-05T11:00:00Z", None), "status": "IN_PROGRESS"}
    rollup = [ran("lint", "FAILURE", "2026-12-05T10:00:00Z", "u1"), running,
              ran("lint", "SUCCESS", "2026-12-05T10:30:00Z", "u2")]  # fmt: skip
    gh = FakeGh(json.dumps([node(40, (BOT, BRIEF), rollup=rollup), node(41)]))

    assert github(gh).open_pulls() == [
        Listed(
            40, "PR 40", BRIEF, (Check("lint", "success", "u2"), Check("ci-ios", "in_progress", ""))
        ),
        Listed(41, "PR 41", None),
    ]
    query = next(arg for arg in gh.calls[0][0] if arg.startswith("query="))
    assert "commits(last: 1)" in query
    assert "statusCheckRollup { contexts(first: 100)" in query


def serve_one(host="localhost"):
    """A `serve` that answers one request for PR 40's page, sent with `host`; what it saw is in
    `answers`, as the port and the answer."""
    answers = []

    def one_request(serving):
        sent = f"GET /owner/repo/pull/40 HTTP/1.1\r\nHost: {host}\r\n\r\n"
        socket = FakeSocket(sent.encode())
        serving.RequestHandlerClass(socket, ("127.0.0.1", 50000), serving)
        answers.append((serving.server_address[1], socket.sent.decode()))

    return answers, one_request


def test_on_starting_it_says_where_the_page_and_each_prs_page_are(repo, capsys):
    gh = FakeGh("owner/repo\n", "The-Owner\n", VIEW, said("the-app[bot]"))
    answers, one_request = serve_one()

    assert inbox_command.main(["--port", "0"], gh_at=at(gh), root=repo, serve=one_request) == 0

    [(port, _)] = answers
    assert capsys.readouterr().out == (
        f"devtool inbox: what needs you is http://127.0.0.1:{port}/\n"
        f"devtool inbox: a PR's page is http://127.0.0.1:{port}/owner/repo/pull/<number>\n"
    )
    assert (COMMENTS, None) in gh.calls


def test_each_name_given_with_host_is_served(repo):
    served = []
    for host in ("a.example", "b.example"):
        gh = FakeGh("owner/repo\n", "The-Owner\n", VIEW, said("the-app[bot]"))
        answers, one_request = serve_one(host)
        argv = ["--port", "0", "--host", "a.example", "--host", "b.example"]

        assert inbox_command.main(argv, gh_at=at(gh), root=repo, serve=one_request) == 0
        served += [answer.split("\r\n")[0] for _, answer in answers]

    assert served == ["HTTP/1.0 200 OK"] * 2


def test_the_port_is_8377_unless_given(repo, capsys, monkeypatch):
    def taken(inbox, port, hosts):
        raise OSError("in use")

    monkeypatch.setattr(inbox_command, "server", taken)
    gh = FakeGh("owner/repo\n", "the-owner\n")

    assert inbox_command.main([], gh_at=at(gh), root=repo, serve=None) == 1
    assert capsys.readouterr().out == (
        "devtool inbox can't start: port 8377 can't be used (in use). Pass --port <other>.\n"
    )


def test_its_help_names_the_command_and_says_what_each_argument_is_for(capsys, monkeypatch):
    monkeypatch.setenv("COLUMNS", "500")

    with pytest.raises(SystemExit):
        inbox_command.main(["--help"])

    out = capsys.readouterr().out
    helps = {line.rsplit("  ", 1)[-1] for line in out.splitlines()}  # each after its argument
    assert out.startswith("usage: devtool inbox ")
    assert (
        "Serve the page the owner decides from, on this machine only: a PR's brief, with Approve "
        "and a text field that post through `gh`, as the owner."
    ) in out
    assert {
        "each repo's checkout to serve, with its .ralph/config (this checkout)",
        "the port on 127.0.0.1 (8377)",
        "another name the page is reached by, such as this machine's name on your private "
        "network; repeat for more",
    } <= helps


ISSUE = {
    "title": "Loosen size",
    "html_url": "https://github.com/owner/repo/issues/65",
    "body": "The gate counts uv.lock.",
    "state": "open",
    "labels": [{"name": "proposal"}],
}


def test_a_proposal_and_its_comments_are_read_through_gh():
    gh = FakeGh(json.dumps(ISSUE), said("the-app[bot]", "Evidence."))

    assert github(gh).proposal(65) == Proposal(
        "Loosen size",
        "https://github.com/owner/repo/issues/65",
        "The gate counts uv.lock.",
        (("the-app[bot]", "Evidence."),),
    )
    assert gh.calls == [
        (["api", "repos/owner/repo/issues/65"], None),
        (["api", "--paginate", "repos/owner/repo/issues/65/comments", "--jq", ".[]"], None),
    ]


@pytest.mark.parametrize(
    ("changed", "expected"),
    [
        ({"state": "closed"}, {"state": "closed"}),
        ({"labels": [{"name": "plan-approved"}]}, {"approved": True}),
        ({"pull_request": {"url": "x"}, "body": None}, {"is_pull": True, "body": ""}),
    ],
    ids=["closed", "approved", "a PR"],
)
def test_a_proposals_state_approval_and_kind_are_read(changed, expected):
    gh = FakeGh(json.dumps(ISSUE | changed), "")

    read = github(gh).proposal(65)

    assert {key: getattr(read, key) for key in expected} == expected


def test_open_proposals_are_the_labelled_issues_not_yet_approved():
    listed = [
        {"number": 65, "title": "Loosen size", "labels": [{"name": "proposal"}]},
        {"number": 66, "title": "Done", "labels": [{"name": "plan-approved"}]},
        {"number": 67, "title": "A PR", "labels": [], "pull_request": {}},
    ]
    gh = FakeGh("".join(json.dumps(item) + "\n" for item in listed))

    assert github(gh).open_proposals() == [(65, "Loosen size")]
    path = "repos/owner/repo/issues?labels=proposal&state=open&per_page=100"
    assert gh.calls == [(["api", "--paginate", path, "--jq", ".[]"], None)]


def test_accept_decline_and_a_comment_go_through_gh_as_the_owner():
    gh = FakeGh("", "", "")

    github(gh).accept(65)
    github(gh).decline(66)
    github(gh).comment_issue(65, "Why now?")

    assert gh.calls == [
        (["issue", "edit", "65", "-R", "owner/repo", "--add-label", "plan-approved"], None),
        (["issue", "close", "66", "-R", "owner/repo", "--reason", "not planned"], None),
        (["issue", "comment", "65", "-R", "owner/repo", "--body-file", "-"], "Why now?"),
    ]


def test_a_comment_by_a_deleted_account_is_shown_as_ghost():
    deleted = json.dumps({"id": 2, "body": "Old.", "user": None}) + "\n"
    gh = FakeGh(json.dumps(ISSUE), deleted)

    assert github(gh).proposal(65).comments == (("ghost", "Old."),)

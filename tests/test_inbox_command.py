import io
import json

import pytest
from test_ralph_github import FakeGh

from devtool import inbox_command
from devtool.inbox import Pull, Response
from devtool.inbox_command import GhGitHub, handler, server

BRIEF = "<!-- devtool:brief -->\n## Why this needs you\nNothing yet.\n"
URL = "https://github.com/owner/repo/pull/40"
VIEW = json.dumps({"title": "Sessions per device", "url": URL})
COMMENTS = ["api", "--paginate", "repos/owner/repo/issues/40/comments", "--jq", ".[]"]


def said(login, body=BRIEF):
    return json.dumps({"id": 1, "body": body, "user": {"login": login}}) + "\n"


def github(gh):
    return GhGitHub("owner/repo", gh, bot="the-app[bot]", owner="the-owner")


def test_a_prs_title_url_and_brief_are_read_through_gh():
    gh = FakeGh(VIEW, said("a-stranger", BRIEF + "Not this one.") + said("the-app[bot]"))

    assert github(gh).pull(40) == Pull("Sessions per device", URL, BRIEF)
    assert gh.calls == [
        (["pr", "view", "40", "-R", "owner/repo", "--json", "title,url"], None),
        (COMMENTS, None),
    ]


def test_a_pr_whose_only_marker_comment_is_a_strangers_has_no_brief():
    gh = FakeGh(VIEW, said("a-stranger"))

    assert github(gh).pull(40).brief is None


def test_the_owners_marker_comment_is_a_brief():
    gh = FakeGh(VIEW, said("the-owner"))

    assert github(gh).pull(40).brief == BRIEF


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

    def get(self, path):
        self.gets.append(path)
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
    socket = FakeSocket(request.encode())
    handler(inbox, hosts)(socket, ("127.0.0.1", 50000), None)
    head, _, body = socket.sent.partition(b"\r\n\r\n")
    return head.decode().split("\r\n"), body.decode()


def test_a_get_reaches_the_page_and_its_answer_comes_back_as_utf8_html():
    inbox = FakeInbox()

    head, body = ask(
        inbox, "GET /owner/repo/pull/40?from=telegram HTTP/1.1\r\nHost: localhost:8377\r\n\r\n"
    )

    assert inbox.gets == ["/owner/repo/pull/40"]
    assert head[0].endswith(" 200 OK")
    assert "Content-Type: text/html; charset=utf-8" in head
    assert "Content-Length: 17" in head
    assert body == "<p>Zażółć</p>"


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


def test_serving_ends_quietly_on_ctrl_c():
    class Interrupted:
        def serve_forever(self):
            raise KeyboardInterrupt

    try:
        inbox_command.forever(Interrupted())
    except KeyboardInterrupt:  # caught, or it would stop pytest itself rather than fail the test
        pytest.fail("Ctrl-C escaped forever()")

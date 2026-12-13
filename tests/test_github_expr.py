"""The test-side Actions expression evaluator, against what GitHub's expression docs say."""

import pytest
from github_expr import evaluate

CONTEXT = {
    "github": {
        "event_name": "push",
        "event": {"labels": [{"name": "Bug"}, {"name": "ok"}], "prs": [{"number": 7}]},
    }
}


@pytest.mark.parametrize(
    ("expression", "expected"),
    [
        ("github.event_name == 'PUSH'", True),
        ("github.event_name != 'push'", False),
        ("github.event.missing.deeper == null", True),
        ("github.event.prs[0].number != null", True),
        ("github.event.prs[3] == null", True),
        ("github.event_name[0] == null", True),
        ("contains(github.event.labels.*.name, 'bug')", True),
        ("contains(github.event.nothing.*.name, 'bug')", False),
        ("!contains(github.event.labels.*.name, 'bug')", False),
        ("(null || 'b') == 'b'", True),
        ("('a' && 'b') == 'b'", True),
        ("(null && 'b') == null", True),
        ("('a' || 'b') == 'a'", True),
        ("null == null", True),
        ("github.event_name == null", False),
    ],
)
def test_it_evaluates_as_actions_does(expression, expected):
    assert evaluate(expression, CONTEXT) is expected


@pytest.mark.parametrize("cancelled", [True, False])
def test_cancelled_is_whether_the_run_was_cancelled_as_the_test_says(cancelled):
    context = {**CONTEXT, "cancelled": cancelled}

    assert evaluate("cancelled()", context) is cancelled
    assert evaluate("!cancelled()", context) is (not cancelled)


@pytest.mark.parametrize(
    "expression",
    [
        "cancelled()",  # the test didn't say whether the run was cancelled
        "cancelled(github.event_name)",
        "github.event_name == 'push' ~",
        "github.event_name == 'push' )",
        "github.event_name ==",
        "(github.event_name == 'push'",
        "null == ''",
        "github.event.labels == 'x'",
        "startsWith(github.event_name, 'p')",
        "contains(github.event_name, 'p')",
        "== 'push'",
        "true",
        "false || github.event_name == 'push'",
        "inputs.x",  # no `inputs` in the context
    ],
)
def test_it_refuses_what_it_doesnt_model_rather_than_guess(expression):
    with pytest.raises(SyntaxError):
        evaluate(expression, CONTEXT)

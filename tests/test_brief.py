from importlib.resources import files

import pytest

from devtool import brief

BODY = """<!-- devtool:brief -->
## Why this needs you
`size` fails: 520 lines, and the migration can't be split.

## Summary
Moves the session table to one row per device.

## Changes
- Storage: a new table.
## Not one of ours
- API: unchanged.

## Risk
Low. The migration is covered by a round-trip test.

## Use cases
Signing in on a second phone no longer signs out the first.
"""


def test_a_comment_with_the_marker_gives_its_five_sections():
    parsed = brief.parse(BODY)

    assert parsed.problems == ()
    assert parsed.sections == {
        "Why this needs you": "`size` fails: 520 lines, and the migration can't be split.",
        "Summary": "Moves the session table to one row per device.",
        "Changes": "- Storage: a new table.\n## Not one of ours\n- API: unchanged.",
        "Risk": "Low. The migration is covered by a round-trip test.",
        "Use cases": "Signing in on a second phone no longer signs out the first.",
    }


def test_a_comment_without_the_marker_is_not_a_brief():
    assert brief.parse(BODY.removeprefix(brief.MARKER + "\n")) is None
    assert brief.parse("## Retro notes\n" + BODY) is None


def test_a_missing_section_is_reported_by_name():
    body = BODY.replace("## Risk\n", "")

    parsed = brief.parse(body)

    assert parsed.problems == (
        "The brief has no `## Risk` section. Its sections are, in order: `## Why this needs "
        "you`, `## Summary`, `## Changes`, `## Risk`, `## Use cases`.",
    )
    assert "Risk" not in parsed.sections


def test_sections_out_of_order_are_reported_and_still_read():
    body = "\n".join(
        [brief.MARKER, "## Summary", "S", "## Why this needs you", "W"]
        + ["## Changes", "C", "## Risk", "R", "## Use cases", "U"]
    )

    parsed = brief.parse(body)

    assert parsed.problems == (
        "The brief's sections are out of order: `## Summary` comes before `## Why this needs "
        "you`. Their order is: `## Why this needs you`, `## Summary`, `## Changes`, `## Risk`, "
        "`## Use cases`.",
    )
    assert parsed.sections["Summary"] == "S" and parsed.sections["Why this needs you"] == "W"


def test_a_repeated_section_is_reported_and_the_first_is_kept():
    parsed = brief.parse(BODY + "\n## Risk\nHigh, on second thoughts.\n")

    assert parsed.problems == ("The brief has two `## Risk` sections. Keep one.",)
    assert parsed.sections["Risk"] == "Low. The migration is covered by a round-trip test."


def test_the_built_in_prompt_names_the_marker_and_every_heading():
    prompt = files("devtool").joinpath("ralph_prompt.md").read_text()

    assert f"`{brief.MARKER}`" in prompt
    for heading in brief.HEADINGS:
        assert f"`## {heading}`" in prompt
    assert f"`{brief.NOTHING_YET}`" in prompt


@pytest.mark.parametrize("nothing", ["Nothing yet.", "Nothing yet", " nothing YET.\n"])
def test_a_brief_whose_why_is_nothing_yet_doesnt_need_the_owner(nothing):
    assert not brief.needs_owner(brief.with_why(BODY, nothing))


def test_a_brief_with_a_reason_needs_the_owner():
    assert brief.needs_owner(brief.with_why(BODY, "Nothing yet decided: Postgres or SQLite?"))


def test_a_brief_without_a_why_section_needs_the_owner_so_it_isnt_missed():
    assert brief.needs_owner(f"{brief.MARKER}\n## Summary\nNo why.\n")


def test_the_risk_section_links_the_reviews_verdict_rather_than_repeating_it():
    prompt = " ".join(files("devtool").joinpath("ralph_prompt.md").read_text().split())

    assert "Once the review has posted, link its verdict rather than repeating it." in prompt


def test_the_built_in_prompt_no_longer_asks_for_a_needs_your_approval_comment():
    prompt = " ".join(files("devtool").joinpath("ralph_prompt.md").read_text().split())

    assert "## Needs your approval" not in prompt


def test_a_heading_or_marker_line_ending_in_whitespace_is_still_read():
    body = BODY.replace("## Risk\n", "## Risk \n").replace(brief.MARKER, brief.MARKER + " ")

    parsed = brief.parse(body)

    assert parsed.problems == ()
    assert parsed.sections["Risk"] == "Low. The migration is covered by a round-trip test."


def test_with_why_replaces_the_why_section_and_keeps_the_other_four():
    assert brief.with_why(BODY, "PR #40: CI failed on 3 runs in a row.") == (
        "<!-- devtool:brief -->\n"
        "## Why this needs you\n"
        "PR #40: CI failed on 3 runs in a row.\n"
        "\n"
        "## Summary\n"
        "Moves the session table to one row per device.\n"
        "\n"
        "## Changes\n"
        "- Storage: a new table.\n"
        "## Not one of ours\n"
        "- API: unchanged.\n"
        "\n"
        "## Risk\n"
        "Low. The migration is covered by a round-trip test.\n"
        "\n"
        "## Use cases\n"
        "Signing in on a second phone no longer signs out the first.\n"
    )


def test_with_why_on_no_brief_gives_one_holding_only_the_why_section():
    assert brief.with_why(None, "no PR checks ran.") == (
        "<!-- devtool:brief -->\n## Why this needs you\nno PR checks ran.\n"
    )


BY_BOT = {"id": 12, "body": BODY, "user": {"login": "the-app[bot]"}}


def test_the_brief_is_the_first_marker_comment_from_the_bot_or_the_owner():
    stranger = {**BY_BOT, "id": 11, "user": {"login": "a-stranger"}}
    ghost = {**BY_BOT, "id": 10, "user": None}
    retro = {"id": 9, "body": "## Retro notes", "user": {"login": "the-app[bot]"}}

    comments = [retro, ghost, stranger, BY_BOT, {**BY_BOT, "id": 13}]

    assert brief.find(comments, "The-App[bot]", "the-owner") == BY_BOT
    assert brief.find([stranger, {**BY_BOT, "user": {"login": "The-Owner"}}], "x", "the-owner")
    assert brief.find([retro, ghost, stranger], "the-app[bot]", "the-owner") is None

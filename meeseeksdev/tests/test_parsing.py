"""Turning a comment body into a list of [command, arguments]."""

import re

import pytest

from ..meeseeksbox.core import process_mentioning_comment

BOT_RE = re.compile("@?" + re.escape("meeseeksdev") + r"(?:\[bot\])?", re.IGNORECASE)


@pytest.mark.parametrize(
    "body, expected",
    [
        ("@meeseeksdev hello", [["hello", None]]),
        ("@meeseeksdev backport to 1.x", [["backport", "to 1.x"]]),
        ("@MeeseeksDev Hello", [["Hello", None]]),
        ("Hi!\n@meeseeksdev please backport to 2.x\nThanks", [["backport", "to 2.x"]]),
        ("@meeseeksdev run zen", [["zen", None]]),
        ("@meeseeksdev please run zen", [["zen", None]]),
        ("!msbox tag bug", [["tag", "bug"]]),
        ("bot> untag bug", [["untag", "bug"]]),
        ("@meeseeksdev tag a\n@meeseeksdev untag b", [["tag", "a"], ["untag", "b"]]),
        # Quoted lines (replies) never trigger commands.
        ("> @meeseeksdev backport to 1.x\nI disagree", []),
        ("No mention here", []),
        ("", []),
    ],
)
def test_process_mentioning_comment(body, expected):
    assert process_mentioning_comment(body, BOT_RE) == expected


def test_other_bot_name_is_not_a_mention():
    staging_re = re.compile("@?" + re.escape("meeseeksdev-staging") + r"(?:\[bot\])?", re.I)
    assert process_mentioning_comment("@meeseeksdev backport to 1.x", staging_re) == []

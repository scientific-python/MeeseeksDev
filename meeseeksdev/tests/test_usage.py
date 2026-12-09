"""Usage counting and reporting (meeseeksbox/usage.py)."""

import json
import re

import pytest

from ..meeseeksbox import usage
from ..meeseeksbox.usage import UsageRecorder, format_report, parse_issue, report


@pytest.mark.parametrize(
    "value, expected",
    [
        ("MeeseeksBox/logs#1", ("MeeseeksBox", "logs", 1)),
        ("https://github.com/MeeseeksBox/logs/issues/1", ("MeeseeksBox", "logs", 1)),
        (" https://github.com/MeeseeksBox/logs/issues/12/ ", ("MeeseeksBox", "logs", 12)),
        ("MeeseeksBox/logs", None),
        ("", None),
        ("https://github.com/MeeseeksBox/logs/pull/1", None),
    ],
)
def test_parse_issue(value, expected):
    assert parse_issue(value) == expected


def record(recorder, command="tag", repo="org/repo", source="comment", allowed_by="permission"):
    recorder.record(command=command, repo=repo, source=source, allowed_by=allowed_by)


def test_record_and_take(capsys):
    recorder = UsageRecorder()
    record(recorder)
    record(recorder)
    record(recorder, command="backport", source="on-merge")
    since, until, counts = recorder.take()
    assert counts[("tag", "org/repo", "comment", "permission")] == 2
    assert counts[("backport", "org/repo", "on-merge", "permission")] == 1
    assert since <= until
    # A new period starts empty.
    assert recorder.take()[2] == {}
    # One greppable log line per command.
    lines = [l for l in capsys.readouterr().out.splitlines() if l.startswith("usage: {")]
    assert len(lines) == 3
    assert json.loads(lines[0].removeprefix("usage: "))["command"] == "tag"


def test_give_back_keeps_counts_and_earliest_start():
    recorder = UsageRecorder()
    record(recorder)
    since, _, counts = recorder.take()
    record(recorder)
    recorder.give_back(since, counts)
    new_since, _, merged = recorder.take()
    assert new_since == since
    assert merged[("tag", "org/repo", "comment", "permission")] == 2


def test_format_report_has_table_and_data():
    recorder = UsageRecorder()
    record(recorder, command="tag", allowed_by="yaml-everyone")
    record(recorder, command="backport")
    record(recorder, command="backport")
    since, until, counts = recorder.take()
    body = format_report(since, until, counts, "shutdown")
    assert "| `backport` | org/repo | comment | permission | 2 |" in body
    assert "| `tag` | org/repo | comment | yaml-everyone | 1 |" in body
    # Most used first.
    assert body.index("`backport`") < body.index("`tag`")
    m = re.search(r"```json\n(.*)\n```", body, re.S)
    assert m
    data = json.loads(m.group(1))
    assert data["reason"] == "shutdown"
    assert {c["command"]: c["count"] for c in data["counts"]} == {"backport": 2, "tag": 1}


class FakeSession:
    def __init__(self, fail=False):
        self.posted: list = []
        self.fail = fail

    def post_comment(self, url, body):
        if self.fail:
            raise RuntimeError("GitHub is down")
        self.posted.append((url, body))


class FakeAuth:
    def __init__(self, session):
        self._session = session
        self.asked: list = []

    def get_session(self, org_repo):
        self.asked.append(org_repo)
        return self._session


def test_report_posts_to_the_issue():
    recorder, session = UsageRecorder(), FakeSession()
    record(recorder)
    assert report(recorder, FakeAuth(session), "MeeseeksBox/logs#1", "periodic")
    [(url, body)] = session.posted
    assert url == "https://api.github.com/repos/MeeseeksBox/logs/issues/1/comments"
    assert "periodic" in body
    assert recorder.take()[2] == {}


def test_report_nothing_to_say():
    recorder, session = UsageRecorder(), FakeSession()
    auth = FakeAuth(session)
    assert report(recorder, auth, "MeeseeksBox/logs#1", "periodic")
    assert session.posted == [] and auth.asked == []


@pytest.mark.parametrize(
    "auth, target",
    [
        (FakeAuth(FakeSession(fail=True)), "MeeseeksBox/logs#1"),
        (FakeAuth(None), "MeeseeksBox/logs#1"),  # app not installed there
        (FakeAuth(FakeSession()), "not an issue"),
    ],
)
def test_failed_report_keeps_counts(auth, target, capsys):
    recorder = UsageRecorder()
    record(recorder)
    assert not report(recorder, auth, target, "shutdown")
    assert recorder.take()[2][("tag", "org/repo", "comment", "permission")] == 1
    assert "usage: c" in capsys.readouterr().out  # "could not report" / "cannot parse"


def test_module_recorder_exists():
    assert isinstance(usage.recorder, UsageRecorder)

"""
End-to-end dispatch: a signed webhook comes in, the right command runs (or
does not), with GitHub replaced by an in-memory fake.

These pin down today's behaviour, so that later changes (for example running
commands off the request path) can be checked against them.
"""

import base64
import hmac
import json
import threading

import httpx
import pytest
import tornado.web

from ..meeseeksbox import usage
from ..meeseeksbox.core import Authenticator, Config, WebHookHandler, command_executor
from ..meeseeksbox.scopes import admin, everyone, pr_author, write
from ..meeseeksbox.utils import Session

SECRET = "s3cret"
BOT = "meeseeksdev"
API = "https://api.github.com"
COMMENTS_URL = f"{API}/repos/org/repo/issues/1/comments"
PR_URL = f"{API}/repos/org/repo/pulls/1"


class FakeGitHub:
    """State shared by every FakeSession of a test."""

    def __init__(self):
        self.permissions: dict = {}  # user -> "none" | "read" | "write" | "admin"
        self.repo_config: dict | None = None  # content of .meeseeksdev.yml, as a dict
        self.prs: dict = {}
        self.labels: dict = {}
        self.calls: list = []
        self.comments: list = []

    def respond(self, method, url, json_body):
        self.calls.append((method, url))
        request = httpx.Request(method, url)
        if method == "POST" and url == COMMENTS_URL:
            self.comments.append(json_body["body"])
            return httpx.Response(201, json={}, request=request)
        if url.endswith("/permission"):
            user = url.split("/collaborators/")[1].split("/")[0]
            perm = self.permissions.get(user, "none")
            return httpx.Response(200, json={"permission": perm}, request=request)
        if url.endswith("/contents/.meeseeksdev.yml"):
            if self.repo_config is None:
                return httpx.Response(404, json={}, request=request)
            import yaml

            content = base64.encodebytes(yaml.safe_dump(self.repo_config).encode()).decode()
            return httpx.Response(200, json={"content": content}, request=request)
        if method == "DELETE" and "/git/refs/heads/" in url:
            return httpx.Response(204, request=request)
        if url in self.prs:
            return httpx.Response(200, json=self.prs[url], request=request)
        if url in self.labels:
            return httpx.Response(200, json=self.labels[url], request=request)
        raise AssertionError(f"unexpected GitHub call {method} {url}")


class FakeSession(Session):
    github: FakeGitHub

    def ghrequest(self, method, url, json=None, **kwargs):
        response = self.github.respond(method, url, json)
        if kwargs.get("raise_for_status", True):
            response.raise_for_status()
        return response

    def personal_request(self, method, url, json=None, raise_for_status=True):
        response = self.github.respond(method, url, json)
        if raise_for_status:
            response.raise_for_status()
        return response


class Recorder:
    def __init__(self):
        self.calls: list = []
        self.threads: list = []

    def make(self, scope, *, let_author=False):
        def command(*, session, payload, arguments, local_config=None):
            self.threads.append(threading.current_thread().name)
            self.calls.append((name, arguments, local_config))

        name = scope.__name__
        command.__name__ = name
        command = scope(command)
        if let_author:
            command = pr_author(command)
        return command


@pytest.fixture
def github():
    return FakeGitHub()


@pytest.fixture
def recorder():
    return Recorder()


@pytest.fixture
def config():
    return Config(
        integration_id=100,
        key=None,
        botname=BOT,
        personal_account_token="foo",
        personal_account_name="bar",
        forward_staging_url="",
        webhook_secret=SECRET,
        user_denylist=["spammer"],
        superusers=["boss"],
    )


@pytest.fixture
def app(github, recorder, config):
    auth = Authenticator(100, None, "foo", "bar", config.superusers)
    FakeSession.github = github
    auth._session_class = FakeSession
    actions = {
        "hello": recorder.make(everyone),
        "push": recorder.make(write),
        "authorpush": recorder.make(write, let_author=True),
        "danger": recorder.make(admin),
    }
    return tornado.web.Application(
        [(r"/webhook", WebHookHandler, {"actions": actions, "config": config, "auth": auth})]
    )


def comment_payload(body, user="alice", pull_request=False):
    issue = {
        "number": 1,
        "comments_url": COMMENTS_URL,
        "user": {"login": "author"},
    }
    if pull_request:
        issue["pull_request"] = {"url": PR_URL}
    return {
        "action": "created",
        "installation": {"id": 1},
        "repository": {"full_name": "org/repo", "name": "repo", "owner": {"login": "org"}},
        "issue": issue,
        "comment": {"user": {"login": user}, "body": body},
        "sender": {"login": user},
    }


def settle():
    """Wait until every queued command has run.

    There is a single command worker, so once a no-op submitted now has run,
    everything queued before it has too.
    """
    command_executor.submit(lambda: None).result(timeout=10)


async def deliver(client, payload, event="issue_comment", wait=True):
    body = json.dumps(payload).encode()
    sig = "sha1=" + hmac.new(SECRET.encode(), body, "sha1").hexdigest()
    headers = {"X-Hub-Signature": sig, "X-GitHub-Event": event}
    response = await client.fetch(
        "/webhook", method="POST", body=body, headers=headers, raise_error=False
    )
    if wait:
        settle()
    return response


async def test_everyone_command_runs_with_arguments(http_server_client, github, recorder):
    response = await deliver(http_server_client, comment_payload("@meeseeksdev hello world"))
    assert response.code == 200
    assert recorder.calls == [("everyone", "world", {})]


async def test_commands_are_case_insensitive(http_server_client, recorder):
    await deliver(http_server_client, comment_payload("@MeeseeksDev HELLO"))
    assert recorder.calls == [("everyone", None, {})]


async def test_several_commands_run_in_order(http_server_client, github, recorder):
    github.permissions["alice"] = "write"
    await deliver(http_server_client, comment_payload("@meeseeksdev hello\n@meeseeksdev push x"))
    assert [c[0] for c in recorder.calls] == ["everyone", "write"]


async def test_insufficient_permission_is_refused(http_server_client, github, recorder):
    github.permissions["alice"] = "write"
    response = await deliver(http_server_client, comment_payload("@meeseeksdev danger"))
    assert response.code == 200
    assert recorder.calls == []
    assert len(github.comments) == 1
    assert "you do not seem to be allowed" in github.comments[0]


async def test_sufficient_permission_is_granted(http_server_client, github, recorder):
    github.permissions["alice"] = "admin"
    await deliver(http_server_client, comment_payload("@meeseeksdev danger"))
    assert recorder.calls == [("admin", None, {})]
    assert github.comments == []


async def test_superuser_is_admin_without_asking_github(http_server_client, github, recorder):
    await deliver(http_server_client, comment_payload("@meeseeksdev danger", user="Boss"))
    assert recorder.calls == [("admin", None, {})]
    assert not any(url.endswith("/permission") for _, url in github.calls)


async def test_repo_config_can_grant_a_command(http_server_client, github, recorder):
    github.permissions["alice"] = "read"
    github.repo_config = {"users": {"alice": {"can": ["danger"]}}}
    await deliver(http_server_client, comment_payload("@meeseeksdev danger"))
    assert recorder.calls == [("admin", None, {})]


async def test_repo_config_can_grant_everyone(http_server_client, github, recorder):
    github.repo_config = {
        "special": {"everyone": {"can": ["push"], "config": {"push": {"only": "this"}}}}
    }
    await deliver(http_server_client, comment_payload("@meeseeksdev push"))
    assert recorder.calls == [("write", None, {"only": "this"})]


async def test_unknown_command_is_ignored(http_server_client, github, recorder):
    response = await deliver(http_server_client, comment_payload("@meeseeksdev frobnicate"))
    assert response.code == 200
    assert recorder.calls == []
    assert github.comments == []


async def test_no_mention_no_github_calls(http_server_client, github, recorder):
    await deliver(http_server_client, comment_payload("just a normal comment"))
    assert recorder.calls == []
    assert github.calls == []


async def test_own_comments_are_ignored(http_server_client, github, recorder):
    payload = comment_payload("@meeseeksdev hello", user="meeseeksdev[bot]")
    await deliver(http_server_client, payload)
    assert recorder.calls == []


async def test_other_bots_are_ignored(http_server_client, github, recorder):
    await deliver(http_server_client, comment_payload("@meeseeksdev hello", user="other[bot]"))
    assert recorder.calls == []


async def test_bot_comment_without_issue_is_ignored(http_server_client, github, recorder):
    # e.g. a bot commenting on a commit (commit_comment): no issue, no PR.
    payload = comment_payload("deployed", user="other[bot]")
    del payload["issue"]
    response = await deliver(http_server_client, payload, event="commit_comment")
    assert response.code == 200
    assert recorder.calls == []


async def test_denylisted_user_is_blocked(http_server_client, github, recorder):
    response = await deliver(
        http_server_client, comment_payload("@meeseeksdev hello", user="spammer")
    )
    assert response.body == b"Blocked user."
    assert recorder.calls == []


def pr(head_owner):
    head: dict
    if head_owner is None:  # the fork the PR came from was deleted
        head = {"repo": None, "user": None}
    else:
        head = {"repo": {"full_name": f"{head_owner}/repo"}, "user": {"login": head_owner}}
    return {"head": head, "maintainer_can_modify": True}


async def test_pr_author_can_use_author_commands(http_server_client, github, recorder):
    github.permissions["author"] = "read"
    github.prs[PR_URL] = pr("author")
    payload = comment_payload("@meeseeksdev authorpush", user="author", pull_request=True)
    await deliver(http_server_client, payload)
    assert recorder.calls == [("write", None, {})]


async def test_pr_author_cannot_use_other_commands(http_server_client, github, recorder):
    github.permissions["author"] = "read"
    github.prs[PR_URL] = pr("author")
    payload = comment_payload("@meeseeksdev push", user="author", pull_request=True)
    await deliver(http_server_client, payload)
    assert recorder.calls == []
    assert len(github.comments) == 1


async def test_pr_from_deleted_fork_does_not_crash(http_server_client, github, recorder):
    github.permissions["author"] = "read"
    github.prs[PR_URL] = pr(None)
    payload = comment_payload("@meeseeksdev authorpush", user="author", pull_request=True)
    response = await deliver(http_server_client, payload)
    assert response.code == 200
    assert recorder.calls == []


def merged_payload(base_ref="main", label_description="on-merge: push to 1.x"):
    label_url = f"{API}/repos/org/repo/labels/backport"
    return label_url, {
        "action": "closed",
        "installation": {"id": 1},
        "repository": {"full_name": "org/repo", "name": "repo", "owner": {"login": "org"}},
        "pull_request": {
            "number": 1,
            "url": PR_URL,
            "merged": True,
            "merged_by": {"login": "maintainer"},
            "labels": [{"url": label_url}],
            "milestone": None,
            "base": {"ref": base_ref},
            "comments_url": COMMENTS_URL,
        },
        "sender": {"login": "maintainer"},
    }


async def test_on_merge_label_triggers_command(http_server_client, github, recorder):
    github.permissions["maintainer"] = "write"
    github.prs[PR_URL] = pr("contributor")
    label_url, payload = merged_payload()
    github.labels[label_url] = {"description": "on-merge: push to 1.x"}
    await deliver(http_server_client, payload, event="pull_request")
    assert recorder.calls == [("write", "to 1.x", {})]


async def test_on_merge_ignored_when_not_targeting_main(http_server_client, github, recorder):
    github.permissions["maintainer"] = "write"
    label_url, payload = merged_payload(base_ref="1.x")
    github.labels[label_url] = {"description": "on-merge: push to 1.x"}
    await deliver(http_server_client, payload, event="pull_request")
    assert recorder.calls == []


# Closed backport Pull Requests have their fork branch deleted.


def closed_backport_payload(head_owner="bar", head_ref="auto-backport-of-pr-7-on-1.x", merged=True):
    return {
        "action": "closed",
        "installation": {"id": 1},
        "repository": {"full_name": "org/repo", "name": "repo", "owner": {"login": "org"}},
        "pull_request": {
            "number": 2,
            "url": f"{API}/repos/org/repo/pulls/2",
            "merged": merged,
            "merged_by": {"login": "maintainer"} if merged else None,
            "labels": [],
            "milestone": None,
            "base": {"ref": "1.x"},
            "head": {
                "ref": head_ref,
                "repo": {"full_name": f"{head_owner}/repo", "owner": {"login": head_owner}},
            },
            "comments_url": COMMENTS_URL,
        },
        "sender": {"login": "maintainer"},
    }


@pytest.mark.parametrize("merged", [True, False])
async def test_closed_backport_deletes_its_branch(http_server_client, github, merged):
    await deliver(http_server_client, closed_backport_payload(merged=merged), event="pull_request")
    assert github.calls == [
        ("DELETE", f"{API}/repos/bar/repo/git/refs/heads/auto-backport-of-pr-7-on-1.x")
    ]


@pytest.mark.parametrize(
    "head_owner, head_ref",
    [
        ("contributor", "auto-backport-of-pr-7-on-1.x"),  # someone else's fork
        ("bar", "my-feature"),  # the bot account, but not a branch the bot named
    ],
)
async def test_other_closed_prs_keep_their_branch(http_server_client, github, head_owner, head_ref):
    payload = closed_backport_payload(head_owner=head_owner, head_ref=head_ref)
    await deliver(http_server_client, payload, event="pull_request")
    assert not [c for c in github.calls if c[0] == "DELETE"]


async def test_closed_pr_from_deleted_fork(http_server_client, github):
    payload = closed_backport_payload()
    payload["pull_request"]["head"]["repo"] = None
    response = await deliver(http_server_client, payload, event="pull_request")
    assert response.code == 200
    assert github.calls == []


# Commands run on the background worker, not in the request.


async def test_webhook_is_answered_before_the_command_finishes(http_server_client, app):
    started, release = threading.Event(), threading.Event()
    done = []

    def slow(*, session, payload, arguments, local_config=None):
        started.set()
        release.wait(timeout=10)
        done.append(arguments)

    actions = app.wildcard_router.rules[0].target_kwargs["actions"]
    actions["slow"] = everyone(slow)
    try:
        response = await deliver(
            http_server_client, comment_payload("@meeseeksdev slow down"), wait=False
        )
        assert response.code == 200
        assert started.wait(timeout=10)
        assert done == []  # still running after the webhook was answered
    finally:
        release.set()
    settle()
    assert done == ["down"]


async def test_commands_run_on_the_worker_thread(http_server_client, recorder):
    await deliver(http_server_client, comment_payload("@meeseeksdev hello"))
    assert recorder.threads and all(t.startswith("command") for t in recorder.threads)


async def test_failing_command_does_not_stop_the_next(http_server_client, app, recorder, capsys):
    def boom(*, session, payload, arguments, local_config=None):
        raise RuntimeError("kaboom")

    actions = app.wildcard_router.rules[0].target_kwargs["actions"]
    actions["boom"] = everyone(boom)
    response = await deliver(http_server_client, comment_payload("@meeseeksdev boom"))
    assert response.code == 200
    await deliver(http_server_client, comment_payload("@meeseeksdev hello"))
    assert recorder.calls == [("everyone", None, {})]
    out = capsys.readouterr()
    assert "kaboom" in out.err
    assert "failed" in out.out


async def test_commands_run_one_at_a_time_in_order(http_server_client, app):
    running: list = []
    seen: list = []
    overlap: list = []

    def track(*, session, payload, arguments, local_config=None):
        if running:
            overlap.append(arguments)
        running.append(arguments)
        threading.Event().wait(0.05)
        seen.append(arguments)
        running.pop()

    actions = app.wildcard_router.rules[0].target_kwargs["actions"]
    actions["track"] = everyone(track)
    for i in range(3):
        await deliver(http_server_client, comment_payload(f"@meeseeksdev track {i}"), wait=False)
    settle()
    assert seen == ["0", "1", "2"]
    assert overlap == []


# Usage counting: every dispatched command is recorded with how it was allowed.


@pytest.fixture
def counted():
    """Start each usage test with empty counts."""
    usage.recorder.take()


def allowed_by(_counted=None):
    """(command, source, allowed_by) -> count, recorded since the last call."""
    return {(k[0], k[2], k[3]): n for k, n in usage.recorder.take()[2].items()}


async def test_usage_permission_and_denied(http_server_client, github, counted):
    github.permissions["alice"] = "write"
    await deliver(http_server_client, comment_payload("@meeseeksdev push\n@meeseeksdev danger"))
    assert allowed_by(counted) == {
        ("push", "comment", "permission"): 1,
        ("danger", "comment", "denied"): 1,
    }


async def test_usage_superuser(http_server_client, github, counted):
    await deliver(http_server_client, comment_payload("@meeseeksdev danger", user="boss"))
    assert allowed_by(counted) == {("danger", "comment", "superuser"): 1}


async def test_usage_yaml_user_and_everyone(http_server_client, github, counted):
    github.repo_config = {
        "users": {"alice": {"can": ["danger"]}},
        "special": {"everyone": {"can": ["push"]}},
    }
    await deliver(http_server_client, comment_payload("@meeseeksdev danger\n@meeseeksdev push"))
    assert allowed_by(counted) == {
        ("danger", "comment", "yaml-user"): 1,
        ("push", "comment", "yaml-everyone"): 1,
    }


async def test_usage_pr_author(http_server_client, github, counted):
    github.permissions["author"] = "read"
    github.prs[PR_URL] = pr("author")
    payload = comment_payload("@meeseeksdev authorpush", user="author", pull_request=True)
    await deliver(http_server_client, payload)
    assert allowed_by(counted) == {("authorpush", "comment", "pr-author"): 1}


async def test_usage_unknown_command(http_server_client, github, counted):
    await deliver(http_server_client, comment_payload("@meeseeksdev frobnicate"))
    assert allowed_by(counted) == {("<unknown>", "comment", "unknown-command"): 1}


async def test_usage_on_merge(http_server_client, github, counted):
    github.permissions["maintainer"] = "write"
    github.prs[PR_URL] = pr("contributor")
    label_url, payload = merged_payload()
    github.labels[label_url] = {"description": "on-merge: push to 1.x"}
    await deliver(http_server_client, payload, event="pull_request")
    assert allowed_by(counted) == {("push", "on-merge", "permission"): 1}

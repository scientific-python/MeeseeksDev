import httpx

from ..meeseeksbox import forks

API = "https://api.github.com"


class FakeSession:
    def __init__(self, status):
        self.status = status
        self.calls: list = []

    def personal_request(self, method, url, json=None, raise_for_status=True):
        self.calls.append((method, url, json))
        return httpx.Response(self.status, json={}, request=httpx.Request(method, url))


def test_seed_branch_creates_the_ref_on_the_fork():
    session = FakeSession(201)
    assert forks.seed_branch(session, "bot/repo", "auto-backport-of-pr-1-on-1.x", "abc")
    assert session.calls == [
        (
            "POST",
            f"{API}/repos/bot/repo/git/refs",
            {"ref": "refs/heads/auto-backport-of-pr-1-on-1.x", "sha": "abc"},
        )
    ]


def test_seed_branch_failure_is_not_fatal():
    # 422: the branch already exists. It is left alone.
    assert not forks.seed_branch(FakeSession(422), "bot/repo", "b", "abc")


def test_seed_branch_network_error_is_not_fatal():
    class Broken:
        def personal_request(self, *args, **kwargs):
            raise httpx.ConnectError("down")

    assert not forks.seed_branch(Broken(), "bot/repo", "b", "abc")


def test_delete_branch():
    session = FakeSession(204)
    assert forks.delete_branch(session, "bot/repo", "b")
    assert session.calls == [("DELETE", f"{API}/repos/bot/repo/git/refs/heads/b", None)]


def test_delete_branch_already_gone():
    assert forks.delete_branch(FakeSession(422), "bot/repo", "b")


def test_delete_branch_refused():
    assert not forks.delete_branch(FakeSession(403), "bot/repo", "b")


def pr(owner, ref):
    return {"head": {"ref": ref, "repo": {"full_name": f"{owner}/repo", "owner": {"login": owner}}}}


def test_bot_backport_branch():
    found = forks.bot_backport_branch(
        pr("MeeseeksMachine", "auto-backport-of-pr-1-on-1.x"), "meeseeksmachine"
    )
    assert found == ("MeeseeksMachine/repo", "auto-backport-of-pr-1-on-1.x")
    assert forks.bot_backport_branch(pr("alice", "auto-backport-of-pr-1-on-1.x"), "bot") is None
    assert forks.bot_backport_branch(pr("bot", "feature"), "bot") is None
    assert forks.bot_backport_branch({"head": {"ref": "x", "repo": None}}, "bot") is None
    assert forks.bot_backport_branch(pr("bot", "auto-backport-of-pr-1-on-1.x"), None) is None

from urllib.parse import parse_qs, urlsplit

import httpx

from ..meeseeksbox import core
from ..meeseeksbox.janitor import ROUND_PAUSE, ForkJanitor

API = "https://api.github.com"


class FakeGitHub:
    """Just enough of GitHub for one bot account with two forks."""

    def __init__(self):
        self.calls: list = []
        self.repos = [
            {"name": "proj", "fork": True},
            {"name": "own-thing", "fork": False},
            {"name": "lib", "fork": True},
        ]
        self.forks = {
            "bot/proj": {
                "default_branch": "master",
                "parent": "up/proj",
                "parent_default": "main",
            },
            "bot/lib": {
                "default_branch": "main",
                "parent": "org/lib",
                "parent_default": "main",
            },
        }
        self.branches = {
            "bot/proj": [
                "auto-backport-of-pr-1-on-1.x",
                "auto-backport-of-pr-2-on-1.x",
                "keep",
            ],
            "bot/lib": [],
        }
        self.open_heads = {"bot:auto-backport-of-pr-2-on-1.x": 42}
        self.not_fast_forward: set = set()
        self.missing_default: set = set()
        self.heads = {"bot/proj": "a" * 40, "bot/lib": "b" * 40}

    def personal_request(self, method, url, json=None, raise_for_status=True):
        self.calls.append((method, url.split("?")[0]))
        parts = urlsplit(url)
        path, query = parts.path, {k: v[0] for k, v in parse_qs(parts.query).items()}
        request = httpx.Request(method, url)

        def ok(body, status=200):
            return httpx.Response(status, json=body, request=request)

        if path == "/users/bot/repos":
            return ok(self.repos if query["page"] == "1" else [])
        for fork, info in self.forks.items():
            if path == f"/repos/{fork}":
                return ok(
                    {
                        "default_branch": info["default_branch"],
                        "parent": {
                            "full_name": info["parent"],
                            "default_branch": info["parent_default"],
                        },
                    }
                )
            if path == f"/repos/{info['parent']}/git/ref/heads/{info['parent_default']}":
                return ok({"object": {"sha": "f" * 40}})
            if path == f"/repos/{fork}/git/refs/heads/{info['default_branch']}":
                if method == "GET":
                    if fork in self.missing_default:
                        return ok({"message": "Not Found"}, 404)
                    return ok({"object": {"sha": self.heads[fork]}})
                if method == "PATCH":
                    assert json["sha"] == "f" * 40
                    if not json["force"] and (
                        fork in self.not_fast_forward or fork in self.missing_default
                    ):
                        return ok({"message": "Update is not a fast forward"}, 422)
                    assert fork not in self.missing_default
                    self.heads[fork] = json["sha"]
                    return ok({})
            if path == f"/repos/{fork}/git/refs" and method == "POST":
                assert json == {
                    "ref": f"refs/heads/{info['default_branch']}",
                    "sha": "f" * 40,
                }
                self.missing_default.discard(fork)
                self.heads[fork] = json["sha"]
                return ok({}, 201)
            if path == f"/repos/{fork}/branches":
                return ok([{"name": b} for b in self.branches[fork]])
            if path.startswith(f"/repos/{fork}/git/refs/heads/") and method == "DELETE":
                self.branches[fork].remove(path.rsplit("/heads/", 1)[1])
                return httpx.Response(204, request=request)
            if path == f"/repos/{info['parent']}/pulls":
                number = self.open_heads.get(query["head"])
                return ok([{"number": number}] if number else [])
        raise AssertionError(f"unexpected {method} {url}")


def run_round(janitor, limit=20):
    log = []
    for _ in range(limit):
        log.append(janitor.step())
        if log[-1] == "round finished":
            return log
    raise AssertionError(f"round did not finish: {log}")


def test_a_round_forwards_default_branches_and_deletes_unused_backports():
    github = FakeGitHub()
    log = run_round(ForkJanitor(github, "bot", clock=lambda: 0.0))
    assert log == [
        "found 2 forks",
        "bot/proj: master forwarded to up/proj@main (ffffffff), 2 backport branches to look at",
        "bot/proj:auto-backport-of-pr-1-on-1.x deleted (1 left)",
        "bot/proj:auto-backport-of-pr-2-on-1.x kept, PR #42 is open",
        "bot/lib: main forwarded to org/lib@main (ffffffff), 0 backport branches to look at",
        "round finished",
    ]
    # Branches that are not the bot's backports are never touched.
    assert github.branches["bot/proj"] == ["auto-backport-of-pr-2-on-1.x", "keep"]


def test_each_step_is_small():
    github = FakeGitHub()
    janitor = ForkJanitor(github, "bot", clock=lambda: 0.0)
    janitor.step()  # list forks
    janitor.step()  # start bot/proj
    github.calls.clear()
    janitor.step()
    assert github.calls == [
        ("GET", f"{API}/repos/up/proj/pulls"),
        ("DELETE", f"{API}/repos/bot/proj/git/refs/heads/auto-backport-of-pr-1-on-1.x"),
    ]


def test_diverged_default_branch_is_reset_to_upstream():
    github = FakeGitHub()
    github.not_fast_forward.add("bot/proj")
    janitor = ForkJanitor(github, "bot", clock=lambda: 0.0)
    janitor.step()
    github.calls.clear()
    assert janitor.step() == (
        f"bot/proj: master reset to up/proj@main (ffffffff), was {'a' * 40}, "
        "2 backport branches to look at"
    )
    assert github.heads["bot/proj"] == "f" * 40
    # Tried a fast-forward first, and only forced after reading the old head.
    patches = [c for c in github.calls if c[1].endswith("/git/refs/heads/master")]
    assert [m for m, _ in patches] == ["PATCH", "GET", "PATCH"]


def test_missing_default_branch_is_recreated():
    github = FakeGitHub()
    github.missing_default.add("bot/proj")
    janitor = ForkJanitor(github, "bot", clock=lambda: 0.0)
    janitor.step()
    assert janitor.step().startswith(
        "bot/proj: master recreated at up/proj@main (ffffffff), 2 backport"
    )
    assert github.heads["bot/proj"] == "f" * 40


def test_waits_a_day_between_rounds():
    now = [0.0]
    github = FakeGitHub()
    janitor = ForkJanitor(github, "bot", clock=lambda: now[0])
    run_round(janitor)
    github.calls.clear()
    now[0] = ROUND_PAUSE - 1
    assert janitor.step() == "nothing to do"
    assert github.calls == []
    now[0] = ROUND_PAUSE
    assert janitor.step() == "found 2 forks"


def test_a_failing_step_does_not_block_the_next_one():
    github = FakeGitHub()
    janitor = ForkJanitor(github, "bot", clock=lambda: 0.0)
    janitor.step()
    del github.forks["bot/proj"]  # any call about it now fails
    try:
        janitor.step()
    except AssertionError:
        pass
    assert janitor.step().startswith("bot/lib:")


def test_idle_tracking():
    core.submit_command("test", lambda: None).result(timeout=10)
    assert core.idle_for(0)
    assert not core.idle_for(3600)

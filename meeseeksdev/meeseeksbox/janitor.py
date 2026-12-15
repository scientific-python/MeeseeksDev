"""Clean the bot's forks a little at a time, while the bot has nothing else to do.

Each `ForkJanitor.step()` does one small piece of work and returns. Steps run
on the command worker only when no command is queued or has run for a while
(see `core.MeeseeksBox.start`), so they never compete with a backport.

A round goes through every fork the personal account owns. For each fork it
first moves the fork's default branch to the upstream default branch (a
fast-forward, or a reset when the two have diverged), so that the fork keeps a
recent ref to push against, then deletes its
`auto-backport-of-pr-*` branches one per step, skipping any that an open Pull
Request still uses. Once every fork is done it waits a day and starts again,
which picks up whatever the close hook missed (the bot down, a PR closed
before that hook existed).
"""

import time
from typing import Any, Callable, Iterator, Optional
from urllib.parse import urlencode

import httpx

from .forks import API, BACKPORT_PREFIX, PersonalRequester, delete_branch
from .utils import http_client

ROUND_PAUSE = 24 * 60 * 60


class TokenRequester:
    """Requests as the personal account, without needing an app installation."""

    def __init__(self, token: str):
        self.token = token

    def personal_request(
        self, method: str, url: str, json: Any = None, raise_for_status: bool = True
    ) -> httpx.Response:
        headers = {
            "Authorization": f"token {self.token}",
            "Accept": "application/vnd.github+json",
            "User-Agent": "python/httpx",
        }
        with http_client() as client:
            response = client.request(method, url, headers=headers, json=json)
        if raise_for_status:
            response.raise_for_status()
        return response


class ForkJanitor:
    def __init__(
        self,
        requester: PersonalRequester,
        account: str,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.requester = requester
        self.account = account
        self.clock = clock
        self.forks: Optional[list] = None  # names left in this round
        self.fork: Optional[str] = None  # `owner/name` being cleaned
        self.parent: Optional[str] = None
        self.branches: list = []  # backport branches left on `self.fork`
        self.next_round = 0.0

    def _get(self, url: str, **params: Any) -> Any:
        query = urlencode(params)
        resp = self.requester.personal_request("GET", f"{url}?{query}" if query else url)
        return resp.json()

    def _pages(self, url: str, **params: Any) -> Iterator[Any]:
        page = 1
        while True:
            items = self._get(url, per_page=100, page=page, **params)
            yield from items
            if len(items) < 100:
                return
            page += 1

    def step(self) -> str:
        """Do one piece of work and say what it was."""
        if self.branches:
            return self._delete_next_branch()
        if self.forks:
            return self._start_fork(self.forks.pop(0))
        if self.forks is not None:
            # Round finished.
            self.forks = None
            self.next_round = self.clock() + ROUND_PAUSE
            return "round finished"
        if self.clock() < self.next_round:
            return "nothing to do"
        repos = self._pages(f"{API}/users/{self.account}/repos", type="owner")
        self.forks = [r["name"] for r in repos if r.get("fork")]
        return f"found {len(self.forks)} forks"

    def _start_fork(self, name: str) -> str:
        self.fork, self.parent, self.branches = f"{self.account}/{name}", None, []
        repo = self._get(f"{API}/repos/{self.fork}")
        parent = repo.get("parent")
        if not parent:
            return f"{self.fork} is not a fork, skipped"
        self.parent = parent["full_name"]
        forwarded = self._forward_default_branch(repo["default_branch"], parent["default_branch"])
        self.branches = [
            b["name"]
            for b in self._pages(f"{API}/repos/{self.fork}/branches")
            if b["name"].startswith(BACKPORT_PREFIX)
        ]
        return f"{self.fork}: {forwarded}, {len(self.branches)} backport branches to look at"

    def _forward_default_branch(self, fork_branch: str, parent_branch: str) -> str:
        """Move the fork's default branch to upstream's default branch.

        Fast-forward when possible. When the fork's branch has diverged (it
        has commits upstream doesn't, typically because upstream rewrote or
        renamed its default branch years ago), reset it to upstream: the bot
        never commits to its forks' default branches, and a stale one only
        makes pushes slower. The old commit is logged so it can be restored.
        """
        ref = self._get(f"{API}/repos/{self.parent}/git/ref/heads/{parent_branch}")
        sha = ref["object"]["sha"]
        url = f"{API}/repos/{self.fork}/git/refs/heads/{fork_branch}"
        resp = self.requester.personal_request(
            "PATCH", url, json={"sha": sha, "force": False}, raise_for_status=False
        )
        target = f"{self.parent}@{parent_branch} ({sha[:8]})"
        if resp.status_code == 200:
            return f"{fork_branch} forwarded to {target}"
        if resp.status_code != 422:
            return f"{fork_branch} not forwarded ({resp.status_code})"
        # 422 "Update is not a fast forward" (or the branch is gone).
        old = self.requester.personal_request("GET", url, raise_for_status=False)
        if old.status_code == 404:
            self.requester.personal_request(
                "POST",
                f"{API}/repos/{self.fork}/git/refs",
                json={"ref": f"refs/heads/{fork_branch}", "sha": sha},
            )
            return f"{fork_branch} recreated at {target}"
        old.raise_for_status()
        old_sha = old.json()["object"]["sha"]
        self.requester.personal_request("PATCH", url, json={"sha": sha, "force": True})
        return f"{fork_branch} reset to {target}, was {old_sha}"

    def _delete_next_branch(self) -> str:
        branch = self.branches.pop(0)
        assert self.fork and self.parent
        # Ask right before deleting rather than trusting a list made earlier:
        # the same branch name is reused if a backport is requested again.
        open_prs = self._get(
            f"{API}/repos/{self.parent}/pulls",
            head=f"{self.account}:{branch}",
            state="open",
        )
        if open_prs:
            return f"{self.fork}:{branch} kept, PR #{open_prs[0]['number']} is open"
        delete_branch(self.requester, self.fork, branch)
        return f"{self.fork}:{branch} deleted ({len(self.branches)} left)"

"""Keep the bot's forks (the personal account's copies of each repository) tidy.

Backports are pushed to `<personal account>/<repo>` as
`auto-backport-of-pr-<n>-on-<branch>` and opened as Pull Requests from there.
Two things go wrong with those forks over time:

- Nothing ever deleted the branches, so the forks hold thousands of them
  (matplotlib alone had ~2800 in December 2026).
- The forks themselves are never synced: most default branches are years
  behind. Since repositories are cloned with `--filter=blob:none`, a push to
  a fork whose refs are all old makes git work out (and lazily download) every
  object written since, which is what made pushes slow.

`seed_branch` fixes the second point without syncing anything: forks share
their objects with the upstream repository, so the API can create a branch on
the fork pointing at an upstream commit. Seeding the backport branch with the
commit it was cherry-picked onto means the push that follows only sends the
backport commit itself. `delete_branch` fixes the first, and is called when a
backport Pull Request is closed.
"""

from typing import Any, Iterable, Optional, Protocol, Tuple

import httpx

BACKPORT_PREFIX = "auto-backport-of-pr-"

API = "https://api.github.com"


class PersonalRequester(Protocol):
    """What these helpers need from a `Session`: requests as the bot's own account."""

    def personal_request(
        self, method: str, url: str, json: Any = None, raise_for_status: bool = True
    ) -> httpx.Response: ...


def seed_branch(session: PersonalRequester, fork: str, branch: str, sha: str) -> bool:
    """Create `branch` on `fork` (`owner/name`) at `sha`, a commit of the upstream repository.

    Returns whether the branch was created. Failure is not an error: the push
    that follows works without it, only slower, and an existing branch is left
    alone (the push then fails as it always did, rather than overwriting it).
    """
    try:
        resp = session.personal_request(
            "POST",
            f"{API}/repos/{fork}/git/refs",
            json={"ref": f"refs/heads/{branch}", "sha": sha},
            raise_for_status=False,
        )
    except Exception as e:
        print(f"Could not seed {fork}:{branch} at {sha}: {e}")
        return False
    if resp.status_code == 201:
        print(f"Seeded {fork}:{branch} at {sha}")
        return True
    print(f"Could not seed {fork}:{branch} at {sha}: {resp.status_code} {resp.text[:200]}")
    return False


def delete_branch(session: PersonalRequester, fork: str, branch: str) -> bool:
    """Delete `branch` from `fork`. A branch that is already gone counts as deleted."""
    try:
        resp = session.personal_request(
            "DELETE",
            f"{API}/repos/{fork}/git/refs/heads/{branch}",
            raise_for_status=False,
        )
    except Exception as e:
        print(f"Could not delete {fork}:{branch}: {e}")
        return False
    # 422 "Reference does not exist" and 404 both mean someone got there first.
    if resp.status_code in (204, 404, 422):
        print(f"Deleted {fork}:{branch} ({resp.status_code})")
        return True
    print(f"Could not delete {fork}:{branch}: {resp.status_code} {resp.text[:200]}")
    return False


def delete_forks_of(
    session: PersonalRequester, account: str, owners: Iterable[str], keep: Iterable[str] = ()
) -> list:
    """Delete `account`'s forks whose upstream repository belongs to one of `owners`.

    Used once the app has been uninstalled from those owners: the forks only
    ever held the bot's backport branches. Owners in `keep` (those that still
    have an installation) are never touched, whatever `owners` says. Matching is
    case-insensitive. Returns the full names of the forks deleted.
    """
    keep_set = {k.lower() for k in keep}
    targets = {o.lower() for o in owners} - keep_set
    if not targets:
        return []

    names: list = []
    page = 1
    while True:
        resp = session.personal_request(
            "GET", f"{API}/users/{account}/repos?type=owner&per_page=100&page={page}"
        )
        repos = resp.json()
        names.extend(r["name"] for r in repos if r.get("fork"))
        if len(repos) < 100:
            break
        page += 1

    deleted: list = []
    for name in names:
        fork = f"{account}/{name}"
        try:
            parent = session.personal_request("GET", f"{API}/repos/{fork}").json().get("parent")
        except Exception as e:
            print(f"[uninstall] could not look at {fork}: {e!r}")
            continue
        if not parent:
            continue
        upstream = parent["full_name"]
        if upstream.split("/")[0].lower() not in targets:
            continue
        try:
            resp = session.personal_request("DELETE", f"{API}/repos/{fork}", raise_for_status=False)
        except Exception as e:
            print(f"[uninstall] could not delete fork {fork} (of {upstream}): {e!r}")
            continue
        if resp.status_code in (204, 404):
            print(f"[uninstall] deleted fork {fork} (of {upstream})")
            deleted.append(fork)
        else:
            # 403 here usually means the token lacks the delete_repo scope.
            print(
                f"[uninstall] could not delete fork {fork} (of {upstream}): "
                f"{resp.status_code} {resp.text[:200]}"
            )
    print(f"[uninstall] deleted {len(deleted)} fork(s) of {', '.join(sorted(targets))}")
    return deleted


def bot_backport_branch(
    pull_request: dict, personal_account_name: Optional[str]
) -> Optional[Tuple[str, str]]:
    """Return `(fork_full_name, branch)` if this PR is one of the bot's backports, else None.

    Only branches the bot itself named, on the bot's own fork, qualify:
    anything else belongs to a person.
    """
    if not personal_account_name:
        return None
    head = pull_request.get("head") or {}
    repo = head.get("repo") or {}
    owner = (repo.get("owner") or {}).get("login", "")
    branch = head.get("ref") or ""
    if owner.lower() != personal_account_name.lower():
        return None
    if not branch.startswith(BACKPORT_PREFIX):
        return None
    return repo["full_name"], branch

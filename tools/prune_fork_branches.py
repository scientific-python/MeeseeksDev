#!/usr/bin/env python
"""Delete the bot's old backport branches from its forks.

The bot pushes every backport to `<account>/<repo>` as
`auto-backport-of-pr-<n>-on-<branch>` and, until it learned to delete them
when their Pull Request closes, never removed them. This removes the ones
that no open Pull Request uses any more.

    PERSONAL_ACCOUNT_NAME=MeeseeksMachine PERSONAL_ACCOUNT_TOKEN=... \\
        python tools/prune_fork_branches.py [repo ...] [--delete]

Without --delete it only prints what it would delete. Without repo names it
goes through every fork the account owns.
"""

import argparse
import os
import sys
import time

import httpx

API = "https://api.github.com"
PREFIX = "auto-backport-of-pr-"


def pages(client, url, **params):
    params.setdefault("per_page", 100)
    while url:
        resp = client.get(url, params=params)
        resp.raise_for_status()
        yield from resp.json()
        url = resp.links.get("next", {}).get("url")
        params = {}  # the next link already carries them


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("repos", nargs="*", help="fork names (default: every fork)")
    parser.add_argument("--delete", action="store_true", help="actually delete")
    parser.add_argument("--pause", type=float, default=1.0, help="seconds between deletes")
    args = parser.parse_args()

    account = os.environ["PERSONAL_ACCOUNT_NAME"]
    headers = {
        "Authorization": f"token {os.environ['PERSONAL_ACCOUNT_TOKEN']}",
        "Accept": "application/vnd.github+json",
    }
    with httpx.Client(headers=headers, timeout=30) as client:
        names = args.repos or [
            r["name"]
            for r in pages(client, f"{API}/users/{account}/repos", type="owner")
            if r["fork"]
        ]
        total = 0
        for name in names:
            fork = client.get(f"{API}/repos/{account}/{name}").raise_for_status().json()
            parent = fork.get("parent", {}).get("full_name")
            if not parent:
                print(f"{account}/{name}: not a fork, skipped")
                continue
            branches = [
                b["name"]
                for b in pages(client, f"{API}/repos/{account}/{name}/branches")
                if b["name"].startswith(PREFIX)
            ]
            # Branches still used by an open Pull Request on the parent are kept.
            in_use = {
                p["head"]["ref"]
                for p in pages(client, f"{API}/repos/{parent}/pulls", state="open")
                if (p["head"].get("repo") or {}).get("owner", {}).get("login", "").lower()
                == account.lower()
            }
            stale = [b for b in branches if b not in in_use]
            print(
                f"{account}/{name} (fork of {parent}): {len(branches)} backport branches, "
                f"{len(branches) - len(stale)} with an open PR, {len(stale)} to delete"
            )
            total += len(stale)
            if not args.delete:
                continue
            for branch in stale:
                resp = client.delete(f"{API}/repos/{account}/{name}/git/refs/heads/{branch}")
                if resp.status_code not in (204, 422):
                    print(f"  {branch}: {resp.status_code} {resp.text[:200]}", file=sys.stderr)
                time.sleep(args.pause)
        print(f"{'Deleted' if args.delete else 'Would delete'} {total} branches")
    return 0


if __name__ == "__main__":
    sys.exit(main())

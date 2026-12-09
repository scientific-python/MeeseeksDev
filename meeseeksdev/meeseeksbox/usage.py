"""
Count which commands are used, where, and how they were allowed.

Meant to run for a few weeks, to find features that can be retired. Counts are
kept in memory and posted as a comment on a GitHub issue (``USAGE_REPORT_ISSUE``,
e.g. ``MeeseeksBox/logs#1``) every few hours and at shutdown, so that dyno
restarts lose (almost) nothing. Each comment holds the counts since the
previous one: totals are the sum over all comments.

No user names are recorded, only counts per (command, repository, source,
how it was allowed).
"""

import json
import re
import threading
import time
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Optional

# How a command was allowed, or not.
PERMISSION = "permission"  # GitHub permission on the repository was enough
SUPERUSER = "superuser"  # SUPERUSERS config var
PR_AUTHOR = "pr-author"  # author of the PR, for commands that let authors in
YAML_USER = "yaml-user"  # .meeseeksdev.yml, `users.<name>.can`
YAML_EVERYONE = "yaml-everyone"  # .meeseeksdev.yml, `special.everyone.can`
DENIED = "denied"
UNKNOWN_COMMAND = "unknown-command"

# Where the command came from.
COMMENT = "comment"
ON_MERGE = "on-merge"

_ISSUE_RE = re.compile(
    r"^(?:https://github\.com/)?(?P<org>[\w.-]+)/(?P<repo>[\w.-]+)(?:#|/issues/)(?P<number>\d+)/?$"
)


def parse_issue(value: str) -> Optional[tuple]:
    """``org/repo#1`` or ``https://github.com/org/repo/issues/1`` -> (org, repo, 1)."""
    m = _ISSUE_RE.match(value.strip())
    if not m:
        return None
    return m["org"], m["repo"], int(m["number"])


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class UsageRecorder:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: Counter = Counter()
        self._since = _now()

    def record(self, *, command: str, repo: str, source: str, allowed_by: str) -> None:
        key = (command, repo, source, allowed_by)
        with self._lock:
            self._counts[key] += 1
        # One greppable line per command, for live checks in the logs.
        print(
            "usage:",
            json.dumps(
                {"command": command, "repo": repo, "source": source, "allowed_by": allowed_by}
            ),
        )

    def take(self) -> tuple:
        """Return (since, until, counts) and start a new period."""
        with self._lock:
            counts, self._counts = self._counts, Counter()
            since, self._since = self._since, _now()
        return since, self._since, counts

    def give_back(self, since: str, counts: Counter) -> None:
        """Merge counts back after a failed report, so they go in the next one."""
        with self._lock:
            self._counts.update(counts)
            self._since = min(self._since, since)


def format_report(since: str, until: str, counts: Counter, reason: str) -> str:
    rows = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    lines = [
        f"Usage from {since} to {until} ({reason}).",
        "",
        "| command | repository | source | allowed by | count |",
        "| --- | --- | --- | --- | ---: |",
    ]
    for (command, repo, source, allowed_by), n in rows:
        lines.append(f"| `{command}` | {repo} | {source} | {allowed_by} | {n} |")
    data = {
        "since": since,
        "until": until,
        "reason": reason,
        "counts": [
            {"command": c, "repo": r, "source": s, "allowed_by": a, "count": n}
            for (c, r, s, a), n in rows
        ],
    }
    lines += [
        "",
        "<details><summary>data</summary>",
        "",
        "```json",
        json.dumps(data, indent=1),
        "```",
        "",
        "</details>",
    ]
    return "\n".join(lines)


def report(recorder: UsageRecorder, auth: Any, target: str, reason: str) -> bool:
    """Post the counts since the last report as a comment on `target`.

    Nothing is posted when there is nothing to report. Returns whether the
    counts were reported (or there were none); on failure they are kept for
    the next report.
    """
    since, until, counts = recorder.take()
    if not counts:
        return True
    parsed = parse_issue(target)
    if not parsed:
        print(f"usage: cannot parse USAGE_REPORT_ISSUE {target!r}, not reporting")
        recorder.give_back(since, counts)
        return False
    org, repo, number = parsed
    started = time.monotonic()
    try:
        session = auth.get_session(f"{org}/{repo}")
        if session is None:
            raise RuntimeError(f"the app is not installed on {org}/{repo}")
        session.post_comment(
            f"https://api.github.com/repos/{org}/{repo}/issues/{number}/comments",
            format_report(since, until, counts, reason),
        )
    except Exception as e:
        print(f"usage: could not report to {target}: {e!r}; keeping counts")
        recorder.give_back(since, counts)
        return False
    print(
        f"usage: reported {sum(counts.values())} command(s) to {target} "
        f"in {time.monotonic() - started:.1f}s"
    )
    return True


recorder = UsageRecorder()

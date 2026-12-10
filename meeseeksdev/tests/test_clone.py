"""Partial clones (`--filter=blob:none`) still support what commands do in them."""

import subprocess

import pytest

from ..meeseeksbox.commands import clone


def git(*args, cwd):
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def origin(tmp_path):
    """A repository with `main` and a `1.x` branch, served with filters enabled."""
    path = tmp_path / "origin"
    path.mkdir()
    git("init", "-q", "-b", "main", cwd=path)
    git("config", "user.email", "test@example.com", cwd=path)
    git("config", "user.name", "Test", cwd=path)
    git("config", "uploadpack.allowFilter", "true", cwd=path)
    git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=path)
    (path / "a.txt").write_text("a\n")
    (path / "b.txt").write_text("b\n")
    git("add", ".", cwd=path)
    git("commit", "-q", "-m", "first", cwd=path)
    git("branch", "1.x", cwd=path)
    (path / "a.txt").write_text("a fixed\n")
    git("commit", "-q", "-am", "fix a", cwd=path)
    (path / "b.txt").write_text("b changed on main\n")
    git("commit", "-q", "-am", "change b", cwd=path)
    return path


def test_clone_is_partial_and_backport_works(origin, tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)

    clone(f"file://{origin}").check_returncode()
    repo = work / "origin"
    assert git("config", "remote.origin.partialclonefilter", cwd=repo) == "blob:none"

    # What safe_backport does: work branch from the target, cherry-pick a commit.
    fix = git("rev-parse", "main~1", cwd=origin)
    git("fetch", "-q", "origin", "refs/heads/1.x:workbranch", cwd=repo)
    git("checkout", "-q", "workbranch", cwd=repo)
    git("fetch", "-q", "origin", fix, cwd=repo)
    git("-c", "user.email=t@e.com", "-c", "user.name=T", "cherry-pick", "-x", fix, cwd=repo)
    assert (repo / "a.txt").read_text() == "a fixed\n"
    assert (repo / "b.txt").read_text() == "b\n"


def test_forced_checkout_recovers_from_conflicted_backport(origin, tmp_path, monkeypatch):
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.chdir(work)
    clone(f"file://{origin}").check_returncode()
    repo = work / "origin"

    git("checkout", "-q", "-b", "workbranch", "origin/1.x", cwd=repo)
    (repo / "b.txt").write_text("b changed on 1.x\n")
    git("-c", "user.email=t@e.com", "-c", "user.name=T", "commit", "-q", "-am", "b", cwd=repo)
    conflicting = git("rev-parse", "origin/main", cwd=repo)
    with pytest.raises(subprocess.CalledProcessError):
        git("-c", "user.email=t@e.com", "-c", "user.name=T", "cherry-pick", conflicting, cwd=repo)

    # Next backport in the same clone: a plain checkout refuses...
    with pytest.raises(subprocess.CalledProcessError):
        git("checkout", "main", cwd=repo)
    # ...the forced one (what safe_backport now does) gets the clone back.
    git("checkout", "-f", "main", cwd=repo)
    git("reset", "--hard", "origin/main", cwd=repo)
    assert git("status", "--porcelain", cwd=repo) == ""
    assert not (repo / ".git" / "CHERRY_PICK_HEAD").exists()

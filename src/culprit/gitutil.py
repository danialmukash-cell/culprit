"""Thin, well-behaved wrapper around the ``git`` CLI used by tools and the demo generator."""

from __future__ import annotations

import os
import re
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator


class GitError(RuntimeError):
    pass


def redact(text: str) -> str:
    """Drop ``user:password@`` from every URL in ``text``."""
    return re.sub(r"://[^/\s]*@", "://", text)


@dataclass
class CommitInfo:
    sha: str
    short: str
    author: str
    date: str
    subject: str
    files: list[str]
    parents: list[str]

    def to_dict(self) -> dict:
        return {
            "sha": self.sha,
            "short": self.short,
            "author": self.author,
            "date": self.date,
            "subject": self.subject,
            "files": self.files,
            "parents": [parent[:12] for parent in self.parents],
        }


def run_git(
    repo: Path | str, *args: str, check: bool = True, env: dict | None = None, timeout: int = 120
) -> str:
    """Run a git command inside ``repo`` and return stdout (stripped)."""
    full_env = {**os.environ, **(env or {})}
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        env=full_env,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        raise GitError(redact(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}"))
    return proc.stdout.strip()


def is_repo(path: Path | str) -> bool:
    try:
        return run_git(path, "rev-parse", "--is-inside-work-tree") == "true"
    except (GitError, FileNotFoundError, NotADirectoryError):
        return False


def resolve_sha(repo: Path | str, ref: str) -> str:
    try:
        return run_git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}")
    except GitError as exc:
        raise GitError(f"unknown ref '{ref}'") from exc


def short_sha(repo: Path | str, ref: str) -> str:
    return run_git(repo, "rev-parse", "--short", ref)


def current_branch(repo: Path | str) -> str:
    return run_git(repo, "rev-parse", "--abbrev-ref", "HEAD")


def resolve_base_branch(repo: Path | str, preferred: str, configured: bool = True) -> str:
    """The branch a fix starts from: ``preferred`` if it exists, else origin's default, else the current one.

    origin's copy of ``preferred`` counts only when someone ``configured`` the name. After a rename upstream,
    an outdated origin/main stays in every clone that is not pruned, and it must not win by default.
    """
    candidates = [preferred]
    if configured:
        candidates.append(f"origin/{preferred}")
    try:
        remote = run_git(repo, "symbolic-ref", "--short", "refs/remotes/origin/HEAD")  # e.g. origin/master
        candidates += [remote.removeprefix("origin/"), remote]
    except GitError:
        pass
    for ref in candidates:
        try:
            resolve_sha(repo, ref)
            return ref
        except GitError:
            continue
    return current_branch(repo)


def log_range(repo: Path | str, good_ref: str, bad_ref: str) -> list[CommitInfo]:
    """Commits reachable from ``bad_ref`` but not ``good_ref``, oldest first."""
    # Shas, not the caller's refs: git would parse a ref like "--output=file" as an option.
    good, bad = resolve_sha(repo, good_ref), resolve_sha(repo, bad_ref)
    sep = "\x1f"
    out = run_git(
        repo,
        "log",
        "--reverse",
        f"--format=%H{sep}%h{sep}%P{sep}%an{sep}%ad{sep}%s",
        "--date=short",
        "--name-only",
        f"{good}..{bad}",
    )
    commits: list[CommitInfo] = []
    current: CommitInfo | None = None
    for line in out.splitlines():
        if sep in line:
            sha, short, parents, author, date, subject = line.split(sep)
            current = CommitInfo(sha, short, author, date, subject, files=[], parents=parents.split())
            commits.append(current)
        elif line.strip() and current is not None:
            current.files.append(line.strip())
    return commits


def show_commit(repo: Path | str, ref: str, max_chars: int = 6000) -> dict:
    """Commit metadata plus a (possibly truncated) unified diff."""
    sha = resolve_sha(repo, ref)
    meta = run_git(repo, "show", "-s", "--format=%h%n%an%n%ad%n%s%n%b", "--date=short", sha)
    lines = meta.splitlines()
    short, author, date, subject = lines[0], lines[1], lines[2], lines[3]
    body = "\n".join(lines[4:]).strip()
    stat = run_git(repo, "show", "--stat", "--format=", sha)
    diff = run_git(repo, "show", "--format=", "--no-color", "--unified=3", sha)
    truncated = len(diff) > max_chars
    if truncated:
        diff = diff[:max_chars] + f"\n... [diff truncated at {max_chars} chars; use read_file for full files]"
    return {
        "sha": sha,
        "short": short,
        "author": author,
        "date": date,
        "subject": subject,
        "body": body,
        "stat": stat,
        "diff": diff,
        "diff_truncated": truncated,
    }


def read_file_at(repo: Path | str, path: str, ref: str = "HEAD") -> str:
    try:
        return run_git(repo, "show", f"{resolve_sha(repo, ref)}:{path}")
    except GitError as exc:
        raise GitError(f"cannot read '{path}' at '{ref}': {exc}") from exc


def add_worktree(repo: Path | str, dest: Path, ref: str, new_branch: str | None = None) -> Path:
    dest = Path(dest).resolve()  # git resolves relative paths against the repo, not our cwd
    dest.parent.mkdir(parents=True, exist_ok=True)
    if dest.exists():
        return dest
    if new_branch:
        run_git(repo, "worktree", "add", "-b", new_branch, str(dest), ref)
    else:
        run_git(repo, "worktree", "add", "--detach", str(dest), ref)
    return dest


def remove_worktree(repo: Path | str, dest: Path) -> None:
    try:
        run_git(repo, "worktree", "remove", "--force", str(dest))
    except GitError:
        pass


def prune_worktrees(repo: Path | str) -> None:
    try:
        run_git(repo, "worktree", "prune")
    except GitError:
        pass


@contextmanager
def fresh_checkout(repo: Path | str, parent: Path, ref: str, tree: str | None = None) -> Iterator[Path]:
    """A new checkout of ``ref`` (with the files of ``tree``, if given) that is deleted afterwards.

    What an earlier run left behind cannot change the result in it, and a file that some program still holds
    open cannot block the next run.
    """
    dest = add_worktree(repo, parent / f"{ref[:12]}-{uuid.uuid4().hex[:6]}", ref)
    try:
        if tree:
            run_git(dest, "read-tree", "--reset", "-u", "--no-recurse-submodules", tree)
        yield dest
    finally:
        remove_worktree(repo, dest)


def changed_paths(repo: Path | str, before: str, after: str) -> list[tuple[str, str]]:
    """(status, path) of every file that differs between two trees; the status "A" means that it is new."""
    out = run_git(repo, "diff-tree", "-r", "--no-renames", "--name-status", "-z", before, after)
    fields = out.split("\0")
    return list(zip(fields[::2], fields[1::2]))


def commit_tree(worktree: Path | str, tree: str, message: str) -> str:
    """Commit exactly the files of ``tree``, whatever else lies in the worktree. Commit hooks run as usual."""
    head = run_git(worktree, "rev-parse", "HEAD")
    run_git(worktree, "read-tree", tree)
    _commit(worktree, message)
    if changed := changed_paths(worktree, tree, "HEAD"):
        run_git(worktree, "reset", "-q", "--soft", head)
        raise GitError(f"a git hook of the repository changed {', '.join(path for _, path in changed)}")
    return run_git(worktree, "rev-parse", "HEAD")


def commit_all(repo: Path | str, message: str) -> str:
    run_git(repo, "add", "-A")
    _commit(repo, message)
    return run_git(repo, "rev-parse", "HEAD")


def _commit(repo: Path | str, message: str) -> None:
    run_git(
        repo,
        "-c",
        "user.name=Culprit",
        "-c",
        "user.email=culprit@example.com",
        "commit",
        "-q",
        "-m",
        message,
        "--author=Culprit <culprit@example.com>",
    )


def diff_worktree(worktree: Path | str) -> str:
    """Unified diff of uncommitted changes (including new files) in a worktree."""
    run_git(worktree, "add", "-N", "-A")  # make new files show up in the diff
    return run_git(worktree, "diff", "--no-color")


def remote_url(repo: Path | str) -> str | None:
    try:
        return run_git(repo, "remote", "get-url", "origin") or None
    except GitError:
        return None

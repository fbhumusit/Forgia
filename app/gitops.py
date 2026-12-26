# SPDX-FileCopyrightText: 2026 Maurizio Girometti
# SPDX-License-Identifier: AGPL-3.0-only
"""Checkout of the project repository for a branch."""
import asyncio
import secrets
from collections.abc import Callable
from pathlib import Path

from .config import settings
from .models import Project


def repo_url(p: Project) -> str:
    if p.git_token:
        return f"https://x-access-token:{p.git_token}@github.com/{p.repo}.git"
    return plain_url(p)


def plain_url(p: Project) -> str:
    """The repository's address without the token: the one saved in the checkout, which the branch's
    Odoo, its Shell and its online editor can read. The token only travels on the git command line."""
    return f"https://github.com/{p.repo}.git"


def submodule_auth(p: Project) -> list[str]:
    """git -c options that let private GitHub submodules use the project's token, like the deploy key
    of Odoo.sh: https://github.com/..., git@github.com:... and ssh://git@github.com/... are rewritten to
    HTTPS with the token, for that command only (git passes -c on to the submodule clones; nothing is
    saved in the checkout). The token must reach those repositories too."""
    if not p.git_token:
        return []
    base = f"url.https://x-access-token:{p.git_token}@github.com/.insteadOf="
    return [x for src in ("https://github.com/", "git@github.com:", "ssh://git@github.com/")
            for x in ("-c", base + src)]


# The online editor hands the checkout to the odoo user: git (root here) must accept it anyway.
GIT_ENV = {"GIT_TERMINAL_PROMPT": "0", "PATH": "/usr/bin:/bin:/usr/local/bin",
           "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}


async def _git(args: list[str], log: Callable[[str], None], secret: str | None, cwd: Path | None = None) -> str:
    proc = await asyncio.create_subprocess_exec(
        "git", *args, cwd=cwd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        env=GIT_ENV)
    out = (await proc.communicate())[0].decode(errors="replace")
    if secret:
        out = out.replace(secret, "***")
    for line in out.splitlines():
        log("git: " + line)
    if proc.returncode != 0:
        cmd = next((x for i, x in enumerate(args) if not x.startswith("-") and (i == 0 or args[i - 1] != "-c")), "")
        raise RuntimeError(f"git {cmd} failed")
    return out


async def checkout(p: Project, branch: str, dest: Path, commit: str | None,
                   log: Callable[[str], None]) -> tuple[str, str, str]:
    """Return (sha, author, subject) of the checked-out revision."""
    if not p.repo:
        dest.mkdir(parents=True, exist_ok=True)
        log("No repository linked: standard modules only.")
        return "", "", "nessun repository"
    if settings.runtime == "fake":
        dest.mkdir(parents=True, exist_ok=True)
        sha = commit or secrets.token_hex(20)
        log(f"(simulated) checkout {p.repo}@{branch} {sha[:7]}")
        return sha, "simulato", f"commit simulato su {branch}"

    url, tok = repo_url(p), p.git_token
    if not (dest / ".git").exists():
        dest.parent.mkdir(parents=True, exist_ok=True)
        log(f"Cloning {p.repo} ({branch})")
        await _git(["clone", "--depth", "50", "--branch", branch, url, str(dest)], log, tok)
        await _git(["remote", "set-url", "origin", plain_url(p)], log, tok, dest)
    else:
        await _git(["remote", "set-url", "origin", plain_url(p)], log, tok, dest)
        await _git(["fetch", "--depth", "50", url, branch], log, tok, dest)
        await _git(["checkout", "-f", "FETCH_HEAD"], log, tok, dest)
    if commit:
        await _git(["fetch", "--depth", "50", url, commit], log, tok, dest)
        await _git(["checkout", "-f", commit], log, tok, dest)
    if (dest / ".gitmodules").is_file():
        auth = submodule_auth(p)
        log("Submodules: " + ("downloading them with the project token" if auth else "downloading them without a token (public only)"))
        await _git(auth + ["submodule", "sync", "--recursive"], log, tok, dest)
        try:
            await _git(auth + ["submodule", "update", "--init", "--recursive", "--depth", "1"], log, tok, dest)
        except RuntimeError as e:
            raise RuntimeError("submodules not downloaded: for a private one the project token must have "
                               "access to its repository too (Contents: read)") from e
    info = (await _git(["log", "-1", "--format=%H%x1f%an%x1f%s"], lambda _: None, tok, dest)).strip()
    sha, author, subject = (info.split("\x1f") + ["", "", ""])[:3]
    return sha, author, subject


async def branch_exists(p: Project, branch: str) -> bool:
    """Whether the branch exists on GitHub (checked before moving an instance onto it)."""
    if not p.repo or settings.runtime == "fake":
        return True
    out = await _git(["ls-remote", "--heads", repo_url(p), branch], lambda _: None, p.git_token)
    return any(line.split("\t")[-1].strip() == f"refs/heads/{branch}" for line in out.splitlines())


async def changed_paths(p: Project, dest: Path, old: str | None, new: str | None,
                        log: Callable[[str], None]) -> list[str] | None:
    """Files changed between two commits of the checkout (paths relative to the repository root).
    None when the difference cannot be computed (no previous commit, history rewritten by a
    force push, commit no longer on GitHub...): the caller then updates every module."""
    if not p.repo or settings.runtime == "fake" or not old or not new:
        return None
    if old == new:
        return []
    tok = p.git_token
    quiet = lambda _: None  # noqa: E731
    try:
        await _git(["cat-file", "-e", f"{old}^{{commit}}"], quiet, tok, dest)
    except RuntimeError:
        try:  # older than the shallow history: fetch it
            await _git(["fetch", "--depth", "50", repo_url(p), old], quiet, tok, dest)
        except RuntimeError:
            log(f"Previous commit {old[:7]} not found on GitHub")
            return None
    try:
        out = await _git(["-c", "core.quotepath=off", "diff", "--name-only", "--no-renames", old, new],
                         quiet, tok, dest)
    except RuntimeError:
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]

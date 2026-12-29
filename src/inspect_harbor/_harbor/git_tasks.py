"""Download tasks that live in git repositories.

Follows the approach Harbor uses: one shallow, blob-less clone per
repository with a sparse checkout of just the requested task paths, then a
copy of each task directory into the local cache. Copies are staged and
renamed into place, and symlinks are materialised only when they stay inside
the task, so a repository cannot pull host files into the cache.

Design notes:

- A commit is checked when the spec is built. It must start with a letter,
  digit or ``_`` and hold only letters, digits, ``.``, ``_``, ``/`` and ``-``,
  without ``..``. It is passed to git after ``--end-of-options`` and resolved
  to a full sha before ``git checkout``, so git never reads it as an option.
  A commit of 40 or 64 hex characters is checked out as that commit, never as
  a branch or tag of that name; one of the wrong length for the repository is
  an error.
  The pattern is narrower than git's own rules for ref names: a branch named
  ``release+1`` cannot be given as the commit (maintainer decision,
  2026-12-21).
- A URL the user typed (``task_git_url``) may name any repository git can
  clone, including a local one. A URL read from a registry makes a
  ``remote_only`` spec: it must be an ``http``, ``https``, ``ssh`` or ``git``
  remote. The rule is the same for a registry fetched by URL and one read
  from a local file (maintainer decision, 2026-12-21).
- Each git command for a ``remote_only`` spec is confined: it runs with git's
  ``file`` and ``ext`` transports turned off, and
  ``GIT_PROTOCOL_FROM_USER=0`` tells git the URL was not typed by the user,
  so a remote helper the git configuration says nothing about is refused.
  Git's transport policy is otherwise the user's (maintainer decision,
  2026-12-21). A ``GIT_ALLOW_PROTOCOL`` already in the environment is
  narrowed to the four network transports. Without one the git configuration
  decides: a transport it forbids is not started, and a helper it allows is.
- The last component of a task's path names its cache directory, and that
  path is written into a compose config. ``$``, ``{``, ``}`` and ``:`` mean
  something there, and Docker's build may rewrite a character that is not
  printable ASCII, so each is written as ``_`` in the directory name.
  ``GitTaskSpec.name`` keeps the name as it is in the repository.
"""

import asyncio
import logging
import os
import re
import shutil
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from inspect_harbor._harbor.cache import cache_root, stable_key

logger = logging.getLogger(__name__)

_GIT_COMMIT_RE = re.compile(r"^[0-9a-fA-F]{40}$|^[0-9a-fA-F]{64}$")
# What a commit may look like. A sha and ``HEAD`` fit; a leading ``-`` does not.
_GIT_REVISION_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/-]*")
_NETWORK_PROTOCOLS = ("http", "https", "git", "ssh")
_NO_LOCAL_TRANSPORTS = (
    "-c",
    "protocol.file.allow=never",
    "-c",
    "protocol.ext.allow=never",
)
# ``scheme://[user@]host[:port][/path]`` for the schemes above.
_NETWORK_URL_RE = re.compile(
    r"(?:https?|git|ssh)://"
    r"(?:[^\s/@-][^\s/@]*@)?"
    r"(?:[A-Za-z0-9][A-Za-z0-9._-]*|\[[0-9A-Fa-f:.]+\])"
    r"(?::[0-9]+)?(?:/\S*)?"
)
# ``[user@]host:path``, git's scp-like form for ssh. A one-letter host is a
# Windows drive, ``host::`` is a remote helper and ``host://`` is a URL.
_SCP_URL_RE = re.compile(
    r"(?:[^\s/@:-][^\s/@:]*@)?[A-Za-z0-9][A-Za-z0-9._-]+:(?![:-]|//)\S+"
)
# Characters that Compose or Docker's build may not read as they are in a path.
_COMPOSE_CHARS_RE = re.compile(r"[${}:]|[^ -~]")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_URL_USERINFO_RE = re.compile(r"(?<=://)[^/@\s]+@")
# A rejected URL did not parse, so all of it before the last ``@`` is hidden,
# apart from a leading ``scheme://``.
_REJECTED_URL_USERINFO_RE = re.compile(r"\A([A-Za-z][A-Za-z0-9+.-]*://)?.*@", re.DOTALL)
_lfs_warning_logged = False


@dataclass(frozen=True)
class GitTaskSpec:
    """A task directory inside a git repository.

    Set ``remote_only`` when ``git_url`` was not typed by the user (a registry
    entry, for example). The URL must then name a network remote, and each git
    command that downloads the task is confined (see the design notes).

    Raises:
        ValueError: When ``path`` is absolute, empty, or contains ``..``; when
            ``git_commit_id`` does not fit the pattern in the design notes; or
            when ``git_url`` starts with ``-`` or, for a ``remote_only`` spec,
            is not a network remote.
    """

    git_url: str
    path: PurePosixPath
    git_commit_id: str | None = None
    remote_only: bool = False

    def __post_init__(self) -> None:
        """Reject values that could leave the checkout or be read as git options."""
        if self.path.is_absolute() or not self.path.parts or ".." in self.path.parts:
            raise ValueError(
                f"Git task path must be relative to the repository and must not "
                f"contain '..': {self.path.as_posix()!r}"
            )
        commit = self.git_commit_id
        if commit is not None and (
            _GIT_REVISION_RE.fullmatch(commit) is None or ".." in commit
        ):
            raise ValueError(
                f"Git commit must start with a letter, digit or '_' and contain only "
                f"letters, digits, '.', '_', '/' and '-', without '..': {commit!r}"
            )
        if self.git_url.startswith("-"):
            raise ValueError(
                f"Git URL must not start with '-': {_redact_rejected(self.git_url)!r}"
            )
        if self.remote_only and not _is_network_url(self.git_url):
            raise ValueError(
                f"Git URL must be an http://, https://, ssh:// or git:// URL, or a "
                f"[user@]host:path remote: {_redact_rejected(self.git_url)!r}"
            )

    @property
    def name(self) -> str:
        """Display name used for dataset filtering: the last path component."""
        return self.path.name

    def describe(self) -> str:
        """``url@commit:path`` for error messages, with credentials redacted."""
        return f"{redact_url(self.git_url)}@{self.git_commit_id or 'HEAD'}:{self.path}"


def is_resolved_commit(commit: str | None) -> bool:
    """Whether ``commit`` is a full sha (so a cached copy can be trusted)."""
    return commit is not None and _GIT_COMMIT_RE.match(commit) is not None


def redact_url(url: str) -> str:
    """Strip any ``user:token@`` from a URL before it reaches logs or errors."""
    return _URL_USERINFO_RE.sub("***@", url)


def clone_args(git_url: str, dest: Path) -> list[str]:
    """Arguments for the initial shallow, no-checkout clone.

    ``--filter=blob:none`` defers blob fetches to git's partial-clone
    protocol. Hugging Face's git server does not implement it, and a later
    ``git checkout`` on such a clone fails, so the filter is skipped there.
    """
    args = ["git", "clone"]
    if "huggingface.co" not in git_url:
        args.append("--filter=blob:none")
    args += ["--depth", "1", "--no-checkout", "--", git_url, str(dest)]
    return args


def target_dir(spec: GitTaskSpec) -> Path:
    """Where ``spec`` is cached: keyed by URL, commit, and path.

    The directory has the task's name, with ``_`` for some characters (see
    the design notes).
    """
    key = stable_key(spec.git_url, spec.git_commit_id or "", spec.path.as_posix())
    return cache_root() / "git" / key / _COMPOSE_CHARS_RE.sub("_", spec.path.name)


def is_cached(target: Path) -> bool:
    """Whether a cache directory holds a complete task (a ``task.toml``)."""
    return (target / "task.toml").is_file()


async def download_git_tasks(
    specs: list[GitTaskSpec], overwrite: bool = False
) -> list[Path]:
    """Download the given tasks and return their cached paths in input order.

    A cached copy is reused only when the spec pins a full commit sha and
    the directory holds a complete task; unpinned (HEAD) specs are always
    refreshed.

    Raises:
        RuntimeError: When a git command fails.
        ValueError: When the task directory contains links that escape it.
    """
    targets = {spec: target_dir(spec) for spec in specs}
    to_fetch = {
        spec: target
        for spec, target in targets.items()
        if overwrite
        or not is_resolved_commit(spec.git_commit_id)
        or not is_cached(target)
    }

    by_url: dict[str, list[tuple[GitTaskSpec, Path]]] = {}
    for spec, target in to_fetch.items():
        by_url.setdefault(spec.git_url, []).append((spec, target))
    for git_url, group in by_url.items():
        await _download_from_repo(git_url, group)

    return [targets[spec] for spec in specs]


def _is_network_url(git_url: str) -> bool:
    """Whether ``git_url`` names an http, https, ssh or git remote."""
    if _CONTROL_CHARS_RE.search(git_url):
        return False
    return (
        _NETWORK_URL_RE.fullmatch(git_url) is not None
        or _SCP_URL_RE.fullmatch(git_url) is not None
    )


def _redact_rejected(git_url: str) -> str:
    """A rejected URL for an error message, without what may be a credential."""
    return _REJECTED_URL_USERINFO_RE.sub(r"\g<1>***@", git_url)


def _confined_env() -> dict[str, str]:
    """The environment for a confined git command (see the design notes).

    ``GIT_ALLOW_PROTOCOL`` replaces git's configured policy, so one already in
    the environment is narrowed to the network transports.
    """
    env = {**os.environ, "GIT_PROTOCOL_FROM_USER": "0"}
    inherited = os.environ.get("GIT_ALLOW_PROTOCOL")
    if inherited is not None:
        allowed = [p for p in _NETWORK_PROTOCOLS if p in inherited.split(":")]
        env["GIT_ALLOW_PROTOCOL"] = ":".join(allowed)
    return env


async def _run_git(
    *args: str,
    cwd: Path | None = None,
    input: bytes | None = None,
    confined: bool = False,
) -> str:
    """Run a ``git ...`` command line; ``confined`` applies the transport limits."""
    env = None
    if confined:
        args = (args[0], *_NO_LOCAL_TRANSPORTS, *args[1:])
        env = _confined_env()
    process = await asyncio.create_subprocess_exec(
        *args,
        cwd=cwd,
        env=env,
        stdin=asyncio.subprocess.PIPE if input is not None else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await process.communicate(input)
    if process.returncode != 0:
        command = " ".join(redact_url(a) for a in args)
        raise RuntimeError(
            f"{command} failed with exit code {process.returncode}:\n"
            f"{redact_url(stderr.decode(errors='replace').strip())}"
        )
    return stdout.decode(errors="replace").strip()


async def _resolve_commit(repo_dir: Path, commit: str, confined: bool) -> str:
    """Resolve ``commit`` to the full sha that ``git checkout`` is given."""
    sha = ""
    if not is_resolved_commit(commit):
        # A local branch first, looked up by its exact ref: ``git checkout
        # <name>`` prefers it to a tag of the same name and ``git rev-parse
        # <name>`` does not. A full sha is never looked up as a branch.
        try:
            sha = await _run_git(
                "git",
                "show-ref",
                "--verify",
                "--hash",
                f"refs/heads/{commit}",
                cwd=repo_dir,
                confined=confined,
            )
        except RuntimeError:
            pass
    if not sha:
        sha = await _run_git(
            "git",
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{commit}^{{commit}}",
            cwd=repo_dir,
            confined=confined,
        )
    if not is_resolved_commit(sha):
        raise RuntimeError(f"git rev-parse did not resolve {commit!r} to a commit sha")
    if is_resolved_commit(commit) and len(sha) != len(commit):
        # Git read an id of the other hash length as a ref name.
        raise RuntimeError(f"{commit!r} is not an object id in this repository")
    return sha


def _repo_uses_lfs(repo_dir: Path) -> bool:
    gitattributes = repo_dir / ".gitattributes"
    if gitattributes.is_symlink() or not gitattributes.is_file():
        return False
    try:
        # The bytes, since the name is ASCII and the file may be in any encoding.
        return b"filter=lfs" in gitattributes.read_bytes()
    except OSError as exc:
        logger.warning("Could not read %s (%s); skipping LFS pull", gitattributes, exc)
        return False


async def _pull_lfs_files(
    repo_dir: Path, paths: list[PurePosixPath], confined: bool
) -> None:
    global _lfs_warning_logged
    if not _repo_uses_lfs(repo_dir):
        return
    if not shutil.which("git-lfs"):
        if not _lfs_warning_logged:
            logger.warning(
                "git-lfs is not installed; LFS-tracked task files will not be "
                "downloaded."
            )
            _lfs_warning_logged = True
        return
    include = ",".join(f"{p.as_posix()}/**" for p in paths)
    await _run_git(
        "git", "lfs", "pull", f"--include={include}", cwd=repo_dir, confined=confined
    )


def _materialize_tree(source_root: Path, destination: Path) -> None:
    """Copy a task tree, resolving symlinks that stay inside it.

    Ported from Harbor: links must be relative, resolve inside the task, and
    point at regular files or directories. Anything else is rejected so a
    repository cannot smuggle host files into the cache.
    """
    source_root = source_root.resolve(strict=True)

    def copy_entry(path: Path, dest: Path, active_dirs: frozenset[Path]) -> None:
        relative = path.relative_to(source_root) if path != source_root else Path(".")
        if path.is_symlink() and path.readlink().is_absolute():
            raise ValueError(f"Git task links must be relative: {relative}")
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            raise ValueError(f"Invalid git task link: {relative}") from exc
        if not resolved.is_relative_to(source_root):
            raise ValueError(f"Git task links must stay within the task: {relative}")
        mode = resolved.stat().st_mode
        if stat.S_ISDIR(mode):
            if resolved in active_dirs:
                raise ValueError(f"Cyclic git task directory: {relative}")
            dest.mkdir()
            for child in sorted(resolved.iterdir()):
                copy_entry(child, dest / child.name, active_dirs | {resolved})
            shutil.copystat(resolved, dest)
        elif stat.S_ISREG(mode):
            shutil.copy2(resolved, dest)
        else:
            raise ValueError(f"Unsupported git task entry: {relative}")

    copy_entry(source_root, destination, frozenset())


def _copy_task(repo_dir: Path, spec: GitTaskSpec, target: Path) -> None:
    """Stage a validated copy of the task and swap it into ``target``."""
    source = repo_dir / spec.path
    current = repo_dir
    for part in spec.path.parts:
        current = current / part
        if current.is_symlink():
            raise ValueError(
                f"Git task paths must not contain symlinks: {spec.describe()}"
            )
    if not source.is_dir():
        raise FileNotFoundError(
            f"Task directory not found in repository: {spec.describe()}"
        )

    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(dir=target.parent, prefix=f".{target.name}."))
    staged = staging / "task"
    try:
        _materialize_tree(source, staged)
        if target.is_symlink():
            target.unlink()
        elif target.exists():
            shutil.rmtree(target)
        staged.rename(target)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


async def _download_from_repo(
    git_url: str, specs: list[tuple[GitTaskSpec, Path]]
) -> None:
    """Clone ``git_url`` once and copy every requested task into place."""
    confined = any(spec.remote_only for spec, _ in specs)
    with tempfile.TemporaryDirectory() as tmp:
        repo_dir = Path(tmp) / "repo"
        await _run_git(*clone_args(git_url, repo_dir), confined=confined)
        sparse_paths = "\n".join(sorted({s.path.as_posix() for s, _ in specs}))
        await _run_git(
            "git",
            "sparse-checkout",
            "set",
            "--no-cone",
            "--stdin",
            cwd=repo_dir,
            input=sparse_paths.encode("utf-8"),
            confined=confined,
        )

        by_commit: dict[str | None, list[tuple[GitTaskSpec, Path]]] = {}
        for spec, target in specs:
            by_commit.setdefault(spec.git_commit_id, []).append((spec, target))

        # Unpinned specs first: once a sha is checked out HEAD is detached, and
        # a bare ``git checkout`` afterwards would hand them that sha's files.
        for commit in sorted(by_commit, key=lambda c: c is not None):
            group = by_commit[commit]
            if commit is None:
                await _run_git("git", "checkout", cwd=repo_dir, confined=confined)
            else:
                await _run_git(
                    "git",
                    "fetch",
                    "--depth",
                    "1",
                    "--end-of-options",
                    "origin",
                    commit,
                    cwd=repo_dir,
                    confined=confined,
                )
                # ``git checkout`` gets a full sha: not every git release
                # accepts ``--end-of-options`` there. ``^{commit}`` keeps git
                # from checking out a branch that is named after the sha.
                sha = await _resolve_commit(repo_dir, commit, confined)
                await _run_git(
                    "git",
                    "checkout",
                    f"{sha}^{{commit}}",
                    cwd=repo_dir,
                    confined=confined,
                )
            await _pull_lfs_files(repo_dir, [s.path for s, _ in group], confined)
            for spec, target in group:
                _copy_task(repo_dir, spec, target)

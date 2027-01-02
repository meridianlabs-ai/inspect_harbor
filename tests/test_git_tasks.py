"""Tests for downloading git-hosted tasks (uses a real local git repository)."""

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path, PurePosixPath
from typing import Any

import pytest
from helpers import make_task
from inspect_harbor._harbor import git_tasks
from inspect_harbor._harbor.git_tasks import (
    GitTaskSpec,
    clone_args,
    download_git_tasks,
    is_resolved_commit,
)
from inspect_harbor._harbor.task import load_harbor_tasks


def _git(*args: str, cwd: Path) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[str, str]:
    """A local repo with two tasks under ``tasks/``; returns ``(file_url, sha)``."""
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo_dir)
    _git("config", "user.email", "t@example.com", cwd=repo_dir)
    _git("config", "user.name", "Test", cwd=repo_dir)
    # Let a shallow fetch by full sha work over file:// like GitHub allows.
    _git("config", "uploadpack.allowAnySHA1InWant", "true", cwd=repo_dir)
    make_task(repo_dir / "tasks", dirname="t1", instruction="first")
    make_task(repo_dir / "tasks", dirname="t2", instruction="second")
    (repo_dir / "README.md").write_text("not a task\n", encoding="utf-8")
    _git("add", ".", cwd=repo_dir)
    _git("commit", "-q", "-m", "init", cwd=repo_dir)
    return f"file://{repo_dir}", _git("rev-parse", "HEAD", cwd=repo_dir)


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Point the task cache at a temp dir for every test."""
    cache = tmp_path / "cache"
    monkeypatch.setenv("INSPECT_HARBOR_CACHE_DIR", str(cache))
    return cache


async def test_download_head(repo: tuple[str, str], isolated_cache: Path) -> None:
    """A HEAD spec clones the repo and copies just the task directory."""
    url, _ = repo
    spec = GitTaskSpec(git_url=url, path=PurePosixPath("tasks/t1"))
    [path] = await download_git_tasks([spec])
    assert path.is_relative_to(isolated_cache / "git")
    assert spec.name == path.name == "t1"
    assert (path / "instruction.md").read_text(encoding="utf-8") == "first"
    assert (path / "tests" / "test.sh").exists()
    assert not (path.parent / "README.md").exists()


@pytest.mark.parametrize(
    "pinned,overwrite,refetched",
    [(True, False, False), (True, True, True), (False, False, True)],
)
async def test_refetch_policy(
    repo: tuple[str, str], pinned: bool, overwrite: bool, refetched: bool
) -> None:
    """Only a pinned, complete copy is served from cache; overwrite and HEAD refetch."""
    url, sha = repo
    spec = GitTaskSpec(
        git_url=url,
        path=PurePosixPath("tasks/t1"),
        git_commit_id=sha if pinned else None,
    )
    [path] = await download_git_tasks([spec])
    (path / "instruction.md").write_text("tampered", encoding="utf-8")
    [again] = await download_git_tasks([spec], overwrite=overwrite)
    assert again == path
    assert (path / "instruction.md").read_text(encoding="utf-8") == (
        "first" if refetched else "tampered"
    )


async def test_incomplete_cache_dir_is_not_a_hit(repo: tuple[str, str]) -> None:
    """A pinned target without a task.toml (interrupted copy) is refetched."""
    url, sha = repo
    spec = GitTaskSpec(git_url=url, path=PurePosixPath("tasks/t1"), git_commit_id=sha)
    target = git_tasks.target_dir(spec)
    (target / "tests").mkdir(parents=True)
    [path] = await download_git_tasks([spec])
    assert path == target
    assert (target / "task.toml").exists()


async def test_same_repo_cloned_once_and_order_preserved(
    repo: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Specs sharing a URL share one clone; results follow input order."""
    url, sha = repo
    specs = [
        GitTaskSpec(git_url=url, path=PurePosixPath("tasks/t2"), git_commit_id=sha),
        GitTaskSpec(git_url=url, path=PurePosixPath("tasks/t1"), git_commit_id=sha),
    ]
    calls: list[tuple[str, ...]] = []
    real = git_tasks._run_git

    async def spy(*args: str, **kwargs: object) -> str:
        calls.append(args)
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(git_tasks, "_run_git", spy)
    paths = await download_git_tasks(specs)
    assert [p.name for p in paths] == ["t2", "t1"]
    assert sum(1 for a in calls if a[:2] == ("git", "clone")) == 1


async def test_unpinned_spec_after_pinned_gets_head_content(
    repo: tuple[str, str],
) -> None:
    """A HEAD spec is not handed the files of a pinned sha from the same repo."""
    url, sha = repo
    repo_dir = Path(url.removeprefix("file://"))
    (repo_dir / "tasks" / "t2" / "instruction.md").write_text(
        "second v2", encoding="utf-8"
    )
    _git("commit", "-q", "-am", "v2", cwd=repo_dir)
    pinned = GitTaskSpec(git_url=url, path=PurePosixPath("tasks/t1"), git_commit_id=sha)
    head = GitTaskSpec(git_url=url, path=PurePosixPath("tasks/t2"))
    _, t2 = await download_git_tasks([pinned, head])
    assert (t2 / "instruction.md").read_text(encoding="utf-8") == "second v2"


@pytest.mark.parametrize(
    "link_target,expected",
    [
        # On Windows a path with no drive letter is not absolute, and the link
        # is refused as one that does not resolve.
        (
            "/etc/hostname",
            "Invalid git task link" if sys.platform == "win32" else "relative",
        ),
        ("..", "within the task"),
        ("missing-file", "Invalid git task link"),
        ("instruction.md", None),
    ],
)
def test_symlinks_are_contained(
    repo: tuple[str, str], link_target: str, expected: str | None
) -> None:
    """Links leaving the task are rejected; links inside it are materialised."""
    url, _ = repo
    repo_dir = Path(url.removeprefix("file://"))
    (repo_dir / "tasks" / "t1" / "link").symlink_to(link_target)
    _git("add", ".", cwd=repo_dir)
    _git("commit", "-q", "-m", "link", cwd=repo_dir)
    spec = GitTaskSpec(git_url=url, path=PurePosixPath("tasks/t1"))
    if expected is not None:
        with pytest.raises(ValueError, match=expected):
            asyncio.run(download_git_tasks([spec]))
        assert not git_tasks.target_dir(spec).exists()
        assert not list(git_tasks.target_dir(spec).parent.glob(".*"))
    else:
        [path] = asyncio.run(download_git_tasks([spec]))
        assert not (path / "link").is_symlink()
        assert (path / "link").read_text(encoding="utf-8") == "first"


@pytest.mark.parametrize("path", ["../escape", "/abs/path", ""])
def test_spec_rejects_paths_that_escape_the_repo(path: str) -> None:
    """Task paths must be relative and free of ``..``."""
    with pytest.raises(ValueError, match="relative"):
        GitTaskSpec(git_url="u", path=PurePosixPath(path))


@pytest.mark.parametrize(
    "commit,valid",
    [
        ("a" * 40, True),
        ("0" * 64, True),
        ("HEAD", True),
        ("main", True),
        ("release/v1.2-rc_1", True),
        ("_tmp", True),
        (".hidden", False),
        ("/main", False),
        ("--upload-pack=touch x", False),
        ("-f", False),
        ("", False),
        ("a b", False),
        ("a\nb", False),
        ("a" * 40 + "\n", False),
        ("main..dev", False),
        ("main:dev", False),
        ("+main", False),
        ("HEAD~1", False),
    ],
)
def test_spec_checks_the_commit_pattern(commit: str, valid: bool) -> None:
    """A commit outside the pattern raises when the spec is built."""
    path = PurePosixPath("t")
    if valid:
        spec = GitTaskSpec(git_url="u", path=path, git_commit_id=commit)
        assert spec.git_commit_id == commit
    else:
        with pytest.raises(ValueError, match="Git commit"):
            GitTaskSpec(git_url="u", path=path, git_commit_id=commit)


@pytest.mark.parametrize(
    "url,valid",
    [
        ("https://github.com/org/repo.git", True),
        ("http://git.internal:8080/org/repo", True),
        ("https://user:token@example.com/org/repo.git", True),
        ("ssh://git@example.com:2222/org/repo.git", True),
        ("git://example.com/org/repo.git", True),
        ("git@github.com:org/repo.git", True),
        ("example.com:/srv/git/repo.git", True),
        (".", False),
        ("repo", False),
        ("../repo", False),
        ("/srv/git/repo", False),
        ("./host:repo", False),
        ("C:/git/repo", False),
        ("file:///srv/git/repo", False),
        ("file://srv/repo", False),
        ("FILE:///srv/git/repo", False),
        ("HTTPS://github.com/org/repo", False),
        ("ext::sh -c true", False),
        ("ext::true", False),
        ("fd::3", False),
        ("foo://example.com/repo", False),
        ("git+ssh://example.com/repo", False),
        ("https://", False),
        ("https:///org/repo", False),
        ("ssh://-oProxyCommand=true/repo", False),
        ("ssh://-oProxyCommand=true@example.com/repo", False),
        ("-oProxyCommand=true@example.com:repo", False),
        ("git@-example.com:repo", False),
        ("git@example.com:-repo", False),
        ("--upload-pack=true", False),
        ("https://example.com/org/repo with space", False),
        ("https://example.com/org/repo\n", False),
        ("https://example.com/org/\x07repo", False),
        ("", False),
    ],
)
def test_remote_only_spec_accepts_only_network_urls(url: str, valid: bool) -> None:
    """A ``remote_only`` spec's URL must be written as a network remote."""
    path = PurePosixPath("t")
    if valid:
        assert GitTaskSpec(git_url=url, path=path, remote_only=True).git_url == url
    else:
        with pytest.raises(ValueError, match="Git URL"):
            GitTaskSpec(git_url=url, path=path, remote_only=True)


@pytest.mark.parametrize(
    "url,valid", [("./-repo", True), ("-repo", False), ("--upload-pack=true", False)]
)
def test_spec_rejects_urls_that_start_with_a_dash(url: str, valid: bool) -> None:
    """A URL the user typed may be a local path, but not one shaped like an option."""
    if valid:
        assert GitTaskSpec(git_url=url, path=PurePosixPath("t")).git_url == url
    else:
        with pytest.raises(ValueError, match="Git URL"):
            GitTaskSpec(git_url=url, path=PurePosixPath("t"))


@pytest.mark.parametrize(
    "url,shown",
    [
        (
            "https://user:dummy secret@example.invalid/r",
            "https://***@example.invalid/r",
        ),
        (
            "https://user:dummy@secret@example.invalid/r",
            "https://***@example.invalid/r",
        ),
        ("-u user:dummy-secret@example.invalid:r", "***@example.invalid:r"),
        ("file:///srv/repo", "file:///srv/repo"),
    ],
)
def test_rejected_url_is_shown_without_credentials(url: str, shown: str) -> None:
    """A URL that fails the check may hold a mistyped password; the error hides it."""
    with pytest.raises(ValueError, match="Git URL") as rejected:
        GitTaskSpec(git_url=url, path=PurePosixPath("t"), remote_only=True)
    assert repr(shown) in str(rejected.value)
    assert "secret" not in str(rejected.value)


@pytest.mark.parametrize(
    "url,commit",
    [("https://example.invalid/r", "-f"), ("--upload-pack=true", None)],
)
def test_option_shaped_task_parameters_fail_before_git_runs(
    monkeypatch: pytest.MonkeyPatch, url: str, commit: str | None
) -> None:
    """``task_git_url`` and ``task_git_commit_id`` are checked before any git call."""

    async def no_subprocess(*args: object, **_: object) -> None:
        raise AssertionError(f"a subprocess was started: {args}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_subprocess)
    with pytest.raises(ValueError, match="Git (commit|URL)"):
        load_harbor_tasks(path="tasks/t1", task_git_url=url, task_git_commit_id=commit)


async def test_commit_reaches_git_as_a_revision_not_an_option(
    repo: tuple[str, str], tmp_path: Path
) -> None:
    """Even with the spec's own check bypassed, git never runs a commit as an option."""
    url, _ = repo
    canary = tmp_path / "canary"
    spec = GitTaskSpec(git_url=url, path=PurePosixPath("tasks/t1"))
    object.__setattr__(spec, "git_commit_id", f"--upload-pack=touch {canary};#")
    with pytest.raises(RuntimeError, match="git fetch"):
        await download_git_tasks([spec])
    assert not canary.exists()


@pytest.mark.parametrize("commit", ["HEAD", "main"])
async def test_download_by_ref_name(
    repo: tuple[str, str], monkeypatch: pytest.MonkeyPatch, commit: str
) -> None:
    """``HEAD`` and the default branch download; ``git checkout`` gets the sha."""
    url, sha = repo
    spec = GitTaskSpec(
        git_url=url, path=PurePosixPath("tasks/t1"), git_commit_id=commit
    )
    calls: list[tuple[str, ...]] = []
    real = git_tasks._run_git

    async def spy(*args: str, **kwargs: object) -> str:
        calls.append(args)
        return await real(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(git_tasks, "_run_git", spy)
    [path] = await download_git_tasks([spec])
    assert (path / "instruction.md").read_text(encoding="utf-8") == "first"
    branch = ("show-ref", "--verify", "--hash", f"refs/heads/{commit}")
    plain = ("rev-parse", "--verify", "--end-of-options", f"{commit}^{{commit}}")
    lookups = ("fetch", "show-ref", "rev-parse", "checkout")
    assert [a[1:] for a in calls if a[1] in lookups] == [
        ("fetch", "--depth", "1", "--end-of-options", "origin", commit),
        *([branch] if commit == "main" else [branch, plain]),
        ("checkout", f"{sha}^{{commit}}"),
    ]


async def test_default_branch_wins_over_a_tag_of_the_same_name(
    repo: tuple[str, str],
) -> None:
    """The default branch's name gets the branch, as with ``git checkout``, not a tag."""
    repo_dir = Path(repo[0].removeprefix("file://"))
    _git("tag", "main", cwd=repo_dir)
    (repo_dir / "tasks" / "t1" / "instruction.md").write_text("later", encoding="utf-8")
    _git("commit", "-q", "-a", "-m", "later", cwd=repo_dir)
    spec = GitTaskSpec(
        git_url=str(repo_dir), path=PurePosixPath("tasks/t1"), git_commit_id="main"
    )
    [cached] = await download_git_tasks([spec])
    assert (cached / "instruction.md").read_text(encoding="utf-8") == "later"


async def test_pinned_sha_is_not_redirected_by_a_tag_named_after_it(
    repo: tuple[str, str],
) -> None:
    """A full sha gets that commit when the repository has tags named after it."""
    url, sha = repo
    repo_dir = Path(url.removeprefix("file://"))
    (repo_dir / "tasks" / "t1" / "instruction.md").write_text("later", encoding="utf-8")
    _git("commit", "-q", "-a", "-m", "later", cwd=repo_dir)
    _git("tag", f"refs/heads/{sha}", cwd=repo_dir)
    _git("tag", sha, cwd=repo_dir)
    spec = GitTaskSpec(git_url=url, path=PurePosixPath("tasks/t1"), git_commit_id=sha)
    [cached] = await download_git_tasks([spec])
    assert (cached / "instruction.md").read_text(encoding="utf-8") == "first"


async def test_pinned_sha_is_not_redirected_by_a_branch_named_after_it(
    repo: tuple[str, str],
) -> None:
    """A full sha gets that commit when the default branch is named after it."""
    url, sha = repo
    repo_dir = Path(url.removeprefix("file://"))
    _git("branch", "-m", sha, cwd=repo_dir)
    (repo_dir / "tasks" / "t1" / "instruction.md").write_text("later", encoding="utf-8")
    _git("commit", "-q", "-a", "-m", "later", cwd=repo_dir)
    spec = GitTaskSpec(git_url=url, path=PurePosixPath("tasks/t1"), git_commit_id=sha)
    [cached] = await download_git_tasks([spec])
    assert (cached / "instruction.md").read_text(encoding="utf-8") == "first"


@pytest.mark.parametrize("object_format,length", [("sha1", 64), ("sha256", 40)])
async def test_commit_id_of_the_other_hash_length_is_not_read_as_a_branch(
    tmp_path: Path, object_format: str, length: int
) -> None:
    """A full sha that the repository's hash cannot produce is refused."""
    repo_dir = tmp_path / "other"
    repo_dir.mkdir()
    _git("init", "-q", f"--object-format={object_format}", "-b", "main", cwd=repo_dir)
    _git("config", "user.email", "t@example.com", cwd=repo_dir)
    _git("config", "user.name", "Test", cwd=repo_dir)
    make_task(repo_dir / "tasks", dirname="t1", instruction="first")
    _git("add", ".", cwd=repo_dir)
    _git("commit", "-q", "-m", "init", cwd=repo_dir)
    name = "a" * length
    _git("branch", "-m", name, cwd=repo_dir)
    spec = GitTaskSpec(
        git_url=f"file://{repo_dir}", path=PurePosixPath("tasks/t1"), git_commit_id=name
    )
    with pytest.raises(RuntimeError, match="is not an object id in this repository"):
        await download_git_tasks([spec])


async def test_remote_only_spec_confines_git_to_network_transports(
    repo: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A network URL that git config rewrites to a local repository is refused."""
    url, _ = repo
    remote = "https://example.invalid/org/repo"
    # A backslash is an escape in git config, so a Windows path is written with "/".
    local = url.replace("\\", "/")
    config = tmp_path / "gitconfig"
    config.write_text(
        f'[protocol "file"]\n\tallow = always\n[url "{local}"]\n\tinsteadOf = {remote}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    path = PurePosixPath("tasks/t1")
    [cached] = await download_git_tasks([GitTaskSpec(git_url=remote, path=path)])
    assert (cached / "instruction.md").read_text(encoding="utf-8") == "first"
    confined = GitTaskSpec(git_url=remote, path=path, remote_only=True)
    with pytest.raises(RuntimeError, match="transport 'file' not allowed"):
        await download_git_tasks([confined], overwrite=True)


@pytest.mark.skipif(
    sys.platform == "win32", reason="a directory name cannot hold ':' on Windows"
)
async def test_remote_only_spec_naming_a_local_directory_is_refused_by_git(
    repo: tuple[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A URL of the ``host:path`` form that is also a local directory is not cloned."""
    url, _ = repo
    Path(url.removeprefix("file://")).rename(tmp_path / "example.invalid:repo")
    monkeypatch.chdir(tmp_path)
    path = PurePosixPath("tasks/t1")
    [cached] = await download_git_tasks(
        [GitTaskSpec(git_url="example.invalid:repo", path=path)]
    )
    assert (cached / "instruction.md").read_text(encoding="utf-8") == "first"
    confined = GitTaskSpec(git_url="example.invalid:repo", path=path, remote_only=True)
    with pytest.raises(RuntimeError, match="transport 'file' not allowed"):
        await download_git_tasks([confined], overwrite=True)


@pytest.mark.parametrize(
    "policy,helper,refused",
    [
        ("[protocol]\n\tallow = always\n", "ext", True),
        ("", "foo", True),
        ('[protocol "foo"]\n\tallow = always\n', "foo", False),
    ],
)
async def test_remote_only_spec_and_a_url_rewritten_to_a_helper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    helper: str,
    refused: bool,
) -> None:
    """``ext`` and a helper git config is silent on are refused; an allowed one runs."""
    canary = tmp_path / "canary"
    foo = tmp_path / "bin" / "git-remote-foo"
    foo.parent.mkdir()
    foo.write_text(f'#!/bin/sh\ntouch "{canary}"\nexit 1\n', encoding="utf-8")
    foo.chmod(0o755)
    monkeypatch.setenv("PATH", f"{foo.parent}{os.pathsep}{os.environ['PATH']}")
    remote = "https://example.invalid/org/repo"
    config = tmp_path / "gitconfig"
    config.write_text(
        f'{policy}[url "{helper}::touch {canary.as_posix()} "]\n\tinsteadOf = {remote}\n',
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.delenv("GIT_ALLOW_PROTOCOL", raising=False)
    path = PurePosixPath("tasks/t1")
    with pytest.raises(RuntimeError) as unconfined:
        await download_git_tasks([GitTaskSpec(git_url=remote, path=path)])
    assert "not allowed" not in str(unconfined.value)
    assert canary.exists()
    canary.unlink()
    confined = GitTaskSpec(git_url=remote, path=path, remote_only=True)
    with pytest.raises(RuntimeError) as outcome:
        await download_git_tasks([confined])
    assert (f"transport '{helper}' not allowed" in str(outcome.value)) is refused
    assert canary.exists() is not refused


@pytest.mark.parametrize(
    "config,inherited,started",
    [
        ("", None, True),
        ('[protocol "ssh"]\n\tallow = never\n', None, False),
        ('[protocol "ssh"]\n\tallow = user\n', None, False),
        ("[protocol]\n\tallow = never\n", None, False),
        ("[protocol]\n\tallow = user\n", None, False),
        (
            '[protocol]\n\tallow = user\n[protocol "ssh"]\n\tallow = always\n',
            None,
            True,
        ),
        ('[protocol "ssh"]\n\tallow = never\n', "ssh", True),
        ("", "https", False),
        ('[protocol "ssh"]\n\tallow = always\n', "https", False),
        ("", "", False),
        ("", "https:ssh", True),
    ],
)
async def test_remote_only_spec_follows_the_users_transport_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: str,
    inherited: str | None,
    started: bool,
) -> None:
    """Git config can forbid a transport; ``GIT_ALLOW_PROTOCOL`` replaces the config."""
    marker = tmp_path / "ssh-started"
    ssh = tmp_path / "ssh"
    ssh.write_text(f'#!/bin/sh\necho started >> "{marker}"\nexit 1\n', encoding="utf-8")
    ssh.chmod(0o755)
    config_file = tmp_path / "gitconfig"
    config_file.write_text(config, encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config_file))
    # Git hands the command to a shell, where a backslash is an escape.
    monkeypatch.setenv("GIT_SSH_COMMAND", ssh.as_posix())
    if inherited is None:
        monkeypatch.delenv("GIT_ALLOW_PROTOCOL", raising=False)
    else:
        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", inherited)
    spec = GitTaskSpec(
        git_url="ssh://example.invalid/org/repo",
        path=PurePosixPath("tasks/t1"),
        remote_only=True,
    )
    match = "Could not read from remote" if started else "transport 'ssh' not allowed"
    with pytest.raises(RuntimeError, match=match):
        await download_git_tasks([spec])
    assert marker.exists() is started


class _FakeGitProcess:
    """A finished process whose output is a full sha."""

    returncode = 0

    async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
        return b"a" * 40, b""


@pytest.mark.parametrize(
    "remote_only,inherited,allow_protocol",
    [
        (False, None, None),
        (True, None, None),
        (True, "ssh", "ssh"),
        (True, "file:ssh", "ssh"),
        (True, "sshx:file", ""),
        (True, "", ""),
    ],
)
@pytest.mark.parametrize(
    "commit,commands",
    [
        ("a" * 40, ("clone", "sparse-checkout", "fetch", "rev-parse", "checkout")),
        ("main", ("clone", "sparse-checkout", "fetch", "show-ref", "checkout")),
        (None, ("clone", "sparse-checkout", "checkout")),
    ],
    ids=["sha", "branch", "no-commit"],
)
async def test_every_git_call_for_a_remote_only_spec_is_confined(
    monkeypatch: pytest.MonkeyPatch,
    remote_only: bool,
    inherited: str | None,
    allow_protocol: str | None,
    commit: str | None,
    commands: tuple[str, ...],
) -> None:
    """Each git call, not only the clone, carries the transport limits."""
    if inherited is None:
        monkeypatch.delenv("GIT_ALLOW_PROTOCOL", raising=False)
    else:
        monkeypatch.setenv("GIT_ALLOW_PROTOCOL", inherited)
    spec = GitTaskSpec(
        git_url="https://example.invalid/org/repo",
        path=PurePosixPath("tasks/t1"),
        git_commit_id=commit,
        remote_only=remote_only,
    )
    seen: list[tuple[tuple[str, ...], dict[str, str] | None]] = []

    async def fake_exec(*args: str, **kwargs: Any) -> _FakeGitProcess:
        seen.append((args, kwargs["env"]))
        if "clone" in args:
            # The cloned repository tracks files with LFS, so each sequence
            # ends with ``git lfs pull``.
            repo_dir = Path(args[-1])
            repo_dir.mkdir()
            (repo_dir / ".gitattributes").write_text(
                "*.bin filter=lfs\n", encoding="utf-8"
            )
        return _FakeGitProcess()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    monkeypatch.setattr(shutil, "which", lambda _: "git-lfs")
    with pytest.raises(FileNotFoundError, match="Task directory not found"):
        await download_git_tasks([spec])
    limits = ("-c", "protocol.file.allow=never", "-c", "protocol.ext.allow=never")
    prefix = ("git", *limits) if remote_only else ("git",)
    assert [args[: len(prefix) + 1] for args, _ in seen] == [
        (*prefix, command) for command in (*commands, "lfs")
    ]
    for _, env in seen:
        if remote_only:
            assert env is not None
            assert env["GIT_PROTOCOL_FROM_USER"] == "0"
            assert env.get("GIT_ALLOW_PROTOCOL") == allow_protocol
        else:
            assert env is None


@pytest.mark.parametrize(
    "commit,lookup", [("main", "show-ref"), ("a" * 40, "rev-parse")]
)
async def test_checkout_is_given_nothing_but_a_full_sha(
    monkeypatch: pytest.MonkeyPatch, commit: str, lookup: str
) -> None:
    """Whatever the lookup prints, ``git checkout`` only runs with a full sha."""

    class NotASha(_FakeGitProcess):
        async def communicate(self, input: bytes | None = None) -> tuple[bytes, bytes]:
            return b"--orphan=x", b""

    seen: list[str] = []

    async def fake_exec(*args: str, **kwargs: Any) -> NotASha:
        seen.append(args[1])
        return NotASha()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    spec = GitTaskSpec(
        git_url="https://example.invalid/org/repo",
        path=PurePosixPath("tasks/t1"),
        git_commit_id=commit,
    )
    with pytest.raises(RuntimeError, match="did not resolve"):
        await download_git_tasks([spec])
    assert seen == ["clone", "sparse-checkout", "fetch", lookup]


async def test_branch_outside_the_pattern_cannot_be_given_as_the_commit(
    repo: tuple[str, str],
) -> None:
    """The pattern rejects ``release+1``; no commit, ``HEAD`` and the sha reach it."""
    url, sha = repo
    _git("branch", "-m", "release+1", cwd=Path(url.removeprefix("file://")))
    path = PurePosixPath("tasks/t1")
    with pytest.raises(ValueError, match="Git commit"):
        GitTaskSpec(git_url=url, path=path, git_commit_id="release+1")
    for commit in (None, "HEAD", sha):
        spec = GitTaskSpec(git_url=url, path=path, git_commit_id=commit)
        [cached] = await download_git_tasks([spec], overwrite=True)
        assert (cached / "instruction.md").read_text(encoding="utf-8") == "first"


async def test_remote_only_spec_keeps_a_stricter_protocol_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``GIT_ALLOW_PROTOCOL`` already in the environment is narrowed, not widened."""
    monkeypatch.setenv("GIT_ALLOW_PROTOCOL", "ssh")
    spec = GitTaskSpec(
        git_url="https://example.invalid/org/repo",
        path=PurePosixPath("tasks/t1"),
        remote_only=True,
    )
    with pytest.raises(RuntimeError, match="transport 'https' not allowed"):
        await download_git_tasks([spec])


async def test_git_errors_redact_credentials(tmp_path: Path) -> None:
    """Git failures surface as ``RuntimeError`` without any embedded token."""
    spec = GitTaskSpec(
        git_url="https://user:s3cret@example.invalid/org/repo.git",
        path=PurePosixPath("tasks/t1"),
    )
    with pytest.raises(RuntimeError, match="git clone") as info:
        await download_git_tasks([spec])
    assert "s3cret" not in str(info.value)
    assert "***@example.invalid" in str(info.value)


def test_clone_args_skip_blob_filter_for_hugging_face(tmp_path: Path) -> None:
    """Hugging Face's git server lacks promisor support, so no blob filter."""
    args = clone_args("https://github.com/org/repo", tmp_path)
    assert "--filter=blob:none" in args
    assert args[-3:] == ["--", "https://github.com/org/repo", str(tmp_path)]
    hf = clone_args("https://huggingface.co/datasets/org/repo", tmp_path)
    assert "--filter=blob:none" not in hf
    assert "--depth" in hf and "--no-checkout" in hf


@pytest.mark.parametrize(
    "commit,expected",
    [
        (None, False),
        ("abc123", False),
        ("a" * 40, True),
        ("0" * 64, True),
        ("a" * 41, False),
    ],
)
def test_is_resolved_commit(commit: str | None, expected: bool) -> None:
    """Only full 40 or 64 hex-digit shas count as pinned."""
    assert is_resolved_commit(commit) is expected


@pytest.mark.parametrize(
    "content,expected",
    [
        (b"*.bin filter=lfs diff=lfs merge=lfs -text\n", True),
        (b"# donn\xe9es\n*.bin filter=lfs\n", True),
        (b"# donn\xe9es\n*.bin binary\n", False),
    ],
)
def test_lfs_is_found_in_gitattributes_of_any_encoding(
    tmp_path: Path, content: bytes, expected: bool
) -> None:
    """The LFS filter is looked for in the file's bytes, so no encoding can fail it."""
    (tmp_path / ".gitattributes").write_bytes(content)
    assert git_tasks._repo_uses_lfs(tmp_path) is expected


async def test_name_that_compose_would_expand_is_not_the_cache_directory(
    tmp_path: Path,
) -> None:
    """The cache path is free of Compose syntax, and the task keeps its name."""
    name = "pkg.$on.${X-1}.\u00e9"
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    _git("init", "-q", "-b", "main", cwd=repo_dir)
    make_task(repo_dir / "tasks", dirname=name, instruction="first")
    _git("add", ".", cwd=repo_dir)
    _git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=t@example.com",
        "commit",
        "-q",
        "-m",
        "init",
        cwd=repo_dir,
    )
    [task] = load_harbor_tasks(
        path=Path("tasks", name),
        task_git_url=f"file://{repo_dir}",
    )
    assert task.name == name
    assert task.task_dir.name == "pkg._on.__X-1_._"
    assert task.instruction == "first"


@pytest.mark.parametrize("name", ["a:b", "${X:+", "C:"])
def test_cache_directory_has_no_character_compose_reads(
    isolated_cache: Path, name: str
) -> None:
    """Each such character is replaced; other names stay as they are."""
    spec = GitTaskSpec(git_url="https://example.invalid/r", path=PurePosixPath(name))
    target = git_tasks.target_dir(spec).relative_to(isolated_cache)
    assert not set("${}:") & set(str(target))
    assert spec.name == name
    plain = GitTaskSpec(git_url=spec.git_url, path=PurePosixPath("t/a b+c@1"))
    assert git_tasks.target_dir(plain).name == "a b+c@1"

"""Tests for downloading git-hosted tasks (uses a real local git repository)."""

import asyncio
import subprocess
import sys
from pathlib import Path, PurePosixPath

import pytest
from helpers import make_task
from inspect_harbor._harbor import git_tasks
from inspect_harbor._harbor.git_tasks import (
    GitTaskSpec,
    clone_args,
    download_git_tasks,
    is_resolved_commit,
)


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
    assert args[-2:] == ["https://github.com/org/repo", str(tmp_path)]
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

"""Tests for JSON registry files (``name@version`` datasets)."""

import asyncio
import json
from pathlib import Path, PurePosixPath

import httpx
import pytest
from helpers import make_task
from inspect_harbor._harbor.git_tasks import GitTaskSpec, target_dir
from inspect_harbor._harbor.registry import (
    DEFAULT_REGISTRY_URL,
    load_registry,
    resolve_registry_dataset,
    resolve_version,
)
from inspect_harbor._harbor.task import load_harbor_tasks

REGISTRY = [
    {
        "name": "aime",
        "version": "1.0",
        "description": "AIME problems",
        "tasks": [
            {
                "name": "aime_i-9",
                "git_url": "https://github.com/org/repo",
                "git_commit_id": "a" * 40,
                "path": "tasks/aime_i-9",
            },
            {
                "name": "aime_ii-3",
                "git_url": "https://github.com/org/repo",
                "git_commit_id": None,
                "path": "tasks/aime_ii-3",
            },
        ],
        "metrics": [{"type": "mean", "kwargs": {}}],
    },
    {
        "name": "aime",
        "version": "2.0",
        "description": "newer",
        "tasks": [{"name": "only", "path": "/abs/local/only"}],
    },
    {"name": "other", "version": "head", "description": "", "tasks": []},
]
AIME_1_0 = [
    GitTaskSpec(
        git_url="https://github.com/org/repo",
        path=PurePosixPath("tasks/aime_i-9"),
        git_commit_id="a" * 40,
        remote_only=True,
    ),
    GitTaskSpec(
        git_url="https://github.com/org/repo",
        path=PurePosixPath("tasks/aime_ii-3"),
        git_commit_id=None,
        remote_only=True,
    ),
]


@pytest.fixture
def registry_file(tmp_path: Path) -> Path:
    """The sample registry written to disk."""
    p = tmp_path / "registry.json"
    p.write_text(json.dumps(REGISTRY), encoding="utf-8")
    return p


def _client(*bodies: bytes, status: int = 200) -> tuple[httpx.AsyncClient, list[str]]:
    """A client whose responses are served from ``bodies`` in order; returns seen URLs."""
    queue = list(bodies)
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(status, content=queue.pop(0) if queue else b"[]")

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


@pytest.mark.parametrize(
    "versions,expected",
    [
        (["1.0", "head", "2.0"], "head"),
        (["1.0", "1.10", "1.9"], "1.10"),
        (["1.0rc1", "1.0"], "1.0"),
        (["1.0", "1.0.0"], "1.0"),
        (["b", "a", "c"], "c"),
        (["1.0", "zzz"], "1.0"),
    ],
)
def test_resolve_version(versions: list[str], expected: str) -> None:
    """``head`` wins, then the highest PEP 440 version (first wins ties), then lexical."""
    assert resolve_version(versions) == expected


def test_resolve_version_empty_raises() -> None:
    """No versions is an error."""
    with pytest.raises(ValueError, match="No versions"):
        resolve_version([])


async def test_load_registry_from_path(registry_file: Path) -> None:
    """A local registry file parses into datasets."""
    datasets = await load_registry(path=registry_file)
    assert [(d.name, d.version) for d in datasets] == [
        ("aime", "1.0"),
        ("aime", "2.0"),
        ("other", "head"),
    ]
    assert datasets[0].tasks[0].git_commit_id == "a" * 40
    assert datasets[0].tasks[0].path == PurePosixPath("tasks/aime_i-9")


async def test_load_registry_from_url_fetches_every_time() -> None:
    """Like Harbor, the registry URL is fetched on each load; nothing is cached."""
    body = json.dumps(REGISTRY).encode()
    client, seen = _client(body, body)
    url = "https://example.test/registry.json"
    await load_registry(url=url, client=client)
    await load_registry(url=url, client=client)
    assert seen == [url, url]


@pytest.mark.parametrize(
    "bad_body,match",
    [
        (b"<html>outage</html>", "not valid JSON"),
        (b'{"name": "x"}', "must be a JSON list"),
    ],
)
async def test_bad_registry_body_raises(bad_body: bytes, match: str) -> None:
    """A non-JSON or non-list body fails with an error naming the source."""
    client, _ = _client(bad_body)
    with pytest.raises(ValueError, match=match):
        await load_registry(url="https://example.test/registry.json", client=client)


async def test_load_registry_errors() -> None:
    """HTTP failures propagate; url and path together are rejected."""
    client, _ = _client(status=404)
    with pytest.raises(httpx.HTTPStatusError):
        await load_registry(url="https://example.test/missing.json", client=client)
    with pytest.raises(ValueError, match="Only one"):
        await load_registry(url="https://x", path=Path("y"))


async def test_registry_file_that_is_not_utf8_is_reported_with_its_path(
    tmp_path: Path,
) -> None:
    """A local registry saved in another encoding fails with an error that names it."""
    registry = tmp_path / "registry.json"
    registry.write_bytes(json.dumps(REGISTRY, ensure_ascii=False).encode("utf-8"))
    assert await load_registry(path=registry)
    registry.write_bytes('[{"description": "café"}]'.encode("cp1252"))
    with pytest.raises(ValueError, match="is not valid UTF-8") as info:
        await load_registry(path=registry)
    assert str(registry) in str(info.value)


@pytest.mark.parametrize(
    "name_version,expected",
    [("aime@1.0", AIME_1_0), ("aime", [Path("/abs/local/only").resolve()])],
)
async def test_resolve_registry_dataset(
    registry_file: Path, name_version: str, expected: list[GitTaskSpec | Path]
) -> None:
    """An explicit version returns its sources in order; no version picks the highest."""
    assert await resolve_registry_dataset(name_version, path=registry_file) == expected


async def test_resolve_registry_dataset_unknown(registry_file: Path) -> None:
    """Unknown dataset names and versions are reported."""
    with pytest.raises(ValueError, match="Dataset 'nope' not found"):
        await resolve_registry_dataset("nope", path=registry_file)
    with pytest.raises(ValueError, match="Version '9.9' of dataset 'aime' not found"):
        await resolve_registry_dataset("aime@9.9", path=registry_file)


@pytest.mark.parametrize(
    "entry,match",
    [
        ({"git_url": ".", "git_commit_id": "--upload-pack=true"}, "Git commit"),
        ({"git_url": "https://example.invalid/r", "git_commit_id": "-f"}, "Git commit"),
        ({"git_url": "."}, "Git URL"),
        ({"git_url": "repos/tasks"}, "Git URL"),
        ({"git_url": "/srv/git/tasks"}, "Git URL"),
        ({"git_url": "file:///srv/git/tasks"}, "Git URL"),
        ({"git_url": "ext::sh -c true"}, "Git URL"),
        ({"git_url": "--upload-pack=true"}, "Git URL"),
    ],
)
def test_registry_git_entry_is_validated_before_git_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    entry: dict[str, str],
    match: str,
) -> None:
    """A registry names git tasks by network URL and plain revision, or not at all."""
    registry = tmp_path / "registry.json"
    task = {"name": "t1", "path": "tasks/t1", **entry}
    registry.write_text(
        json.dumps([{"name": "d", "version": "1", "tasks": [task]}]), encoding="utf-8"
    )

    async def no_subprocess(*args: object, **_: object) -> None:
        raise AssertionError(f"a subprocess was started: {args}")

    monkeypatch.setattr(asyncio, "create_subprocess_exec", no_subprocess)
    with pytest.raises(ValueError, match=match):
        load_harbor_tasks(dataset_name_version="d@1", registry_path=registry)


def test_one_rejected_entry_fails_its_dataset(tmp_path: Path) -> None:
    """A dataset is checked as a whole, before any task filter is applied."""
    url = "https://example.invalid/org/repo"
    tasks = [
        {"name": "good", "path": "tasks/good", "git_url": url, "git_commit_id": "HEAD"},
        {"name": "bad", "path": "tasks/bad", "git_url": url, "git_commit_id": "a+b"},
    ]
    registry = tmp_path / "registry.json"
    registry.write_text(
        json.dumps([{"name": "d", "version": "1", "tasks": tasks}]), encoding="utf-8"
    )
    with pytest.raises(ValueError, match="Git commit"):
        load_harbor_tasks(
            dataset_name_version="d@1",
            registry_path=registry,
            dataset_task_names=["good"],
        )


async def test_fetched_registry_is_held_to_the_same_git_url_rule() -> None:
    """A registry fetched by URL names git tasks by network URL, like a local file."""
    task = {"name": "t1", "path": "tasks/t1", "git_url": "file:///srv/git/tasks"}
    body = json.dumps([{"name": "d", "version": "1", "tasks": [task]}]).encode()
    client, _ = _client(body)
    with pytest.raises(ValueError, match="Git URL"):
        await resolve_registry_dataset("d@1", client=client)


async def test_resolve_registry_dataset_uses_default_url() -> None:
    """Without ``url`` or ``path`` the curated registry URL is fetched."""
    client, seen = _client(json.dumps(REGISTRY).encode())
    assert await resolve_registry_dataset("other@head", client=client) == []
    assert seen == [DEFAULT_REGISTRY_URL]


@pytest.mark.parametrize(
    "toml,expected", [("", "pkg.$on.1"), ('[task]\nname = "org/own"\n', "org/own")]
)
def test_registry_task_keeps_a_name_the_cache_directory_cannot_have(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toml: str, expected: str
) -> None:
    """Filters use the registry's name, and so does a task that has none of its own."""
    url = "https://example.invalid/org/repo"
    tasks = [
        {"name": name, "path": f"tasks/{name}", "git_url": url}
        for name in ("pkg.$on.1", "plain")
    ]
    registry = tmp_path / "registry.json"
    registry.write_text(
        json.dumps([{"name": "d", "version": "1", "tasks": tasks}]), encoding="utf-8"
    )
    monkeypatch.setenv("INSPECT_HARBOR_CACHE_DIR", str(tmp_path / "cache"))

    async def download(specs: list[GitTaskSpec], overwrite: bool) -> list[Path]:
        return [
            make_task(target_dir(spec).parent, toml, dirname=target_dir(spec).name)
            for spec in specs
        ]

    monkeypatch.setattr("inspect_harbor._harbor.task.download_git_tasks", download)
    [task] = load_harbor_tasks(
        dataset_name_version="d@1",
        registry_path=registry,
        dataset_task_names=["pkg.$on.*"],
    )
    assert (task.name, task.task_dir.name) == (expected, "pkg._on.1")

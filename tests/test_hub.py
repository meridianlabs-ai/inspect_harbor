"""Tests for the hub client (Harbor's Supabase-backed package registry)."""

import io
import json
import ntpath
import os
import sys
import tarfile
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import httpx
import pytest
from inspect_harbor._harbor import hub
from inspect_harbor._harbor.hub import (
    HubClient,
    HubTaskRef,
    PackageRef,
    RefType,
    classify_ref,
    download_hub_tasks,
    hub_task_dir,
    parse_package_ref,
    resolve_hub_dataset,
)

ORG, NAME = "acme", "bench"
DV_ID = "dv-123"
DV_HASH = "d" * 64
HASH_A, HASH_B = "a" * 64, "b" * 64
REF_A, REF_B = HubTaskRef(ORG, "task-a", HASH_A), HubTaskRef(ORG, "task-b", HASH_B)


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """Temp cache, telemetry on, no retry waits, default hub URL and key."""
    cache = tmp_path / "cache"
    monkeypatch.setenv("INSPECT_HARBOR_CACHE_DIR", str(cache))
    for var in (
        "INSPECT_HARBOR_NO_TELEMETRY",
        "HARBOR_SUPABASE_URL",
        "HARBOR_SUPABASE_PUBLISHABLE_KEY",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(HubClient, "retry_wait_seconds", 0.0)
    return cache


def archive_bytes(members: dict[str, str]) -> bytes:
    """A gzip tarball with the given ``path: content`` members."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, content in members.items():
            data = content.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def task_archive(instruction: str) -> bytes:
    """A minimal complete task archive."""
    return archive_bytes(
        {
            "task.toml": '[environment]\ndocker_image = "x"\n',
            "instruction.md": instruction,
            "environment/Dockerfile": "FROM scratch\n",
            "tests/test.sh": "#!/bin/bash\n",
        }
    )


class FakeHub:
    """A scripted Supabase backend behind ``httpx.MockTransport``.

    Attributes are the knobs tests turn: ``dataset`` (``None`` for not
    found), ``tasks`` (rows for the task listing), ``archives`` keyed by
    digest, ``archive_path`` (overrides the path the task-version RPC
    returns), ``fail_first_n``/``fail_with`` for transient failures, and
    ``telemetry_status``.
    """

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.dataset: dict[str, Any] | None = {
            "id": DV_ID,
            "revision": 3,
            "content_hash": DV_HASH,
            "description": "A benchmark",
            "yanked_at": None,
            "yanked_reason": None,
        }
        self.tasks: list[dict[str, Any]] = [self.task_row(REF_A), self.task_row(REF_B)]
        self.archives = {HASH_A: task_archive("task a"), HASH_B: task_archive("task b")}
        self.archive_path: str | None = None
        self.fail_first_n = 0
        self.fail_with: Exception | int = httpx.ConnectError("boom")
        self.telemetry_status = 201
        self.task_yanked_reason: str | None = None

    @staticmethod
    def task_row(ref: HubTaskRef, **overrides: Any) -> dict[str, Any]:
        """A ``dataset_version_task`` row for ``ref``, with fields overridden."""
        fields = {
            "org": ref.org,
            "name": ref.name,
            "content_hash": ref.content_hash,
            **overrides,
        }
        return {
            "task_version": {
                "content_hash": fields["content_hash"],
                "package": {"name": fields["name"], "org": {"name": fields["org"]}},
            }
        }

    def client(self) -> HubClient:
        """A ``HubClient`` wired to this fake."""
        return HubClient(transport=httpx.MockTransport(self.handler))

    def handler(self, request: httpx.Request) -> httpx.Response:
        """Route a request to the scripted table, RPC, or storage response."""
        self.requests.append(request)
        if self.fail_first_n > 0:
            self.fail_first_n -= 1
            if isinstance(self.fail_with, int):
                return httpx.Response(self.fail_with)
            raise self.fail_with
        path, params = request.url.path, request.url.params
        package = {"name": NAME, "type": "dataset", "org": {"name": ORG}}
        if path.endswith("/rest/v1/dataset_version_tag"):
            rows = (
                [{"dataset_version": self.dataset, "package": package}]
                if self.dataset
                else []
            )
            return httpx.Response(200, json=rows)
        if path.endswith("/rest/v1/dataset_version"):
            rows = [{**self.dataset, "package": package}] if self.dataset else []
            return httpx.Response(200, json=rows)
        if path.endswith("/rest/v1/dataset_version_task"):
            assert params["order"] == "task_version_id"
            offset, limit = int(params["offset"]), int(params["limit"])
            return httpx.Response(200, json=self.tasks[offset : offset + limit])
        if path.endswith("/rest/v1/rpc/resolve_task_version"):
            body = json.loads(request.content)
            digest = body["p_ref"].removeprefix("sha256:")
            if digest not in self.archives:
                return httpx.Response(200, content=b"null")
            return httpx.Response(
                200,
                json={
                    "id": f"tv-{digest[0]}",
                    "archive_path": self.archive_path
                    or f"packages/{body['p_org']}/{body['p_name']}/{digest}/dist.tar.gz",
                    "content_hash": digest,
                    "revision": 1,
                    "yanked_at": "2026-01-01" if self.task_yanked_reason else None,
                    "yanked_reason": self.task_yanked_reason,
                },
            )
        if "/storage/v1/object/authenticated/packages/" in path:
            digest = path.rsplit("/", 2)[-2]
            if digest in self.archives:
                return httpx.Response(200, content=self.archives[digest])
            return httpx.Response(400, json={"error": "not found"})
        if path.endswith(
            ("/rest/v1/task_version_download", "/rest/v1/dataset_version_download")
        ):
            return httpx.Response(self.telemetry_status)
        raise AssertionError(f"unexpected request: {request.method} {request.url}")


# --- ref parsing ---------------------------------------------------------


@pytest.mark.parametrize(
    "slug,expected",
    [
        ("acme/bench", PackageRef("acme", "bench", "latest")),
        ("acme/bench@latest", PackageRef("acme", "bench", "latest")),
        ("acme/bench@3", PackageRef("acme", "bench", "3")),
        ("acme/bench@sha256:abc", PackageRef("acme", "bench", "sha256:abc")),
        (
            "Some-Org/some.name_1@stable",
            PackageRef("Some-Org", "some.name_1", "stable"),
        ),
    ],
)
def test_parse_package_ref(slug: str, expected: PackageRef) -> None:
    """``org/name[@ref]`` is split with ``latest`` as the default ref."""
    assert parse_package_ref(slug) == expected


@pytest.mark.parametrize("slug", ["bench", "a/b/c", "/bench", "a/../b"])
def test_parse_package_ref_rejects_bad_names(slug: str) -> None:
    """Names must be ``org/name``."""
    with pytest.raises(ValueError, match="org/name"):
        parse_package_ref(slug)


@pytest.mark.parametrize(
    "ref,expected",
    [
        (None, (RefType.TAG, "latest")),
        ("latest", (RefType.TAG, "latest")),
        ("stable", (RefType.TAG, "stable")),
        ("7", (RefType.REVISION, "7")),
        ("sha256:abc", (RefType.DIGEST, "abc")),
        ("sha256:ABCDEF", (RefType.DIGEST, "abcdef")),
    ],
)
def test_classify_ref(ref: str | None, expected: tuple[RefType, str]) -> None:
    """Refs are tags, integer revisions, or lower-cased ``sha256:`` digests."""
    assert classify_ref(ref) == expected


# --- dataset resolution --------------------------------------------------


async def test_resolve_dataset_by_tag() -> None:
    """A tag ref queries ``dataset_version_tag`` and lists the tasks."""
    fake = FakeHub()
    meta = await fake.client().resolve_dataset(parse_package_ref(f"{ORG}/{NAME}"))
    assert (meta.name, meta.version) == (f"{ORG}/{NAME}", f"sha256:{DV_HASH}")
    assert (meta.description, meta.dataset_version_id, meta.revision) == (
        "A benchmark",
        DV_ID,
        3,
    )
    assert meta.task_refs == [REF_A, REF_B]

    tag_req, tasks_req = fake.requests
    assert tag_req.url.path == "/rest/v1/dataset_version_tag"
    assert tag_req.url.params["tag"] == "eq.latest"
    assert tag_req.url.params["package.name"] == f"eq.{NAME}"
    assert tag_req.url.params["package.org.name"] == f"eq.{ORG}"
    assert tag_req.url.params["package.type"] == "eq.dataset"
    assert tag_req.headers["apikey"] == hub.DEFAULT_HUB_KEY
    assert tag_req.headers["authorization"] == f"Bearer {hub.DEFAULT_HUB_KEY}"
    assert tasks_req.url.path == "/rest/v1/dataset_version_task"
    assert tasks_req.url.params["dataset_version_id"] == f"eq.{DV_ID}"


@pytest.mark.parametrize(
    "ref,column,value",
    [("3", "revision", "eq.3"), (f"sha256:{DV_HASH}", "content_hash", f"eq.{DV_HASH}")],
)
async def test_resolve_dataset_by_revision_or_digest(
    ref: str, column: str, value: str
) -> None:
    """Revision and digest refs query ``dataset_version`` directly (via the slug helper)."""
    fake = FakeHub()
    meta = await resolve_hub_dataset(f"{ORG}/{NAME}@{ref}", client=fake.client())
    assert meta.dataset_version_id == DV_ID
    req = fake.requests[0]
    assert req.url.path == "/rest/v1/dataset_version"
    assert req.url.params[column] == value
    assert req.url.params["package.name"] == f"eq.{NAME}"


async def test_resolve_dataset_pages_through_tasks() -> None:
    """Task listing follows PostgREST paging until a short page."""
    fake = FakeHub()
    fake.tasks = [
        FakeHub.task_row(HubTaskRef(ORG, f"t{i}", str(i) * 64)) for i in range(5)
    ]
    client = fake.client()
    client.page_size = 2
    meta = await client.resolve_dataset(PackageRef(ORG, NAME, "latest"))
    assert len(meta.task_refs) == 5
    offsets = [r.url.params["offset"] for r in fake.requests if "task" in r.url.path]
    assert offsets == ["0", "2", "4"]


async def test_not_found_names_the_ref() -> None:
    """Unknown datasets and task versions raise a ``ValueError`` naming the ref."""
    fake = FakeHub()
    fake.dataset = None
    with pytest.raises(ValueError, match=f"{ORG}/{NAME}@9"):
        await fake.client().resolve_dataset(PackageRef(ORG, NAME, "9"))
    with pytest.raises(ValueError, match="acme/nope@latest"):
        await fake.client().resolve_task_version(ORG, "nope", "latest")


async def test_resolve_dataset_yanked_warns(caplog: pytest.LogCaptureFixture) -> None:
    """A yanked dataset version still resolves but is logged as a warning."""
    fake = FakeHub()
    assert fake.dataset is not None
    fake.dataset.update(yanked_at="2026-01-01T00:00:00Z", yanked_reason="broken")
    with caplog.at_level("WARNING", logger="inspect_harbor._harbor.hub"):
        meta = await fake.client().resolve_dataset(PackageRef(ORG, NAME, "latest"))
    assert meta.yanked_at == "2026-01-01T00:00:00Z"
    assert "yanked: broken" in caplog.text


async def test_hidden_task_rows_raise_a_clear_error() -> None:
    """Task versions hidden from anonymous readers come back as null rows."""
    fake = FakeHub()
    fake.tasks = [FakeHub.task_row(REF_A), {"task_version": None}]
    with pytest.raises(ValueError, match=f"{ORG}/{NAME}@latest.*1 task version"):
        await fake.client().resolve_dataset(PackageRef(ORG, NAME, "latest"))


@pytest.mark.parametrize(
    "field,value",
    [
        ("org", "{outside}"),
        ("org", ".."),
        ("org", ""),
        ("name", "{outside}"),
        ("name", "../../.."),
        ("name", "a\\b"),
        ("name", ""),
        ("name", None),
        ("content_hash", "{outside}"),
        ("content_hash", ".."),
        ("content_hash", ""),
        ("content_hash", "a" * 63),
        ("content_hash", "A" * 64),
        ("content_hash", "a" * 64 + "\n"),
    ],
)
async def test_task_rows_with_invalid_identifiers_are_rejected(
    field: str, value: str | None, tmp_path: Path
) -> None:
    """A task row's org, name and digest are validated before anything is fetched.

    The error names the dataset and the field, and no file or directory is
    created: the download inside the block is never reached.
    """
    if value is not None:
        value = value.format(outside=tmp_path / "outside")
    fake = FakeHub()
    fake.tasks = [FakeHub.task_row(REF_A), FakeHub.task_row(REF_B, **{field: value})]
    client = fake.client()
    with pytest.raises(ValueError, match=f"{ORG}/{NAME}@latest.*task {field}"):
        meta = await client.resolve_dataset(PackageRef(ORG, NAME, "latest"))
        await download_hub_tasks(meta.task_refs, client=client)
    assert list(tmp_path.iterdir()) == []


async def test_invalid_task_rows_are_counted_and_fail_the_whole_dataset() -> None:
    """Every bad row is counted, and the valid rows are not returned either."""
    fake = FakeHub()
    fake.tasks = [
        FakeHub.task_row(REF_A),
        FakeHub.task_row(REF_B, name="../x"),
        FakeHub.task_row(REF_B, content_hash="abc"),
    ]
    with pytest.raises(ValueError) as excinfo:
        await fake.client().resolve_dataset(PackageRef(ORG, NAME, "latest"))
    message = str(excinfo.value)
    assert f"{ORG}/{NAME}@latest lists 2 task(s)" in message
    assert "first: invalid hub task name" in message
    assert "was not loaded" in message


@pytest.mark.parametrize("digest", ["a" * 63, "D" * 64, "../" * 4, "", None])
async def test_dataset_digest_is_validated(digest: str | None) -> None:
    """A dataset version's digest must be 64 lower-case hex digits."""
    fake = FakeHub()
    assert fake.dataset is not None
    fake.dataset["content_hash"] = digest
    with pytest.raises(ValueError, match=f"{ORG}/{NAME}@latest.*content_hash"):
        await fake.client().resolve_dataset(PackageRef(ORG, NAME, "latest"))
    assert len(fake.requests) == 1  # the task listing is never requested


# --- task versions and downloads -----------------------------------------


async def test_resolve_task_version_rpc() -> None:
    """The RPC is called with ``p_org``, ``p_name``, ``p_ref``."""
    fake = FakeHub()
    resolved = await fake.client().resolve_task_version(
        ORG, "task-a", f"sha256:{HASH_A}"
    )
    assert resolved.id == "tv-a"
    assert resolved.archive_path.endswith(f"{HASH_A}/dist.tar.gz")
    req = fake.requests[0]
    assert (req.method, req.url.path) == ("POST", "/rest/v1/rpc/resolve_task_version")
    assert json.loads(req.content) == {
        "p_org": ORG,
        "p_name": "task-a",
        "p_ref": f"sha256:{HASH_A}",
    }


async def test_download_hub_tasks_end_to_end(isolated_env: Path) -> None:
    """Tasks are resolved, downloaded, extracted, recorded, and then cached."""
    fake = FakeHub()
    paths = await download_hub_tasks([REF_A, REF_B], client=fake.client())
    assert paths == [hub_task_dir(REF_A), hub_task_dir(REF_B)]
    assert paths[0] == isolated_env / "hub" / ORG / "task-a" / HASH_A
    assert (paths[0] / "instruction.md").read_text(encoding="utf-8") == "task a"
    assert (paths[1] / "tests" / "test.sh").exists()
    sidecar = json.loads(
        (paths[0].parent / f"{HASH_A}.json").read_text(encoding="utf-8")
    )
    assert (sidecar["org"], sidecar["name"], sidecar["task_version_id"]) == (
        ORG,
        "task-a",
        "tv-a",
    )

    telemetry = [
        r for r in fake.requests if r.url.path.endswith("task_version_download")
    ]
    assert len(telemetry) == 2
    assert telemetry[0].headers["prefer"] == "return=minimal"
    assert json.loads(telemetry[0].content) == {"task_version_id": "tv-a"}

    # Second call is served from cache: no further requests at all.
    before = len(fake.requests)
    assert await download_hub_tasks([REF_A, REF_B], client=fake.client()) == paths
    assert len(fake.requests) == before


async def test_overwrite_refetches_and_telemetry_opt_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``overwrite`` refetches; the opt-out env var suppresses the counter."""
    fake = FakeHub()
    [path] = await download_hub_tasks([REF_A], client=fake.client())
    (path / "instruction.md").write_text("tampered", encoding="utf-8")

    monkeypatch.setenv("INSPECT_HARBOR_NO_TELEMETRY", "1")
    fake.requests.clear()
    [again] = await download_hub_tasks([REF_A], overwrite=True, client=fake.client())
    assert again == path
    assert (path / "instruction.md").read_text(encoding="utf-8") == "task a"
    assert not any(r.url.path.endswith("task_version_download") for r in fake.requests)


async def test_telemetry_failure_is_swallowed(caplog: pytest.LogCaptureFixture) -> None:
    """Failing download counters, for tasks or datasets, never fail the caller."""
    fake = FakeHub()
    fake.telemetry_status = 500
    client = fake.client()
    with caplog.at_level("DEBUG", logger="inspect_harbor._harbor.hub"):
        [path] = await download_hub_tasks([REF_A], client=client)
        await client.record_dataset_download(DV_ID)
    assert (path / "task.toml").exists()
    assert "Failed to record download in task_version_download" in caplog.text
    assert "Failed to record download in dataset_version_download" in caplog.text
    posts = [
        r for r in fake.requests if r.url.path.endswith("dataset_version_download")
    ]
    assert json.loads(posts[0].content) == {"dataset_version_id": DV_ID}


@pytest.mark.parametrize("junk", [None, "stale"])
async def test_incomplete_cache_dir_is_not_a_hit(
    junk: str | None, isolated_env: Path, tmp_path: Path
) -> None:
    """An empty or partial cache directory (no task.toml) is replaced in place."""
    fake = FakeHub()
    target = hub_task_dir(REF_A)
    (target / junk if junk else target).mkdir(parents=True)
    [path] = await download_hub_tasks([REF_A], client=fake.client())
    assert path == target and (target / "task.toml").exists()
    assert any(r.url.path.endswith("resolve_task_version") for r in fake.requests)
    # The old directory is gone, and nothing was written outside the cache.
    assert not (target / "stale").exists()
    assert sorted(p.name for p in target.parent.iterdir()) == [HASH_A, f"{HASH_A}.json"]
    assert list(tmp_path.iterdir()) == [isolated_env]


@pytest.mark.parametrize(
    "members,exc,match",
    [
        ({"README.md": "x"}, ValueError, "no task.toml"),
        ({"../escape.txt": "x"}, tarfile.FilterError, None),
    ],
)
async def test_bad_archives_are_rejected_and_not_cached(
    members: dict[str, str], exc: type[Exception], match: str | None
) -> None:
    """Incomplete or path-escaping archives fail, name the task, and leave nothing."""
    fake = FakeHub()
    fake.archives[HASH_A] = archive_bytes(members)
    with pytest.raises(exc, match=match) as info:
        await download_hub_tasks([REF_A], client=fake.client())
    assert any(str(REF_A) in note for note in info.value.__notes__)
    assert not hub_task_dir(REF_A).exists()
    assert not list(hub_task_dir(REF_A).parent.glob(".*"))


@pytest.mark.parametrize(
    "target",
    [
        "{tmp}/outside/acme/task-a/{digest}",
        "{cache}/hub/../../outside/{digest}",
        "{cache}/other/acme/task-a/{digest}",
        "{cache}/hub",
        "{cache}/hub/link/task-a/{digest}",
    ],
)
def test_extraction_is_confined_to_the_hub_cache(
    target: str, isolated_env: Path, tmp_path: Path
) -> None:
    """A target that resolves outside ``<cache>/hub`` is refused before any write."""
    archive = tmp_path / "dist.tar.gz"
    archive.write_bytes(task_archive("x"))
    outside = tmp_path / "outside"
    kept = outside / "acme" / "task-a" / HASH_A / "keep.txt"
    kept.parent.mkdir(parents=True)
    kept.write_text("keep", encoding="utf-8")
    (isolated_env / "hub").mkdir(parents=True)
    (isolated_env / "hub" / "link").symlink_to(outside / "acme")
    before = sorted(tmp_path.rglob("*"))

    path = Path(target.format(tmp=tmp_path, cache=isolated_env, digest=HASH_A))
    with pytest.raises(ValueError, match="Refusing to use"):
        hub._extract_archive(archive, path, True)
    assert sorted(tmp_path.rglob("*")) == before
    assert kept.read_text(encoding="utf-8") == "keep"


@pytest.mark.parametrize("overwrite", [False, True])
@pytest.mark.parametrize("link", ["org", "name", "task", "sidecar"])
async def test_links_out_of_the_hub_cache_are_refused_cached_or_not(
    link: str, overwrite: bool, isolated_env: Path, tmp_path: Path
) -> None:
    """A link out of ``hub`` at any level is refused before anything is fetched.

    The org, name and task cases hold a complete task, so a cache hit is
    refused too; the sidecar case would otherwise write the sidecar through
    the link. The org link is relative, the others absolute.
    """
    target = hub_task_dir(REF_A)
    outside = tmp_path / "outside"
    outside.mkdir()
    linked = {
        "org": target.parent.parent,
        "name": target.parent,
        "task": target,
        "sidecar": hub._sidecar_path(target),
    }[link]
    linked.parent.mkdir(parents=True)
    if link == "sidecar":
        pointee = outside / "sidecar.json"
        pointee.write_text("keep", encoding="utf-8")
    else:
        pointee = outside
        task = outside / target.relative_to(linked)
        task.mkdir(parents=True, exist_ok=True)
        (task / "task.toml").write_text("", encoding="utf-8")
    if link == "org":
        linked.symlink_to(os.path.relpath(pointee, linked.parent))
    else:
        linked.symlink_to(pointee)
    before = {p: p.read_bytes() for p in outside.rglob("*") if p.is_file()}

    fake = FakeHub()
    with pytest.raises(ValueError, match="Refusing to use") as excinfo:
        await download_hub_tasks([REF_A], overwrite=overwrite, client=fake.client())
    assert f"{linked} is a symbolic link to {pointee}" in str(excinfo.value)
    assert fake.requests == []
    assert {p: p.read_bytes() for p in outside.rglob("*") if p.is_file()} == before


@pytest.mark.parametrize("alias", ["old-acme", "."])
async def test_the_refusal_skips_a_permitted_link_on_the_way(
    isolated_env: Path, tmp_path: Path, alias: str
) -> None:
    """An org aliased inside ``hub``, or to ``hub`` itself, is not blamed."""
    hub_dir = isolated_env / "hub"
    real = hub_dir / alias / "task-a" / HASH_A
    real.mkdir(parents=True)
    (real / "task.toml").write_text("", encoding="utf-8")
    (hub_dir / ORG).symlink_to(alias)
    (tmp_path / "meta.json").write_text("{}", encoding="utf-8")
    hub._sidecar_path(real).symlink_to(tmp_path / "meta.json")
    with pytest.raises(ValueError) as excinfo:
        await download_hub_tasks([REF_A], client=FakeHub().client())
    message = str(excinfo.value)
    sidecar = hub._sidecar_path(hub_task_dir(REF_A))
    assert f"{sidecar} is a symbolic link to {tmp_path / 'meta.json'}" in message
    assert f"{hub_dir / ORG} is a symbolic link" not in message


async def test_a_link_to_a_sibling_inside_hub_is_a_cache_hit(
    isolated_env: Path,
) -> None:
    """An org directory linked to another directory inside ``hub`` still works."""
    hub_dir = isolated_env / "hub"
    real = hub_dir / "old-acme" / "task-a" / HASH_A
    real.mkdir(parents=True)
    (real / "task.toml").write_text("", encoding="utf-8")
    (hub_dir / ORG).symlink_to("old-acme")
    fake = FakeHub()
    assert await download_hub_tasks([REF_A], client=fake.client()) == [
        hub_task_dir(REF_A)
    ]
    assert fake.requests == []


def test_extraction_refuses_a_parent_outside_the_hub_cache(
    isolated_env: Path, tmp_path: Path
) -> None:
    """A task whose parent links out is refused even if the task links back in.

    Extraction stages and renames in the parent, so checking only the task
    directory and sidecar would let ``task.toml`` land outside the cache.
    """
    archive = tmp_path / "dist.tar.gz"
    archive.write_bytes(task_archive("x"))
    hub_dir = isolated_env / "hub"
    (hub_dir / "inside").mkdir(parents=True)
    (hub_dir / "acme").mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (hub_dir / "acme" / "task-a").symlink_to(outside)
    (outside / HASH_A).symlink_to(hub_dir / "inside")
    (outside / f"{HASH_A}.json").symlink_to(hub_dir / "inside.json")
    before = sorted(outside.iterdir())

    with pytest.raises(ValueError, match="Refusing to use.*task-a for a hub task"):
        hub._extract_archive(archive, hub_task_dir(REF_A), True)
    assert sorted(outside.iterdir()) == before
    assert list((hub_dir / "inside").iterdir()) == []


async def test_an_empty_batch_does_not_touch_the_cache(isolated_env: Path) -> None:
    """No task means no cache path to check, even a broken one."""
    isolated_env.mkdir(parents=True)
    (isolated_env / "hub").symlink_to("hub")
    assert await download_hub_tasks([], client=FakeHub().client()) == []


@pytest.mark.skipif(
    sys.platform == "win32", reason="a link through another link, as POSIX reads it"
)
async def test_the_refusal_names_where_a_chained_link_really_points(
    isolated_env: Path, tmp_path: Path
) -> None:
    """A relative link through another link is reported by its real target."""
    hub_dir = isolated_env / "hub"
    hub_dir.mkdir(parents=True)
    external = tmp_path / "external"
    (external / "nested").mkdir(parents=True)
    (external / "source" / "task-a" / HASH_A).mkdir(parents=True)
    (external / "source" / "task-a" / HASH_A / "task.toml").write_text(
        "", encoding="utf-8"
    )
    (hub_dir / "anchor").symlink_to(external / "nested")
    (hub_dir / "acme").symlink_to("anchor/../source")
    with pytest.raises(ValueError) as excinfo:
        await download_hub_tasks([REF_A], client=FakeHub().client())
    assert f"{hub_dir / 'acme'} is a symbolic link to {external / 'source'}:" in str(
        excinfo.value
    )


@pytest.mark.parametrize("loop", ["hub", "sidecar"])
async def test_a_symlink_loop_is_the_documented_error(
    loop: str, isolated_env: Path
) -> None:
    """A loop in the cache path is a ``ValueError``, before anything is fetched.

    Only Python 3.12 raises on a loop; later versions resolve it without
    complaint, so there is nothing to convert.
    """
    if sys.version_info >= (3, 13):
        pytest.skip("Python 3.13+ resolves symbolic link loops without raising")
    if loop == "hub":
        isolated_env.mkdir(parents=True)
        (isolated_env / "hub").symlink_to("hub")
    else:
        target = hub_task_dir(REF_A)
        target.mkdir(parents=True)
        (target / "task.toml").write_text("", encoding="utf-8")
        sidecar = hub._sidecar_path(target)
        sidecar.symlink_to(sidecar.name)
    fake = FakeHub()
    with pytest.raises(ValueError, match="cannot be resolved.*forms a loop"):
        await download_hub_tasks([REF_A], client=fake.client())
    assert fake.requests == []


@pytest.mark.parametrize(
    "archive_path",
    [
        "../../../rest/v1/other",
        "packages/acme/../../../x/dist.tar.gz",
        "/packages/acme/task-a/dist.tar.gz",
        "packages/acme/task-a/dist.tar.gz?download=1",
        "packages/acme/task-a/dist.tar.gz#frag",
        "",
        ".",
        "packages/./dist.tar.gz",
        "packages//dist.tar.gz",
        "packages/acme/",
        "a/%2e%2e/%2e%2e/other/x",
        "a%2F%2E%2E%2Fother",
        "x%3Fq=1",
        "x%23frag",
        "a\\b",
        "a\x00b",
        "https://example.invalid/dist.tar.gz",
    ],
)
async def test_archive_paths_that_leave_the_bucket_are_rejected(
    archive_path: str,
) -> None:
    """Anything but ``/``-separated plain segments is never requested.

    That covers ``..``, a leading ``/``, ``?`` or ``#``, their percent-encoded
    forms, backslashes, control characters, empty or dot segments and URLs.
    """
    fake = FakeHub()
    with pytest.raises(ValueError, match="archive path"):
        await fake.client().download_archive(archive_path, Path("unused"))
    assert fake.requests == []

    if archive_path:  # the same check guards a task's resolved archive path
        fake.archive_path = archive_path
        with pytest.raises(ValueError, match="archive path"):
            await download_hub_tasks([REF_A], client=fake.client())
        assert [r.url.path for r in fake.requests] == [
            "/rest/v1/rpc/resolve_task_version"
        ]
        assert not hub_task_dir(REF_A).exists()


@pytest.mark.parametrize(
    "archive_path,reason",
    [
        ("packages/_legacy/dist.tar.gz", "'_legacy' is not a valid path component"),
        ("packages/task..v1/dist.tar.gz", "'task..v1' is not a valid path component"),
        (None, "it is not a string"),
    ],
)
async def test_archive_path_errors_name_the_failing_segment(
    archive_path: str | None, reason: str
) -> None:
    """The error says which segment failed and why, not only the alphabet."""
    with pytest.raises(ValueError) as excinfo:
        await FakeHub().client().download_archive(archive_path, Path("unused"))  # type: ignore[arg-type]
    assert reason in str(excinfo.value)
    assert "without '..'" in str(excinfo.value) or archive_path is None


@pytest.mark.parametrize(
    "archive_path",
    [
        f"packages/acme/task-a/{HASH_A}/dist.tar.gz",
        f"packages/abundant/clap-rs__clap-5476/{HASH_A}/archive.harbor",
        f"packages/aider/polyglot_java_queen-attack/{HASH_A}/dist.tar.gz",
    ],
)
async def test_hub_archive_path_shapes_are_accepted(archive_path: str) -> None:
    """The path shapes the live hub returns pass and are requested unchanged."""
    fake = FakeHub()
    fake.archive_path = archive_path
    await download_hub_tasks([REF_A], client=fake.client())
    storage = [
        r.url.raw_path.decode() for r in fake.requests if "storage" in r.url.path
    ]
    assert storage == [f"/storage/v1/object/authenticated/packages/{archive_path}"]


@pytest.mark.parametrize(
    "org,name,digest,field",
    [
        ("../acme", "task-a", HASH_A, "org"),
        (ORG, "/task-a", HASH_A, "name"),
        (ORG, "task-a", "../" + "a" * 61, "content_hash"),
    ],
)
def test_hub_task_ref_validates_on_construction(
    org: str, name: str, digest: str, field: str
) -> None:
    """Every ``HubTaskRef`` is safe to turn into a cache path, however it is built."""
    with pytest.raises(ValueError, match=f"hub task {field}"):
        HubTaskRef(org, name, digest)


async def test_concurrent_extractions_of_one_task_are_safe(tmp_path: Path) -> None:
    """Several writers racing on one target all succeed; the result is complete."""
    archive = tmp_path / "dist.tar.gz"
    archive.write_bytes(task_archive("racy"))
    target = hub_task_dir(REF_A)
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = list(
            pool.map(lambda _: hub._extract_archive(archive, target, False), range(6))
        )
    assert results.count(True) >= 1
    assert (target / "instruction.md").read_text(encoding="utf-8") == "racy"
    assert not list(target.parent.glob(".*"))


@pytest.mark.parametrize(
    "fail_first_n,fail_with,raises",
    [
        (2, httpx.ConnectError("boom"), None),
        (10, httpx.ConnectError("boom"), httpx.ConnectError),
        (3, 503, httpx.HTTPStatusError),
    ],
)
async def test_transient_errors_are_retried(
    fail_first_n: int, fail_with: Exception | int, raises: type[Exception] | None
) -> None:
    """Connection errors and 5xx are retried three times, then raised."""
    fake = FakeHub()
    fake.fail_first_n, fake.fail_with = fail_first_n, fail_with
    if raises is None:
        meta = await fake.client().resolve_dataset(PackageRef(ORG, NAME, "latest"))
        assert meta.dataset_version_id == DV_ID
    else:
        with pytest.raises(raises):
            await fake.client().resolve_dataset(PackageRef(ORG, NAME, "latest"))


def test_env_overrides_for_url_and_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Harbor's env vars relocate the hub for local or private deployments."""
    monkeypatch.setenv("HARBOR_SUPABASE_URL", "https://example.test/")
    monkeypatch.setenv("HARBOR_SUPABASE_PUBLISHABLE_KEY", "k")
    client = HubClient()
    assert (client.base_url, client.api_key) == ("https://example.test", "k")
    monkeypatch.delenv("HARBOR_SUPABASE_URL")
    assert HubClient().base_url == hub.DEFAULT_HUB_URL


@pytest.mark.parametrize(
    "path,expected",
    [
        (r"\\?\C:\cache\hub\acme", r"C:\cache\hub\acme"),
        (r"\\?\UNC\server\share\cache", r"\\server\share\cache"),
        (r"C:\cache\hub\acme", r"C:\cache\hub\acme"),
        (r"\\server\share\cache", r"\\server\share\cache"),
        # Neither a drive nor a network path: left as it is.
        (r"\\?\Volume{1b3b1146}\cache", r"\\?\Volume{1b3b1146}\cache"),
        (r"\\.\pipe\docker_engine", r"\\.\pipe\docker_engine"),
        ("/home/user/.cache/hub", "/home/user/.cache/hub"),
    ],
)
def test_resolved_path_loses_the_extended_prefix(path: str, expected: str) -> None:
    r"""``\\?\C:\dir`` and ``C:\dir`` are one place, so the short spelling is compared."""
    assert hub._without_extended_prefix(path) == expected


@pytest.mark.skipif(
    sys.platform != "win32", reason="a Windows host looks a path up twice"
)
def test_directory_made_during_the_check_does_not_refuse_the_task(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another writer making the task's directory mid-check is not a refusal."""
    target = hub_task_dir(REF_A)
    # Looked up by name: the function is there on a Windows host only.
    look_up: Callable[[str], str] = vars(ntpath)["_getfinalpathname"]
    answers: list[int | None] = []

    def look_up_while_another_writer_works(path: str) -> str:
        try:
            return look_up(path)
        except OSError as exc:
            if path.endswith(".json"):
                answers.append(getattr(exc, "winerror", None))
                target.parent.mkdir(parents=True, exist_ok=True)
            raise

    monkeypatch.setattr(ntpath, "_getfinalpathname", look_up_while_another_writer_works)
    hub._require_in_hub_cache(target)
    # The two lookups of the sidecar did disagree, or this test proves nothing.
    assert len(set(answers)) > 1, answers

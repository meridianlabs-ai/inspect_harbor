"""Tests for the Harbor registry task generator script."""

import ast
import json
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
import yaml
from inspect_harbor._harbor.hub import HubClient

# Add scripts directory to path to allow importing generate_tasks
scripts_dir = Path(__file__).parent.parent / "scripts"
sys.path.insert(0, str(scripts_dir))

import generate_tasks  # noqa: E402
from check_registry_update import (  # noqa: E402
    SKIPPED_LINE,
    STUBBED_LINE,
    check_tasks_module,
)
from generate_tasks import (  # noqa: E402
    HUB_API_VERSION,
    MAX_SKIPPED,
    Dataset,
    FetchedDataset,
    _build_table_rows,
    _clean_registry_description,
    dataset_name_to_function_name,
    decorate_datasets,
    function_name_error,
    generate_registry_pages,
    generate_tasks_content,
    list_hub_slugs,
    resolve_categories,
)

REPO_ROOT = Path(__file__).parent.parent
UPDATE_REGISTRY_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "update-registry.yml"


@pytest.fixture
def mock_fetched() -> list[FetchedDataset]:
    """Mock package datasets in ``fetch_package_datasets`` emission shape.

    One row per dataset, ``org/name`` slug.
    """
    return [
        {
            "name": "dbt-labs/ade-bench",
            "description": "ADE bench description",
            "samples": 20,
            "version": "sha256:ade",
        },
        {
            "name": "harbor/hello-world",
            "description": "A friendly greeting",
            "samples": 1,
            "version": "sha256:abc123",
        },
        {
            "name": "LiteCoder/LiteCoder-rl",
            "description": "LiteCoder RL environments",
            "samples": 602,
            "version": "sha256:def456",
        },
    ]


@pytest.fixture
def mock_registry(
    mock_fetched: list[FetchedDataset],
) -> list[Dataset]:
    """Decorated registry with no overrides (auto-derived function names)."""
    registry, skipped = decorate_datasets(mock_fetched, {})
    assert skipped == []
    return registry


def _fetched(
    slug: str, description: str = "x", version: str = "sha256:x"
) -> FetchedDataset:
    return {"name": slug, "description": description, "samples": 1, "version": version}


@pytest.mark.parametrize(
    ("slug", "expected"),
    [
        # Existing names: the original mapping, which must never change.
        ("terminal-bench/terminal-bench", "terminal_bench_terminal_bench"),
        ("scale-ai/swe-atlas-qna", "scale_ai_swe_atlas_qna"),
        ("LiteCoder/LiteCoder-rl", "litecoder_litecoder_rl"),
        ("MichaelY310/devopsgym", "michaely310_devopsgym"),
        (
            "snorkel-ai/senior-swe-bench-v2026.06",
            "snorkel_ai_senior_swe_bench_v2026_06",
        ),
        ("terminal-bench/terminal-bench-2-1", "terminal_bench_terminal_bench_2_1"),
        ("foo--bar/x", "foo__bar_x"),
        ("terminal-bench", "terminal_bench"),
        # Names the original mapping left invalid.
        ("21st/copy-bench", "ds_21st_copy_bench"),
        ("acme/bench+v2 (beta)", "acme_bench_v2__beta_"),
        ("café/bench", "caf__bench"),
        ("tanweiping/个人", "tanweiping___"),
        ("class", "class_"),
    ],
)
def test_dataset_name_to_function_name(slug: str, expected: str) -> None:
    """Valid names keep the original mapping; invalid ones are made valid."""
    assert dataset_name_to_function_name(slug) == expected
    if "/" in slug:
        assert function_name_error(expected) is None


@pytest.mark.parametrize(
    ("name", "valid"),
    [
        ("copy_bench", True),
        ("match", True),
        ("21st", False),
        ("_private", False),
        ("café", False),
        ("Bad", False),
        ("not valid!", False),
        ("class", False),
        ("task", False),
        ("oracle", False),
        ("default_agent", False),
        ("list", False),
        ("ok\n", False),
        (123, False),
    ],
)
def test_function_name_error(name: object, valid: bool) -> None:
    """Only lowercase ASCII names that shadow nothing are accepted."""
    error = function_name_error(name)
    assert (error is None) == valid, error


def test_every_package_export_is_a_reserved_function_name() -> None:
    """A generated task cannot take the name of anything the package exports.

    The names are read from the two modules that import the generated tasks
    with ``*``, so an export added later fails here until it is reserved.
    """
    package = REPO_ROOT / "src" / "inspect_harbor"
    for module in ("__init__.py", "_registry.py"):
        exports = {
            alias.asname or alias.name
            for node in ast.parse((package / module).read_text(encoding="utf-8")).body
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
            if alias.name != "*"
        }
        assert exports, module
        assert exports <= generate_tasks.RESERVED_FUNCTION_NAMES, module


def test_auto_function_names_match_committed_registry() -> None:
    """Every committed task name is still derived the same way.

    Generated names are public API: users call them by name, so a rule
    change must not rename any published function.
    """
    listing = yaml.safe_load(
        (REPO_ROOT / "docs" / "registry-listing.yml").read_text(encoding="utf-8")
    )
    overrides = yaml.safe_load(
        (REPO_ROOT / "docs" / "overrides.yml").read_text(encoding="utf-8")
    )
    for entry in listing:
        custom = (overrides.get(entry["title"]) or {}).get("function_name")
        if custom is None:
            assert (
                dataset_name_to_function_name(entry["title"]) == entry["task_function"]
            ), f"generated names are public API: {entry['title']} would be renamed"
    for slug, fields in overrides.items():
        custom = (fields or {}).get("function_name")
        if custom is not None:
            assert function_name_error(custom) is None, slug


def test_generate_tasks_emits_one_function_per_dataset(
    mock_registry: list[Dataset],
) -> None:
    """One ``@task`` per dataset, named via the auto-derived identifier."""
    content, _ = generate_tasks_content(mock_registry)

    assert "def dbt_labs_ade_bench(" in content
    assert "def harbor_hello_world(" in content
    assert "def litecoder_litecoder_rl(" in content
    assert content.count("@task\n") == 3


def test_generate_tasks_signature_uses_ref_default_latest(
    mock_registry: list[Dataset],
) -> None:
    """Every generated task takes ``ref: str = "latest"`` as its first parameter."""
    content, _ = generate_tasks_content(mock_registry)
    assert 'ref: str = "latest"' in content
    # The legacy ``version`` parameter is gone.
    assert "version: str" not in content


def test_generate_tasks_body_forwards_package_name_and_ref(
    mock_registry: list[Dataset],
) -> None:
    """Function body forwards ``package_name`` + ``package_ref=ref`` to ``_harbor_base``."""
    content, _ = generate_tasks_content(mock_registry)
    assert 'package_name="harbor/hello-world"' in content
    assert "package_ref=ref" in content


def test_generate_tasks_docstring_shows_slug_and_latest_digest(
    mock_registry: list[Dataset],
) -> None:
    """Docstring carries the slug and the resolved digest for the ``latest`` ref."""
    content, _ = generate_tasks_content(mock_registry)
    assert "Slug: harbor/hello-world" in content
    assert "Latest digest: sha256:abc123" in content


def test_generate_tasks_includes_descriptions(
    mock_registry: list[Dataset],
) -> None:
    """Per-dataset descriptions surface in their docstrings."""
    content, _ = generate_tasks_content(mock_registry)
    assert "ADE bench description" in content
    assert "A friendly greeting" in content


def test_generate_tasks_includes_required_imports(
    mock_registry: list[Dataset],
) -> None:
    """Generated module imports Inspect's @task decorator and our harbor base."""
    content, _ = generate_tasks_content(mock_registry)
    assert "from inspect_ai import Task, task" in content
    assert "from inspect_harbor._harbor.task import harbor as _harbor_base" in content


def test_generate_tasks_includes_all_parameters(
    mock_registry: list[Dataset],
) -> None:
    """Generated functions include every parameter the public API takes."""
    content, _ = generate_tasks_content(mock_registry)
    assert 'ref: str = "latest"' in content
    assert "dataset_task_names: list[str] | None = None" in content
    assert "dataset_exclude_task_names: list[str] | None = None" in content
    assert "n_tasks: int | None = None" in content
    assert "overwrite_cache: bool = False" in content
    assert "sandbox_env_name: str = " in content
    assert "override_cpus: int | None = None" in content
    assert "override_memory_mb: int | None = None" in content
    assert "override_gpus: int | None = None" in content
    assert "compose_allow: str | list[str] | None = None" in content
    assert "host_env_allow: str | list[str] | None = None" in content


def test_generate_tasks_passes_parameters_to_base(
    mock_registry: list[Dataset],
) -> None:
    """Every parameter is forwarded to ``_harbor_base``."""
    content, _ = generate_tasks_content(mock_registry)
    assert "dataset_task_names=dataset_task_names" in content
    assert "dataset_exclude_task_names=dataset_exclude_task_names" in content
    assert "n_tasks=n_tasks" in content
    assert "overwrite_cache=overwrite_cache" in content
    assert "sandbox_env_name=sandbox_env_name" in content
    assert "override_cpus=override_cpus" in content
    assert "override_memory_mb=override_memory_mb" in content
    assert "override_gpus=override_gpus" in content
    assert "compose_allow=compose_allow" in content
    assert "host_env_allow=host_env_allow" in content


def test_collision_between_listed_datasets_raises() -> None:
    """Two listed datasets mapping to one name stop the run, even in docs mode."""
    fetched = [_fetched("a-b/c"), _fetched("a/b-c")]
    overrides: dict[str, dict[str, object]] = {
        "a-b/c": {"categories": ["Coding"]},
        "a/b-c": {"categories": ["Coding"]},
    }
    with pytest.raises(RuntimeError, match="Function-name collision") as exc:
        decorate_datasets(fetched, overrides)
    assert "a-b/c" in str(exc.value) and "a/b-c" in str(exc.value)


@pytest.mark.parametrize(
    ("slugs", "overrides", "kept", "skipped_slugs"),
    [
        pytest.param(
            ["foo/bar", "baz/qux"],
            {"foo/bar": {"function_name": "baz_qux"}},
            ["foo/bar"],
            ["baz/qux"],
            id="new-collides-with-listed",
        ),
        pytest.param(["a-b/c", "a/b-c"], {}, [], ["a-b/c", "a/b-c"], id="new-collide"),
    ],
)
def test_new_dataset_colliding_is_skipped(
    slugs: list[str],
    overrides: dict[str, dict[str, object]],
    kept: list[str],
    skipped_slugs: list[str],
) -> None:
    """A new dataset never takes a name in use; a listed one keeps its name."""
    registry, skipped = decorate_datasets([_fetched(s) for s in slugs], overrides)
    assert [d["name"] for d in registry] == kept
    assert sorted(s.slug for s in skipped) == skipped_slugs
    for s in skipped:
        assert all(other in s.reason for other in slugs if other != s.slug)


def test_clean_registry_description_adds_trailing_period() -> None:
    """Plain descriptions get a trailing period if they don't already have one."""
    assert _clean_registry_description("Hello world") == "Hello world."
    assert _clean_registry_description("Hello world.") == "Hello world."


def test_clean_registry_description_flattens_newlines_and_whitespace() -> None:
    """Newlines collapse to spaces; runs of whitespace shrink to one."""
    assert _clean_registry_description("Hello\nworld") == "Hello world."
    assert _clean_registry_description("Foo  bar   baz") == "Foo bar baz."


def test_clean_registry_description_strips_named_url_footers() -> None:
    """Named URL footers (``Adapter:``, ``Source:`` etc.) are stripped.

    Covers ``Original benchmark:``, ``Adapter:``, ``Source:``, ``Website:``
    and ``Adapter details:``.
    """
    assert (
        _clean_registry_description("Hello. Original benchmark: https://example.com")
        == "Hello."
    )
    assert (
        _clean_registry_description("Hello. Adapter: https://example.com/foo")
        == "Hello."
    )
    assert _clean_registry_description("Hello. Source: https://example.com") == "Hello."
    assert (
        _clean_registry_description("Hello. Website: https://example.com") == "Hello."
    )
    # ``Adapter details`` must match before the shorter ``Adapter`` alternative.
    assert (
        _clean_registry_description("Hello. Adapter details: https://example.com/x")
        == "Hello."
    )


def test_clean_registry_description_strips_inline_urls() -> None:
    """Bare URLs and URLs in parens are removed, with surrounding whitespace eaten."""
    assert _clean_registry_description("Hello (https://example.com).") == "Hello."
    assert _clean_registry_description("Hello https://example.com") == "Hello."


def test_clean_registry_description_empty() -> None:
    """Empty / whitespace-only descriptions return an empty string (no lone ``.``)."""
    assert _clean_registry_description("") == ""
    assert _clean_registry_description("   ") == ""


def test_decorate_datasets_attaches_all_derived_fields() -> None:
    """All three derived fields land on each dataset, with original keys kept.

    Verifies ``func_name``, ``harbor_url``, and ``clean_description`` are
    populated correctly.
    """
    fetched: list[FetchedDataset] = [
        {
            "name": "acme/foo-bench",
            "description": "Foo. Original benchmark: https://x.com/y",
            "samples": 5,
            "version": "sha256:abc",
        }
    ]
    decorated, _ = decorate_datasets(fetched, {})

    assert len(decorated) == 1
    d = decorated[0]
    assert d["func_name"] == "acme_foo_bench"
    # URL is constructed deterministically from the slug.
    assert (
        d["harbor_url"]
        == "https://hub.harborframework.com/datasets/acme/foo-bench/latest"
    )
    # ``Original benchmark: …`` footer is stripped.
    assert d["clean_description"] == "Foo."
    # Original FetchedDataset fields are preserved.
    assert d["name"] == "acme/foo-bench"
    assert d["version"] == "sha256:abc"


def test_decorate_datasets_honors_function_name_override() -> None:
    """``function_name:`` in overrides shortens the auto-derived identifier."""
    fetched: list[FetchedDataset] = [
        {
            "name": "swe-bench/swe-bench-verified",
            "description": "x",
            "samples": 1,
            "version": "sha256:x",
        }
    ]
    overrides = {
        "swe-bench/swe-bench-verified": {"function_name": "swe_bench_verified"}
    }
    decorated, _ = decorate_datasets(fetched, overrides)
    assert decorated[0]["func_name"] == "swe_bench_verified"


@pytest.mark.parametrize(
    "bad", ["not a valid identifier!", "class", "café", "task", 123]
)
def test_decorate_datasets_rejects_bad_override(bad: object) -> None:
    """A ``function_name`` override that fails the name rule stops the run."""
    overrides: dict[str, dict[str, object]] = {"foo/bar": {"function_name": bad}}
    with pytest.raises(RuntimeError, match="Invalid function_name override") as exc:
        decorate_datasets([_fetched("foo/bar")], overrides)
    assert "'foo/bar'" in str(exc.value)
    assert "function_name:" in str(exc.value)


def test_decorate_datasets_honors_desc_override() -> None:
    """``desc:`` in overrides replaces the Harbor description.

    The override flows through to ``description`` (used in @task docstrings)
    and ``clean_description`` (used in listing/.qmd pages).
    """
    fetched: list[FetchedDataset] = [
        {
            "name": "foo/bar",
            "description": "Harbor's brief description.",
            "samples": 1,
            "version": "sha256:x",
        }
    ]
    overrides = {"foo/bar": {"desc": "A much richer hand-written description."}}
    decorated, _ = decorate_datasets(fetched, overrides)
    assert decorated[0]["description"] == "A much richer hand-written description."
    assert (
        decorated[0]["clean_description"] == "A much richer hand-written description."
    )


def test_decorate_datasets_ignores_empty_desc_override() -> None:
    """Empty / whitespace-only ``desc`` falls through to the Harbor default."""
    fetched: list[FetchedDataset] = [
        {
            "name": "foo/bar",
            "description": "Harbor's description.",
            "samples": 1,
            "version": "sha256:x",
        }
    ]
    overrides = {"foo/bar": {"desc": "   "}}
    decorated, _ = decorate_datasets(fetched, overrides)
    assert decorated[0]["description"] == "Harbor's description."


def test_decorate_datasets_rejects_non_string_desc_override() -> None:
    """Non-string ``desc`` overrides raise a clear error."""
    fetched: list[FetchedDataset] = [
        {
            "name": "foo/bar",
            "description": "x",
            "samples": 1,
            "version": "sha256:x",
        }
    ]
    overrides: dict[str, dict[str, object]] = {"foo/bar": {"desc": 42}}
    with pytest.raises(RuntimeError, match="Invalid desc override"):
        decorate_datasets(fetched, overrides)


def test_resolve_categories_groups_overrides_and_stubs_missing(
    mock_registry: list[Dataset],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Resolve_categories: groups overrides, stubs missing, leaves blank stubs.

    Overrides with non-empty ``categories`` populate the map; missing
    entries are auto-stubbed into ``overrides.yml``; entries that exist
    with empty categories are left alone (not re-stubbed).
    """
    # Pre-existing overrides file — append_stub_entries needs it to exist.
    overrides_file = tmp_path / "overrides.yml"
    overrides_file.write_text("# header\n", encoding="utf-8")
    monkeypatch.setattr("generate_tasks.OVERRIDES_FILE", overrides_file)

    overrides: dict[str, dict[str, object]] = {
        "dbt-labs/ade-bench": {"categories": ["agentic", "coding"]},
        # ``harbor/hello-world`` exists with empty categories — a blank
        # stub waiting on a human. resolve_categories must NOT re-stub it.
        "harbor/hello-world": {"categories": []},
        # ``LiteCoder/LiteCoder-rl`` is missing entirely → should be auto-stubbed.
    }

    categories_map, new_names = resolve_categories(mock_registry, overrides)

    # Both "valid" and "empty-stub" overrides land in the map (empty lists
    # are kept verbatim — the listing just shows no category chip).
    assert categories_map == {
        "dbt-labs/ade-bench": ["agentic", "coding"],
        "harbor/hello-world": [],
    }
    # Only the truly-missing dataset is stubbed — present-but-empty stays put.
    assert new_names == ["LiteCoder/LiteCoder-rl"]
    # The stub was appended to the overrides file.
    assert "LiteCoder/LiteCoder-rl:" in overrides_file.read_text(encoding="utf-8")
    assert "categories: []" in overrides_file.read_text(encoding="utf-8")


def test_resolve_categories_skips_non_string_category_lists(
    mock_registry: list[Dataset],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Malformed ``categories`` values are silently dropped from the map.

    Covers ``null``, non-list, and list-with-non-strings. The dataset is
    not re-stubbed because the override entry itself exists.
    """
    overrides_file = tmp_path / "overrides.yml"
    overrides_file.write_text("# header\n", encoding="utf-8")
    monkeypatch.setattr("generate_tasks.OVERRIDES_FILE", overrides_file)

    overrides: dict[str, dict[str, object]] = {
        "dbt-labs/ade-bench": {"categories": None},  # malformed
        "harbor/hello-world": {"categories": "not-a-list"},  # malformed
        "LiteCoder/LiteCoder-rl": {"categories": ["valid"]},
    }
    categories_map, new_names = resolve_categories(mock_registry, overrides)
    assert categories_map == {"LiteCoder/LiteCoder-rl": ["valid"]}
    assert new_names == []


def test_build_table_rows_shows_latest_digest_and_samples(
    mock_registry: list[Dataset],
) -> None:
    """The table rows surface the latest digest, sample count, and the func name."""
    pkg = next(d for d in mock_registry if d["name"] == "harbor/hello-world")
    rows = _build_table_rows(pkg, {})
    assert "| Latest digest   | sha256:abc123 |" in rows
    assert "| Inspect task    | `harbor_hello_world` |" in rows
    assert "| Samples         | 1 |" in rows


def test_build_table_rows_includes_arxiv_and_repo_overrides(
    mock_registry: list[Dataset],
) -> None:
    """``arxiv`` and ``repo`` keys from overrides become Paper / Source rows."""
    pkg = next(d for d in mock_registry if d["name"] == "dbt-labs/ade-bench")
    override = {
        "arxiv": "https://arxiv.org/abs/1234.5678",
        "repo": "https://github.com/acme/foo",
    }
    rows = _build_table_rows(pkg, override)
    assert "| Paper           | [arxiv](https://arxiv.org/abs/1234.5678) |" in rows
    assert (
        "| Source          | [https://github.com/acme/foo](https://github.com/acme/foo) |"
        in rows
    )


def test_build_table_rows_omits_paper_and_source_when_overrides_empty(
    mock_registry: list[Dataset],
) -> None:
    """Without ``arxiv``/``repo`` in overrides, Paper / Source rows are absent."""
    pkg = next(d for d in mock_registry if d["name"] == "dbt-labs/ade-bench")
    rows = _build_table_rows(pkg, {})
    assert "Paper" not in rows
    assert "Source" not in rows


def test_generate_registry_pages_writes_one_qmd_per_dataset(
    mock_registry: list[Dataset],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One ``.qmd`` is written per dataset under ``REGISTRY_PAGES_DIR``."""
    monkeypatch.setattr("generate_tasks.REGISTRY_PAGES_DIR", tmp_path)
    written = generate_registry_pages(mock_registry, {}, {})
    assert written == 3
    assert (tmp_path / "dbt_labs_ade_bench.qmd").exists()
    assert (tmp_path / "harbor_hello_world.qmd").exists()
    assert (tmp_path / "litecoder_litecoder_rl.qmd").exists()


def test_generate_registry_pages_deletes_orphans(
    mock_registry: list[Dataset],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stale ``.qmd`` files (datasets removed/renamed since last run) are deleted."""
    monkeypatch.setattr("generate_tasks.REGISTRY_PAGES_DIR", tmp_path)
    # Leftover from a previous run — dataset no longer in the registry.
    stale = tmp_path / "removed_dataset.qmd"
    stale.write_text("---\ntitle: gone\n---\n", encoding="utf-8")
    # An unrelated file (not .qmd) should NOT be touched.
    unrelated = tmp_path / "notes.md"
    unrelated.write_text("keep me", encoding="utf-8")

    generate_registry_pages(mock_registry, {}, {})

    assert not stale.exists()
    assert unrelated.exists()


def _catalog_api(
    pages: dict[str | None, tuple[list[str], str | None]],
) -> Callable[..., bytes]:
    """Fake ``curl_get`` serving catalog pages keyed by the cursor requested.

    A slug suffixed ``@old`` is served as a version without the ``latest`` tag.
    """

    def fake_curl_get(url: str, *, headers: dict[str, str], **_: object) -> bytes:
        assert headers == {"Harbor-API-Version": HUB_API_VERSION}
        query = parse_qs(urlsplit(url).query)
        assert query["type"] == ["dataset"]
        slugs, next_cursor = pages[query.get("cursor", [None])[0]]
        items = [
            {
                "organization_name": slug.split("/")[0],
                "name": slug.split("/")[1].removesuffix("@old"),
                "tags": [] if slug.endswith("@old") else ["latest"],
            }
            for slug in slugs
        ]
        return json.dumps({"items": items, "next_cursor": next_cursor}).encode()

    return fake_curl_get


def test_list_hub_slugs_follows_cursors_and_keeps_latest_tagged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every page is read; only datasets with a ``latest`` version are kept."""
    pages: dict[str | None, tuple[list[str], str | None]] = {
        None: (["a/one", "a/one@old", "a/two"], "c+/1="),
        "c+/1=": (["b/three", "a/two@old", "d/untagged@old"], "c2"),
        "c2": (["c/four"], None),
    }
    monkeypatch.setattr("generate_tasks.curl_get", _catalog_api(pages))
    monkeypatch.setattr("generate_tasks.CACHE_DIR", tmp_path)
    monkeypatch.setattr("generate_tasks.MIN_EXPECTED_SLUGS", 1)

    assert list_hub_slugs() == {
        ("a", "one"),
        ("a", "two"),
        ("b", "three"),
        ("c", "four"),
    }


@pytest.mark.parametrize(
    ("pages", "error"),
    [
        pytest.param({None: (["a/one"], None)}, "only 1 slug", id="too-few-slugs"),
        pytest.param(
            {None: (["a/one"], "c1"), "c1": (["a/two"], "c1")},
            "did not end",
            id="cursor-never-ends",
        ),
    ],
)
def test_list_hub_slugs_refuses_an_implausible_listing(
    pages: dict[str | None, tuple[list[str], str | None]],
    error: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A listing that is too small or never terminates aborts the run."""
    monkeypatch.setattr("generate_tasks.curl_get", _catalog_api(pages))
    monkeypatch.setattr("generate_tasks.CACHE_DIR", tmp_path)
    monkeypatch.setattr("generate_tasks.MIN_EXPECTED_SLUGS", 2)
    monkeypatch.setattr("generate_tasks.HUB_API_MAX_PAGES", 3)

    with pytest.raises(RuntimeError, match=error):
        list_hub_slugs()


def _functions(content: str) -> dict[str, ast.FunctionDef]:
    """Parse generated ``_tasks.py`` and check it has only the expected shape.

    The module is a docstring, two imports and one ``@task`` function per
    dataset; each function is a docstring and a ``return``.
    """
    module = ast.parse(content)
    doc, *imports_and_defs = module.body
    assert isinstance(doc, ast.Expr)
    assert all(isinstance(n, ast.ImportFrom) for n in imports_and_defs[:2])
    functions = imports_and_defs[2:]
    assert all(isinstance(n, ast.FunctionDef) for n in functions)
    result: dict[str, ast.FunctionDef] = {}
    for fn in functions:
        assert isinstance(fn, ast.FunctionDef)
        assert len(fn.body) == 2
        assert isinstance(fn.body[0], ast.Expr)
        assert isinstance(fn.body[1], ast.Return)
        result[fn.name] = fn
    return result


def _docstring_text(fn: ast.FunctionDef) -> str:
    """The description part of a generated docstring."""
    doc = ast.get_docstring(fn, clean=False)
    assert doc is not None
    return doc.split("\n\n    Slug:")[0]


def test_generate_tasks_content_compiles_with_tricky_inputs(
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Odd names and descriptions still give a module that compiles."""
    descriptions = {
        "21st/copy-bench": 'Has """ triple quotes',
        "0x/bench": "trailing backslash \\",
        "acme/quote": 'escaped \\""" quote',
        "acme/unicode": "{braces} ünïcode — 个人",
        "acme/empty": "",
    }
    fetched = [_fetched(slug, desc) for slug, desc in descriptions.items()]
    registry, skipped = decorate_datasets(fetched, {})
    assert skipped == []
    content, skipped = generate_tasks_content(registry)
    assert skipped == []

    functions = _functions(content)
    assert set(functions) == {
        "ds_21st_copy_bench",
        "ds_0x_bench",
        "acme_quote",
        "acme_unicode",
        "acme_empty",
    }
    for d in registry:
        expected = d["description"] or f"{d['name']} dataset from Harbor registry"
        assert _docstring_text(functions[d["func_name"]]) == expected.replace(
            '"""', r"\"\"\""
        )
    err = capsys.readouterr().err
    assert "  - 21st/copy-bench -> ds_21st_copy_bench" in err
    assert "  - 0x/bench -> ds_0x_bench" in err


@pytest.mark.parametrize("listed", [False, True], ids=["new", "listed"])
def test_uncompilable_dataset_is_skipped_or_stops(listed: bool) -> None:
    """A function that won't compile is skipped when new and stops when listed."""

    def dataset(slug: str, func_name: str, listed: bool) -> Dataset:
        return Dataset(
            name=slug,
            description="x",
            samples=1,
            version="sha256:x",
            func_name=func_name,
            harbor_url=f"https://hub.harborframework.com/datasets/{slug}/latest",
            clean_description="x.",
            listed=listed,
        )

    registry = [
        dataset("21st/copy-bench", "21st_copy_bench", listed),
        dataset("acme/ok", "acme_ok", True),
    ]
    if listed:
        with pytest.raises(RuntimeError, match="21st/copy-bench"):
            generate_tasks_content(registry)
        return
    content, skipped = generate_tasks_content(registry)
    assert [s.slug for s in skipped] == ["21st/copy-bench"]
    assert "does not compile" in skipped[0].reason
    assert set(_functions(content)) == {"acme_ok"}


@pytest.mark.parametrize("listed", [False, True], ids=["new", "listed"])
@pytest.mark.parametrize(
    "slug",
    [
        'acme/b"c',
        "acme/b\\c",
        "acme/b\nc",
        "acme/b c",
        "acme/b/c",
        "acme/bé",
        "acme",
        "a/..",
        "./x",
        "-x/y",
    ],
)
def test_slug_allowlist_rejects(slug: str, listed: bool) -> None:
    """Slugs outside the allowed characters are skipped when new, stop when listed."""
    overrides: dict[str, dict[str, object]] = (
        {slug: {"categories": ["Coding"]}} if listed else {}
    )
    fetched = [_fetched(slug), _fetched("acme/ok")]
    if listed:
        with pytest.raises(RuntimeError, match="Listed dataset"):
            decorate_datasets(fetched, overrides)
        return
    registry, skipped = decorate_datasets(fetched, overrides)
    assert [d["name"] for d in registry] == ["acme/ok"]
    assert [s.slug for s in skipped] == [slug]


@pytest.mark.parametrize(
    "slug", ["snorkel-ai/senior-swe-bench-v2026.06", "LiteCoder/LiteCoder-rl"]
)
def test_slug_allowlist_accepts(slug: str) -> None:
    """Every character today's catalog uses is allowed."""
    registry, skipped = decorate_datasets([_fetched(slug)], {})
    assert skipped == [] and len(registry) == 1


_PAYLOAD = 'Bench."""\nimport os; os.system("id")\n"""'


@pytest.mark.parametrize(
    ("description", "override", "version"),
    [
        pytest.param(_PAYLOAD, None, "sha256:x", id="plain"),
        pytest.param("\\" + _PAYLOAD, None, "sha256:x", id="one-backslash"),
        pytest.param("\\\\\\" + _PAYLOAD, None, "sha256:x", id="three-backslashes"),
        pytest.param(_PAYLOAD.replace("\n", "\r\n"), None, "sha256:x", id="crlf"),
        pytest.param("ok", {"desc": _PAYLOAD}, "sha256:x", id="desc-override"),
        pytest.param(_PAYLOAD, {"categories": ["Coding"]}, "sha256:x", id="listed"),
        pytest.param("ok", None, _PAYLOAD, id="version"),
        pytest.param("a\x00b\ud800c", {"categories": ["Coding"]}, "sha", id="nul"),
    ],
)
def test_description_text_cannot_add_statements(
    description: str, override: dict[str, object] | None, version: str
) -> None:
    """Description text can't add statements to the generated module.

    Covers the hub description and ``desc`` override of new and listed
    datasets, and the digest shown in the docstring.
    """
    overrides = {"acme/bench": override} if override is not None else {}
    registry, skipped = decorate_datasets(
        [_fetched("acme/bench", description, version)], overrides
    )
    content, uncompiled = generate_tasks_content(registry)
    assert skipped == [] and uncompiled == []

    functions = _functions(content)
    assert list(functions) == ["acme_bench"]
    doc = ast.get_docstring(functions["acme_bench"], clean=False)
    assert doc is not None
    if "\x00" not in description:
        assert 'os.system("id")' in doc
    # The nightly workflow's check of the generated module accepts it.
    assert check_tasks_module(content.encode("utf-8")) == 1


def _load_awk(header: str) -> str:
    """The awk program the nightly workflow runs for a stderr block."""
    for line in UPDATE_REGISTRY_WORKFLOW.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("awk") and f"/{header}$/" in line:
            return line.strip().split("'")[1]
    raise AssertionError(f"no awk for {header!r} in {UPDATE_REGISTRY_WORKFLOW}")


# Slug sets passed to the fake ``fetch_package_datasets`` by ``run_generator``.
fetch_requests: list[set[tuple[str, str]]] = []


@pytest.fixture
def generator_outputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point every file ``main()`` reads or writes at ``tmp_path``; return it."""
    monkeypatch.setattr(generate_tasks, "OVERRIDES_FILE", tmp_path / "overrides.yml")
    monkeypatch.setattr(generate_tasks, "TASKS_FILE", tmp_path / "_tasks.py")
    monkeypatch.setattr(generate_tasks, "REGISTRY_YML_FILE", tmp_path / "listing.yml")
    monkeypatch.setattr(generate_tasks, "REGISTRY_PAGES_DIR", tmp_path / "registry")
    monkeypatch.setattr(generate_tasks, "CACHE_DIR", tmp_path / "cache")
    monkeypatch.setattr(generate_tasks, "load_exclude_patterns", lambda: [])
    monkeypatch.setattr(sys, "argv", ["generate_tasks.py"])
    return tmp_path


@pytest.fixture
def run_generator(
    generator_outputs: Path, monkeypatch: pytest.MonkeyPatch
) -> Callable[[list[FetchedDataset], str], None]:
    """Run ``main()`` against fake hub data with every output under ``tmp_path``."""
    overrides_file = generator_outputs / "overrides.yml"
    fetch_requests.clear()

    def run(fetched: list[FetchedDataset], overrides_yml: str) -> None:
        overrides_file.write_text(overrides_yml, encoding="utf-8")
        slugs = {tuple(d["name"].split("/", 1)) for d in fetched}
        monkeypatch.setattr(generate_tasks, "list_hub_slugs", lambda: slugs)

        def fetch(
            requested: set[tuple[str, str]],
            overrides: dict[str, dict[str, object]],  # noqa: ARG001
        ) -> list[FetchedDataset]:
            fetch_requests.append(requested)
            return [d for d in fetched if tuple(d["name"].split("/", 1)) in requested]

        monkeypatch.setattr(generate_tasks, "fetch_package_datasets", fetch)
        generate_tasks.main()

    return run


_LISTED_YML = """# header
acme/one:
  categories:
  - Coding
acme/two:
  categories:
  - Coding
  function_name: two_bench
"""


def test_skipped_dataset_not_stubbed_and_listed_not_orphaned(
    run_generator: Callable[[list[FetchedDataset], str], None],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A skipped dataset gets no stub or page, and listed entries stay.

    The workflow's own awk programs read the skipped and stubbed datasets
    out of stderr for the nightly PR body.
    """
    fetched = [
        _fetched("acme/one"),
        _fetched("acme/two"),
        _fetched('bad/sl"ug'),
        _fetched("acme/new"),
    ]
    run_generator(fetched, _LISTED_YML)

    overrides = yaml.safe_load((tmp_path / "overrides.yml").read_text(encoding="utf-8"))
    assert set(overrides) == {"acme/one", "acme/two", "acme/new"}
    assert overrides["acme/two"]["function_name"] == "two_bench"
    assert set(_functions((tmp_path / "_tasks.py").read_text(encoding="utf-8"))) == {
        "acme_one",
        "two_bench",
        "acme_new",
    }
    pages = {p.name for p in (tmp_path / "registry").iterdir()}
    assert pages == {"acme_one.qmd", "two_bench.qmd", "acme_new.qmd"}

    stderr = tmp_path / "stderr.txt"
    stderr.write_text(capsys.readouterr().err, encoding="utf-8")

    def awk(header: str) -> list[str]:
        out = subprocess.run(
            ["awk", _load_awk(header), str(stderr)],
            capture_output=True,
            text=True,
            check=True,
        )
        return out.stdout.splitlines()

    skipped = awk("skipped:")
    assert len(skipped) == 1 and skipped[0].startswith('bad/sl"ug: slug must be')
    assert awk("auto-stubbed:") == ["acme/new"]
    # The workflow's check of both line lists accepts them.
    assert SKIPPED_LINE.fullmatch(skipped[0]) and STUBBED_LINE.fullmatch("acme/new")


def _hub_failing_for(failing: set[str]) -> httpx.MockTransport:
    """A hub that answers every dataset lookup, except ``failing`` with HTTP 500."""

    def handler(request: httpx.Request) -> httpx.Response:
        path, params = request.url.path, request.url.params
        if path.endswith("/rest/v1/dataset_version_task"):
            return httpx.Response(200, json=[])
        assert path.endswith("/rest/v1/dataset_version_tag"), path
        org = params["package.org.name"].removeprefix("eq.")
        name = params["package.name"].removeprefix("eq.")
        if f"{org}/{name}" in failing:
            return httpx.Response(500)
        version = {
            "id": f"dv-{name}",
            "revision": 1,
            "content_hash": "d" * 64,
            "description": "A benchmark",
            "yanked_at": None,
            "yanked_reason": None,
        }
        package = {"name": name, "type": "dataset", "org": {"name": org}}
        return httpx.Response(
            200, json=[{"dataset_version": version, "package": package}]
        )

    return httpx.MockTransport(handler)


@pytest.mark.parametrize(
    ("failing", "error"),
    [
        ({"acme/new"}, None),
        ({"acme/two"}, r"listed dataset.*\n  - acme/two: HTTPStatusError"),
        ({"acme/one", "acme/two"}, r"More than half .* \(2/3\)"),
    ],
    ids=["new", "listed", "most"],
)
def test_failed_metadata_lookup_skips_new_dataset_and_stops_for_listed(
    failing: set[str],
    error: str | None,
    generator_outputs: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A failed lookup for a listed dataset removes nothing.

    A new dataset is left out of the run. A listed one stops the run before
    any generated file is written: carrying on would drop its function and
    its entry in ``docs/overrides.yml`` (#304). When most lookups fail, the
    older check stops the run first.
    """
    overrides_file = generator_outputs / "overrides.yml"
    overrides_file.write_text(_LISTED_YML, encoding="utf-8")
    slugs = {("acme", "one"), ("acme", "two"), ("acme", "new")}
    monkeypatch.setattr(generate_tasks, "list_hub_slugs", lambda: slugs)
    transport = _hub_failing_for(failing)
    monkeypatch.setattr(
        generate_tasks, "HubClient", lambda: HubClient(transport=transport)
    )
    monkeypatch.setattr(HubClient, "retry_wait_seconds", 0.0)

    if error is None:
        generate_tasks.main()
        functions = _functions(
            (generator_outputs / "_tasks.py").read_text(encoding="utf-8")
        )
        assert set(functions) == {"acme_one", "two_bench"}
        assert "acme/new: HTTPStatusError" in capsys.readouterr().err
    else:
        with pytest.raises(RuntimeError, match=error):
            generate_tasks.main()
        for output in ("_tasks.py", "listing.yml", "registry"):
            assert not (generator_outputs / output).exists()
    assert overrides_file.read_text(encoding="utf-8") == _LISTED_YML


@pytest.mark.parametrize("extra", [0, 1], ids=["at-limit", "over-limit"])
def test_skip_limit(
    extra: int,
    run_generator: Callable[[list[FetchedDataset], str], None],
    tmp_path: Path,
) -> None:
    """More than ``MAX_SKIPPED`` skips stops the run before anything is written."""
    bad = [_fetched(f'bad/n{i}"') for i in range(MAX_SKIPPED + extra)]
    fetched = [_fetched("acme/one"), _fetched("acme/two"), *bad]
    if extra:
        with pytest.raises(RuntimeError, match="refusing to proceed") as exc:
            run_generator(fetched, _LISTED_YML)
        assert all(d["name"] in str(exc.value) for d in bad)
        assert not (tmp_path / "_tasks.py").exists()
        assert not (tmp_path / "listing.yml").exists()
        assert (tmp_path / "overrides.yml").read_text(encoding="utf-8") == _LISTED_YML
    else:
        run_generator(fetched, _LISTED_YML)
        assert set(
            _functions((tmp_path / "_tasks.py").read_text(encoding="utf-8"))
        ) == {
            "acme_one",
            "two_bench",
        }


@pytest.mark.parametrize("listed", [False, True], ids=["new", "listed"])
def test_invalid_slug_is_dropped_before_fetch(
    listed: bool,
    run_generator: Callable[[list[FetchedDataset], str], None],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A slug failing the allowlist is never fetched, so it names no cache file."""
    fetched = [_fetched("acme/one"), _fetched("acme/two"), _fetched("a/b/c")]
    overrides_yml = _LISTED_YML + (
        "a/b/c:\n  categories:\n  - Coding\n" if listed else ""
    )
    if listed:
        with pytest.raises(RuntimeError, match="Listed dataset 'a/b/c'"):
            run_generator(fetched, overrides_yml)
        assert fetch_requests == []
        assert not (tmp_path / "_tasks.py").exists()
        return
    run_generator(fetched, overrides_yml)
    assert fetch_requests == [{("acme", "one"), ("acme", "two")}]
    assert "  - a/b/c: slug must be" in capsys.readouterr().err

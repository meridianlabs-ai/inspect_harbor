#!/usr/bin/env python3
"""Generate static task functions from the Harbor registry.

We discover every dataset by paging through Harbor's public catalog API
(``GET /v1/packages/versions?type=dataset``, the endpoint behind ``harbor``'s
``PackageDatasetClient.list_datasets``) for the ``(org, name)`` slugs that
have a ``latest`` version, then fetch metadata for each via
``inspect_harbor._harbor.hub.resolve_hub_dataset``.

Per-dataset overrides (categories, hand-mapped function names, paper /
repo links) live in ``docs/overrides.yml``.
"""

import argparse
import asyncio
import builtins
import fnmatch
import json
import keyword
import re
import sys
import time
from pathlib import Path
from typing import Any, Callable, NamedTuple, TypedDict
from urllib.parse import urlencode

import yaml
from _http import curl_get
from _templates import (
    PACKAGE_TASK_TEMPLATE,
    PAGE_TEMPLATE,
    REGISTRY_YML_HEADER,
    TASKS_TEMPLATE,
)
from inspect_harbor._harbor.hub import HubClient, resolve_hub_dataset

REGISTRY_SITE_BASE = "https://hub.harborframework.com"
# Harbor's public API (anonymous for public packages). Every request must
# name a dated API version: the ``info.version`` of the OpenAPI schema bundled
# in a ``harbor-framework-client`` release (ours is from 0.6.0). Harbor keeps
# serving old versions, so bump it only if this one is retired or we need a
# field a newer one adds.
HUB_API_BASE = "https://api.harborframework.com/functions/v1/api"
HUB_API_VERSION = "2026-12-03"
HUB_API_PAGE_SIZE = 100  # the API's maximum
# Bound on catalog pages (one row per dataset version; ~1,100 rows today),
# so a cursor that never ends fails the run instead of hanging it.
HUB_API_MAX_PAGES = 200
# Concurrency cap on Supabase metadata fetches. ~190 packages × 600ms each
# is ~2min sequential; with 10 in flight it's ~12s.
PACKAGE_FETCH_CONCURRENCY = 10
# Minimum slug count we expect from the catalog (pre-exclude). Below this we
# refuse to proceed: the API likely changed shape or is serving a partial
# listing. Without this guard a broken listing would silently orphan-drop
# every entry in overrides.yml.
MIN_EXPECTED_SLUGS = 50
# Hard cap on description length in the registry listing table; longer descs
# are truncated with an ellipsis. Per-dataset .qmd pages keep the full text.
LISTING_DESC_MAX = 100
# Above this many skipped new datasets the run stops instead of opening a PR:
# that many bad datasets at once points to a hub or generator change, not to
# a few odd uploads.
MAX_SKIPPED = 10
# Names a generated task function must not take: they would replace the
# decorator in ``_tasks.py`` or a package export in ``inspect_harbor``.
RESERVED_FUNCTION_NAMES = frozenset(
    {"task", "harbor", "harbor_scorer", "harbor_setup", "oracle", "default_agent"}
)
# Prefix for auto-derived names that would otherwise start with a digit. A
# leading ``_`` would hide the function from ``from inspect_harbor import *``.
LEADING_DIGIT_PREFIX = "ds_"
# Each part starts with a letter or digit, so ``.``, ``..`` and ``-x`` fail.
_SLUG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
_FUNCTION_NAME_RE = re.compile(r"[a-z][a-z0-9_]*")

TASKS_FILE = Path(__file__).parent.parent / "src" / "inspect_harbor" / "_tasks.py"
REGISTRY_YML_FILE = Path(__file__).parent.parent / "docs" / "registry-listing.yml"
OVERRIDES_FILE = Path(__file__).parent.parent / "docs" / "overrides.yml"
EXCLUDE_FILE = Path(__file__).parent.parent / "docs" / "exclude.yml"
# Per-dataset landing pages, one ``.qmd`` per dataset, linked from the
# registry listing. Wiped and regenerated on every run; don't hand-edit.
REGISTRY_PAGES_DIR = Path(__file__).parent.parent / "docs" / "registry"
# Local-dev cache: speeds up Quarto preview reloads (otherwise every
# reload would re-list + re-fetch metadata). Cleared by deleting the dir.
CACHE_DIR = Path(__file__).parent.parent / ".cache" / "harbor-registry"
CACHE_TTL_SECONDS = 10 * 60  # 10 minutes


class FetchedDataset(TypedDict):
    """Raw shape produced by ``fetch_package_datasets``."""

    name: str  # ``org/name`` slug
    description: str
    samples: int
    version: str  # resolved sha for the ``latest`` ref


class Dataset(FetchedDataset):
    """A ``FetchedDataset`` decorated by ``decorate_datasets``.

    Adds the bits consumers (templates, listing emitter) need.
    """

    func_name: str
    harbor_url: str
    clean_description: str
    listed: bool  # has an entry in ``docs/overrides.yml``


class SkippedDataset(NamedTuple):
    """A new dataset left out of this run, and why."""

    slug: str
    reason: str


def _cached(
    cache_name: str, fetch: Callable[[], bytes], ttl: int = CACHE_TTL_SECONDS
) -> bytes:
    """Read ``cache_name`` from CACHE_DIR if fresh, else call ``fetch`` and write."""
    path = CACHE_DIR / cache_name
    if path.exists():
        age = time.time() - path.stat().st_mtime
        if age < ttl:
            return path.read_bytes()
    data = fetch()
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return data


def _write_if_changed(path: Path, content: str) -> bool:
    """Write ``content`` to ``path`` only if it differs from what's there."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text(encoding="utf-8") == content:
        return False
    path.write_text(content, encoding="utf-8")
    return True


def _default_description(dataset_name: str) -> str:
    """Fallback used when a Harbor metadata entry has no ``description``."""
    return f"{dataset_name} dataset from Harbor registry"


def list_hub_slugs() -> set[tuple[str, str]]:
    """Page through Harbor's dataset catalog and return all (org, name) pairs.

    The catalog has one row per published dataset version. We keep the row
    tagged ``latest``: that is the version every generated task resolves, so
    a dataset without one could not be generated.

    Raises:
        RuntimeError: if the catalog does not end within ``HUB_API_MAX_PAGES``
            pages, or lists fewer than ``MIN_EXPECTED_SLUGS`` datasets.
    """
    print(f"Listing datasets from {HUB_API_BASE}...")
    pairs = {
        (org, name)
        for org, name in json.loads(_cached("hub-slugs.json", _fetch_hub_slugs))
    }
    print(f"  {len(pairs)} unique slugs")
    if len(pairs) < MIN_EXPECTED_SLUGS:
        raise RuntimeError(
            f"Catalog returned only {len(pairs)} slug(s) (expected ≥ "
            f"{MIN_EXPECTED_SLUGS}). The API likely changed shape; refusing "
            "to proceed (would orphan-drop every override)."
        )
    return pairs


def _fetch_hub_slugs() -> bytes:
    """Fetch every catalog page; return the slugs as JSON ``[[org, name], …]``."""
    pairs: set[tuple[str, str]] = set()
    cursor: str | None = None
    for _ in range(HUB_API_MAX_PAGES):
        query = {"type": "dataset", "page_size": str(HUB_API_PAGE_SIZE)}
        if cursor is not None:
            query["cursor"] = cursor
        page = json.loads(
            curl_get(
                f"{HUB_API_BASE}/v1/packages/versions?{urlencode(query)}",
                max_time=60,
                headers={"Harbor-API-Version": HUB_API_VERSION},
            )
        )
        pairs |= {
            (item["organization_name"], item["name"])
            for item in page["items"]
            if "latest" in item["tags"]
        }
        cursor = page.get("next_cursor")
        if cursor is None:
            return json.dumps(sorted(pairs)).encode()
    raise RuntimeError(
        f"Catalog did not end within {HUB_API_MAX_PAGES} pages of "
        f"{HUB_API_PAGE_SIZE}; refusing to proceed with a partial listing "
        "(would orphan-drop live datasets)."
    )


def load_exclude_patterns() -> list[str]:
    """Load slug-exclusion globs from ``docs/exclude.yml``.

    Each entry is a fnmatch pattern matched against the full ``org/name``
    slug (e.g. ``openthoughts/*``, ``harbor/hello-world``). Empty list if
    the file is absent or malformed.
    """
    if not EXCLUDE_FILE.exists():
        return []
    try:
        data = yaml.safe_load(EXCLUDE_FILE.read_text(encoding="utf-8")) or []
    except yaml.YAMLError as exc:
        print(f"  ⚠ {EXCLUDE_FILE} failed to parse ({exc})", file=sys.stderr)
        return []
    if not isinstance(data, list):
        print(
            f"  ⚠ {EXCLUDE_FILE} top-level must be a list; got {type(data).__name__}",
            file=sys.stderr,
        )
        return []
    return [p for p in data if isinstance(p, str)]


def filter_excluded(
    slugs: set[tuple[str, str]], patterns: list[str]
) -> set[tuple[str, str]]:
    """Drop any ``(org, name)`` whose ``org/name`` slug matches a pattern."""
    if not patterns:
        return slugs
    kept: set[tuple[str, str]] = set()
    excluded = 0
    for org, name in slugs:
        slug = f"{org}/{name}"
        if any(fnmatch.fnmatch(slug, p) for p in patterns):
            excluded += 1
            continue
        kept.add((org, name))
    if excluded:
        print(f"  Excluded {excluded} slug(s) via {len(patterns)} exclude pattern(s)")
    return kept


def fetch_package_datasets(
    slugs: set[tuple[str, str]], overrides: dict[str, dict[str, Any]]
) -> list[FetchedDataset]:
    """Fetch metadata for every catalog slug from the Harbor hub.

    Per-slug responses are cached under
    ``.cache/harbor-registry/pkg-<org>__<name>.json`` to keep Quarto
    preview reloads cheap.

    A new dataset whose fetch fails is left out of the run with a warning.
    A failed fetch for a listed dataset (one with an entry in
    ``docs/overrides.yml``) raises, as in ``decorate_datasets``: the catalog
    still lists it, and leaving it out would remove its override.

    Raises:
        RuntimeError: if more than half of the fetches fail (checked first,
            so that error does not name the datasets), or the fetch for a
            listed dataset fails.
    """
    candidates = sorted(slugs)
    print(f"Fetching metadata for {len(candidates)} package candidate(s)...")

    sem = asyncio.Semaphore(PACKAGE_FETCH_CONCURRENCY)
    failures: dict[str, str] = {}

    async def _fetch_one(org: str, name: str) -> FetchedDataset | None:
        slug = f"{org}/{name}"
        cache_path = CACHE_DIR / f"pkg-{org}__{name}.json"
        if cache_path.exists():
            age = time.time() - cache_path.stat().st_mtime
            if age < CACHE_TTL_SECONDS:
                return json.loads(cache_path.read_text(encoding="utf-8"))
        async with sem:
            try:
                meta = await resolve_hub_dataset(slug, client=hub_client)
            except Exception as e:
                failures[slug] = f"{type(e).__name__}: {str(e)[:120]}"
                print(f"  ⚠ {slug}: {failures[slug]}", file=sys.stderr)
                return None
        entry: FetchedDataset = FetchedDataset(
            name=slug,
            description=(meta.description or "").strip(),
            samples=len(meta.task_refs),
            version=meta.version or "",
        )
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(entry), encoding="utf-8")
        return entry

    async def _fetch_all() -> list[FetchedDataset | None]:
        nonlocal hub_client
        hub_client = HubClient()
        try:
            return list(
                await asyncio.gather(*[_fetch_one(o, n) for o, n in candidates])
            )
        finally:
            await hub_client.aclose()

    hub_client: HubClient | None = None
    raw = asyncio.run(_fetch_all())
    packages = [r for r in raw if r is not None]
    failed = len(raw) - len(packages)
    if raw and failed / len(raw) > 0.5:
        raise RuntimeError(
            f"More than half of package metadata fetches failed "
            f"({failed}/{len(raw)}); aborting (likely Supabase or network "
            "issue). See per-slug warnings above."
        )
    listed_failures = sorted(slug for slug in failures if slug in overrides)
    if listed_failures:
        raise RuntimeError(
            f"Metadata fetch failed for {len(listed_failures)} listed dataset(s); "
            "refusing to proceed (would remove each one's entry in "
            "docs/overrides.yml). No generated file was written. Run again, or "
            "exclude a dataset that keeps failing in docs/exclude.yml.\n"
            + "\n".join(
                f"  - {_one_line(slug)}: {_one_line(failures[slug])}"
                for slug in listed_failures
            )
        )
    print(f"  Fetched {len(packages)} package metadata entries")
    return packages


def dataset_name_to_function_name(dataset_name: str) -> str:
    """Convert a slug to a valid Python function name (auto-derived default).

    Callers can override per-dataset via ``function_name:`` in
    ``docs/overrides.yml`` — see ``decorate_datasets``.

    The first step (lowercase; ``-``, ``.`` and ``/`` to ``_``) is the
    original mapping, and published names depend on it. The later steps only
    change names that step leaves invalid: any other character becomes ``_``,
    a leading digit gets ``LEADING_DIGIT_PREFIX``, and a keyword gets a
    trailing ``_``. Repeated ``_`` are kept, so no existing name changes.

    Examples:
        terminal-bench/terminal-bench   -> terminal_bench_terminal_bench
        scale-ai/swe-atlas-qna          -> scale_ai_swe_atlas_qna
        harbor/hello-world              -> harbor_hello_world
        LiteCoder/LiteCoder-rl          -> litecoder_litecoder_rl
        21st/copy-bench                 -> ds_21st_copy_bench
    """
    name = _legacy_function_name(dataset_name)
    name = re.sub(r"[^a-z0-9_]", "_", name)
    if name[:1].isdigit():
        name = LEADING_DIGIT_PREFIX + name
    if keyword.iskeyword(name):
        name += "_"
    return name


def derived_name_was_cleaned(dataset_name: str) -> bool:
    """Whether ``dataset_name_to_function_name`` had to fix the original mapping.

    True for names it prefixed, suffixed or had characters replaced, such as
    ``21st/copy-bench`` -> ``ds_21st_copy_bench``. Such names read badly, so
    ``validate_overrides.py`` requires a curated ``function_name:`` for them
    before they are listed.
    """
    return dataset_name_to_function_name(dataset_name) != _legacy_function_name(
        dataset_name
    )


def slug_error(slug: str) -> str | None:
    """Say why ``slug`` can't be used for naming, templating or paths, or None."""
    if _SLUG_RE.fullmatch(slug):
        return None
    return (
        "slug must be org/name, each part using only A-Z a-z 0-9 . _ - "
        "and starting with a letter or digit"
    )


def drop_invalid_slugs(
    slugs: set[tuple[str, str]], overrides: dict[str, dict[str, Any]]
) -> tuple[set[tuple[str, str]], list[SkippedDataset]]:
    """Remove catalog slugs that fail ``slug_error`` before anything is fetched.

    The slug names the metadata cache file, so it is checked before the
    fetch. A new dataset is skipped; a listed one raises, as in
    ``decorate_datasets``.

    Raises:
        RuntimeError: if a slug with an entry in ``docs/overrides.yml`` fails.
    """
    kept: set[tuple[str, str]] = set()
    skipped: list[SkippedDataset] = []
    for org, name in slugs:
        slug = f"{org}/{name}"
        problem = slug_error(slug)
        if problem is None:
            kept.add((org, name))
        elif slug in overrides:
            raise RuntimeError(
                f"Listed dataset {slug!r}: {problem}. Fix its entry in "
                "docs/overrides.yml or exclude it in docs/exclude.yml."
            )
        else:
            skipped.append(SkippedDataset(slug, problem))
    return kept, skipped


def function_name_error(name: object) -> str | None:
    """Say why ``name`` can't be a generated task function, or return None.

    The same rule applies to auto-derived names and to ``function_name:``
    overrides: lowercase ASCII starting with a letter, not a keyword, not a
    builtin, and not one of ``RESERVED_FUNCTION_NAMES``.
    """
    if not isinstance(name, str):
        return f"must be a string, not {type(name).__name__}"
    if not _FUNCTION_NAME_RE.fullmatch(name):
        return (
            "must be lowercase ASCII letters, digits and underscores, "
            "starting with a letter"
        )
    if keyword.iskeyword(name):
        return "is a Python keyword"
    if name in vars(builtins):
        return "would shadow a Python builtin"
    if name in RESERVED_FUNCTION_NAMES:
        return "is reserved by inspect_harbor"
    return None


def decorate_datasets(
    fetched: list[FetchedDataset], overrides: dict[str, dict[str, Any]]
) -> tuple[list[Dataset], list[SkippedDataset]]:
    """Attach the derived fields every consumer needs; skip bad new datasets.

    Honors two per-dataset overrides from ``docs/overrides.yml``:

    * ``function_name`` — replace the auto-derived Python identifier
      (e.g. ``swe_bench_swe_bench_verified`` → ``swe_bench_verified``).
      Must pass ``function_name_error``.
    * ``desc`` — replace Harbor's metadata description. Flows through to
      the @task docstring, the listing entry, and the per-dataset .qmd.
      Same field that ``inspect_ai/docs/evals/sync_harbor.py`` reads, so
      one override drives every consumer.

    A dataset is *listed* when it has an entry in ``docs/overrides.yml``,
    and *new* otherwise. A new dataset whose slug or derived name fails a
    check, or whose name collides with another dataset's, is returned in
    the skipped list so one bad upload doesn't stop the run. The same
    problem on a listed dataset raises: skipping it would remove a
    published function.

    Returns:
        The decorated datasets, and the new datasets that were skipped.

    Raises:
        RuntimeError: for an invalid override, or any problem with a listed
            dataset.
    """
    candidates: list[Dataset] = []
    skipped: list[SkippedDataset] = []
    for d in fetched:
        slug = d["name"]
        listed = slug in overrides
        override = overrides.get(slug, {})

        problem: str | None = None
        func_name = ""
        problem = slug_error(slug)
        if problem is None:
            custom = override.get("function_name")
            if custom is not None:
                error = function_name_error(custom)
                if error is not None:
                    raise RuntimeError(
                        f"Invalid function_name override for {slug!r} in "
                        f"docs/overrides.yml: function_name: {custom!r} {error}."
                    )
                func_name = custom
            else:
                func_name = dataset_name_to_function_name(slug)
                error = function_name_error(func_name)
                if error is not None:
                    problem = f"derived function name {func_name!r} {error}"
        if problem is not None:
            if listed:
                raise RuntimeError(
                    f"Listed dataset {slug!r}: {problem}. Fix its entry in "
                    "docs/overrides.yml or exclude it in docs/exclude.yml."
                )
            skipped.append(SkippedDataset(slug, problem))
            continue

        org, short = slug.split("/", 1)
        url = f"{REGISTRY_SITE_BASE}/datasets/{org}/{short}/latest"

        description = _plain_text(d["description"])
        custom_desc = override.get("desc")
        if custom_desc is not None:
            if not isinstance(custom_desc, str):
                raise RuntimeError(
                    f"Invalid desc override for {slug!r}: must be a string."
                )
            if custom_desc.strip():
                description = _plain_text(custom_desc)

        candidates.append(
            Dataset(
                name=slug,
                description=description,
                samples=d["samples"],
                version=_plain_text(d["version"]),
                func_name=func_name,
                harbor_url=url,
                clean_description=_clean_registry_description(description),
                listed=listed,
            )
        )

    out, collisions = _drop_name_collisions(candidates)
    skipped.extend(collisions)
    _report_cleaned_names(out, overrides)
    return out, skipped


def generate_tasks_content(
    registry: list[Dataset],
) -> tuple[str, list[SkippedDataset]]:
    """Generate the content of ``_tasks.py`` — one ``@task`` per dataset.

    Each function takes ``ref: str = "latest"`` and forwards
    ``package_name``/``package_ref`` to ``_harbor_base``. The resolved sha
    for ``latest`` is surfaced in the docstring. Descriptions are escaped so
    they can't end the docstring.

    Each function is compiled on its own before it is kept. One that doesn't
    compile is skipped for a new dataset and raises for a listed one. The
    whole module is then compiled again, so a broken ``_tasks.py`` is never
    returned.

    Returns:
        The module source, and the new datasets that were skipped.

    Raises:
        RuntimeError: if two datasets share a function name, or a listed
            dataset's function doesn't compile.
    """
    functions: list[str] = []
    skipped: list[SkippedDataset] = []
    func_name_to_source: dict[str, str] = {}

    for d in registry:
        name = d["name"]
        func_name = d["func_name"]

        prior = func_name_to_source.get(func_name)
        if prior is not None and prior != name:
            raise RuntimeError(
                f"Function-name collision: both {prior!r} and {name!r} map "
                f"to {func_name!r}. Add a ``function_name:`` override in "
                f"docs/overrides.yml to disambiguate."
            )

        fn_src = PACKAGE_TASK_TEMPLATE.format(
            func_name=func_name,
            description=_docstring_safe(d["description"] or _default_description(name)),
            package_name=name,
            resolved_version=_docstring_safe(d["version"]),
        )
        try:
            compile(fn_src, f"<{name}>", "exec", dont_inherit=True)
        except (SyntaxError, ValueError) as e:
            reason = f"generated function does not compile: {_error_text(e)}"
            if d["listed"]:
                raise RuntimeError(f"Listed dataset {name!r}: {reason}") from e
            skipped.append(SkippedDataset(name, reason))
            continue

        func_name_to_source[func_name] = name
        functions.append(fn_src)

    content = TASKS_TEMPLATE.format(functions="\n".join(functions))
    compile(content, "<_tasks.py>", "exec", dont_inherit=True)
    return content, skipped


def report_skipped(skipped: list[SkippedDataset]) -> None:
    """Print the skipped-datasets block; stop the run above ``MAX_SKIPPED``.

    The nightly workflow copies the ``  - `` lines between the header (which
    ends ``skipped:``) and the ``  Fix`` footer into its PR body.

    Raises:
        RuntimeError: if more than ``MAX_SKIPPED`` datasets were skipped.
    """
    if not skipped:
        return
    lines = [f"  - {_one_line(s.slug)}: {_one_line(s.reason)}" for s in sorted(skipped)]
    print(
        f"\n⚠ {len(skipped)} new dataset(s) failed a check and were skipped:",
        file=sys.stderr,
    )
    for line in lines:
        print(line, file=sys.stderr)
    print(
        "\n  Fix each by excluding it in docs/exclude.yml or, for a name "
        "problem, adding a function_name: override in docs/overrides.yml.",
        file=sys.stderr,
    )
    if len(skipped) > MAX_SKIPPED:
        raise RuntimeError(
            f"{len(skipped)} new datasets failed a check (more than "
            f"{MAX_SKIPPED}); refusing to proceed. Nothing was written.\n"
            + "\n".join(lines)
        )


def _clean_registry_description(description: str) -> str:
    """Flatten whitespace and strip inline URLs from a registry description."""
    description = description.replace("\n", " ").strip()
    # Strip "Original benchmark:", "Adapter:", "Source:", "Website:" footers.
    description = re.sub(
        r"\s*(Original benchmark|Adapter details|Adapter|Source|Website)"
        r":\s*https?://\S+\.?\s*",
        " ",
        description,
    )
    # Eat any leading whitespace alongside the parens so "X (URL)." → "X."
    # rather than "X ."
    description = re.sub(r"\s*\(https?://\S+\)", "", description)
    description = re.sub(r"\s*https?://\S+", "", description)
    description = re.sub(r"\s{2,}", " ", description)
    result = description.strip().rstrip(" .")
    return (result + ".") if result else ""


def _legacy_function_name(dataset_name: str) -> str:
    """The original slug-to-name mapping, kept so published names never change."""
    return dataset_name.lower().replace("-", "_").replace(".", "_").replace("/", "_")


def _drop_name_collisions(
    candidates: list[Dataset],
) -> tuple[list[Dataset], list[SkippedDataset]]:
    """Resolve datasets that share a function name.

    A listed dataset keeps its name and the new ones sharing it are skipped.
    New datasets that only collide with each other are all skipped. Two
    listed datasets sharing a name raise.
    """
    by_name: dict[str, list[Dataset]] = {}
    for d in candidates:
        by_name.setdefault(d["func_name"], []).append(d)

    skipped: list[SkippedDataset] = []
    for func_name, group in by_name.items():
        if len(group) < 2:
            continue
        slugs = [d["name"] for d in group]
        listed = [d["name"] for d in group if d["listed"]]
        if len(listed) > 1:
            raise RuntimeError(
                f"Function-name collision: {' and '.join(map(repr, listed))} "
                f"map to {func_name!r}. Add a ``function_name:`` override "
                "in docs/overrides.yml to disambiguate."
            )
        for d in group:
            if d["listed"]:
                continue
            others = ", ".join(s for s in slugs if s != d["name"])
            skipped.append(
                SkippedDataset(
                    d["name"], f"function name {func_name!r} is also used by {others}"
                )
            )

    dropped = {s.slug for s in skipped}
    return [d for d in candidates if d["name"] not in dropped], skipped


def _report_cleaned_names(
    registry: list[Dataset], overrides: dict[str, dict[str, Any]]
) -> None:
    """Print the datasets whose derived name differs from the original mapping."""
    cleaned = [
        (d["name"], d["func_name"])
        for d in registry
        if "function_name" not in overrides.get(d["name"], {})
        and d["func_name"] != _legacy_function_name(d["name"])
    ]
    if not cleaned:
        return
    print(
        f"\n⚠ {len(cleaned)} derived function name(s) were adjusted to be "
        "valid Python identifiers:",
        file=sys.stderr,
    )
    for slug, func_name in cleaned:
        print(f"  - {slug} -> {func_name}", file=sys.stderr)
    print(
        "\n  Add a function_name: override in docs/overrides.yml for a "
        "curated name before merging.",
        file=sys.stderr,
    )


def _plain_text(text: str) -> str:
    """Drop NUL characters and replace lone surrogates, which can't be written."""
    return text.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")


def _docstring_safe(text: str) -> str:
    """Escape triple quotes so ``text`` can't end the raw docstring it fills.

    In a raw string a backslash keeps the next quote from closing it, so no
    run of three unescaped quotes survives, whatever backslashes precede it.
    """
    return text.replace('"""', r"\"\"\"")


def _one_line(text: str) -> str:
    """Render ``text`` on one printable line for the PR body's code block."""
    return text.encode("unicode_escape").decode("ascii").replace("`", "'")


def _error_text(error: SyntaxError | ValueError) -> str:
    """The message of a compile error, without the source location."""
    if isinstance(error, SyntaxError) and error.msg:
        return error.msg
    return str(error)


def load_overrides() -> dict[str, dict[str, Any]]:
    """Load the hand-maintained per-dataset overrides from docs/overrides.yml.

    Returns a mapping of ``{dataset_name: {field: value, ...}}``.
    """
    if not OVERRIDES_FILE.exists():
        print(
            f"  ⚠ {OVERRIDES_FILE} not found. Listing will render "
            f"without category filters.",
            file=sys.stderr,
        )
        return {}
    try:
        data = yaml.safe_load(OVERRIDES_FILE.read_text(encoding="utf-8")) or {}
    except yaml.YAMLError as exc:
        print(
            f"  ⚠ {OVERRIDES_FILE} failed to parse ({exc}). "
            f"Listing will render without category filters.",
            file=sys.stderr,
        )
        return {}
    if not isinstance(data, dict):
        print(
            f"  ⚠ {OVERRIDES_FILE} has unexpected shape (not a mapping). "
            f"Listing will render without category filters.",
            file=sys.stderr,
        )
        return {}
    return {name: fields for name, fields in data.items() if isinstance(fields, dict)}


def write_overrides_file(data: dict[str, dict[str, Any]]) -> None:
    """Rewrite docs/overrides.yml: preserve the header comment block, sort body.

    Every field on every entry is written back verbatim — ``categories``,
    ``function_name``, ``arxiv``, ``repo``, etc. The header (everything
    before the first non-comment line) is preserved; inline comments inside
    the body are not (the body is purely machine-managed key/value content).
    """
    if not OVERRIDES_FILE.exists():
        print(
            f"  ⚠ Cannot write overrides: {OVERRIDES_FILE} does not exist.",
            file=sys.stderr,
        )
        return
    lines = OVERRIDES_FILE.read_text(encoding="utf-8").splitlines(keepends=True)
    body_start = next(
        (
            i
            for i, line in enumerate(lines)
            if line and not line.startswith("#") and not line.isspace()
        ),
        len(lines),
    )
    header = "".join(lines[:body_start])

    chunks: list[str] = []
    for key, value in sorted(data.items()):
        chunk = yaml.safe_dump(
            {key: value},
            sort_keys=False,
            allow_unicode=True,
            default_flow_style=False,
            width=10000,
        )
        chunks.append(chunk)
    OVERRIDES_FILE.write_text(header + "\n".join(chunks), encoding="utf-8")


def resolve_categories(
    registry: list[Dataset], overrides: dict[str, dict[str, Any]]
) -> tuple[dict[str, list[str]], list[str]]:
    """Build the dataset→categories map; reconcile overrides.yml with the registry.

    Symmetric reconciliation on every run:

    * **Missing** entries (registered slug, no override) get an empty
      ``categories: []`` stub. ``validate_overrides.py`` blocks merging
      until a human fills it in.
    * **Orphan** entries (override key, no longer-registered slug) are
      dropped (e.g. dataset removed from the hub, or newly added to
      ``docs/exclude.yml``).

    The file is rewritten only if anything changed.
    """
    categories_map: dict[str, list[str]] = {}
    registry_names: set[str] = set()

    for entry in registry:
        name = entry.get("name")
        if not name or name in registry_names:
            continue
        registry_names.add(name)
        cats = (overrides.get(name) or {}).get("categories")
        if isinstance(cats, list) and all(isinstance(c, str) for c in cats):
            categories_map[name] = list(cats)

    missing = sorted(registry_names - set(overrides))
    orphans = sorted(set(overrides) - registry_names)

    if missing:
        print(
            f"\n⚠ {len(missing)} registry dataset(s) have no override entry "
            "in docs/overrides.yml and were auto-stubbed:",
            file=sys.stderr,
        )
        for n in missing:
            print(f"  - {n}", file=sys.stderr)
        print(
            "\n  Fill in `categories:` for each before merging. "
            "scripts/validate_overrides.py will block merges on empty stubs.",
            file=sys.stderr,
        )

    if orphans:
        print(
            f"\n⚠ {len(orphans)} override entry/entries no longer match a "
            "registered dataset and were dropped:",
            file=sys.stderr,
        )
        for n in orphans:
            print(f"  - {n}", file=sys.stderr)

    if missing or orphans:
        orphan_set = set(orphans)
        new_data = {k: v for k, v in overrides.items() if k not in orphan_set}
        for n in missing:
            new_data[n] = {"categories": []}
        write_overrides_file(new_data)

    return categories_map, missing


def generate_registry_yml_content(
    registry: list[Dataset],
    categories_map: dict[str, list[str]],
) -> str:
    """Build docs/registry-listing.yml — the data source for the Quarto listing.

    One entry per dataset. Title is the ``org/name`` slug; ``version`` is
    the live ``latest`` tag (Harbor packages are content-addressed under it).
    """
    entries: list[dict[str, Any]] = []

    for d in registry:
        desc = d["clean_description"]
        if len(desc) > LISTING_DESC_MAX:
            desc_trunc = desc[: LISTING_DESC_MAX - 1].rstrip(" .") + "…"
        else:
            desc_trunc = desc
        entry: dict[str, Any] = {
            "title": d["name"],
            "path": f"registry/{d['func_name']}.html",
            "desc": desc,
            "desc_trunc": desc_trunc,
            "task_function": d["func_name"],
            "samples": d["samples"],
            "version": "latest",
        }
        cats = categories_map.get(d["name"])
        if cats:
            entry["categories"] = cats
        entries.append(entry)

    body = yaml.safe_dump(
        entries,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=10000,
    )
    return REGISTRY_YML_HEADER + "\n" + body


def _build_table_rows(dataset: Dataset, override: dict[str, Any]) -> str:
    """Render the Markdown rows for a per-dataset details table."""
    rows: list[str] = [
        f"| Harbor registry | [{dataset['name']}]({dataset['harbor_url']}) |",
        f"| Inspect task    | `{dataset['func_name']}` |",
        f"| Latest digest   | {dataset['version']} |",
        f"| Samples         | {dataset['samples']} |",
    ]

    arxiv = override.get("arxiv")
    repo = override.get("repo")
    if isinstance(arxiv, str) and arxiv:
        rows.append(f"| Paper           | [arxiv]({arxiv}) |")
    if isinstance(repo, str) and repo:
        rows.append(f"| Source          | [{repo}]({repo}) |")
    return "\n".join(rows)


def _render_page(
    dataset: Dataset,
    categories: list[str],
    override: dict[str, Any],
) -> str:
    """Render the .qmd body for a single per-dataset landing page."""
    # Render frontmatter categories as a YAML block list. Empty string
    # (not ``categories: []``) when no categories, so the frontmatter
    # doesn't carry an empty key.
    categories_block = (
        "categories:\n" + "\n".join(f"  - {c}" for c in categories) + "\n"
        if categories
        else ""
    )
    return PAGE_TEMPLATE.format(
        title=dataset["name"],
        description=dataset["clean_description"],
        categories_block=categories_block,
        func_name=dataset["func_name"],
        table_rows=_build_table_rows(dataset, override),
    )


def generate_registry_pages(
    registry: list[Dataset],
    overrides: dict[str, dict[str, Any]],
    categories_map: dict[str, list[str]],
) -> int:
    """Write per-dataset landing pages under docs/registry/.

    One ``.qmd`` per dataset. Orphan pages (for datasets no
    longer present in the registry) are deleted.
    """
    REGISTRY_PAGES_DIR.mkdir(parents=True, exist_ok=True)

    expected_files: set[Path] = set()
    written = 0

    for d in registry:
        content = _render_page(
            dataset=d,
            categories=categories_map.get(d["name"], []),
            override=overrides.get(d["name"], {}),
        )

        page_path = REGISTRY_PAGES_DIR / f"{d['func_name']}.qmd"
        expected_files.add(page_path)
        if _write_if_changed(page_path, content):
            written += 1

    # Delete any .qmd that shouldn't be there (dataset removed or renamed).
    for stale in REGISTRY_PAGES_DIR.glob("*.qmd"):
        if stale not in expected_files:
            stale.unlink()

    return written


def main():
    """Main entry point."""
    parser = argparse.ArgumentParser(
        description="Generate inspect_harbor task bindings and docs artifacts "
        "from the Harbor registry.",
    )
    parser.add_argument(
        "--docs-only",
        action="store_true",
        help="Skip regenerating src/inspect_harbor/_tasks.py and only emit "
        "the docs artifacts (registry-listing.yml + registry/*.qmd, plus "
        "auto-stubs into overrides.yml). Used by Quarto's pre-render so "
        "local docs builds don't churn _tasks.py.",
    )
    args = parser.parse_args()

    print("Harbor Registry Task Generator")
    print("=" * 50)

    # Discover datasets via the catalog API, then fetch metadata for each.
    slugs = list_hub_slugs()
    slugs = filter_excluded(slugs, load_exclude_patterns())

    # Load overrides — decoration honors ``function_name`` overrides, and
    # the slug check needs them to tell new datasets from listed ones.
    print(f"\nLoading overrides from {OVERRIDES_FILE}...")
    overrides = load_overrides()

    slugs, skipped = drop_invalid_slugs(slugs, overrides)
    fetched = fetch_package_datasets(slugs, overrides)

    registry, decorate_skipped = decorate_datasets(fetched, overrides)
    skipped += decorate_skipped
    # Built in --docs-only mode too, so the same datasets are skipped
    # everywhere and nothing is written for a dataset that fails a check.
    tasks_content, uncompiled = generate_tasks_content(registry)
    skipped += uncompiled
    report_skipped(skipped)
    dropped = {s.slug for s in uncompiled}
    registry = [d for d in registry if d["name"] not in dropped]

    if not args.docs_only:
        print("\nGenerating _tasks.py...")
        changed = _write_if_changed(TASKS_FILE, tasks_content)
        print(f"{'✓ Wrote' if changed else '= Unchanged'}: {TASKS_FILE}")
        print(f"  Size: {len(tasks_content)} bytes")
        print(f"  Functions: {tasks_content.count('@task\n')}")
    else:
        print("\nSkipping _tasks.py regeneration (--docs-only).")

    # Auto-stub any new dataset names. The nightly PR carries the stubs and
    # CI (scripts/validate_overrides.py) blocks merging until a human fills
    # ``categories:`` in.
    categories_map, newly_stubbed = resolve_categories(registry, overrides)
    print(f"  Loaded categories for {len(categories_map)} dataset(s)")
    if newly_stubbed:
        print(f"  Auto-stubbed {len(newly_stubbed)} new dataset(s) in {OVERRIDES_FILE}")

    print("\nGenerating docs/registry-listing.yml...")
    registry_yml_content = generate_registry_yml_content(registry, categories_map)
    changed = _write_if_changed(REGISTRY_YML_FILE, registry_yml_content)
    print(f"{'✓ Wrote' if changed else '= Unchanged'}: {REGISTRY_YML_FILE}")
    print(f"  Size: {len(registry_yml_content)} bytes")

    print(f"\nGenerating per-benchmark pages in {REGISTRY_PAGES_DIR}...")
    pages_written = generate_registry_pages(registry, overrides, categories_map)
    if pages_written:
        print(f"✓ Wrote {pages_written} page(s) (others unchanged)")
    else:
        print("= All pages unchanged")


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""Validate docs/overrides.yml against the Harbor registry.

Runs as a CI check on every PR (see .github/workflows/build.yaml). The goal
is to catch an overrides file that is valid YAML but semantically broken.

Hard failures (exit non-zero) all validate the *committed* overrides.yml and
need no network:

    1. An entry has empty/missing/invalid `categories`. Usually the nightly
       cron auto-stubbed a new dataset with `categories: []` and it wasn't
       filled in — this is what gates the nightly triage PR.

    2. An entry uses a category not in the fixed vocabulary. Usually a typo
       or a new category that inspect_ai hasn't added to its CATEGORY_VOCAB.

    3. An entry sets a `function_name` that fails the generator's name
       rule (`generate_tasks.function_name_error`: lowercase ASCII starting
       with a letter, not a keyword, builtin or package export). The
       generator would stop at decorate time.

    4. Two entries would get the same function name, counting both
       `function_name` overrides and names derived from the slug. The
       generator would stop on the collision.

    5. An entry's key is not a valid slug (`generate_tasks.slug_error`).
       The generator would stop on it.

Non-fatal warnings (surfaced, but exit zero) reflect *upstream* drift rather
than a problem with this PR, so they must not block unrelated PRs:

    - A registered hub slug has no entry in overrides.yml yet. The nightly
      cron's generate_tasks.py run auto-stubs new datasets into overrides.yml
      (which then trips failure 1 until triaged), so hard-failing here too
      would only block unrelated PRs whenever a dataset lands upstream.

    - An override entry has no matching registered slug (renamed upstream, or
      regen not yet run).

When a hard failure fires the script exits non-zero with a bulleted summary;
otherwise it prints any warnings and a one-line OK summary.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import yaml
from generate_tasks import (
    dataset_name_to_function_name,
    derived_name_was_cleaned,
    filter_excluded,
    function_name_error,
    list_hub_slugs,
    load_exclude_patterns,
    slug_error,
)

OVERRIDES_FILE = Path(__file__).parent.parent / "docs" / "overrides.yml"

# Mirror of inspect_ai's docs/evals/sync.py:CATEGORY_VOCAB. Must be kept in
# sync if inspect_ai extends the taxonomy; their sync_harbor.py will reject
# categories outside its own vocabulary regardless of what we accept here.
CATEGORY_VOCAB: set[str] = {
    "Coding",
    "Assistants",
    "Cybersecurity",
    "Safeguards",
    "Mathematics",
    "Reasoning",
    "Knowledge",
    "Science",
    "Biology",
    "Chemistry",
    "Physics",
    "Professional",
    "Finance",
    "Medicine",
    "Law",
    "Multimodal",
    "Scheming",
    "Behavior",
}


def fetch_registered_slugs() -> set[str]:
    """Return the canonical ``{org/name}`` slug set the registry would emit.

    Uses the same list + exclude pipeline as ``generate_tasks.py`` — what
    you get back is exactly the dataset set that ends up in
    ``src/inspect_harbor/_tasks.py``. Skips the per-package metadata fetch
    (we only need slug identity, not version/samples), so it's quick.
    """
    slugs = list_hub_slugs()
    slugs = filter_excluded(slugs, load_exclude_patterns())
    return {f"{org}/{name}" for org, name in slugs}


def load_overrides() -> dict[str, dict[str, Any]]:
    """Load docs/overrides.yml and return ``{slug: fields}``."""
    if not OVERRIDES_FILE.exists():
        sys.exit(f"error: {OVERRIDES_FILE} does not exist")
    data = yaml.safe_load(OVERRIDES_FILE.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        sys.exit(f"error: {OVERRIDES_FILE} must be a mapping at top level")
    return {name: fields for name, fields in data.items() if isinstance(fields, dict)}


def override_errors(overrides: dict[str, dict[str, Any]]) -> list[str]:
    """Return one message per hard failure in the committed overrides.

    Needs no network: every check reads only ``overrides``.
    """
    empty_categories: list[str] = []
    invalid_categories: list[tuple[str, list[str]]] = []
    invalid_func_names: list[tuple[str, object, str]] = []
    invalid_slugs: list[tuple[str, str]] = []
    uncurated_names: list[tuple[str, str]] = []
    func_name_owners: dict[str, list[str]] = {}

    for name, fields in overrides.items():
        cats = fields.get("categories")
        if not isinstance(cats, list) or len(cats) == 0:
            empty_categories.append(name)
        else:
            bad = [c for c in cats if not isinstance(c, str) or c not in CATEGORY_VOCAB]
            if bad:
                invalid_categories.append((name, bad))

        slug_problem = slug_error(name)
        if slug_problem is not None:
            invalid_slugs.append((name, slug_problem))
            continue

        # The name the generator will give this entry: the override, else
        # the derived name. Two entries sharing one would stop the nightly.
        fn = fields.get("function_name")
        if fn is None:
            fn = dataset_name_to_function_name(name)
            # A cleaned-up name (``ds_`` prefix and the like) would ship and
            # then break users when someone later curates it, so require the
            # curated name before the entry is listed.
            if derived_name_was_cleaned(name):
                uncurated_names.append((name, fn))
        # Derived names get the same check: a reserved one (``harbor/scorer``
        # -> ``harbor_scorer``) would otherwise pass here and stop the nightly.
        error = function_name_error(fn)
        if error is not None:
            invalid_func_names.append((name, fn, error))
            continue
        func_name_owners.setdefault(fn, []).append(name)

    duplicate_func_names = {
        fn: names for fn, names in func_name_owners.items() if len(names) > 1
    }

    errors: list[str] = []

    if empty_categories:
        lines = [
            f"{len(empty_categories)} override entr(ies) have empty or missing "
            f"`categories`:",
            *(f"  - {n}" for n in empty_categories),
            "  Fix: add one or more categories from the vocabulary in "
            "docs/overrides.yml's header.",
        ]
        errors.append("\n".join(lines))

    if invalid_categories:
        lines = [
            f"{len(invalid_categories)} override entr(ies) use categories "
            f"outside the vocabulary:",
            *(f"  - {name}: {bad}" for name, bad in invalid_categories),
            f"  Valid categories: {sorted(CATEGORY_VOCAB)}",
        ]
        errors.append("\n".join(lines))

    if invalid_func_names:
        lines = [
            f"{len(invalid_func_names)} override entr(ies) have invalid "
            f"`function_name`:",
            *(f"  - {name}: {fn!r} {error}" for name, fn, error in invalid_func_names),
        ]
        errors.append("\n".join(lines))

    if invalid_slugs:
        lines = [
            f"{len(invalid_slugs)} override key(s) are not valid slugs:",
            *(f"  - {name!r}: {problem}" for name, problem in invalid_slugs),
        ]
        errors.append("\n".join(lines))

    if uncurated_names:
        lines = [
            f"{len(uncurated_names)} override entr(ies) need a curated "
            "`function_name`:",
            *(
                f"  - {name}: its derived name had to be cleaned up ({fn}); "
                "add a function_name: override"
                for name, fn in uncurated_names
            ),
        ]
        errors.append("\n".join(lines))

    if duplicate_func_names:
        lines = [
            f"{len(duplicate_func_names)} function name(s) would be generated "
            "for more than one entry (from `function_name:` or derived from "
            "the slug):",
            *(
                f"  - {fn}: {', '.join(sorted(names))}"
                for fn, names in sorted(duplicate_func_names.items())
            ),
        ]
        errors.append("\n".join(lines))

    return errors


def main() -> None:
    """Validate docs/overrides.yml against the registry; exit non-zero on failure."""
    print(f"Validating {OVERRIDES_FILE}...")
    overrides = load_overrides()
    print(f"  Parsed {len(overrides)} override entries")

    print("Resolving registered slugs (list + exclude)...")
    registered = fetch_registered_slugs()
    print(f"  Found {len(registered)} registered slug(s)")

    missing_overrides = sorted(registered - overrides.keys())
    orphan_overrides = sorted(overrides.keys() - registered)

    errors = override_errors(overrides)

    if missing_overrides:
        print(
            f"\nwarning: {len(missing_overrides)} registered hub slug(s) have "
            f"no entry in docs/overrides.yml yet (new upstream dataset(s) — the "
            f"nightly cron will auto-stub them; not a failure for this PR):",
            file=sys.stderr,
        )
        for n in missing_overrides:
            print(f"  - {n}", file=sys.stderr)
        print(
            "  To stub now: run `uv run python scripts/generate_tasks.py`, "
            "then fill in the `categories:` field.",
            file=sys.stderr,
        )

    if orphan_overrides:
        print(
            f"\nwarning: {len(orphan_overrides)} override entr(ies) have no "
            f"matching registered slug (possibly renamed upstream or "
            f"regen not run):",
            file=sys.stderr,
        )
        for n in orphan_overrides:
            print(f"  - {n}", file=sys.stderr)

    if errors:
        print("\n" + ("=" * 60), file=sys.stderr)
        print("VALIDATION FAILED", file=sys.stderr)
        print("=" * 60, file=sys.stderr)
        for err in errors:
            print("\n" + err, file=sys.stderr)
        sys.exit(1)

    print(f"\n✓ All {len(overrides)} override entries valid")


if __name__ == "__main__":
    main()

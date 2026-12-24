"""Tests for the dependency cooldown in pyproject.toml and the CI jobs around it.

pyproject.toml holds back releases younger than seven days, or six hours for a
list of model provider SDKs. In-house Inspect and Petri packages have no uv
cooldown (false). Dependabot applies the seven days to its uv.lock bumps and
leaves both lists to uv. CI installs from uv.lock,
and the build toolchain from scripts/build-dist/requirements.txt, pinned with
hashes. The nightly Harbor parity job alone installs the newest releases,
because it compares against the latest harbor. Testing against the newest
releases of the other dependencies happens in meridianlabs-ai/canaries,
outside this repository.
"""

import pathlib
import re
import tomllib
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
import yaml

REPO = pathlib.Path(__file__).parents[1]
GITHUB = REPO / ".github"
WORKFLOWS = GITHUB / "workflows"
SHARED_ACTIONS = "meridianlabs-ai/actions/"
SHARED_INSTALLERS = ("setup-uv@", "install-python-dependencies@")
INSTALL_ACTION = SHARED_ACTIONS + "install-python-dependencies@"
EXEMPT_COOLDOWN = "6 hours"
# In-house packages (inspect-*, petri*) have no uv cooldown.
IN_HOUSE_COOLDOWN = False
BUILD_REQUIREMENTS = "scripts/build-dist/requirements.txt"
SHARED_BUILD = SHARED_ACTIONS + ".github/workflows/build-python-dist.yml@"
PUBLISH_STEPS = ("actions/download-artifact@", "pypa/gh-action-pypi-publish@")
DOWNLOAD_INPUTS = {
    "artifact-ids": "${{ needs.build.outputs.artifact-id }}",
    "path": "dist/",
}
# The only job that installs the newest releases (versions: unlocked).
UNLOCKED_JOBS = ["harbor-parity.yml:parity"]


def uv_config() -> dict[str, Any]:
    """The [tool.uv] table of pyproject.toml."""
    config: dict[str, Any] = tomllib.loads(
        (REPO / "pyproject.toml").read_text(encoding="utf-8")
    )["tool"]["uv"]
    return config


def normalize(package: str) -> str:
    """The normalized form of a package name."""
    return re.sub(r"[-_.]+", "-", package).lower()


def in_house(package: str) -> bool:
    """Whether a package is one of our own Inspect or Petri packages."""
    return normalize(package).startswith(("inspect-", "petri"))


def direct_dependencies() -> set[str]:
    """Packages in the pyproject.toml `dependencies` or the `dev` extra."""
    project = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]
    requirements = project["dependencies"] + project["optional-dependencies"]["dev"]
    return {
        normalize(re.split(r"[^A-Za-z0-9._-]", requirement, maxsplit=1)[0])
        for requirement in requirements
    }


def exempt_packages(config: dict[str, Any]) -> list[str]:
    """The packages with a "6 hours" cooldown or none (false), sorted."""
    return sorted(
        package
        for package, cooldown in config["exclude-newer-package"].items()
        if cooldown is IN_HOUSE_COOLDOWN or cooldown == EXEMPT_COOLDOWN
    )


def dependabot_uv() -> dict[str, Any]:
    """The Dependabot uv entry for uv.lock."""
    updates = yaml.safe_load((GITHUB / "dependabot.yml").read_text(encoding="utf-8"))[
        "updates"
    ]
    root = [
        u for u in updates if u["package-ecosystem"] == "uv" and u["directory"] == "/"
    ]
    assert len(root) == 1, "expected one uv entry for directory / in dependabot.yml"
    entry: dict[str, Any] = root[0]
    return entry


def jobs() -> list[tuple[str, dict[str, Any], Any]]:
    """Every job of every workflow, with its location and its permissions."""
    return [
        (
            f"{path.name}:{name}",
            job,
            job.get("permissions", workflow.get("permissions")),
        )
        for path in sorted([*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml")])
        for workflow in [yaml.safe_load(path.read_text(encoding="utf-8"))]
        for name, job in workflow["jobs"].items()
    ]


def steps() -> list[tuple[str, dict[str, Any]]]:
    """Every step of every workflow and local composite action, with its location."""
    return [
        *[(where, step) for where, job, _ in jobs() for step in job.get("steps", [])],
        *[
            (f"actions/{path.parent.name}", step)
            for path in sorted((GITHUB / "actions").glob("*/action.y*ml"))
            for step in yaml.safe_load(path.read_text(encoding="utf-8"))["runs"].get(
                "steps", []
            )
        ],
    ]


def installs() -> list[tuple[str, dict[str, Any]]]:
    """Every call of the shared install action, with its inputs."""
    return [
        (where, step["with"])
        for where, step in steps()
        if step.get("uses", "").startswith(INSTALL_ACTION)
    ]


def run_lines() -> list[tuple[str, str]]:
    """Every `run` line, with backslash continuations joined, and its location."""
    return [
        (where, line.strip())
        for where, step in steps()
        for line in step.get("run", "").replace("\\\n", " ").splitlines()
        if line.strip()
    ]


def verify_exclude_newer_package(
    config: dict[str, Any], direct: set[str], now: datetime
) -> None:
    """Check the cooldown and each exception.

    An in-house package must be false. Any other package must be "6 hours" or a
    fresh date.
    """
    assert config["exclude-newer"] == "7 days", config["exclude-newer"]
    for package, cooldown in config["exclude-newer-package"].items():
        assert normalize(package) in direct, f"{package} is not a direct dependency"
        if in_house(package):
            assert cooldown is IN_HOUSE_COOLDOWN, (
                f"in-house {package} = {cooldown!r} must be false"
            )
        elif cooldown is IN_HOUSE_COOLDOWN:
            raise AssertionError(f"only in-house packages can be false: {package}")
        elif cooldown != EXEMPT_COOLDOWN:
            age = now - datetime.fromisoformat(cooldown)
            assert timedelta(0) <= age < timedelta(days=7), (
                f'dated entry {package} = "{cooldown}" is in the future or stale'
            )


def test_exclude_newer_package_entries() -> None:
    """The cooldown is 7 days, and each exception is valid."""
    verify_exclude_newer_package(uv_config(), direct_dependencies(), datetime.now(UTC))


def test_non_direct_entry_is_caught() -> None:
    """An exception for a package that is not a direct dependency fails."""
    config = uv_config()
    config["exclude-newer-package"]["certifi"] = EXEMPT_COOLDOWN
    with pytest.raises(AssertionError, match="not a direct dependency"):
        verify_exclude_newer_package(config, direct_dependencies(), datetime.now(UTC))


@pytest.mark.parametrize(
    "package,cooldown,match",
    [
        ("inspect-ai", EXEMPT_COOLDOWN, "must be false"),
        ("httpx", IN_HOUSE_COOLDOWN, "only in-house"),
    ],
    ids=["in-house-6-hours", "other-false"],
)
def test_wrong_kind_of_exception_is_caught(
    package: str, cooldown: str | bool, match: str
) -> None:
    """An in-house package must be false, and only an in-house package."""
    config = uv_config()
    config["exclude-newer-package"][package] = cooldown
    with pytest.raises(AssertionError, match=match):
        verify_exclude_newer_package(config, direct_dependencies(), datetime.now(UTC))


@pytest.mark.parametrize(
    "age,caught",
    [(timedelta(days=6), False), (timedelta(days=7), True), (-timedelta(days=1), True)],
    ids=["fresh", "stale", "future"],
)
def test_dated_entry_age(age: timedelta, caught: bool) -> None:
    """A dated entry must be less than 7 days old and not in the future."""
    config = uv_config()
    now = datetime.now(UTC)
    config["exclude-newer-package"]["httpx"] = (now - age).isoformat()
    if caught:
        with pytest.raises(AssertionError, match="dated entry"):
            verify_exclude_newer_package(config, direct_dependencies(), now)
    else:
        verify_exclude_newer_package(config, direct_dependencies(), now)


def test_dependabot_cooldown_matches_pyproject() -> None:
    """Dependabot has the cooldown and the exempt list of pyproject.toml.

    Dependabot's cooldown counts whole days, so it leaves the "6 hours" and
    false entries to uv. Dated entries are locked by hand.
    """
    dependabot = dependabot_uv()
    assert dependabot["cooldown"]["default-days"] == 7
    exempt = exempt_packages(uv_config())
    assert sorted(dependabot["cooldown"]["exclude"]) == exempt
    # The exempt packages have their own group, listed before the catch-all.
    groups = dependabot["groups"]
    assert list(groups) == ["six-hour-cooldown", "python-packages"]
    assert sorted(groups["six-hour-cooldown"]["patterns"]) == exempt
    assert groups["python-packages"]["patterns"] == ["*"]


def test_python_comes_from_the_shared_actions() -> None:
    """No step sets up Python or uv outside the shared actions."""
    direct = [
        (where, step["uses"])
        for where, step in steps()
        if step.get("uses", "").startswith(
            ("astral-sh/setup-uv@", "actions/setup-python@")
        )
    ]
    assert direct == [], "use meridianlabs-ai/actions/install-python-dependencies"


def test_shared_actions_share_one_pinned_commit_and_pin_versions() -> None:
    """The shared actions use one commit, so one uv, and install pinned versions."""
    shared = [
        step["uses"]
        for _, step in steps()
        if step.get("uses", "").startswith(
            tuple(SHARED_ACTIONS + name for name in SHARED_INSTALLERS)
        )
    ]
    assert shared, "no workflow uses the shared install actions"
    refs = {uses.split("@")[1].split()[0] for uses in shared}
    assert len(refs) == 1, f"shared actions pin different commits: {refs}"
    assert re.fullmatch(r"[0-9a-f]{40}", refs.pop()), "pin a 40-character SHA"
    unlocked = [
        where
        for where, inputs in installs()
        if inputs["versions"] not in ("locked", "hashed-requirements")
    ]
    assert unlocked == UNLOCKED_JOBS, "use versions: locked or hashed-requirements"


def test_jobs_that_can_write_use_no_cache() -> None:
    """A job that can write restores no Actions cache.

    A cache that a write-capable job restores could run code from a less
    trusted run. Jobs without permissions get the read-only repo default.
    """
    cached = [
        where
        for where, job, permissions in jobs()
        if permissions == "write-all"
        or "write" in (permissions.values() if isinstance(permissions, dict) else [])
        for step in job.get("steps", [])
        if step.get("uses", "").startswith(INSTALL_ACTION)
        and step["with"].get("actions-cache") != "none"
    ]
    assert cached == [], f"use actions-cache: none in {cached}"


def test_ruff_comes_from_uv_lock() -> None:
    """Ruff is the version in uv.lock: ruff-action installs its own."""
    ruff = [
        w for w, s in steps() if s.get("uses", "").startswith("astral-sh/ruff-action@")
    ]
    assert ruff == [], f"run ruff with uv run --no-sync in {ruff}"


def test_build_toolchain_is_hashed_wheels() -> None:
    """The build toolchain installs from the hashed file, wheels only."""
    hashed = [
        (where, inputs)
        for where, inputs in installs()
        if inputs["versions"] == "hashed-requirements"
    ]
    assert hashed, "no workflow installs the hashed build toolchain"
    wrong = [
        where
        for where, inputs in hashed
        if inputs.get("package-format") != "wheels-only"
        or inputs.get("requirements-file") != BUILD_REQUIREMENTS
    ]
    assert wrong == [], f"use wheels-only and {BUILD_REQUIREMENTS} in {wrong}"


def test_builds_use_the_installed_toolchain() -> None:
    """Each build uses the hashed toolchain.

    An isolated build or `uv build` resolves its own build backend, outside the
    hashes.
    """
    builds = [(w, line) for w, line in run_lines() if re.search(r"-m build\b", line)]
    assert builds, "no workflow builds the package"
    isolated = [(w, line) for w, line in builds if "--no-isolation" not in line.split()]
    assert isolated == [], f"build with --no-isolation in {isolated}"
    uv_build = [
        (w, line) for w, line in run_lines() if re.search(r"\buv build\b", line)
    ]
    assert uv_build == [], f"uv build resolves the build backend in {uv_build}"


def test_publish_jobs_only_upload_the_shared_build() -> None:
    """A job with `id-token: write` only downloads the dist and publishes it.

    The build runs in the shared workflow, in a job with no publishing
    credential. A job that calls a shared workflow, such as the docs job, has no
    steps here.
    """
    publishers = [
        (where, job)
        for where, job, permissions in jobs()
        if isinstance(permissions, dict)
        and cast(dict[str, str], permissions).get("id-token") == "write"
        and "uses" not in job
    ]
    assert publishers, "no job holds id-token: write"
    wrong = [
        where
        for where, job in publishers
        if len(job["steps"]) != len(PUBLISH_STEPS)
        or not all(
            step.get("uses", "").startswith(prefix)
            for step, prefix in zip(job["steps"], PUBLISH_STEPS, strict=True)
        )
    ]
    assert wrong == [], f"only download the dist and publish it in {wrong}"
    unlinked = [
        where
        for where, job in publishers
        for needs in [job.get("needs", [])]
        if "build" not in ([needs] if isinstance(needs, str) else needs)
        or job["steps"][0].get("with") != DOWNLOAD_INPUTS
    ]
    assert unlinked == [], f"download only the shared build artifact in {unlinked}"
    release = yaml.safe_load((WORKFLOWS / "release.yaml").read_text(encoding="utf-8"))[
        "jobs"
    ]
    build = release["build"]
    assert build["uses"].startswith(SHARED_BUILD), build["uses"]
    ref = build["uses"].split("@")[1].split()[0]
    assert re.fullmatch(r"[0-9a-f]{40}", ref), "pin a 40-character SHA"
    # Before the tag exists, hatch-vcs builds a dev version.
    assert build["needs"] in ("release-please", ["release-please"])
    assert build["if"] == release["publish"]["if"]


def test_docs_job_runs_only_the_shared_docs_workflow() -> None:
    """The docs deploy waits for the PyPI publish and renders the release tag.

    The run's ref is main, so the shared workflow is passed the tag to render.
    """
    jobs = yaml.safe_load((WORKFLOWS / "release.yaml").read_text(encoding="utf-8"))[
        "jobs"
    ]
    docs = jobs["docs"]
    assert docs["permissions"] == {
        "contents": "read",
        "pages": "write",
        "id-token": "write",
    }
    assert docs["needs"] == ["release-please", "publish"]
    assert docs["if"] == jobs["publish"]["if"]
    workflow, ref = docs["uses"].split("@")
    assert workflow == "meridianlabs-ai/actions/.github/workflows/publish-docs.yml"
    assert re.fullmatch(r"[0-9a-f]{40}", ref), "pin a 40-character SHA"
    assert docs["with"]["tag"] == "${{ needs.release-please.outputs.tag_name }}"


def test_uv_never_relocks() -> None:
    """No `uv run` or `uv sync` can re-lock.

    A bare `uv run` or `uv sync` re-resolves an out-of-date uv.lock and installs
    the result. `--with` installs unlocked packages whatever the other flags.
    """
    relocks = [
        (where, line)
        for where, line in run_lines()
        if re.search(r"\buv (run|sync)\b", line)
        and ("--with" in line or not {"--locked", "--no-sync"} & set(line.split()))
    ]
    assert relocks == []


def test_no_workflow_runs_pip_install() -> None:
    """No step runs `pip install`, which skips uv.lock."""
    pip = [
        (where, line)
        for where, line in run_lines()
        if re.search(r"\bpip3? install\b", line)
    ]
    assert pip == [], "pip installs skip uv.lock; use the shared action"


def test_no_workflow_opts_out_of_the_cooldown() -> None:
    """No step turns off the cooldown."""
    floating = [
        (where, line)
        for where, line in run_lines()
        if re.search(r"--exclude-newer(=|\s+)false", line)
    ]
    assert floating == []

"""Tests for the workflows' permissions.

Build runs every same-repository pull request's code, including its build and
dependency configuration (pyproject.toml, uv.lock). So no Build job that
checks out the branch may hold a write permission or leave the job token in
.git/config, and the coverage writes run where nothing from the branch does.
py-test computes main's coverage data read-only and hands the commit to the
`coverage` job as a git bundle; that handoff is run here against local
repositories with the workflow's own step scripts.

The nightly registry update has the same shape. Its `generate` job installs
the project and runs the generator read-only, and hands the generated files
to `open-pr` as an artifact. `open-pr` holds the write permissions and the
pull request token, and runs only git, cp and the standard-library check of
that artifact. That handoff is run here too.
"""

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO_ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _templates import PACKAGE_TASK_TEMPLATE  # noqa: E402

WORKFLOWS = REPO_ROOT / ".github" / "workflows"
BUILD = WORKFLOWS / "build.yaml"
REGISTRY = WORKFLOWS / "update-registry.yml"
RUNS_A_LINUX_STEP = "runs a step of a Linux job with bash, git and cp"

# The `main` ruleset's required status checks.
REQUIRED_CHECKS = {
    f"{job} ({python})"
    for job in ("py-build", "py-lint", "py-test", "py-type")
    for python in ("3.12", "3.14")
}


def _load(path: Path) -> dict[Any, Any]:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _actions(job: dict[str, Any]) -> list[str]:
    return [s["uses"].split("@")[0] for s in job["steps"] if "uses" in s]


def _writes(permissions: dict[str, str]) -> set[str]:
    return {scope for scope, level in permissions.items() if level == "write"}


def test_build_jobs_that_check_out_hold_no_write_permission() -> None:
    """Jobs that check out the branch are read-only and persist no credentials.

    The only writer checks nothing out and uses no action but
    download-artifact: it runs no code from the branch, directly or through
    an action (the coverage action, say, loads the project's coverage
    configuration and plugins).
    """
    workflow = _load(BUILD)
    assert workflow["permissions"] == {"contents": "read"}
    writers: dict[str, tuple[set[str], list[str]]] = {}
    for name, job in workflow["jobs"].items():
        permissions = job.get("permissions", workflow["permissions"])
        if "actions/checkout" in _actions(job):
            assert not _writes(permissions), name
            for step in job["steps"]:
                if step.get("uses", "").startswith("actions/checkout@"):
                    assert step["with"]["persist-credentials"] is False, name
        elif _writes(permissions):
            writers[name] = (_writes(permissions), _actions(job))
    assert writers == {"coverage": ({"contents"}, ["actions/download-artifact"])}


def test_build_keeps_the_required_check_names() -> None:
    """The matrix jobs still produce exactly the ruleset's required checks."""
    workflow = _load(BUILD)
    checks = {
        f"{name} ({python})"
        for name, job in workflow["jobs"].items()
        for python in job.get("strategy", {})
        .get("matrix", {})
        .get("python-version", [])
    }
    assert checks == REQUIRED_CHECKS


def _steps(job: str, workflow: Path = BUILD) -> dict[str, dict[str, Any]]:
    steps = _load(workflow)["jobs"][job]["steps"]
    return {s.get("id", s.get("name")): s for s in steps}


MAIN_PUSH = "github.event_name == 'push' && github.ref == 'refs/heads/main'"


def test_coverage_writes_run_nothing_from_the_pr() -> None:
    """The coverage comment and data branch are written outside branch code.

    py-test runs the coverage action read-only, on a PR for the comment and
    on main for the data branch; the workflow_run workflow posts the comment
    without a checkout, and the `coverage` job only pushes py-test's commit.
    """
    build = _load(BUILD)
    py_test = _steps("py-test")
    action = py_test["coverage_comment"]
    assert action["uses"].startswith("py-cov-action/python-coverage-comment-action@")
    assert " ".join(action["if"].split()) == (
        "matrix.python-version == '3.12' && (github.event_name == 'pull_request' "
        f"|| ({MAIN_PUSH}))"
    )
    stored = py_test["Store the coverage comment"]["with"]
    assert stored["name"] == "python-coverage-comment-action"
    assert stored["path"] == "python-coverage-comment-action.txt"

    main_only = f"matrix.python-version == '3.12' && {MAIN_PUSH}"
    names = list(py_test)
    handoff = [
        "Send the coverage data push to a local repository",
        "coverage_comment",
        "Store the coverage comment",
        "Bundle the coverage data commit",
        "Store the coverage data commit",
    ]
    assert names[names.index(handoff[0]) :] == handoff
    for name in (handoff[0], handoff[3], handoff[4]):
        assert py_test[name]["if"] == main_only, name
    branch = action["with"]["COVERAGE_DATA_BRANCH"]
    assert py_test[handoff[3]]["env"]["BRANCH"] == branch
    assert py_test[handoff[4]]["with"]["path"] == py_test[handoff[3]]["env"]["OUT"]

    coverage = build["jobs"]["coverage"]
    assert coverage["needs"] == "py-test"
    assert coverage["if"] == MAIN_PUSH
    download, push = coverage["steps"]
    assert download["with"] == {
        "name": py_test[handoff[4]]["with"]["name"],
        "path": "coverage-data",
    }
    assert push["env"]["BRANCH"] == branch

    comment = _load(WORKFLOWS / "coverage-comment.yml")
    # PyYAML reads the bare `on` key as True.
    assert comment[True]["workflow_run"]["workflows"] == [build["name"]]
    assert comment["permissions"] == {}
    (job,) = comment["jobs"].values()
    assert "head_repository.full_name == github.repository" in job["if"]
    assert _writes(job["permissions"]) == {"pull-requests"}
    (step,) = job["steps"]
    assert step["uses"].startswith("py-cov-action/python-coverage-comment-action@")
    assert step["with"]["GITHUB_PR_RUN_ID"] == "${{ github.event.workflow_run.id }}"


BRANCH = "python-coverage-comment-action-data"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "test",
    "GIT_AUTHOR_EMAIL": "test@example.com",
    "GIT_COMMITTER_NAME": "test",
    "GIT_COMMITTER_EMAIL": "test@example.com",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}

# A project-configured coverage plugin that would leave a marker if anything
# in the writer loaded the project's coverage configuration or its modules.
MARKER_PLUGIN = """import pathlib
pathlib.Path(__file__).with_name("PLUGIN-RAN").write_text("yes")
def coverage_init(reg, options):
    pass
"""


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        env={**os.environ, **GIT_ENV},
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _run_step(
    cwd: Path, job: str, name: str, env: dict[str, str], workflow: Path = BUILD
) -> None:
    subprocess.run(
        ["bash", "-euo", "pipefail", "-c", _steps(job, workflow)[name]["run"]],
        cwd=cwd,
        env={**os.environ, **GIT_ENV, **env},
        check=True,
    )


def _commit_files(repo: Path, files: dict[str, str], message: str) -> None:
    for path, content in files.items():
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_text(content, encoding="utf-8")
        _git(repo, "add", path)
    _git(repo, "commit", "-q", "-m", message)


def _origin(tmp_path: Path, with_data_branch: bool) -> Path:
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _commit_files(seed, {"README.md": "project\n"}, "main")
    if with_data_branch:
        _git(seed, "switch", "-q", "--orphan", BRANCH)
        _commit_files(seed, {"data.json": '{"coverage": 90}'}, "old data")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    return origin


def _writer_env(origin: Path) -> dict[str, str]:
    """The environment of a run for the commit that main is at now."""
    return {
        "BRANCH": BRANCH,
        "ORIGIN": str(origin),
        "GH_TOKEN": "not-a-token",
        "GITHUB_SHA": _git(origin, "rev-parse", "refs/heads/main"),
    }


def _act_like_the_coverage_action(workspace: Path, change: str) -> None:
    """What the action's push mode does (storage.commit_operations, v3)."""
    if change == "new branch":
        _git(workspace, "switch", "-q", "--orphan", BRANCH)
    else:
        _git(workspace, "fetch", "-q", "origin", BRANCH)
        _git(workspace, "switch", "-q", BRANCH)
    if change != "unchanged":
        _commit_files(
            workspace,
            {
                "data.json": '{"coverage": 95}',
                "pyproject.toml": '[tool.coverage.run]\nplugins = ["marker"]\n',
                "marker.py": MARKER_PLUGIN,
            },
            "ci: Update coverage data",
        )
        _git(workspace, "push", "-q", "origin", BRANCH)
    _git(workspace, "switch", "-q", "main")


@pytest.mark.skipif(sys.platform == "win32", reason=RUNS_A_LINUX_STEP)
@pytest.mark.parametrize("change", ["changed", "unchanged", "new branch"])
def test_coverage_data_handoff_pushes_only_py_tests_commit(
    tmp_path: Path, change: str
) -> None:
    """py-test's commit reaches the data branch; the writer runs none of it."""
    origin = _origin(tmp_path, with_data_branch=change != "new branch")
    before = _git(
        origin, "for-each-ref", "--format=%(objectname)", f"refs/heads/{BRANCH}"
    )
    workspace = tmp_path / "workspace"
    _git(tmp_path, "clone", "-q", str(origin), str(workspace))
    runner_temp = tmp_path / "runner-temp"

    _run_step(
        workspace, "py-test", "Send the coverage data push to a local repository", {}
    )
    _act_like_the_coverage_action(workspace, change)
    _run_step(
        workspace,
        "py-test",
        "Bundle the coverage data commit",
        {"BRANCH": BRANCH, "OUT": str(runner_temp / "coverage-data")},
    )
    # The action pushed to the local repository, never to origin.
    assert (
        _git(origin, "for-each-ref", "--format=%(objectname)", f"refs/heads/{BRANCH}")
        == before
    )

    writer = tmp_path / "writer"
    writer.mkdir()
    subprocess.run(
        ["cp", "-R", str(runner_temp / "coverage-data"), str(writer)], check=True
    )
    _run_step(
        writer,
        "coverage",
        "Push the coverage data branch",
        _writer_env(origin),
    )

    after = _git(origin, "rev-parse", f"refs/heads/{BRANCH}")
    if change == "unchanged":
        assert after == before
    else:
        assert after == _git(workspace, "rev-parse", f"refs/heads/{BRANCH}")
        assert _git(origin, "show", f"{after}:data.json") == '{"coverage": 95}'
        if before:
            assert _git(origin, "rev-parse", f"{after}^") == before
    # Nothing was checked out in the writer, so nothing in the commit ran.
    assert sorted(p.name for p in writer.iterdir()) == (
        ["coverage-data"] if change == "unchanged" else ["coverage-data", "data.git"]
    )
    assert not list(tmp_path.rglob("PLUGIN-RAN"))


@pytest.mark.skipif(sys.platform == "win32", reason=RUNS_A_LINUX_STEP)
@pytest.mark.parametrize("moved", ["before the bundle", "after the bundle"])
def test_coverage_data_push_is_fast_forward_only(tmp_path: Path, moved: str) -> None:
    """A commit that does not build on the data branch's tip is refused.

    py-test still bundles it if the branch moved after the action fetched it,
    and leaves out the history the commit builds on.
    """
    origin = _origin(tmp_path, with_data_branch=True)
    old = _git(origin, "rev-parse", f"refs/heads/{BRANCH}")
    workspace = tmp_path / "workspace"
    _git(tmp_path, "clone", "-q", str(origin), str(workspace))
    _run_step(
        workspace, "py-test", "Send the coverage data push to a local repository", {}
    )
    _act_like_the_coverage_action(workspace, "changed")
    bundle_env = {"BRANCH": BRANCH, "OUT": str(tmp_path / "coverage-data")}
    if moved == "after the bundle":
        _run_step(workspace, "py-test", "Bundle the coverage data commit", bundle_env)
    other = tmp_path / "other"
    _git(tmp_path, "clone", "-q", "--branch", BRANCH, str(origin), str(other))
    _commit_files(other, {"data.json": '{"coverage": 91}'}, "newer data")
    _git(other, "push", "-q", "origin", BRANCH)
    tip = _git(origin, "rev-parse", f"refs/heads/{BRANCH}")
    if moved == "before the bundle":
        _run_step(workspace, "py-test", "Bundle the coverage data commit", bundle_env)
    bundle = (tmp_path / "coverage-data" / "data.bundle").read_bytes()
    header = bundle.split(b"\n\n")[0].decode().splitlines()
    assert [line[1:41] for line in header if line.startswith("-")] == [old]

    writer = tmp_path / "writer"
    writer.mkdir()
    subprocess.run(["cp", "-R", bundle_env["OUT"], str(writer)], check=True)
    with pytest.raises(subprocess.CalledProcessError):
        _run_step(
            writer, "coverage", "Push the coverage data branch", _writer_env(origin)
        )
    assert _git(origin, "rev-parse", f"refs/heads/{BRANCH}") == tip


@pytest.mark.skipif(sys.platform == "win32", reason=RUNS_A_LINUX_STEP)
@pytest.mark.parametrize("main", ["has a newer commit", "is missing"])
def test_coverage_data_comes_from_mains_newest_commit(
    tmp_path: Path, main: str, capfd: pytest.CaptureFixture[str]
) -> None:
    """A run gives way if main has moved on, even where git would accept its push."""
    origin = _origin(tmp_path, with_data_branch=True)
    workspace = tmp_path / "workspace"
    _git(tmp_path, "clone", "-q", str(origin), str(workspace))
    _run_step(
        workspace, "py-test", "Send the coverage data push to a local repository", {}
    )
    _act_like_the_coverage_action(workspace, "changed")
    writer = tmp_path / "writer"
    _run_step(
        workspace,
        "py-test",
        "Bundle the coverage data commit",
        {"BRANCH": BRANCH, "OUT": str(writer / "coverage-data")},
    )
    env = _writer_env(origin)
    tip = _git(origin, "rev-parse", f"refs/heads/{BRANCH}")
    if main == "is missing":
        _git(origin, "update-ref", "-d", "refs/heads/main")
        with pytest.raises(subprocess.CalledProcessError):
            _run_step(writer, "coverage", "Push the coverage data branch", env)
    else:
        newer = tmp_path / "newer"
        _git(tmp_path, "clone", "-q", "--branch", "main", str(origin), str(newer))
        _commit_files(newer, {"README.md": "newer\n"}, "newer main")
        _git(newer, "push", "-q", "origin", "main")
        _run_step(writer, "coverage", "Push the coverage data branch", env)
        assert "::notice::" in capfd.readouterr().out
    assert _git(origin, "rev-parse", f"refs/heads/{BRANCH}") == tip


# The nightly registry update: update-registry.yml.

CHECKER = "scripts/check_registry_update.py"
# The checker reads the generator's templates from the checkout.
TEMPLATES = "scripts/_templates.py"
GENERATED = (
    "src/inspect_harbor/_tasks.py",
    "docs/registry-listing.yml",
    "docs/overrides.yml",
)
ARTIFACT = "${{ runner.temp }}/registry-update"
PIN = re.compile(r"^\s*(?:- )?uses: (\S+)@(\S+)(.*)$", re.MULTILINE)


def test_registry_generator_runs_without_write_credentials() -> None:
    """Only `open-pr` can write or read a secret, and it runs nothing installed.

    `generate`, which installs the project and runs the generator, is
    read-only, keeps no token in .git/config and passes on one artifact.
    """
    workflow = _load(REGISTRY)
    # Permissions are set per job.
    assert "permissions" not in workflow
    assert list(workflow["jobs"]) == ["generate", "open-pr"]
    generate, open_pr = workflow["jobs"].values()
    assert generate["permissions"] == {"contents": "read"}
    assert open_pr["permissions"] == {"contents": "write", "pull-requests": "write"}
    assert open_pr["needs"] == "generate"
    for job in (generate, open_pr):
        (checkout,) = [
            s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@")
        ]
        # No `ref`: both jobs check out the commit the run started from.
        assert checkout["with"] == {"persist-credentials": False}

    # Nothing but the artifact passes from `generate` to `open-pr`, and it is
    # downloaded outside the checkout.
    assert "outputs" not in generate
    assert "needs." not in str(open_pr)
    upload = _steps("generate", REGISTRY)["Store the generated files"]
    assert upload["with"] == {
        "name": "registry-update",
        "path": ARTIFACT,
        "if-no-files-found": "error",
    }
    steps = _steps("open-pr", REGISTRY)
    assert list(steps) == [
        "Checkout repository",
        "Download the generated files",
        "check",
        "Copy the generated files into place",
        "git-check",
        "app-token",
        "Create Pull Request",
    ]
    # A failed step stops the job: nothing may run after a rejected check.
    for job in (generate, open_pr):
        assert "continue-on-error" not in job and "if" not in job
        for step in job["steps"]:
            assert "continue-on-error" not in step, step
    assert [name for name, s in steps.items() if "if" in s] == [
        "app-token",
        "Create Pull Request",
    ]
    assert steps["Download the generated files"]["with"] == {
        "name": "registry-update",
        "path": ARTIFACT,
    }

    # `open-pr` has no install step, and its scripts call no installed tool:
    # the one Python it runs is the runner's, on the standard-library check.
    assert _actions(open_pr) == [
        "actions/checkout",
        "actions/download-artifact",
        "actions/create-github-app-token",
        "peter-evans/create-pull-request",
    ]
    runs = [s["run"] for s in steps.values() if "run" in s]
    for run in runs:
        assert not re.search(r"\b(uv|uvx|pip|pipx)\b", run), run
    assert [line for run in runs for line in run.splitlines() if "python" in line] == [
        f'python3 -I {CHECKER} "$RUNNER_TEMP/registry-update"'
    ]

    # The only secrets are the release bot's App credentials, read by the step
    # that mints the token the pull request is opened with.
    outside_jobs = {k: v for k, v in workflow.items() if k != "jobs"}
    assert "secrets." not in str(outside_jobs).lower()
    assert "secrets." not in str(generate).lower()
    assert [name for name, s in steps.items() if "secrets." in str(s).lower()] == [
        "app-token"
    ]
    assert steps["app-token"]["with"] == {
        "app-id": "${{ secrets.RELEASE_PLEASE_APP_ID }}",
        "private-key": "${{ secrets.RELEASE_PLEASE_APP_PRIVATE_KEY }}",
        "permission-contents": "write",
        "permission-pull-requests": "write",
    }
    assert steps["app-token"]["if"] == steps["Create Pull Request"]["if"]
    assert (
        steps["Create Pull Request"]["with"]["token"]
        == "${{ steps.app-token.outputs.token }}"
    )

    # The pull request's expressions name earlier steps of its own job. The
    # handoff test below reads back the outputs those steps write.
    pull_request = steps["Create Pull Request"]
    assert set(
        re.findall(
            r"steps\.([\w-]+)\.outputs\.(\w+)",
            pull_request["if"] + pull_request["with"]["body"],
        )
    ) == {("git-check", "changed"), ("check", "stubbed"), ("check", "skipped")}


def test_registry_workflow_actions_are_pinned() -> None:
    """Each action is pinned to a commit; the artifact actions match Build's."""
    pins = PIN.findall(REGISTRY.read_text(encoding="utf-8"))
    assert len(pins) == 7
    for action, ref, comment in pins:
        assert re.fullmatch(r"[0-9a-f]{40}", ref), action
        assert re.fullmatch(r" # \S+", comment), action
    artifact_pins = {pin for pin in pins if pin[0].endswith("-artifact")}
    assert len(artifact_pins) == 2
    assert artifact_pins <= set(PIN.findall(BUILD.read_text(encoding="utf-8")))


# A function from the generator's template, as a new dataset adds one.
NEW_TASK = PACKAGE_TASK_TEMPLATE.format(
    func_name="acme_new",
    description="Acme.",
    package_name="acme/new",
    resolved_version="sha256:abc",
)


def _step_outputs(path: Path) -> dict[str, str]:
    """Read a GITHUB_OUTPUT file: `name=value` lines and delimited blocks."""
    outputs: dict[str, str] = {}
    lines = iter(path.read_text(encoding="utf-8").splitlines() if path.exists() else [])
    for line in lines:
        name, block, delimiter = line.partition("<<")
        if block and "=" not in name:
            value: list[str] = []
            for row in lines:
                if row == delimiter:
                    break
                value.append(row)
            outputs[name] = "\n".join(value)
        else:
            name, _, outputs[name] = line.partition("=")
    return outputs


@pytest.mark.skipif(sys.platform == "win32", reason=RUNS_A_LINUX_STEP)
@pytest.mark.parametrize("artifact", ["changed", "unchanged", "extra file", "symlink"])
def test_registry_handoff_uses_only_checked_files(
    tmp_path: Path, artifact: str
) -> None:
    """`open-pr` copies in only an artifact that passed the check.

    Runs the workflow's own step scripts: `generate` collects its files, and
    `open-pr` checks them, copies them into its checkout and tests for a
    change.
    """
    origin = tmp_path / "origin"
    for path in (*GENERATED, CHECKER, TEMPLATES):
        (origin / path).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO_ROOT / path, origin / path)
    _git(origin, "init", "-q", "-b", "main")
    _git(origin, "add", ".")
    _git(origin, "commit", "-q", "-m", "main")
    generate, open_pr = tmp_path / "generate", tmp_path / "open-pr"
    for checkout in (generate, open_pr):
        _git(tmp_path, "clone", "-q", str(origin), str(checkout))

    # What the generator and the "Generate tasks" step leave behind.
    generate_temp = tmp_path / "generate-temp"
    generate_temp.mkdir()
    if artifact != "unchanged":
        with open(generate / GENERATED[0], "a", encoding="utf-8") as f:
            f.write(NEW_TASK)
        # The YAML files change too, so a missing copy shows below.
        for path in GENERATED[1:]:
            with open(generate / path, "a", encoding="utf-8") as f:
                f.write("# changed\n")
    stubbed = "" if artifact == "unchanged" else "acme/new\n"
    (generate_temp / "stubbed.txt").write_text(stubbed, encoding="utf-8")
    (generate_temp / "skipped.txt").write_text("", encoding="utf-8")
    _run_step(
        generate,
        "generate",
        "Collect the generated files",
        {"RUNNER_TEMP": str(generate_temp)},
        REGISTRY,
    )

    # The upload and download move that one directory and nothing else.
    open_pr_temp = tmp_path / "open-pr-temp"
    received = open_pr_temp / "registry-update"
    shutil.copytree(generate_temp / "registry-update", received)
    if artifact == "extra file":
        (received / "conftest.py").write_text("raise SystemExit\n", encoding="utf-8")
    elif artifact == "symlink":
        (received / "overrides.yml").unlink()
        (received / "overrides.yml").symlink_to(open_pr / ".git" / "config")
    output = tmp_path / "github-output"

    def run(step: str) -> None:
        env = {"RUNNER_TEMP": str(open_pr_temp), "GITHUB_OUTPUT": str(output)}
        _run_step(open_pr, "open-pr", step, env, REGISTRY)

    if artifact in ("extra file", "symlink"):
        with pytest.raises(subprocess.CalledProcessError):
            run("check")
        # The job stops here, with nothing copied and no output written.
        assert _git(open_pr, "status", "--porcelain") == ""
        assert _step_outputs(output) == {}
        return

    for step in ("check", "Copy the generated files into place", "git-check"):
        run(step)
    outputs = _step_outputs(output)
    if artifact == "changed":
        assert outputs == {"stubbed": "acme/new", "skipped": "", "changed": "true"}
        # All the pull request step would commit.
        status = _git(open_pr, "status", "--porcelain").splitlines()
        assert sorted(line.strip() for line in status) == sorted(
            f"M {path}" for path in GENERATED
        )
        assert (open_pr / GENERATED[0]).read_text(encoding="utf-8").endswith(NEW_TASK)
    else:
        assert outputs == {"stubbed": "", "skipped": ""}
        assert _git(open_pr, "status", "--porcelain") == ""

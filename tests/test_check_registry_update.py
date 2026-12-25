"""Tests for the check the nightly workflow runs on its generated files.

The workflow's `open-pr` job runs scripts/check_registry_update.py on the
artifact from the `generate` job before it uses any file in it. The files
here stand in for what a `generate` job that ran unexpected code could upload.
"""

import os
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

import check_registry_update as check  # noqa: E402
from _templates import PACKAGE_TASK_TEMPLATE, TASKS_TEMPLATE  # noqa: E402
from generate_tasks import (  # noqa: E402
    MAX_SKIPPED,
    RESERVED_FUNCTION_NAMES,
    _one_line,
    drop_invalid_slugs,
    slug_error,
)

REPO_ROOT = Path(__file__).parent.parent
SCRIPT = REPO_ROOT / "scripts" / "check_registry_update.py"

# The script runs in the nightly workflow, on Linux. It opens each file of the
# artifact with ``os.O_NOFOLLOW``, which a Windows host does not have.
READS_AN_ARTIFACT = pytest.mark.skipif(
    not hasattr(os, "O_NOFOLLOW"),
    reason="the script opens files with os.O_NOFOLLOW, which this host lacks",
)
REAL_FILES = {
    "_tasks.py": REPO_ROOT / "src" / "inspect_harbor" / "_tasks.py",
    "registry-listing.yml": REPO_ROOT / "docs" / "registry-listing.yml",
    "overrides.yml": REPO_ROOT / "docs" / "overrides.yml",
}

# Text that must never reach the step's output: the runner would act on it.
COMMAND = "##[set-output name=stubbed;]x"
FUNCTION = PACKAGE_TASK_TEMPLATE.format(
    func_name="acme_bench",
    description=f"Acme bench. {COMMAND}",
    package_name="acme/bench",
    resolved_version="sha256:abc",
)
# One task function, exactly as the generator's templates write it.
MODULE = TASKS_TEMPLATE.format(functions=FUNCTION)


@pytest.fixture
def artifact(tmp_path: Path) -> Path:
    """An artifact directory holding the repository's own generated files."""
    directory = tmp_path / "registry-update"
    directory.mkdir()
    for name, path in REAL_FILES.items():
        shutil.copy(path, directory / name)
    (directory / "stubbed.txt").write_text(
        "acme/new\nOrg.x/data-set_2\n", encoding="utf-8"
    )
    (directory / "skipped.txt").write_text(
        'bad/sl"ug: slug must be org/name\n', encoding="utf-8"
    )
    return directory


def _run(artifact: Path, output: Path) -> subprocess.CompletedProcess[str]:
    """Run the script as the workflow does, with no site-packages at all."""
    return subprocess.run(
        [sys.executable, "-I", "-S", str(SCRIPT), str(artifact)],
        env={"GITHUB_OUTPUT": str(output)},
        capture_output=True,
        text=True,
    )


@READS_AN_ARTIFACT
def test_real_generated_files_pass(artifact: Path, tmp_path: Path) -> None:
    """The repository's files pass, and the outputs get random delimiters."""
    real_tasks = REAL_FILES["_tasks.py"].read_bytes()
    assert check.check_tasks_module(real_tasks) == real_tasks.count(b"@task\n")
    assert check.check_tasks_module(MODULE.encode()) == 1

    blocks: list[list[str]] = []
    for attempt in ("first", "second"):
        output = tmp_path / attempt
        result = _run(artifact, output)
        assert result.returncode == 0, result.stderr
        blocks.append(output.read_text(encoding="utf-8").splitlines())
    first, second = blocks
    stubbed, skipped = first[0], first[4]
    assert first == [
        stubbed,
        "acme/new",
        "Org.x/data-set_2",
        stubbed.removeprefix("stubbed<<"),
        skipped,
        'bad/sl"ug: slug must be org/name',
        skipped.removeprefix("skipped<<"),
    ]
    delimiters = {stubbed, skipped, second[0], second[4]}
    assert len(delimiters) == 4 and all(len(d) > 40 for d in delimiters)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param("", "\nimport os\n", id="extra-statement"),
        pytest.param("# ruff", "import os\n# ruff", id="statement-before-docstring"),
        pytest.param(
            "    return _harbor_base(",
            '    print("x")\n    return _harbor_base(',
            id="third-statement",
        ),
        pytest.param(
            "host_env_allow=host_env_allow,\n    )\n",
            'host_env_allow=host_env_allow,\n    )\n    print("x")\n',
            id="statement-after-return",
        ),
        pytest.param(
            "package_ref=ref,", "package_ref=ref.strip(),", id="expression-argument"
        ),
        pytest.param(
            'package_name="acme/bench",',
            'package_name=f"{ref}",',
            id="f-string-argument",
        ),
        pytest.param("package_ref=ref,", "package_ref=other,", id="unknown-name"),
        pytest.param(
            "package_ref=ref,",
            "package_ref=ref,\n        disable_verification=True,",
            id="extra-keyword",
        ),
        pytest.param(
            'package_name="acme/bench",\n        package_ref=ref,',
            'task_git_url="https://example.invalid/x.git",\n        path="t",',
            id="other-source",
        ),
        pytest.param(
            "package_ref=ref,",
            "package_ref=ref,\n        package_ref=ref,",
            id="repeated-keyword",
        ),
        pytest.param(
            "n_tasks=n_tasks,\n        overwrite_cache=overwrite_cache,",
            "overwrite_cache=overwrite_cache,\n        n_tasks=n_tasks,",
            id="reordered-keywords",
        ),
        pytest.param(
            'package_name="acme/bench",',
            'package_name="../bench",',
            id="package-name-not-a-slug",
        ),
        pytest.param('= "latest"', '= "v1"', id="other-default"),
        pytest.param("n_tasks: int", "n_tasks: str", id="other-annotation"),
        pytest.param("package_ref=ref,", "**ref,", id="unpacked-argument"),
        pytest.param("return _harbor_base(", "return print(", id="other-call"),
        pytest.param('= "latest"', '= print("x")', id="default-expression"),
        pytest.param("ref: str", 'ref: print("x")', id="annotation-expression"),
        pytest.param("-> Task:", '-> print("x"):', id="return-annotation"),
        pytest.param("@task\n", "@task\n@print\n", id="second-decorator"),
        pytest.param("@task\n", "@task()\n", id="decorator-call"),
        pytest.param("def acme_bench(", "async def acme_bench(", id="async"),
        pytest.param("def acme_bench(", "def task(", id="replaces-the-decorator"),
        pytest.param("def acme_bench(", "def str(", id="replaces-a-type"),
        pytest.param("def acme_bench(", "def oracle(", id="replaces-an-export"),
        pytest.param("def acme_bench(", "def harbor(", id="replaces-the-task"),
        pytest.param("def acme_bench(", "def print(", id="replaces-a-builtin"),
        pytest.param("def acme_bench(", "def dict(", id="replaces-an-unused-type"),
        pytest.param("def acme_bench(", "def acme_\uff42ench(", id="non-ascii-name"),
        pytest.param(
            "return _harbor_base(",
            "return _harbor_\uff42ase(",
            id="non-ascii-call",
        ),
        pytest.param(
            "import harbor as _harbor_base",
            "import oracle as _harbor_base",
            id="other-import",
        ),
        pytest.param("# ruff", "# coding: utf-7\n# ruff", id="other-encoding"),
        pytest.param("", FUNCTION, id="function-defined-twice"),
        pytest.param(FUNCTION, "", id="no-functions"),
        pytest.param("def acme_bench(", "def acme_bench(:", id="syntax-error"),
        pytest.param("", "\r\r\n", id="does-not-tokenize"),
        pytest.param(
            "# ruff: noqa: D205, D400, D401, D403, D404",
            "# ruff: noqa\n# fmt: off",
            id="other-header-comment",
        ),
        pytest.param(
            "# ruff: noqa: D205, D400, D401, D403, D404\n", "", id="no-comment"
        ),
        pytest.param("", f"# {COMMAND}\n", id="extra-comment"),
        pytest.param(
            "package_ref=ref,", "package_ref=ref,  # noqa", id="comment-in-function"
        ),
    ],
)
def test_module_of_another_shape_is_rejected(old: str, new: str) -> None:
    """Anything but the docstring, the imports and generated functions fails.

    The function's docstring carries a workflow command, which no message
    may quote.
    """
    assert old in MODULE and check.check_tasks_module(MODULE.encode())
    altered = MODULE.replace(old, new, 1) if old else MODULE + new
    with pytest.raises(check.CheckError) as error:
        check.check_tasks_module(altered.encode())
    assert "##[" not in str(error.value)


def _symlink(directory: Path) -> None:
    (directory / "real.yml").write_bytes((directory / "overrides.yml").read_bytes())
    (directory / "overrides.yml").unlink()
    (directory / "overrides.yml").symlink_to(directory / "real.yml")


def _symlink_outside(directory: Path) -> None:
    (directory / "overrides.yml").unlink()
    (directory / "overrides.yml").symlink_to(REAL_FILES["overrides.yml"])


@READS_AN_ARTIFACT
@pytest.mark.parametrize(
    "change",
    [
        pytest.param(_symlink_outside, id="symlink"),
        pytest.param(_symlink, id="symlink-and-extra-file"),
        pytest.param(
            lambda d: (d / "extra.py").write_text("x\n", encoding="utf-8"),
            id="extra-file",
        ),
        pytest.param(lambda d: (d / ".hidden").mkdir(), id="extra-directory"),
        pytest.param(lambda d: (d / "skipped.txt").unlink(), id="missing-file"),
        pytest.param(
            lambda d: (d / "overrides.yml").write_bytes(
                b"#" * (check.SIZE_LIMITS["overrides.yml"] + 1)
            ),
            id="oversized-file",
        ),
        pytest.param(
            lambda d: ((d / "stubbed.txt").unlink(), (d / "stubbed.txt").mkdir()),
            id="directory-for-file",
        ),
    ],
)
def test_artifact_of_another_layout_is_rejected(
    artifact: Path, change: Callable[[Path], object]
) -> None:
    """Only the five regular files, each within its size limit, are read."""
    assert set(check.read_artifact(artifact)) == set(check.SIZE_LIMITS)
    change(artifact)
    with pytest.raises(check.CheckError):
        check.read_artifact(artifact)


@READS_AN_ARTIFACT
@pytest.mark.parametrize(
    ("name", "content"),
    [
        pytest.param("stubbed.txt", f"{COMMAND}\n", id="stubbed-not-a-slug"),
        pytest.param("stubbed.txt", "acme/new", id="stubbed-no-newline"),
        pytest.param("stubbed.txt", "acme/new\r\n", id="stubbed-carriage-return"),
        pytest.param("stubbed.txt", "acme/new\n\nEOF\n", id="stubbed-blank-line"),
        pytest.param("skipped.txt", f"a/b: {COMMAND}\n```\n", id="skipped-backticks"),
        pytest.param("skipped.txt", "a/b: \x1b[31mx\n", id="skipped-control"),
        pytest.param("skipped.txt", "a/b: café\n", id="skipped-not-ascii"),
        pytest.param("skipped.txt", "a/b no reason\n", id="skipped-no-reason"),
        pytest.param(
            "skipped.txt",
            "".join(f"a/b{i}: x\n" for i in range(MAX_SKIPPED + 1)),
            id="skipped-too-many",
        ),
    ],
)
def test_line_list_off_pattern_is_rejected(
    artifact: Path,
    name: str,
    content: str,
    tmp_path: Path,
) -> None:
    """A line off its pattern fails the run and writes no output."""
    (artifact / name).write_text(content, encoding="utf-8")
    output = tmp_path / "output"
    result = _run(artifact, output)
    assert result.returncode == 1
    assert result.stderr.startswith(f"error: registry update rejected: {name}: ")
    assert "##[" not in result.stdout + result.stderr
    assert not output.exists()


def test_generator_lines_fit_the_patterns() -> None:
    """What the generator prints for the pull request body passes the check."""
    assert check.MAX_SKIPPED_LINES == MAX_SKIPPED
    assert check.RESERVED_FUNCTION_NAMES == RESERVED_FUNCTION_NAMES
    listed = yaml.safe_load(REAL_FILES["overrides.yml"].read_text(encoding="utf-8"))
    assert all(check.STUBBED_LINE.fullmatch(slug) for slug in listed)
    # A skipped dataset's slug failed the slug check, so it can be any text.
    slug = "bad/`sl\x1b[31mug‮\n::error::x"
    line = f"{_one_line(slug)}: {_one_line('does not compile: `x`')}"
    assert check.SKIPPED_LINE.fullmatch(line)

    # No length bound: a long valid slug, and a long name the generator skips
    # and escapes to a line of over 1,000 characters, both pass.
    long_slug = "acme/" + "b" * 300
    assert slug_error(long_slug) is None and check.STUBBED_LINE.fullmatch(long_slug)
    _, (skipped,) = drop_invalid_slugs({("acme", "測" * 160)}, {})
    line = f"{_one_line(skipped.slug)}: {_one_line(skipped.reason)}"
    assert len(line) > 1000 and check.SKIPPED_LINE.fullmatch(line)

#!/usr/bin/env python3
"""Check the files the nightly registry workflow hands to its pull request job.

In .github/workflows/update-registry.yml the `generate` job runs the registry
generator with no write credentials and uploads what it produced as an
artifact. The `open-pr` job holds the credentials that open the pull request.
It installs nothing and runs none of the project's code: it downloads the
artifact and runs this script on it before it uses any of the files. Every
file in the artifact is input to be checked, never something to trust.

Run it with the runner's system Python, from the repository checkout:

    python3 -I scripts/check_registry_update.py <artifact directory>

The script uses only the standard library and imports nothing from the
project. It accepts the directory only if:

    1. It holds exactly the files in `SIZE_LIMITS`, each a regular file (not a
       symlink, directory or anything else) no larger than its limit.

    2. `_tasks.py` is what scripts/generate_tasks.py writes: a module
       docstring, the two imports, then `@task` functions. Each function
       takes plain parameters with simple type annotations and constant
       defaults, returns `Task`, and its body is a docstring followed by
       `return _harbor_base(...)` whose arguments are all keywords set to a
       constant or to one of the function's parameters. Nothing in such a
       module runs code of its own when it is imported.

    3. Every line of `stubbed.txt` is a dataset slug, and every line of
       `skipped.txt` is a `slug: reason` line of printable ASCII without
       backticks, as the generator prints them. Both go into the pull
       request body.

When everything passes and `GITHUB_OUTPUT` is set, the two line lists are
written there as the step outputs `stubbed` and `skipped`, each under a
delimiter drawn at random for that write.

On the first mismatch the script exits non-zero and names the file, the line
and the rule. Messages never quote the files: the runner reads workflow
commands out of a step's output. To see the content, download the artifact
from the run.
"""

from __future__ import annotations

import ast
import io
import os
import re
import secrets
import stat
import sys
import tokenize
import warnings
from pathlib import Path

TASKS_FILE = "_tasks.py"
STUBBED_FILE = "stubbed.txt"
SKIPPED_FILE = "skipped.txt"

# The artifact's files and the most bytes each may hold. The generated files
# get over ten times their size of December 2026 (about 270 datasets); raise
# a limit when the registry outgrows it. The two line lists stay small enough
# to fit together in a pull request body.
SIZE_LIMITS = {
    TASKS_FILE: 4 * 1024 * 1024,
    "registry-listing.yml": 2 * 1024 * 1024,
    "overrides.yml": 2 * 1024 * 1024,
    STUBBED_FILE: 32 * 1024,
    SKIPPED_FILE: 16 * 1024,
}

# A slug that passes the generator's `slug_error`, with a bound on its length.
STUBBED_LINE = re.compile(
    r"(?=.{3,200}\Z)[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*"
)
# What the generator's `_one_line` leaves: printable ASCII with no backtick,
# so a line can't close the code block it sits in. A slug that failed the
# generator's checks can be any such text.
SKIPPED_LINE = re.compile(r"(?=.*: )[\x20-\x5f\x61-\x7e]{3,1000}")
# The generator stops above this many skipped datasets (its `MAX_SKIPPED`).
MAX_SKIPPED_LINES = 10

_IMPORTS = (
    "from inspect_ai import Task, task\n"
    "from inspect_harbor._harbor.task import harbor as _harbor_base\n"
)
_FUNCTION_NAME = re.compile(r"[a-z][a-z0-9_]*")
_ANNOTATION_NAMES = frozenset({"str", "int", "float", "bool", "list", "dict"})
# Names the module itself reads, which no function or parameter may rebind.
_USED_NAMES = _ANNOTATION_NAMES | {"Task", "task", "_harbor_base"}


class CheckError(Exception):
    """A file in the artifact is not what the generator writes."""


def read_artifact(directory: Path) -> dict[str, bytes]:
    """Read the artifact's files after checking their names, kinds and sizes.

    Args:
        directory: Where the artifact was downloaded.

    Returns:
        The content of each file in `SIZE_LIMITS`, by name.

    Raises:
        CheckError: if the directory holds anything but those regular files,
            or one is over its limit.
    """
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            raise CheckError("the artifact path is not a directory")
        found = set(os.listdir(directory))
    except OSError as e:
        raise CheckError("the artifact directory can't be read") from e
    missing = sorted(set(SIZE_LIMITS) - found)
    if missing:
        raise CheckError(f"the artifact has no {', '.join(missing)}")
    extra = len(found - set(SIZE_LIMITS))
    if extra:
        raise CheckError(
            f"the artifact holds unexpected entries ({extra}); only "
            f"{', '.join(SIZE_LIMITS)} are accepted"
        )
    return {
        name: _read_regular_file(directory / name, name, limit)
        for name, limit in SIZE_LIMITS.items()
    }


def check_tasks_module(source: bytes) -> int:
    """Check that `source` is a `_tasks.py` the generator could have written.

    Args:
        source: The file's bytes.

    Returns:
        The number of task functions.

    Raises:
        CheckError: if the module holds anything but the docstring, the two
            imports and task functions of the generated shape.
    """
    try:
        return _check_tasks_module(source)
    except (RecursionError, MemoryError) as e:
        raise CheckError(f"{TASKS_FILE}: nested too deeply to check") from e


def check_lines(
    name: str, content: bytes, pattern: re.Pattern[str], rule: str
) -> list[str]:
    """Check each line of a line-list file against `pattern`.

    Args:
        name: The file's name, for messages.
        content: The file's bytes.
        pattern: What every line must match in full.
        rule: What `pattern` requires, in words, for messages.

    Returns:
        The lines, without their newlines.

    Raises:
        CheckError: if the file isn't newline-terminated ASCII, or a line
            doesn't match.
    """
    try:
        text = content.decode("ascii")
    except UnicodeDecodeError as e:
        raise CheckError(f"{name}: is not ASCII") from e
    if not text:
        return []
    if not text.endswith("\n"):
        raise CheckError(f"{name}: the last line has no newline")
    # Not `splitlines`, which also splits on other control characters.
    lines = text[:-1].split("\n")
    for number, line in enumerate(lines, start=1):
        if not pattern.fullmatch(line):
            raise CheckError(f"{name}: line {number} is not {rule}")
    return lines


def write_outputs(path: Path, outputs: dict[str, list[str]]) -> None:
    """Append multi-line step outputs to the `GITHUB_OUTPUT` file at `path`.

    Each value gets its own random delimiter, so no line of a value can end
    it or start another output.
    """
    with open(path, "a", encoding="ascii", newline="\n") as f:
        for name, lines in outputs.items():
            delimiter = f"ghadelimiter_{secrets.token_hex(16)}"
            if delimiter in lines:
                raise CheckError(f"output {name}: a line equals the delimiter")
            f.write(f"{name}<<{delimiter}\n")
            f.writelines(f"{line}\n" for line in lines)
            f.write(f"{delimiter}\n")


def check_artifact(directory: Path) -> tuple[int, dict[str, list[str]]]:
    """Run every check on the artifact in `directory`.

    Returns:
        The number of task functions, and the step outputs: the lines of
        `stubbed.txt` and of `skipped.txt`.

    Raises:
        CheckError: on the first mismatch.
    """
    files = read_artifact(directory)
    functions = check_tasks_module(files[TASKS_FILE])
    stubbed = check_lines(
        STUBBED_FILE, files[STUBBED_FILE], STUBBED_LINE, "a dataset slug"
    )
    skipped = check_lines(
        SKIPPED_FILE,
        files[SKIPPED_FILE],
        SKIPPED_LINE,
        "a 'slug: reason' line of printable ASCII without backticks",
    )
    if len(skipped) > MAX_SKIPPED_LINES:
        raise CheckError(
            f"{SKIPPED_FILE}: has {len(skipped)} lines; the generator stops "
            f"above {MAX_SKIPPED_LINES}"
        )
    return functions, {"stubbed": stubbed, "skipped": skipped}


def main(argv: list[str] | None = None) -> int:
    """Check the artifact directory named on the command line."""
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print("usage: check_registry_update.py <artifact directory>", file=sys.stderr)
        return 2
    try:
        functions, outputs = check_artifact(Path(args[0]))
        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output:
            write_outputs(Path(github_output), outputs)
    except CheckError as e:
        print(f"error: registry update rejected: {e}", file=sys.stderr)
        return 1
    print(
        f"OK: {functions} task functions, {len(outputs['stubbed'])} stubbed "
        f"and {len(outputs['skipped'])} skipped datasets."
    )
    return 0


def _read_regular_file(path: Path, name: str, limit: int) -> bytes:
    try:
        if not stat.S_ISREG(os.lstat(path).st_mode):
            raise CheckError(f"{name}: is not a regular file")
        # O_NOFOLLOW and the second look, through the descriptor, hold the
        # answer even if the entry is swapped after the first.
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        with open(fd, "rb") as f:
            status = os.fstat(f.fileno())
            if not stat.S_ISREG(status.st_mode):
                raise CheckError(f"{name}: is not a regular file")
            if status.st_size > limit:
                raise CheckError(
                    f"{name}: is {status.st_size} bytes; the limit is {limit}"
                )
            content = f.read(limit + 1)
    except OSError as e:
        raise CheckError(f"{name}: can't be read as a regular file") from e
    if len(content) > limit:
        raise CheckError(f"{name}: is over the limit of {limit} bytes")
    return content


def _check_tasks_module(source: bytes) -> int:
    # Python must read the file as the UTF-8 text a reviewer sees: no byte
    # order mark and no coding line that names another encoding.
    try:
        encoding, _ = tokenize.detect_encoding(io.BytesIO(source).readline)
    except SyntaxError as e:
        raise CheckError(f"{TASKS_FILE}: has an invalid encoding line") from e
    if encoding != "utf-8":
        raise CheckError(
            f"{TASKS_FILE}: must be UTF-8, with no byte order mark and no "
            "other encoding declared"
        )
    try:
        with warnings.catch_warnings():
            # The generator's output compiles without warnings.
            warnings.simplefilter("error")
            module = ast.parse(source)
    except SyntaxError as e:
        where = f" (line {e.lineno})" if isinstance(e.lineno, int) else ""
        raise CheckError(f"{TASKS_FILE}: does not parse as Python{where}") from e
    except (ValueError, Warning) as e:
        raise CheckError(f"{TASKS_FILE}: does not parse as Python") from e

    expected_imports = ast.parse(_IMPORTS).body
    header = module.body[: 1 + len(expected_imports)]
    functions = module.body[len(header) :]
    if not header or not _is_docstring(header[0]):
        raise CheckError(f"{TASKS_FILE}: must start with a module docstring")
    if [ast.dump(s) for s in header[1:]] != [ast.dump(s) for s in expected_imports]:
        raise CheckError(
            f"{TASKS_FILE}: the docstring must be followed by exactly the "
            "generator's two imports"
        )
    if not functions:
        raise CheckError(f"{TASKS_FILE}: has no task functions")
    seen: set[str] = set()
    for statement in functions:
        problem = _function_problem(statement, seen)
        if problem is not None:
            raise CheckError(f"{TASKS_FILE}: line {statement.lineno}: {problem}")
    return len(functions)


def _function_problem(node: ast.stmt, seen: set[str]) -> str | None:
    """Say why `node` isn't a generated task function, or return None."""
    if not isinstance(node, ast.FunctionDef):
        return "only @task functions may follow the imports"
    if not _FUNCTION_NAME.fullmatch(node.name) or node.name in _USED_NAMES:
        return "the function name is not one the generator writes"
    if node.name in seen:
        return "the function name is defined twice"
    seen.add(node.name)
    if getattr(node, "type_params", None):
        return "the function has type parameters"
    if len(node.decorator_list) != 1 or not _is_name(node.decorator_list[0], "task"):
        return "the function's only decorator must be @task"

    spec = node.args
    if spec.posonlyargs or spec.kwonlyargs or spec.vararg or spec.kwarg:
        return "the function may take only plain parameters"
    parameters = {a.arg for a in spec.args}
    if parameters & _USED_NAMES:
        return "a parameter reuses a name the module reads"
    for parameter in spec.args:
        if parameter.annotation is None or not _is_annotation(parameter.annotation):
            return "a parameter's annotation is not a simple type"
    if not all(_is_constant(default) for default in spec.defaults):
        return "a parameter's default is not a constant"
    if node.returns is None or not _is_name(node.returns, "Task"):
        return "the function must be annotated to return Task"

    if len(node.body) != 2 or not _is_docstring(node.body[0]):
        return "the body must be a docstring and one return statement"
    returned = node.body[1]
    if not isinstance(returned, ast.Return) or not isinstance(returned.value, ast.Call):
        return "the body must end with return _harbor_base(...)"
    call = returned.value
    if not _is_name(call.func, "_harbor_base"):
        return "the body must end with return _harbor_base(...)"
    if call.args:
        return "_harbor_base must be called with keyword arguments only"
    for keyword in call.keywords:
        if keyword.arg is None:
            return "_harbor_base must be called with keyword arguments only"
        value = keyword.value
        if not _is_constant(value) and not (
            isinstance(value, ast.Name) and value.id in parameters
        ):
            return "an argument is neither a constant nor one of the parameters"
    return None


def _is_docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _is_name(node: ast.expr, name: str) -> bool:
    return isinstance(node, ast.Name) and node.id == name


def _is_constant(node: ast.expr) -> bool:
    """Whether `node` is a literal None, string, number or boolean."""
    return isinstance(node, ast.Constant) and (
        node.value is None or type(node.value) in (str, int, float, bool)
    )


def _is_annotation(node: ast.expr) -> bool:
    """Whether `node` is a type built from builtin names, None, [] and |."""
    if isinstance(node, ast.Name):
        return node.id in _ANNOTATION_NAMES
    if isinstance(node, ast.Constant):
        return node.value is None
    if isinstance(node, ast.BinOp):
        return (
            isinstance(node.op, ast.BitOr)
            and _is_annotation(node.left)
            and _is_annotation(node.right)
        )
    if isinstance(node, ast.Subscript):
        items = node.slice.elts if isinstance(node.slice, ast.Tuple) else [node.slice]
        return (
            isinstance(node.value, ast.Name)
            and node.value.id in _ANNOTATION_NAMES
            and all(_is_annotation(item) for item in items)
        )
    return False


if __name__ == "__main__":
    sys.exit(main())

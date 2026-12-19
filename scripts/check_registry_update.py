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
project. It reads the generator's templates from scripts/_templates.py in the
checkout as text, without running that file. It accepts the directory only if:

    1. It holds exactly the files in `SIZE_LIMITS`, each a regular file (not a
       symlink, directory or anything else) no larger than its limit.

    2. `_tasks.py` is built from the generator's templates: the header of
       `TASKS_TEMPLATE`, then functions that each parse to the same syntax
       tree as `PACKAGE_TASK_TEMPLATE`. Only the three values the generator
       fills in may differ: the function name, which must pass the
       generator's `function_name_error` rule, the docstring text, and the
       `package_name` string, which must be a dataset slug. Every name in
       the source is ASCII, so the text a reviewer reads is what is compared,
       and the comments are the templates' own (comments never reach the
       syntax tree, but tool directives in them change what CI checks). Everything else
       (parameters, defaults, annotations, the decorator, and the keywords
       passed to `_harbor_base` and their order) must match the template.

    3. Every line of `stubbed.txt` is a dataset slug, and every line of
       `skipped.txt` is a `slug: reason` line of printable ASCII without
       backticks, as the generator prints them. Both go into the pull
       request body.

`registry-listing.yml` and `overrides.yml` are checked only by name, kind and
size: the standard library has no YAML parser. On a pull request to `main`,
Build parses both (the `validate-overrides` job and
tests/test_generate_tasks.py). A manual run on another branch opens its pull
request against that branch, where Build does not run.

When everything passes and `GITHUB_OUTPUT` is set, the two line lists are
written there as the step outputs `stubbed` and `skipped`, each under a
delimiter drawn at random for that write.

On the first mismatch the script exits non-zero and names the file and the
rule. Messages never quote the files: the runner reads workflow
commands out of a step's output. To see the content, download the artifact
from the run.
"""

from __future__ import annotations

import ast
import builtins
import copy
import io
import keyword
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

# A slug that passes the generator's `slug_error` (its `_SLUG_RE`).
SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*")
# The line patterns set no length: the generator sets none, and a line it
# printed must not stop the run. `SIZE_LIMITS` bounds each file.
STUBBED_LINE = SLUG
# What the generator's `_one_line` leaves: printable ASCII with no backtick,
# so a line can't close the code block it sits in. A slug that failed the
# generator's checks can be any such text.
SKIPPED_LINE = re.compile(r"(?=.*: )[\x20-\x5f\x61-\x7e]{3,}")
# The generator stops above this many skipped datasets (its `MAX_SKIPPED`).
MAX_SKIPPED_LINES = 10

# The generator's templates, read as text from the checkout.
TEMPLATES_FILE = Path(__file__).resolve().parent / "_templates.py"
# The generator's `function_name_error` rule: this pattern, not a keyword,
# not a builtin and not one of these names, which would replace the decorator
# or a package export through `from inspect_harbor._tasks import *`.
_FUNCTION_NAME = re.compile(r"[a-z][a-z0-9_]*")
RESERVED_FUNCTION_NAMES = frozenset(
    {"task", "harbor", "harbor_scorer", "harbor_setup", "oracle", "default_agent"}
)
# What a function's name, docstring and slug are replaced with before its
# syntax tree is compared with the template's.
_PLACEHOLDER_NAME = "generated_task"
_PLACEHOLDER_SLUG = "org/name"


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
    """Check that `source` is a `_tasks.py` built from the generator's templates.

    Args:
        source: The file's bytes.

    Returns:
        The number of task functions.

    Raises:
        CheckError: if the module holds anything but the template's header
            and functions that match the template.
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
    # Python folds identifiers to NFKC, so `ｏracle` in the source is `oracle`
    # in the tree. Names must be ASCII, so the source shows what is compared.
    try:
        tokens = _tokens(source)
    except (tokenize.TokenError, SyntaxError) as e:
        # `ast.parse` accepts some sources, such as two carriage returns in
        # a row, that the tokenizer rejects.
        raise CheckError(f"{TASKS_FILE}: does not tokenize as Python") from e
    for token in tokens:
        if token.type == tokenize.NAME and not token.string.isascii():
            raise CheckError(
                f"{TASKS_FILE}: line {token.start[0]}: a name is not ASCII"
            )

    header_template, function_template, header_comments, function_comments = (
        _templates()
    )
    header = module.body[: len(header_template)]
    functions = module.body[len(header) :]
    if [ast.dump(s) for s in header] != [ast.dump(s) for s in header_template]:
        raise CheckError(
            f"{TASKS_FILE}: must start with the generator's module docstring "
            "and its two imports"
        )
    if not functions:
        raise CheckError(f"{TASKS_FILE}: has no task functions")
    seen: set[str] = set()
    for statement in functions:
        problem = _function_problem(statement, function_template, seen)
        if problem is not None:
            raise CheckError(f"{TASKS_FILE}: line {statement.lineno}: {problem}")
    # Comments never reach the syntax tree, but a tool directive such as
    # `# ruff: noqa` or `# fmt: off` changes what the pull request's CI checks.
    # The comments must be the templates' own.
    expected = header_comments + function_comments * len(functions)
    for token in tokens:
        if token.type == tokenize.COMMENT and (
            not expected or token.string != expected.pop(0)
        ):
            raise CheckError(
                f"{TASKS_FILE}: line {token.start[0]}: a comment is not one "
                "the templates write"
            )
    if expected:
        raise CheckError(f"{TASKS_FILE}: a comment the templates write is missing")
    return len(functions)


def _templates() -> tuple[list[ast.stmt], str, list[str], list[str]]:
    """Parse the generator's templates from `TEMPLATES_FILE`.

    Returns:
        The statements of the `_tasks.py` header, the normalised dump of one
        task function, and the comments of the header and of one function.
    """
    try:
        tree = ast.parse(TEMPLATES_FILE.read_bytes())
    except (OSError, SyntaxError) as e:
        raise CheckError(f"{TEMPLATES_FILE.name}: can't be read") from e
    text: dict[str, str] = {}
    for node in tree.body:
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Constant)
            and isinstance(node.value.value, str)
        ):
            text[node.targets[0].id] = node.value.value
    try:
        header_text = text["TASKS_TEMPLATE"].format(functions="")
        function_text = text["PACKAGE_TASK_TEMPLATE"].format(
            func_name=_PLACEHOLDER_NAME,
            description="",
            package_name=_PLACEHOLDER_SLUG,
            resolved_version="",
        )
        header = ast.parse(header_text).body
        (function,) = ast.parse(function_text).body
        header_comments = _comments(_tokens(header_text.encode()))
        function_comments = _comments(_tokens(function_text.encode()))
    except (KeyError, ValueError, SyntaxError, tokenize.TokenError) as e:
        raise CheckError(f"{TEMPLATES_FILE.name}: has no usable templates") from e
    if not isinstance(function, ast.FunctionDef):
        raise CheckError(f"{TEMPLATES_FILE.name}: has no usable templates")
    dump, _ = _normalised(function)
    return header, dump, header_comments, function_comments


def _tokens(source: bytes) -> list[tokenize.TokenInfo]:
    return list(tokenize.tokenize(io.BytesIO(source).readline))


def _comments(tokens: list[tokenize.TokenInfo]) -> list[str]:
    return [t.string for t in tokens if t.type == tokenize.COMMENT]


def _function_problem(node: ast.stmt, template: str, seen: set[str]) -> str | None:
    """Say why `node` isn't a function built from the template, or return None."""
    if not isinstance(node, ast.FunctionDef):
        return "only @task functions may follow the imports"
    if (
        not _FUNCTION_NAME.fullmatch(node.name)
        or keyword.iskeyword(node.name)
        or node.name in vars(builtins)
        or node.name in RESERVED_FUNCTION_NAMES
    ):
        return "the function name is not one the generator writes"
    if node.name in seen:
        return "the function name is defined twice"
    seen.add(node.name)
    dump, slug = _normalised(node)
    if dump != template:
        return "the function differs from the generator's template"
    if slug is None or not SLUG.fullmatch(slug):
        return "package_name is not a dataset slug"
    return None


def _normalised(node: ast.FunctionDef) -> tuple[str, str | None]:
    """Dump `node` with the values the generator fills in replaced.

    Returns:
        The dump, and the `package_name` string, if the function passes one
        to the call it returns.
    """
    clone = copy.deepcopy(node)
    clone.name = _PLACEHOLDER_NAME
    if clone.body and _is_docstring(clone.body[0]):
        clone.body[0] = ast.Expr(ast.Constant(""))
    slug = None
    returned = clone.body[-1] if clone.body else None
    if isinstance(returned, ast.Return) and isinstance(returned.value, ast.Call):
        for argument in returned.value.keywords:
            value = argument.value
            if (
                argument.arg == "package_name"
                and isinstance(value, ast.Constant)
                and isinstance(value.value, str)
                and slug is None
            ):
                slug = value.value
                argument.value = ast.Constant(_PLACEHOLDER_SLUG)
    return ast.dump(clone), slug


def _is_docstring(node: ast.stmt) -> bool:
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


if __name__ == "__main__":
    sys.exit(main())

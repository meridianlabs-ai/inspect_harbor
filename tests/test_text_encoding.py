"""Text files are read and written as UTF-8 on every host.

A call that opens a file as text and names no encoding uses the host's
default, and that is not UTF-8 on every host. Task files, registry files and
the files this repository generates are UTF-8, so every such call in the
source, the scripts and the tests names its encoding.
"""

import ast
from pathlib import Path

import pytest

REPO = Path(__file__).parents[1]
CHECKED = ("src", "scripts", "tests")
# ``open`` on these modules does not open a text file with the host's default.
NOT_TEXT_FILES = frozenset({"os", "tarfile", "gzip", "zipfile"})


def _text_io_without_encoding(source: str) -> list[int]:
    """Lines of ``source`` that open a file as text and name no encoding."""
    lines: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        keywords = {keyword.arg: keyword.value for keyword in node.keywords}
        if "encoding" in keywords or None in keywords:  # None: ``**kwargs``
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "open":
            mode = keywords.get("mode", node.args[1] if len(node.args) > 1 else None)
        elif isinstance(func, ast.Attribute) and func.attr == "open":
            if isinstance(func.value, ast.Name) and func.value.id in NOT_TEXT_FILES:
                continue
            mode = keywords.get("mode", node.args[0] if node.args else None)
        elif isinstance(func, ast.Attribute) and func.attr in (
            "read_text",
            "write_text",
        ):
            mode = None
        else:
            continue
        binary = isinstance(mode, ast.Constant) and "b" in str(mode.value)
        if not binary:
            lines.append(node.lineno)
    return lines


@pytest.mark.parametrize(
    ("call", "flagged"),
    [
        ("open(path)", True),
        ('open(path, "a")', True),
        ('open(path, mode="w")', True),
        ('open(path, "rb")', False),
        ('open(path, mode="wb")', False),
        ('open(path, encoding="utf-8")', False),
        ("open(path, **options)", False),
        ("path.open()", True),
        ('path.open("a")', True),
        ('path.open("rb")', False),
        ('path.open(encoding="utf-8")', False),
        ("path.read_text()", True),
        ('path.read_text(encoding="utf-8")', False),
        ("path.write_text(text)", True),
        ('path.write_text(text, encoding="ascii")', False),
        ("path.read_bytes()", False),
        ("os.open(path, os.O_RDONLY)", False),
        ('tarfile.open(path, "r:gz")', False),
    ],
)
def test_the_check_finds_text_io_that_names_no_encoding(
    call: str, flagged: bool
) -> None:
    """The check below reports a call exactly when it would use the host's default."""
    assert _text_io_without_encoding(f"x = 1\n{call}\n") == ([2] if flagged else [])


def test_every_text_file_is_opened_with_an_encoding() -> None:
    """No call in the source, the scripts or the tests leaves the encoding out."""
    missing = [
        f"{path.relative_to(REPO).as_posix()}:{line}"
        for directory in CHECKED
        for path in sorted((REPO / directory).rglob("*.py"))
        for line in _text_io_without_encoding(path.read_text(encoding="utf-8"))
    ]
    assert not missing, 'add encoding="utf-8" at: ' + ", ".join(missing)

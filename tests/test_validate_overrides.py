"""Tests for the overrides validator's hard failures."""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))

from validate_overrides import override_errors  # noqa: E402

_OK: dict[str, object] = {"categories": ["Coding"]}


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        pytest.param(
            {"foo/bar": _OK, "baz/qux": {**_OK, "function_name": "copy_bench"}},
            [],
            id="valid",
        ),
        pytest.param(
            {"foo/bar": _OK, "baz/qux": {**_OK, "function_name": "foo_bar"}},
            ["foo_bar: baz/qux, foo/bar"],
            id="override-matches-derived-name",
        ),
        pytest.param(
            {
                "a/one": {**_OK, "function_name": "shared"},
                "a/two": {**_OK, "function_name": "shared"},
            },
            ["shared: a/one, a/two"],
            id="two-overrides",
        ),
        pytest.param(
            {"a-b/c": _OK, "a/b-c": _OK},
            ["a_b_c: a-b/c, a/b-c"],
            id="two-derived-names",
        ),
        pytest.param({"a/b/c": _OK}, ["'a/b/c': slug must be"], id="bad-slug"),
        pytest.param({"a/..": _OK}, ["'a/..': slug must be"], id="dot-slug"),
        pytest.param(
            {"21st/copy-bench": _OK},
            [
                "21st/copy-bench: its derived name had to be cleaned up "
                "(ds_21st_copy_bench)"
            ],
            id="cleaned-name-needs-override",
        ),
        pytest.param(
            {"21st/copy-bench": {**_OK, "function_name": "copy_bench"}},
            [],
            id="cleaned-name-with-override",
        ),
        pytest.param(
            {"harbor/scorer": _OK},
            ["'harbor_scorer' is reserved"],
            id="reserved-derived-name",
        ),
        pytest.param(
            {"foo/bar": {**_OK, "function_name": "task"}},
            ["'task' is reserved"],
            id="reserved-override",
        ),
    ],
)
def test_override_errors(
    overrides: dict[str, dict[str, object]], expected: list[str]
) -> None:
    """Problems that would stop the nightly generator fail validation."""
    errors = "\n".join(override_errors(overrides))
    if not expected:
        assert errors == ""
    for text in expected:
        assert text in errors

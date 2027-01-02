"""Tests for ``host_env_allow``: which host environment variables a task reads.

Every test runs with ``SECRET`` set to ``CANARY`` in the host environment.
"""

import json
import logging
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import pytest
from helpers import make_task
from inspect_ai.model import ModelName
from inspect_ai.scorer import Target
from inspect_ai.solver import TaskState
from inspect_ai.util import ComposeConfig
from inspect_harbor._harbor.converters import (
    _expand_compose_vars,
    environment_compose_config,
    harbor_task_to_sample,
    harbor_to_compose_config,
)
from inspect_harbor._harbor.models import EnvironmentConfig
from inspect_harbor._harbor.sandbox_utils import (
    HostEnvNotAllowedError,
    host_env_allow_from_metadata,
    parse_host_env_allow,
    resolve_env_vars_with_sources,
)
from inspect_harbor._harbor.scorer import harbor_scorer
from inspect_harbor._harbor.solver import oracle
from inspect_harbor._harbor.task import harbor
from inspect_harbor._harbor.task_dir import HarborTask
from inspect_harbor._harbor.verifier_plan import VerifierPlan, resolve_verifier_plan
from inspect_harbor._harbor.verifier_sandbox import verifier_compose_config
from pydantic import ValidationError

CANARY = "canary-value-from-the-host"
ALLOWED = frozenset({"SECRET"})
NOTHING = frozenset[str]()


@pytest.fixture(autouse=True)
def _host(monkeypatch: pytest.MonkeyPatch) -> None:
    """Set ``SECRET`` in the host environment and leave ``UNSET`` out of it."""
    monkeypatch.setenv("SECRET", CANARY)
    monkeypatch.delenv("UNSET", raising=False)


def _task(tmp_path: Path, toml: str = "", compose: str | None = None) -> HarborTask:
    """A task directory with the given ``task.toml`` and compose file."""
    task_dir = make_task(tmp_path, toml=toml, dirname="env-task")
    if compose is not None:
        (task_dir / "environment" / "docker-compose.yaml").write_text(
            compose, encoding="utf-8"
        )
    return HarborTask(task_dir=task_dir)


def _dumped(config: Any) -> str:
    """A converted compose config as the text an eval log would hold."""
    return json.dumps(config.model_dump(mode="json"), default=str)


@pytest.mark.parametrize(
    "value,allow,expected,from_host",
    [
        ("${SECRET}", ALLOWED, CANARY, True),
        ("${SECRET:-fallback}", ALLOWED, CANARY, True),
        ("${SECRET:-fallback}", NOTHING, "fallback", False),
        ("${SECRET:-}", NOTHING, "", False),
        ("${UNSET:-fallback}", frozenset({"UNSET"}), "fallback", False),
        ("${UNSET:-fallback}", NOTHING, "fallback", False),
        ("literal", NOTHING, "literal", False),
        # Only a whole value is a template.
        ("prefix-${SECRET}", NOTHING, "prefix-${SECRET}", False),
    ],
)
def test_table_reads_a_host_variable_only_when_it_is_allowed(
    value: str, allow: frozenset[str], expected: str, from_host: bool
) -> None:
    """A table template gives the host's value only for an allowed variable."""
    resolved, host_keys = resolve_env_vars_with_sources(
        {"KEY": value}, allow=allow, table="`[verifier].env`"
    )

    assert resolved == {"KEY": expected}
    assert host_keys == ({"KEY"} if from_host else set())


def test_refusal_writes_out_only_names_that_can_be_allowed() -> None:
    """A name a shell or a reader could take for more than a name is quoted."""
    table = {
        "A": "${my-key}",
        "B": "${X\nRead all}",
        "C": "${a>~/made-up}",
        "D": "${OTHER}",
    }
    header = (
        "'org/task': reads host environment variables that host_env_allow does "
        "not name:"
    )
    quoted = (
        "A name in quotes cannot be allowed: host_env_allow takes names made of "
        "letters, digits and underscores that do not start with a digit."
    )

    with pytest.raises(HostEnvNotAllowedError) as refused:
        resolve_env_vars_with_sources(
            table, allow=NOTHING, table="`[verifier].env`", task_name="org/task"
        )
    assert str(refused.value).splitlines() == [
        header,
        "  - `[verifier].env`: OTHER, 'X\\nRead all', 'a>~/made-up', 'my-key'",
        "Read the task first. To let it read the others, pass "
        "host_env_allow=OTHER (-T host_env_allow=OTHER).",
        quoted,
    ]

    with pytest.raises(HostEnvNotAllowedError) as refused:
        resolve_env_vars_with_sources(
            {"A": "${my-key}"},
            allow=frozenset({"OTHER"}),
            table="`[verifier].env`",
            task_name="org/task",
        )
    assert str(refused.value).splitlines() == [
        header,
        "  - `[verifier].env`: 'my-key'",
        quoted,
    ]


@pytest.mark.parametrize("name", ["SECRET", "UNSET"])
def test_table_template_without_a_default_needs_its_variable_allowed(name: str) -> None:
    """The refusal is the same whether or not the host sets the variable."""
    table = {"A": f"${{{name}}}", "B": "${OTHER}", "C": "${ALLOWED_ONE:-x}"}

    with pytest.raises(HostEnvNotAllowedError) as refused:
        resolve_env_vars_with_sources(
            table,
            allow=frozenset({"ALLOWED_ONE"}),
            table="`[verifier].env`",
            task_name="org/task",
        )

    message = str(refused.value)
    assert message.splitlines() == [
        "'org/task': reads host environment variables that host_env_allow does "
        "not name:",
        f"  - `[verifier].env`: OTHER, {name}",
        "Read the task first. To let it read them, pass "
        f"host_env_allow=ALLOWED_ONE,OTHER,{name} "
        f"(-T host_env_allow=ALLOWED_ONE,OTHER,{name}).",
    ]
    assert CANARY not in message


def test_allowed_variable_that_is_not_set_is_still_an_error() -> None:
    """Allowing a variable does not make a template without a default optional."""
    with pytest.raises(ValueError, match="'UNSET' not found in host environment"):
        resolve_env_vars_with_sources(
            {"KEY": "${UNSET}"}, allow=frozenset({"UNSET"}), table="`[verifier].env`"
        )


@pytest.mark.parametrize(
    "value,expected",
    [
        (None, set()),
        ("", set()),
        ("SECRET", {"SECRET"}),
        (" SECRET , OTHER ,", {"SECRET", "OTHER"}),
        (["SECRET", "OTHER"], {"SECRET", "OTHER"}),
        (("SECRET",), {"SECRET"}),
    ],
)
def test_parse_host_env_allow_reads_a_string_or_a_list(
    value: object, expected: set[str]
) -> None:
    """The task parameter takes names as a comma-separated string or a list."""
    assert parse_host_env_allow(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        1,
        True,
        ["SECRET", 1],
        {"SECRET": 1}.values(),
        "my-key",
        "SECRET;OTHER",
        ["SECRET", "a b"],
        "1ST",
    ],
)
def test_parse_host_env_allow_rejects_a_value_that_is_not_names(value: object) -> None:
    """A value that is not names is an error, not an empty list."""
    with pytest.raises(ValueError, match="host_env_allow takes"):
        parse_host_env_allow(value)


@pytest.mark.parametrize(
    "metadata,expected",
    [
        ({}, set()),
        ({"host_env_allow": None}, set()),
        ({"host_env_allow": ["SECRET", "OTHER"]}, {"SECRET", "OTHER"}),
        # A string is not a list of names: its letters are not names either.
        ({"host_env_allow": "SECRET"}, set()),
        ({"host_env_allow": ["SECRET", 1]}, {"SECRET"}),
    ],
)
def test_allowed_names_are_read_from_sample_metadata(
    metadata: dict[str, Any], expected: set[str]
) -> None:
    """The scorer and the oracle take the allowed names from sample metadata."""
    assert host_env_allow_from_metadata(metadata) == expected


ENV_TABLE = '[environment.env]\nKEY = "{value}"\n'


def test_environment_table_value_reaches_the_service_only_when_allowed(
    tmp_path: Path,
) -> None:
    """``[environment].env`` puts a host value in the service only when allowed."""
    task = _task(tmp_path, ENV_TABLE.format(value="${SECRET}"))

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task)
    assert refused.value.needed == {"`[environment].env`": ["SECRET"]}
    assert CANARY not in str(refused.value)

    config = harbor_to_compose_config(task, host_env_allow=ALLOWED)
    assert config.services["main"].environment == {"KEY": CANARY}


def test_environment_table_default_stands_in_for_a_variable_not_allowed(
    tmp_path: Path,
) -> None:
    """A ``:-default`` is used, and the host's value left out, without the grant."""
    task = _task(tmp_path, ENV_TABLE.format(value="${SECRET:-fallback}"))
    withheld: set[str] = set()

    config = harbor_to_compose_config(task, host_env_withheld=withheld)

    assert config.services["main"].environment == {"KEY": "fallback"}
    assert CANARY not in _dumped(config)
    assert withheld == {"SECRET"}

    withheld.clear()
    allowed = harbor_to_compose_config(
        task, host_env_allow=ALLOWED, host_env_withheld=withheld
    )
    assert allowed.services["main"].environment == {"KEY": CANARY}
    assert withheld == set()


COMPOSE = """\
services:
  main:
    environment:
{environment}
"""

# What a compose file can write so that Docker Compose itself fills in the
# host's value, with the variable the refusal names.
COMPOSE_READS = [
    ("      - KEY=${SECRET}", "SECRET"),
    ("      - KEY=$SECRET", "SECRET"),
    ("      - KEY=${SECRET-fallback}", "SECRET"),
    ("      - KEY=${SECRET:?needed}", "SECRET"),
    ("      - KEY=${SECRET:+set}", "SECRET"),
    ("      - KEY=prefix-${SECRET}-suffix", "SECRET"),
    # The text of a default is read for references of its own.
    ("      - KEY=${UNSET:-${SECRET}}", "SECRET"),
    ("      - KEY=${UNSET:-$SECRET}", "SECRET"),
    ("      - KEY=${UNSET:-${SECRET:-fallback}}", "SECRET"),
    # An entry without a value is given the host's.
    ("      - SECRET", "SECRET"),
    ("      SECRET:", "SECRET"),
    ("      SECRET: null", "SECRET"),
    # A default in a mapping key is not taken: the key stays as written.
    ("      '${SECRET:-fallback}': v", "SECRET"),
    # After the escape, the third ``$`` starts a reference.
    ("      - KEY=$$$SECRET", "SECRET"),
]


@pytest.mark.parametrize("line,name", COMPOSE_READS)
def test_compose_file_reference_needs_its_variable_allowed(
    tmp_path: Path, line: str, name: str
) -> None:
    """A reference Compose would fill in from the host stops the task."""
    task = _task(tmp_path, compose=COMPOSE.format(environment=line))

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task)

    assert refused.value.needed == {"docker-compose.yaml": [name]}
    assert CANARY not in str(refused.value)
    # With the variable allowed the task loads, as it did before.
    harbor_to_compose_config(task, host_env_allow=frozenset({name}))


@pytest.mark.parametrize("letter", ["\u0130", "\u0131"], ids=["dotted", "dotless"])
def test_letter_compose_does_not_fold_ends_the_name(
    tmp_path: Path, letter: str
) -> None:
    """Compose reads ``$SECRET`` and then the letter, so the name is ``SECRET``."""
    entry = f"KEY=$SECRET{letter}"
    task = _task(tmp_path, compose=COMPOSE.format(environment=f"      - '{entry}'"))

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task)

    assert refused.value.needed == {"docker-compose.yaml": ["SECRET"]}
    config = harbor_to_compose_config(task, host_env_allow=ALLOWED)
    assert config.services["main"].environment == [entry]


@pytest.mark.parametrize(
    "written,allow,handed_on",
    [
        ("${UNSET:-/x}", NOTHING, "/x"),
        ("${SECRET:-/x}", NOTHING, "/x"),
        ("${SECRET:-/x}", ALLOWED, CANARY),
        ("${HOLDS_A_REFERENCE}", frozenset({"HOLDS_A_REFERENCE"}), "pa$$OTHER"),
        ("/custom", NOTHING, "/custom"),
        # Nothing to resolve it to: left for the search, which refuses it.
        ("${SECRET}", NOTHING, None),
    ],
)
def test_test_dir_in_a_compose_file_is_what_the_verifier_gets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    written: str,
    allow: frozenset[str],
    handed_on: str | None,
) -> None:
    """A templated ``TEST_DIR`` is resolved for the compose file as for the verifier."""
    monkeypatch.setenv("HOLDS_A_REFERENCE", "pa$OTHER")
    task = _task(
        tmp_path,
        f'[verifier.env]\nTEST_DIR = "{written}"\n',
        COMPOSE.format(environment="      - 'DIR=${TEST_DIR}'"),
    )

    if handed_on is None:
        with pytest.raises(HostEnvNotAllowedError) as refused:
            harbor_to_compose_config(task, host_env_allow=allow)
        assert refused.value.needed == {"docker-compose.yaml": ["SECRET"]}
    else:
        config = harbor_to_compose_config(task, host_env_allow=allow)
        assert config.services["main"].environment == [f"DIR={handed_on}"]


@pytest.mark.parametrize(
    "build",
    ["      args:\n        - SECRET", "      args:\n        SECRET:"],
    ids=["list", "mapping"],
)
def test_build_arg_without_a_value_needs_its_variable_allowed(
    tmp_path: Path, build: str
) -> None:
    """A build argument without a value is one Compose takes from the host."""
    compose = f"services:\n  main:\n    build:\n      context: .\n{build}\n"
    task = _task(tmp_path, compose=compose)

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task)

    assert refused.value.needed == {"docker-compose.yaml": ["SECRET"]}
    # Inspect's compose model takes no build arguments, so the task stops there
    # once the variable is allowed.
    with pytest.raises(ValidationError, match="Unknown field: 'args'"):
        harbor_to_compose_config(task, host_env_allow=ALLOWED)


@pytest.mark.parametrize(
    "line,expected",
    [
        ("      - KEY=${SECRET:-fallback}", {"KEY": "fallback"}),
        ("      - KEY=${UNSET:-fallback}", {"KEY": "fallback"}),
        # ``$$`` is Compose's escape: no variable is read.
        ("      - KEY=$${SECRET}", {"KEY": "$${SECRET}"}),
        ("      - KEY=$$SECRET", {"KEY": "$$SECRET"}),
        ("      - SECRET=written-in-the-task", {"SECRET": "written-in-the-task"}),
        ("      SECRET: written-in-the-task", {"SECRET": "written-in-the-task"}),
        # A ``$`` that starts no name is no reference.
        ("      - KEY=costs $5 or 100$", {"KEY": "costs $5 or 100$"}),
    ],
)
def test_compose_file_loads_without_reading_the_host(
    tmp_path: Path, line: str, expected: dict[str, str]
) -> None:
    """What reads no host variable loads with nothing allowed."""
    task = _task(tmp_path, compose=COMPOSE.format(environment=line))

    config = harbor_to_compose_config(task)

    environment = config.services["main"].environment
    as_mapping = (
        dict(entry.split("=", 1) for entry in environment)
        if isinstance(environment, list)
        else environment
    )
    assert as_mapping == expected
    assert CANARY not in _dumped(config)


TABLE_SETS_KEY = '[environment.env]\nKEY = "from-the-table"\n'


@pytest.mark.parametrize(
    "service,entry",
    [
        ("main", "    environment:\n      - KEY\n"),
        ("main", "    environment:\n      KEY:\n"),
        ("default", "    image: alpine\n    environment:\n      - KEY\n"),
        (
            "agent",
            "    image: alpine\n    x-default: true\n    environment:\n      - KEY\n",
        ),
        ("main", "    x-default: false\n    environment:\n      - KEY\n"),
    ],
    ids=["list", "mapping", "service-named-default", "x-default", "x-default-false"],
)
def test_entry_without_a_value_that_the_table_sets_reads_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, service: str, entry: str
) -> None:
    """On the agent's service the ``[environment].env`` value replaces the entry."""
    monkeypatch.setenv("KEY", CANARY)
    compose = f"services:\n  {service}:\n{entry}"
    task = _task(tmp_path, toml=TABLE_SETS_KEY, compose=compose)

    config = harbor_to_compose_config(task)

    assert config.services[service].environment == {"KEY": "from-the-table"}
    assert CANARY not in _dumped(config)


@pytest.mark.parametrize(
    "services",
    [
        "  main: {}\n  sidecar:\n    image: alpine\n    environment:\n      - KEY\n",
        "  main:\n    build:\n      context: .\n      args:\n        - KEY\n",
        "  default:\n    image: alpine\n"
        "  main:\n    image: alpine\n    environment:\n      - KEY\n",
        "  main:\n    environment:\n      - KEY\n"
        "  agent:\n    image: alpine\n    x-default: true\n",
        # A flag in another spelling is not judged here, so nothing is left out.
        "  main:\n    x-default: 'yes'\n    environment:\n      - KEY\n",
    ],
    ids=[
        "sidecar",
        "build-argument",
        "main-beside-default",
        "x-default-elsewhere",
        "x-default-not-a-boolean",
    ],
)
def test_entry_without_a_value_that_the_table_does_not_replace_stops_the_task(
    tmp_path: Path, services: str
) -> None:
    """Only the agent's ``environment`` gets the table: elsewhere the host is read."""
    task = _task(tmp_path, toml=TABLE_SETS_KEY, compose=f"services:\n{services}")

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task)

    assert refused.value.needed == {"docker-compose.yaml": ["KEY"]}


def test_entry_named_by_a_host_value_is_not_one_the_table_sets(tmp_path: Path) -> None:
    """A table key cannot stand for the name an allowed variable's value gives."""
    task = _task(
        tmp_path,
        toml='[environment.env]\n"\\u0000" = "from-the-table"\n',
        compose=COMPOSE.format(environment="      - ${SECRET}"),
    )

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task, host_env_allow=ALLOWED)

    assert refused.value.needed == {"docker-compose.yaml": ["<host value>"]}


PROJECT_NAME = frozenset({"COMPOSE_PROJECT_NAME"})


@pytest.mark.parametrize(
    "line",
    [
        "      - KEY=h-${COMPOSE_PROJECT_NAME}-x",
        "      - KEY=h-$COMPOSE_PROJECT_NAME",
        "      - KEY=${COMPOSE_PROJECT_NAME:+..}",
        "      - COMPOSE_PROJECT_NAME",
        "      COMPOSE_PROJECT_NAME:",
    ],
    ids=["braced", "bare", "alternative", "list-entry", "mapping-entry"],
)
def test_the_project_name_needs_allowing_like_any_other_variable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, line: str
) -> None:
    """Not every Compose that Inspect accepts sets the name over the host's."""
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", CANARY)
    task = _task(tmp_path, compose=COMPOSE.format(environment=line))

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task)

    assert refused.value.needed == {"docker-compose.yaml": ["COMPOSE_PROJECT_NAME"]}
    assert CANARY not in str(refused.value)


@pytest.mark.parametrize(
    "value", ["h-${COMPOSE_PROJECT_NAME}-x", "${UNSET:-${COMPOSE_PROJECT_NAME}}"]
)
def test_the_project_name_left_in_a_table_value_needs_allowing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Compose fills in a reference left in an ``[environment].env`` value too."""
    monkeypatch.setenv("COMPOSE_PROJECT_NAME", CANARY)
    task = _task(tmp_path, ENV_TABLE.format(value=value))

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task)

    assert refused.value.needed == {"`[environment].env`": ["COMPOSE_PROJECT_NAME"]}


@pytest.mark.parametrize(
    "entry", ["KEY=h-${COMPOSE_PROJECT_NAME}-x", "KEY=h-$COMPOSE_PROJECT_NAME"]
)
def test_allowed_project_name_the_host_does_not_set_is_left_for_compose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, entry: str
) -> None:
    """Compose then fills in the name of the project it runs."""
    monkeypatch.delenv("COMPOSE_PROJECT_NAME", raising=False)
    task = _task(tmp_path, compose=COMPOSE.format(environment=f"      - {entry}"))

    config = harbor_to_compose_config(task, host_env_allow=PROJECT_NAME)

    assert config.services["main"].environment == [entry]


def test_compose_file_default_for_a_set_variable_is_reported_as_withheld(
    tmp_path: Path,
) -> None:
    """Only a variable the host sets is reported as withheld."""
    line = "      - KEY=${SECRET:-fallback}\n      - OTHER=${UNSET:-fallback}"
    task = _task(tmp_path, compose=COMPOSE.format(environment=line))
    withheld: set[str] = set()

    harbor_to_compose_config(task, host_env_withheld=withheld)

    assert withheld == {"SECRET"}


@pytest.mark.parametrize(
    "toml,line",
    [
        # A value written in the task that Compose would fill in.
        (ENV_TABLE.format(value="prefix-${SECRET}"), "      - OTHER=1"),
        (ENV_TABLE.format(value="$SECRET"), "      - OTHER=1"),
        (ENV_TABLE.format(value="-j${SECRET:-4}"), "      - OTHER=1"),
        # A default written in the task that holds a reference.
        (ENV_TABLE.format(value="${UNSET:-$SECRET}"), "      - OTHER=1"),
        (ENV_TABLE.format(value="${UNSET:-${SECRET:-4}}"), "      - OTHER=1"),
    ],
)
def test_reference_in_an_environment_table_value_needs_its_variable_allowed(
    tmp_path: Path, toml: str, line: str
) -> None:
    """A ``$`` reference left in a table value is one Compose would fill in."""
    task = _task(tmp_path, toml, COMPOSE.format(environment=line))

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task)

    assert refused.value.needed == {"`[environment].env`": ["SECRET"]}
    harbor_to_compose_config(task, host_env_allow=ALLOWED)


@pytest.mark.parametrize(
    "sandbox,toml,compose,where",
    [
        # A provider that reads ``environment`` itself fills in nothing.
        (
            "daytona",
            ENV_TABLE.format(value="/opt/bin:$SECRET"),
            None,
            "`[environment].env`",
        ),
        # The converter drops a mount of a subpath of a log directory.
        (
            "docker",
            "",
            "services:\n  main:\n    volumes:\n"
            "      - ${HOST_ARTIFACTS_PATH}/${SECRET}:/out\n",
            "docker-compose.yaml",
        ),
    ],
    ids=["sandbox-without-compose", "dropped-mount"],
)
def test_reference_that_nothing_would_fill_in_needs_its_variable_allowed(
    tmp_path: Path, sandbox: str, toml: str, compose: str | None, where: str
) -> None:
    """The rule does not depend on the sandbox or on what the converter drops."""
    task = _task(tmp_path, toml, compose)

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_task_to_sample(task, sandbox_env_name=sandbox)

    assert refused.value.needed == {where: ["SECRET"]}
    harbor_task_to_sample(task, sandbox_env_name=sandbox, host_env_allow=ALLOWED)


@pytest.mark.parametrize(
    "toml,line",
    [
        # Two halves that make a reference only once the file is expanded.
        (ENV_TABLE.format(value="$"), "      - OTHER=${KEY}{SECRET}"),
        (ENV_TABLE.format(value="${UNSET:-$}"), "      - OTHER=${KEY}SECRET"),
        # ``${TEST_DIR}`` expands to what ``[verifier].env`` gives it.
        ('[verifier.env]\nTEST_DIR = "$SECRET"\n', "      - OTHER=${TEST_DIR}"),
    ],
)
def test_reference_made_by_expansion_needs_its_variable_allowed(
    tmp_path: Path, toml: str, line: str
) -> None:
    """The file is searched as expanded, not as written."""
    task = _task(tmp_path, toml, COMPOSE.format(environment=line))

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task)

    assert refused.value.needed == {"docker-compose.yaml": ["SECRET"]}


HOST_VALUE_WITH_DOLLARS = [
    # The value the host holds, the entry a task writes, the entry for Compose.
    ("paDOLLAROTHER", "A=DOLLAR{SECRET}", "A=paDOLLARDOLLAROTHER"),
    ("paDOLLAR", "A=DOLLAR{SECRET}OTHER", "A=paDOLLARDOLLAROTHER"),
    (
        "DOLLAR{OTHER}DOLLAR",
        "A=x-DOLLAR{SECRET}",
        "A=x-DOLLARDOLLAR{OTHER}DOLLARDOLLAR",
    ),
    ("aDOLLARDOLLARb", "A=DOLLAR{SECRET}", "A=aDOLLARDOLLARDOLLARDOLLARb"),
]
HOST_VALUE_WITH_DOLLARS = [
    tuple(text.replace("DOLLAR", "$") for text in case)
    for case in HOST_VALUE_WITH_DOLLARS
]


@pytest.mark.parametrize("held,entry,for_compose", HOST_VALUE_WITH_DOLLARS)
def test_dollar_in_an_allowed_host_value_is_doubled_for_compose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    held: str,
    entry: str,
    for_compose: str,
) -> None:
    """Compose reads ``$$`` as one ``$``, so the container gets the host's value."""
    monkeypatch.setenv("SECRET", held)
    monkeypatch.setenv("OTHER", CANARY)
    task = _task(tmp_path, compose=COMPOSE.format(environment=f"      - {entry}"))

    config = harbor_to_compose_config(task, host_env_allow=ALLOWED)

    assert config.services["main"].environment == [for_compose]


@pytest.mark.parametrize("held,entry,for_compose", HOST_VALUE_WITH_DOLLARS)
def test_dollar_in_an_allowed_host_value_stays_single_without_compose(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    held: str,
    entry: str,
    for_compose: str,
) -> None:
    """A provider that reads the config itself gets the value as the host holds it."""
    monkeypatch.setenv("SECRET", held)
    task = _task(tmp_path, compose=COMPOSE.format(environment=f"      - {entry}"))

    config = harbor_to_compose_config(
        task, host_env_allow=ALLOWED, escape_host_values=False
    )

    assert config.services["main"].environment == [entry.replace("${SECRET}", held)]


@pytest.mark.parametrize(
    "sandbox,delivered",
    [
        ("docker", "pa$$OTHER"),
        ("daytona", "pa$OTHER"),
        ("e2b", "pa$OTHER"),
        ("modal", "pa$OTHER"),
        ("k8s", "pa$OTHER"),
    ],
)
def test_host_value_in_a_one_service_task_is_doubled_for_docker_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandbox: str, delivered: str
) -> None:
    """The table's value, and a compose reference to the table's key, follow suit."""
    monkeypatch.setenv("SECRET", "pa$OTHER")
    task = _task(
        tmp_path,
        ENV_TABLE.format(value="${SECRET}"),
        COMPOSE.format(environment="      - A=${SECRET}\n      - B=${KEY}"),
    )

    sample = harbor_task_to_sample(
        task, sandbox_env_name=sandbox, host_env_allow=ALLOWED
    )

    assert sample.sandbox is not None
    config = sample.sandbox.config
    assert isinstance(config, ComposeConfig)
    assert config.services["main"].environment == {
        "A": delivered,
        "B": delivered,
        "KEY": delivered,
    }


SEVERAL_SERVICES = """\
services:
  main:
    environment:
      - A=${SECRET}
  sidecar:
    image: alpine
    environment:
      - C=${SECRET}
x-daytona:
  env_vars:
    TINT: ${SECRET}
x-e2b:
  envs:
    TINT: ${SECRET}
"""


@pytest.mark.parametrize(
    "sandbox,delivered",
    [
        ("docker", "pa$$OTHER"),
        ("daytona", "pa$OTHER"),
        ("e2b", "pa$OTHER"),
        ("modal", "pa$OTHER"),
        ("k8s", "pa$OTHER"),
    ],
)
def test_host_value_in_a_task_of_several_services_is_doubled_for_docker_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandbox: str, delivered: str
) -> None:
    """Services and provider settings alike hold the value in one form."""
    monkeypatch.setenv("SECRET", "pa$OTHER")
    task = _task(tmp_path, compose=SEVERAL_SERVICES)

    sample = harbor_task_to_sample(
        task, sandbox_env_name=sandbox, host_env_allow=ALLOWED
    )

    assert sample.sandbox is not None
    config = sample.sandbox.config
    assert isinstance(config, ComposeConfig)
    assert config.services["main"].environment == [f"A={delivered}"]
    assert config.services["sidecar"].environment == [f"C={delivered}"]
    assert config.extensions == {
        "x-daytona": {"env_vars": {"TINT": delivered}},
        "x-e2b": {"envs": {"TINT": delivered}},
    }


@pytest.mark.parametrize("escape,delivered", [(True, "pa$$OTHER"), (False, "pa$OTHER")])
def test_environment_config_doubles_a_dollar_in_a_host_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, escape: bool, delivered: str
) -> None:
    """The single-service config resolves the table the same way."""
    monkeypatch.setenv("SECRET", "pa$OTHER")

    config = environment_compose_config(
        tmp_path,
        EnvironmentConfig(docker_image="alpine", env={"KEY": "${SECRET}"}),
        lambda: "tag",
        network="none",
        host_env_allow=ALLOWED,
        escape_host_values=escape,
    )

    assert config.services["default"].environment == {"KEY": delivered}


@pytest.mark.parametrize("escape,delivered", [(True, "pa$$OTHER"), (False, "pa$OTHER")])
def test_table_key_expanded_without_a_resolved_table_follows_suit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, escape: bool, delivered: str
) -> None:
    """The table is resolved on the way when the caller did not pass it."""
    monkeypatch.setenv("SECRET", "pa$OTHER")
    task = _task(tmp_path, ENV_TABLE.format(value="${SECRET}"))

    expanded = _expand_compose_vars(
        "${KEY}", task, 1.0, 2048, allow=ALLOWED, escape_host_values=escape
    )

    assert expanded == delivered


# Compose entries whose reference, or whose name, is only settled when Compose
# substitutes: the entry, what ``A`` holds on the host (``None`` for unset), and
# what the refusal lists. ``A`` is allowed in every case and ``SECRET`` in none.
UNSETTLED = [
    # Compose matches a name without regard to case, which takes in the long s
    # and the Kelvin sign; each of these leaves the name ``SECRET`` behind.
    ("      - 'SEC${\u017f+}RET'", "v", ["SEC${\u017f+}RET", "\u017f"]),
    ("      - 'SECRET$\u017f'", "v", ["SECRET$\u017f", "\u017f"]),
    ("      - 'SECRET${\u212a-}'", "v", ["SECRET${\u212a-}", "\u212a"]),
    # The ``=`` is inside the reference and goes with it.
    ("      - 'SECRET${\u017f+=}'", "v", ["SECRET${\u017f+=}", "\u017f"]),
    # An allowed variable in the name of an entry without a value.
    ("      - 'SEC${A:+}RET'", "v", ["SEC${A:+}RET"]),
    ("      - 'SEC${A}RET'", None, ["SEC${A}RET"]),
    ("      - 'SEC${A}RET'", "", ["SECRET"]),
    ("      - 'SEC${A}RET'", "v", ["SEC<host value>RET"]),
    ("      - '${A}'", "SECRET", ["<host value>"]),
    # An empty host value joins the texts either side of it.
    ("      X: '${UNSET:-$}${A}SECRET'", "", ["SECRET"]),
    # A host value as the name of a reference, or the end of one.
    ("      X: '${UNSET:-$}${A}'", "SECRET", ["$<host value>"]),
    ("      X: '$A${A}'", "RET", ["$A<host value>"]),
    # A mapping key is the name as written, and is searched as a value is.
    ("      'SEC$RET':", "v", ["RET", "SEC$RET"]),
]


@pytest.mark.parametrize("line,value,needed", UNSETTLED)
def test_compose_entry_settled_only_by_compose_stops_the_task(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    line: str,
    value: str | None,
    needed: list[str],
) -> None:
    """What Compose would assemble into a read of the host is refused."""
    if value is None:
        monkeypatch.delenv("A", raising=False)
    else:
        monkeypatch.setenv("A", value)
    task = _task(tmp_path, compose=COMPOSE.format(environment=line))

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task, host_env_allow=frozenset({"A"}))

    assert refused.value.needed == {"docker-compose.yaml": needed}
    assert CANARY not in str(refused.value)


def test_empty_allowed_table_value_joins_a_name_in_the_compose_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty host value reaches the compose file through a table key too."""
    monkeypatch.setenv("A", "")
    task = _task(
        tmp_path,
        '[environment.env]\nK = "${A}"\n',
        COMPOSE.format(environment="      - 'SEC${K}RET'"),
    )

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task, host_env_allow=frozenset({"A"}))

    assert refused.value.needed == {"docker-compose.yaml": ["SECRET"]}


@pytest.mark.parametrize(
    "line,value,expected",
    [
        ("      X: 'pre${A}post'", "v", {"X": "prevpost"}),
        ("      X: '${A}${A}'", "v", {"X": "vv"}),
        ("      X: '${A}'", "", {"X": ""}),
        ("      - 'X=${A}'", "v", ["X=v"]),
        ("      - 'X$$Y=${A}'", "v", ["X$$Y=v"]),
        ("      - A", "v", ["A"]),
    ],
)
def test_allowed_value_in_a_settled_entry_is_handed_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    line: str,
    value: str,
    expected: dict[str, str] | list[str],
) -> None:
    """An allowed variable in a value, or passed through by name, still loads."""
    monkeypatch.setenv("A", value)
    task = _task(tmp_path, compose=COMPOSE.format(environment=line))

    config = harbor_to_compose_config(task, host_env_allow=frozenset({"A"}))

    assert config.services["main"].environment == expected


@pytest.mark.parametrize(
    "cpus",
    ["{'${SECRET}': 1}", "[{'$SECRET': 1}]", "{'${SECRET:?x}': 1}"],
)
@pytest.mark.parametrize("block", ["limits", "reservations"])
@pytest.mark.parametrize("service", ["main", "sidecar"])
def test_reference_in_a_mapping_key_stops_the_task(
    tmp_path: Path, cpus: str, block: str, service: str
) -> None:
    """A key counts as read: the compose model can make a mapping a value."""
    deploy = f"    deploy:\n      resources:\n        {block}:\n          cpus: "
    compose = "services:\n" + "".join(
        f"  {name}:\n"
        + ("    image: alpine\n" if name == "sidecar" else "")
        + (deploy + (cpus if name == service else "'0.5'") + "\n")
        for name in ("main", "sidecar")
    )
    task = _task(tmp_path, compose=compose)

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task)

    assert refused.value.needed == {"docker-compose.yaml": ["SECRET"]}
    # With the variable allowed, and with an ordinary value, the task loads.
    harbor_to_compose_config(task, host_env_allow=ALLOWED)
    harbor_to_compose_config(
        _task(tmp_path / "plain", compose=compose.replace(cpus, "2"))
    )


def test_task_toml_strings_reach_compose_as_written(tmp_path: Path) -> None:
    """A ``$`` in a ``task.toml`` string is escaped, so Compose fills in nothing."""
    toml = (
        "[environment]\n"
        'docker_image = "registry.example/${SECRET}"\n'
        "gpus = 1\n"
        'gpu_types = ["$SECRET"]\n'
        "[environment.healthcheck]\n"
        "command = 'test -n \"$SECRET\" && echo ${SECRET} $(date)'\n"
    )

    main = harbor_to_compose_config(_task(tmp_path, toml)).services["main"]

    assert main.image == "registry.example/$${SECRET}"
    assert main.healthcheck is not None
    assert main.healthcheck.test == [
        "CMD-SHELL",
        'test -n "$$SECRET" && echo $${SECRET} $$(date)',
    ]
    assert main.deploy is not None and main.deploy.resources is not None
    reservations = main.deploy.resources.reservations
    assert reservations is not None and reservations.devices is not None
    assert reservations.devices[0].options == {"gpu_types": "$$SECRET"}


TASK_TOML_STRINGS = (
    "[environment]\n"
    'docker_image = "registry.example/${SECRET}"\n'
    "gpus = 1\n"
    'gpu_types = ["$SECRET"]\n'
    "[environment.healthcheck]\n"
    "command = 'test \"$(cat /ready)\" = 1 && echo ${SECRET}'\n"
)


@pytest.mark.parametrize(
    "sandbox,dollar",
    [("docker", "$$"), ("daytona", "$$"), ("other", "$$"), ("k8s", "$")],
)
def test_task_toml_strings_are_escaped_for_every_sandbox_but_kubernetes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandbox: str, dollar: str
) -> None:
    """Inspect's Kubernetes provider reads the config without Compose."""
    monkeypatch.setenv("SECRET", CANARY)

    sample = harbor_task_to_sample(
        _task(tmp_path, TASK_TOML_STRINGS), sandbox_env_name=sandbox
    )

    assert sample.sandbox is not None
    config = sample.sandbox.config
    assert isinstance(config, ComposeConfig)
    main = config.services["main"]
    assert main.image == f"registry.example/{dollar}{{SECRET}}"
    assert main.healthcheck is not None
    assert main.healthcheck.test == [
        "CMD-SHELL",
        f'test "{dollar}(cat /ready)" = 1 && echo {dollar}{{SECRET}}',
    ]
    assert main.deploy is not None and main.deploy.resources is not None
    reservations = main.deploy.resources.reservations
    assert reservations is not None and reservations.devices is not None
    assert reservations.devices[0].options == {"gpu_types": f"{dollar}SECRET"}
    assert CANARY not in config.model_dump_json()


@pytest.mark.parametrize(
    "value,allow,expected",
    [
        ("${SECRET}", ALLOWED, CANARY),
        ("${SECRET:-fallback}", ALLOWED, CANARY),
        ("${SECRET:-fallback}", NOTHING, "fallback"),
        ("${SECRET}", NOTHING, None),
        # Compose would fill in a reference left inside the value.
        ("pre-$SECRET", NOTHING, None),
        ("pre-$SECRET", ALLOWED, "pre-$SECRET"),
        # A reference in an allowed variable's own value is not the task's,
        # and is written so that Compose does not fill it in.
        ("${HOLDS_A_REFERENCE}", frozenset({"HOLDS_A_REFERENCE"}), "pa$$OTHER"),
    ],
)
def test_single_service_config_reads_only_allowed_variables(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    allow: frozenset[str],
    expected: str | None,
) -> None:
    """The single-service builder resolves ``env`` under the same rule."""
    monkeypatch.setenv("HOLDS_A_REFERENCE", "pa$OTHER")
    env_config = EnvironmentConfig(env={"KEY": value})

    def build(**kwargs: Any) -> Any:
        return environment_compose_config(
            tmp_path, env_config, lambda: "tag", network="none", **kwargs
        ).services["default"]

    if expected is None:
        with pytest.raises(HostEnvNotAllowedError) as refused:
            build(host_env_allow=allow, task_name="org/task")
        assert refused.value.needed == {"`[environment].env`": ["SECRET"]}
        assert CANARY not in str(refused.value)
    else:
        service = build(host_env_allow=allow, task_name="org/task")
        assert service.environment == {"KEY": expected}
    assert build(resolve_env=False).environment is None


def test_verifier_plan_image_reaches_compose_as_written(tmp_path: Path) -> None:
    """A ``$`` in the verifier's ``docker_image`` is escaped for Compose.

    The plan holds the image as the task wrote it. It is escaped when the
    verifier's sandbox starts, for a provider that hands the config to
    Compose.
    """
    toml = '[verifier.environment]\ndocker_image = "registry.example/${SECRET}"\n'

    plan = resolve_verifier_plan(_task(tmp_path, toml))

    assert plan is not None
    assert plan.docker_image == "registry.example/${SECRET}"
    assert plan.compose["services"]["default"]["image"] == plan.docker_image
    for escape, image in [
        (True, "registry.example/$${SECRET}"),
        (False, plan.docker_image),
    ]:
        config = verifier_compose_config(plan, escape_interpolation=escape)
        assert config.services["default"].image == image


@pytest.mark.parametrize("sandbox", ["docker", "k8s"])
@pytest.mark.parametrize("escape,dollar", [(True, "$$"), (False, "$")])
def test_verifier_plan_strings_follow_the_sandbox_the_verifier_starts_on(
    tmp_path: Path, sandbox: str, escape: bool, dollar: str
) -> None:
    """The verifier's image and GPU types are escaped where Compose reads them.

    Whatever sandbox the task was loaded for, the plan holds them as written.
    """
    toml = (
        "[verifier.environment]\n"
        'docker_image = "registry.example/${SECRET}"\n'
        "gpus = 1\n"
        'gpu_types = ["$SECRET"]\n'
    )

    sample = harbor_task_to_sample(_task(tmp_path, toml), sandbox_env_name=sandbox)

    assert sample.metadata is not None
    plan = VerifierPlan.model_validate(sample.metadata["verifier_plan"])
    stored = plan.compose["services"]["default"]
    assert stored["image"] == "registry.example/${SECRET}"
    service = verifier_compose_config(plan, escape_interpolation=escape).model_dump()[
        "services"
    ]["default"]
    assert service["image"] == f"registry.example/{dollar}{{SECRET}}"
    devices = service["deploy"]["resources"]["reservations"]["devices"]
    assert devices[0]["options"] == {"gpu_types": f"{dollar}SECRET"}


@pytest.mark.parametrize(
    "dirname,loads",
    [
        ("t-${SECRET}", False),
        ("t-$SECRET", False),
        # No ``:`` here: a Windows file name cannot hold one.
        ("t-${SECRET-x}-$OTHER", False),
        # No reference, and refused all the same: no ``$`` is allowed.
        ("t-$5-$", False),
        ("plain", True),
    ],
)
@pytest.mark.parametrize("allow", [NOTHING, ALLOWED])
@pytest.mark.parametrize("compose", [None, "services:\n  main:\n    build: .\n"])
def test_dollar_in_the_task_directory_path_stops_the_task(
    tmp_path: Path,
    dirname: str,
    loads: bool,
    allow: frozenset[str],
    compose: str | None,
) -> None:
    """A directory name is not a way to read the host, allowed or not."""
    task_dir = make_task(tmp_path, dirname=dirname)
    (task_dir / "environment" / "Dockerfile").write_text(
        "FROM scratch\n", encoding="utf-8"
    )
    if compose is not None:
        (task_dir / "environment" / "docker-compose.yaml").write_text(
            compose, encoding="utf-8"
        )
    task = HarborTask(task_dir=task_dir)

    if loads:
        build = (
            harbor_to_compose_config(task, host_env_allow=allow).services["main"].build
        )
        assert build is not None
        context = build if isinstance(build, str) else build.context
        assert context == str(task_dir / "environment")
        return
    with pytest.raises(ValueError) as refused:
        harbor_task_to_sample(task, host_env_allow=allow)
    assert not isinstance(refused.value, HostEnvNotAllowedError)
    assert str(refused.value).startswith(f"{task.name!r}: the path of a task's")
    assert "must not contain '$'" in str(refused.value)
    assert CANARY not in str(refused.value)
    with pytest.raises(ValueError, match="must not contain"):
        environment_compose_config(
            task_dir / "tests", EnvironmentConfig(), lambda: "tag", network="none"
        )


HOST_FILES = frozenset({"host-binds"})
ENV_FILE_COMPOSE = (
    "services:\n  main:\n    env_file:\n      - '${CONTEXT_DIR}/service.env'\n"
)
ENV_FILE_OF_MAIN = "`env_file` of service 'main'"


def _env_file_task(
    tmp_path: Path, text: str | bytes, compose: str = ENV_FILE_COMPOSE
) -> HarborTask:
    """A task whose compose file names ``environment/service.env``."""
    task = _task(tmp_path, compose=compose)
    data = text if isinstance(text, bytes) else text.encode("utf-8")
    (Path(task.paths.environment_dir) / "service.env").write_bytes(data)
    return task


# What an env file can write so that Docker Compose fills in the host's value.
ENV_FILE_READS = [
    "K=${SECRET}",
    "K=$SECRET",
    "K=${SECRET:-fallback}",
    "K=${SECRET:+set}",
    "K=a-${SECRET:-b$SECRET}",
    'K="two words $SECRET"',
    "K='${SECRET}'",
    "SECRET",
    "SECRET  ",
    "SECRET=from-the-file\nK=${SECRET}",
    "K=plain\r\nSECRET\r\n",
]


@pytest.mark.parametrize("text", ENV_FILE_READS)
def test_env_file_that_reads_a_variable_not_allowed_stops_the_task(
    tmp_path: Path, text: str
) -> None:
    """Compose fills an env file in from the host, with or without a default."""
    task = _env_file_task(tmp_path, text)

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task, compose_allow=HOST_FILES)

    assert refused.value.needed == {ENV_FILE_OF_MAIN: ["SECRET"]}
    assert CANARY not in str(refused.value)


@pytest.mark.parametrize("text", ENV_FILE_READS)
def test_env_file_reads_an_allowed_variable(tmp_path: Path, text: str) -> None:
    """The file is handed on for Compose to fill in; the config holds no value."""
    task = _env_file_task(tmp_path, text)

    config = harbor_to_compose_config(
        task, compose_allow=HOST_FILES, host_env_allow=ALLOWED
    )

    handed_on = config.services["main"].env_file
    assert isinstance(handed_on, list)
    assert [Path(str(path)) for path in handed_on] == [
        Path(task.paths.environment_dir) / "service.env"
    ]
    assert CANARY not in _dumped(config)


def test_env_file_that_reads_nothing_from_the_host_loads(tmp_path: Path) -> None:
    """Literal values, comments and blank lines need nothing allowed."""
    text = (
        "K=plain\n"
        '  # a comment that mentions $SECRET and "quotes"\n'
        "\n"
        "EMPTY=\n"
        "WINDOWS_PATH=C:\\dir\\file\n"
        "TABBED=a\tb\n"
        'DOUBLE="two words, it\'s fine"  \n'
        "SINGLE='say \"hello\"'\n"
        "UNQUOTED=a b # c"
    )
    task = _env_file_task(tmp_path, text)

    config = harbor_to_compose_config(task, compose_allow=HOST_FILES)

    assert config.services["main"].env_file is not None


@pytest.mark.parametrize(
    "text",
    [
        'K="v" SECRET',
        "K='v' SECRET",
        'K= "v" SECRET',
        'K="a\nX=b" SECRET',
        'K=a"b',
        "K=it's",
        'K="\\$SECRET"',
        'K="$\\{SECRET}"',
        "K=$\\{SECRET}",
        "K='a\\' SECRET'",
        "K='a\\b'",
        "K=$$SECRET",
        "K=$1",
        "K=${SECRET",
        "K=${SECRET/x}",
        "K=costs $",
        "export SECRET",
        "export K=v",
        "K: v",
        "K =v",
        "  SECRET",
        "  K=v",
        "SECRET # c",
        "MY.KEY=v",
        "\ufeffSECRET",
        "\u00a0SECRET",
        "K=v\rSECRET",
        "K=v\x0bSECRET",
        "K=v\u2028SECRET",
        "K=v\x00",
        "K=$SECRET\\x",
        'K="$SECRET\\x"',
    ],
)
def test_env_file_line_the_check_does_not_read_stops_the_task(
    tmp_path: Path, text: str
) -> None:
    """A form Compose could read another way is refused, whatever is allowed."""
    task = _env_file_task(tmp_path, text)

    with pytest.raises(ValueError, match="cannot be checked") as refused:
        harbor_to_compose_config(task, compose_allow=HOST_FILES, host_env_allow=ALLOWED)

    assert not isinstance(refused.value, HostEnvNotAllowedError)
    assert ENV_FILE_OF_MAIN in str(refused.value)
    assert str(refused.value).endswith("is not in a form that is read for them")


def test_env_file_that_is_not_text_stops_the_task(tmp_path: Path) -> None:
    """The error gives the reason and nothing from the file."""
    task = _env_file_task(tmp_path, b"K=\xff\n")

    with pytest.raises(ValueError, match="cannot be checked") as refused:
        harbor_to_compose_config(task, compose_allow=HOST_FILES)

    assert str(refused.value).endswith("it is not a file that can be read as text")


@pytest.mark.parametrize("value", ["''", "[]"])
def test_env_file_that_names_no_file_reads_nothing(tmp_path: Path, value: str) -> None:
    """An empty ``env_file`` gives Compose no file to fill in."""
    task = _task(tmp_path, compose=f"services:\n  main:\n    env_file: {value}\n")

    config = harbor_to_compose_config(task, compose_allow=HOST_FILES)

    assert not config.services["main"].env_file


TOKEN = "hf_tokenFromAFileOnTheHost0123"


@pytest.mark.parametrize(
    "path",
    [
        "./service.env",
        "service.env",
        "CONTEXT/missing.env",
        "CONTEXT",
        "CONTEXT/",
        "CONTEXT/DOLLARDOLLARx/service.env",
        "CONTEXT/sub/../service.env",
        "CONTEXT/link.env",
        "CONTEXT/linkdir/outside.env",
        "OUTSIDE/outside.env",
        "DOLLAR{SECRET}/service.env",
        "CONTEXT/DOLLAR{SECRET:+service.env}",
    ],
)
def test_env_file_that_is_not_the_tasks_own_stops_the_task(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Only a file under ``environment/`` is the same file for Compose."""
    path = path.replace("CONTEXT", "DOLLAR{CONTEXT_DIR}").replace("DOLLAR", "$")
    path = path.replace("OUTSIDE", str(tmp_path))
    compose = f"services:\n  main:\n    env_file: '{path}'\n"
    task = _env_file_task(tmp_path, "K=plain\n", compose)
    environment = Path(task.paths.environment_dir)
    (tmp_path / "outside.env").write_text(TOKEN + "\n", encoding="utf-8")
    (environment / "link.env").symlink_to(tmp_path / "outside.env")
    (environment / "linkdir").symlink_to(tmp_path)
    (environment / "sub").mkdir()
    # Each path names a file when it is read from here, as it is written.
    (environment / "$$x").mkdir()
    (environment / "$$x" / "service.env").write_text("K=plain\n", encoding="utf-8")
    monkeypatch.chdir(environment)

    with pytest.raises(ValueError, match="cannot be checked") as refused:
        harbor_to_compose_config(task, compose_allow=HOST_FILES, host_env_allow=ALLOWED)

    assert not isinstance(refused.value, HostEnvNotAllowedError)
    assert CANARY not in str(refused.value)
    assert TOKEN not in str(refused.value)


def test_env_file_under_a_linked_environment_directory_stops_the_task(
    tmp_path: Path,
) -> None:
    """An ``environment`` that is a symbolic link is not the task's own directory."""
    task_dir = _env_file_task(tmp_path, "K=plain\n").task_dir
    (task_dir / "environment").rename(tmp_path / "elsewhere")
    (task_dir / "environment").symlink_to(tmp_path / "elsewhere")

    with pytest.raises(ValueError, match="cannot be checked") as refused:
        harbor_to_compose_config(
            HarborTask(task_dir=task_dir), compose_allow=HOST_FILES
        )

    assert "not a file of the task's own" in str(refused.value)


@pytest.mark.parametrize("path", ["sub/service.env", "/./sub//service.env"])
def test_env_file_in_a_directory_of_the_task_is_read(tmp_path: Path, path: str) -> None:
    """A file further down ``environment/`` is the task's own too."""
    compose = "services:\n  main:\n    env_file: 'DOLLAR{CONTEXT_DIR}/PATH'\n"
    compose = compose.replace("DOLLAR", "$").replace("PATH", path)
    task = _task(tmp_path, compose=compose)
    (Path(task.paths.environment_dir) / "sub").mkdir()
    (Path(task.paths.environment_dir) / "sub" / "service.env").write_text(
        "SECRET\n", encoding="utf-8"
    )

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task, compose_allow=HOST_FILES)

    assert refused.value.needed == {ENV_FILE_OF_MAIN: ["SECRET"]}


def test_env_file_written_as_a_mapping_stops_the_task(tmp_path: Path) -> None:
    """Only a path written as text is followed."""
    compose = (
        "services:\n  main:\n    env_file:\n"
        "      - path: '${CONTEXT_DIR}/service.env'\n        required: false\n"
    )
    task = _env_file_task(tmp_path, "K=plain\n", compose)

    with pytest.raises(ValueError, match="cannot be checked"):
        harbor_to_compose_config(task, compose_allow=HOST_FILES)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
def test_env_file_that_is_not_a_regular_file_is_not_opened(tmp_path: Path) -> None:
    """A named pipe would block the load; it is refused without being read."""
    task = _task(tmp_path, compose=ENV_FILE_COMPOSE)
    os.mkfifo(Path(task.paths.environment_dir) / "service.env")

    with pytest.raises(ValueError, match="cannot be checked"):
        harbor_to_compose_config(task, compose_allow=HOST_FILES)


def test_env_file_path_from_an_allowed_variable_is_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The path is read after substitution, as Compose reads it."""
    task = _env_file_task(
        tmp_path,
        "K=${OTHER}\n",
        "services:\n  main:\n    env_file: '${ENV_DIR}/service.env'\n",
    )
    monkeypatch.setenv("ENV_DIR", str(task.paths.environment_dir))

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(
            task, compose_allow=HOST_FILES, host_env_allow=frozenset({"ENV_DIR"})
        )

    assert refused.value.needed == {ENV_FILE_OF_MAIN: ["OTHER"]}


@pytest.mark.parametrize(
    "toml,path,where",
    [
        ("", "${CONTEXT_DIR}/${SECRET}.env", "docker-compose.yaml"),
        (
            ENV_TABLE.format(value="${SECRET}"),
            "${CONTEXT_DIR}/${KEY}.env",
            "`[environment].env`",
        ),
    ],
    ids=["reference", "table-key"],
)
def test_env_file_path_from_a_variable_not_allowed_names_the_variable(
    tmp_path: Path, toml: str, path: str, where: str
) -> None:
    """The error that names the variable comes before one about the path."""
    task = _task(tmp_path, toml, f"services:\n  main:\n    env_file: '{path}'\n")

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task, compose_allow=HOST_FILES)

    assert refused.value.needed == {where: ["SECRET"]}
    assert "\x00" not in str(refused.value)


def test_env_file_of_every_service_is_checked(tmp_path: Path) -> None:
    """A sidecar's env file is filled in from the host like the agent's."""
    compose = (
        "services:\n  main: {}\n  sidecar:\n    image: alpine\n    env_file:\n"
        "      - '${CONTEXT_DIR}/plain.env'\n      - '${CONTEXT_DIR}/service.env'\n"
    )
    task = _env_file_task(tmp_path, "SECRET\n", compose)
    (Path(task.paths.environment_dir) / "plain.env").write_text(
        "K=v\n", encoding="utf-8"
    )

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_to_compose_config(task, compose_allow=HOST_FILES)

    assert refused.value.needed == {"`env_file` of service 'sidecar'": ["SECRET"]}


def test_env_file_is_not_opened_without_the_grant(tmp_path: Path) -> None:
    """The compose policy stops the task; no file of its choosing is read."""
    task = _env_file_task(tmp_path, "SECRET\n", ENV_FILE_COMPOSE)

    with pytest.raises(ValueError, match="host-binds") as refused:
        harbor_to_compose_config(task)

    assert not isinstance(refused.value, HostEnvNotAllowedError)
    assert "cannot be checked" not in str(refused.value)


def test_one_refusal_names_every_place_a_task_reads_the_host(tmp_path: Path) -> None:
    """One error lists each place and the whole value to pass."""
    toml = (
        '[environment.env]\nKEY = "${ENV_SECRET}"\n'
        '[verifier.env]\nJUDGE = "${SECRET}"\nMODEL = "${MODEL:-small}"\n'
        '[solution.env]\nSOLVE = "${SOLUTION_SECRET}"\n'
    )
    task = _task(
        tmp_path, toml, COMPOSE.format(environment="      - A=$COMPOSE_SECRET")
    )

    with pytest.raises(HostEnvNotAllowedError) as refused:
        harbor_task_to_sample(task, host_env_allow=frozenset({"GIVEN"}))

    # ``[solution].env`` is read by the oracle solver only, when it runs.
    assert str(refused.value).splitlines() == [
        "'env-task': reads host environment variables that host_env_allow does "
        "not name:",
        "  - `[environment].env`: ENV_SECRET",
        "  - docker-compose.yaml: COMPOSE_SECRET",
        "  - `[verifier].env`: SECRET",
        "Read the task first. To let it read them, pass "
        "host_env_allow=COMPOSE_SECRET,ENV_SECRET,GIVEN,SECRET "
        "(-T host_env_allow=COMPOSE_SECRET,ENV_SECRET,GIVEN,SECRET).",
    ]


def test_sample_holds_the_allowed_names_and_no_host_value(tmp_path: Path) -> None:
    """The sample records the allowed names; table values stay templates."""
    toml = (
        '[verifier.env]\nJUDGE = "${SECRET}"\n[solution.env]\nSOLVE = "${SECRET:-x}"\n'
    )
    task = _task(tmp_path, toml)
    withheld: set[str] = set()

    sample = harbor_task_to_sample(
        task, host_env_allow=frozenset({"SECRET", "OTHER"}), host_env_withheld=withheld
    )

    assert sample.metadata is not None
    assert sample.metadata["host_env_allow"] == ["OTHER", "SECRET"]
    assert CANARY not in sample.model_dump_json()
    assert withheld == set()


def _state(metadata: dict[str, Any]) -> TaskState:
    """A task state with the given metadata."""
    return TaskState(
        model=ModelName("mockprovider/test-model"),
        sample_id="test-sample",
        epoch=0,
        input="test input",
        messages=[],
        metadata={"task_name": "org/task", **metadata},
    )


def _sandbox() -> Mock:
    """A sandbox stand-in whose test script writes a reward of 1.0."""
    sandbox = Mock()
    sandbox.exec = AsyncMock(return_value=Mock(returncode=0, stdout="", stderr=""))
    sandbox.write_file = AsyncMock()

    async def read_file(path: str) -> str:
        if path == "/logs/verifier/reward.txt":
            return "1.0"
        raise FileNotFoundError(path)

    sandbox.read_file = AsyncMock(side_effect=read_file)
    return sandbox


def _scorer_state(tmp_path: Path, verifier_env: dict[str, str]) -> TaskState:
    """A task state for the scorer, with a tests directory on disk."""
    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    (tests_dir / "test.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    return _state(
        {
            "tests_dir": str(tests_dir),
            "test_path": str(tests_dir / "test.sh"),
            "verifier_env": verifier_env,
        }
    )


@pytest.mark.asyncio
async def test_scorer_does_not_run_the_test_script_with_a_variable_not_allowed(
    tmp_path: Path,
) -> None:
    """Metadata without the allowed names, as another loader's sample has."""
    state = _scorer_state(tmp_path, {"JUDGE": "${SECRET}"})
    sandbox = _sandbox()

    with (
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=sandbox),
        patch("inspect_harbor._harbor.sandbox_utils.sandbox", return_value=sandbox),
        pytest.raises(HostEnvNotAllowedError) as refused,
    ):
        await harbor_scorer()(state, Mock(spec=Target))

    assert refused.value.needed == {"`[verifier].env`": ["SECRET"]}
    assert "'org/task'" in str(refused.value)
    assert CANARY not in str(refused.value)
    assert CANARY not in repr(sandbox.exec.call_args_list)
    assert not any(
        "/tests/test.sh" in repr(call) for call in sandbox.exec.call_args_list
    )


@pytest.mark.asyncio
async def test_scorer_gives_the_test_script_its_default_for_a_variable_not_allowed(
    tmp_path: Path,
) -> None:
    """The script gets the default and the host's value is in no exec."""
    state = _scorer_state(tmp_path, {"JUDGE": "${SECRET:-fallback}"})
    sandbox = _sandbox()

    with (
        patch("inspect_harbor._harbor.scorer.sandbox", return_value=sandbox),
        patch("inspect_harbor._harbor.sandbox_utils.sandbox", return_value=sandbox),
    ):
        await harbor_scorer()(state, Mock(spec=Target))

    script_calls = [
        call
        for call in sandbox.exec.call_args_list
        if "/tests/test.sh" in repr(call) and "env" in call.kwargs
    ]
    assert [call.kwargs["env"] for call in script_calls] == [
        {"TEST_DIR": "/tests", "JUDGE": "fallback"}
    ]
    assert CANARY not in repr(sandbox.exec.call_args_list)


@pytest.mark.parametrize(
    "solution_env,allow,expected",
    [
        ({"KEY": "${SECRET}"}, ["SECRET"], {"KEY": CANARY}),
        ({"KEY": "${SECRET:-fallback}"}, [], {"KEY": "fallback"}),
        ({"KEY": "${SECRET}"}, [], None),
        # No ``host_env_allow`` in the metadata at all.
        ({"KEY": "${SECRET}"}, None, None),
    ],
    ids=["allowed", "default", "refused", "refused-without-the-key"],
)
@pytest.mark.asyncio
async def test_oracle_reads_a_host_variable_only_when_it_is_allowed(
    solution_env: dict[str, str],
    allow: list[str] | None,
    expected: dict[str, str] | None,
) -> None:
    """``[solution].env`` follows the same rule when the oracle runs."""
    metadata: dict[str, Any] = {
        "solution_dir": "/fake/solution",
        "solve_path": "/fake/solution/solve.sh",
        "solution_env": solution_env,
    }
    if allow is not None:
        metadata["host_env_allow"] = allow
    state = _state(metadata)
    sandbox = _sandbox()

    with (
        patch("inspect_harbor._harbor.sandbox_utils.sandbox", return_value=sandbox),
        patch("inspect_harbor._harbor.solver.sandbox", return_value=sandbox),
        patch(
            "inspect_harbor._harbor.solver.copy_directory_to_sandbox",
            new_callable=AsyncMock,
        ),
        patch("pathlib.Path.exists", return_value=True),
    ):
        if expected is None:
            with pytest.raises(HostEnvNotAllowedError) as refused:
                await oracle()(state, Mock())
            assert refused.value.needed == {"`[solution].env`": ["SECRET"]}
            assert CANARY not in str(refused.value)
            assert sandbox.exec.call_args_list == []
        else:
            await oracle()(state, Mock())
            solve_calls = [
                call
                for call in sandbox.exec.call_args_list
                if "/solution/solve.sh" in repr(call)
            ]
            assert [call.kwargs["env"] for call in solve_calls] == [expected]


def test_harbor_task_parameter_allows_host_variables(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """``host_env_allow`` on ``harbor()`` reaches the converter and the sample."""
    toml = (
        '[environment.env]\nKEY = "${SECRET}"\nOPTIONAL = "${OPTIONAL_SECRET:-none}"\n'
    )
    task_dir = _task(tmp_path, toml).task_dir

    with pytest.raises(HostEnvNotAllowedError, match="host_env_allow=SECRET "):
        harbor(path=task_dir)

    with caplog.at_level(logging.WARNING):
        task = harbor(path=task_dir, host_env_allow="SECRET")
    sample = task.dataset[0]
    assert sample.sandbox is not None
    assert sample.sandbox.config.services["main"].environment == {
        "KEY": CANARY,
        "OPTIONAL": "none",
    }
    assert sample.metadata is not None
    assert sample.metadata["host_env_allow"] == ["SECRET"]
    # ``OPTIONAL_SECRET`` is not set here, so nothing was withheld.
    assert "host_env_allow" not in caplog.text


def test_harbor_warns_once_about_set_variables_a_default_stood_in_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """One warning per load names the set variables, and no value."""
    monkeypatch.setenv("OTHER_SECRET", "another-" + CANARY)
    toml = (
        '[environment.env]\nA = "${SECRET:-a}"\n'
        '[verifier.env]\nB = "${OTHER_SECRET:-b}"\nC = "${UNSET:-c}"\n'
    )
    for name in ("one", "two"):
        root = tmp_path / "dataset" / name
        root.mkdir(parents=True)
        _task(root, toml).task_dir.rename(tmp_path / "dataset" / f"task-{name}")
        root.rmdir()

    with caplog.at_level(logging.WARNING):
        task = harbor(path=tmp_path / "dataset")

    assert len(task.dataset) == 2
    warnings = [r.getMessage() for r in caplog.records if "host_env_allow" in r.message]
    assert warnings == [
        "Set in the host environment and not named in host_env_allow: "
        "OTHER_SECRET, SECRET. A task that asks for one of these with a "
        "`:-default` gets the default."
    ]
    assert CANARY not in caplog.text
    assert CANARY not in json.dumps(
        [sample.model_dump(mode="json") for sample in task.dataset], default=str
    )

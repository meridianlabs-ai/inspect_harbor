"""Tests for which user the default agent and the oracle run commands as.

They run against ``RecordingSandbox``, a sandbox provider that executes
nothing: it notes the user, environment and time limit each command was given,
answers ``id``, and refuses a switch to any user it was not told about, by a
failed command or by raising.
"""

import contextlib
import logging
from collections.abc import Iterator
from pathlib import Path
from typing import Any, ClassVar, NamedTuple
from unittest.mock import patch

import pytest
from helpers import make_task
from inspect_ai import eval as inspect_eval
from inspect_ai import task_with
from inspect_ai.log import EvalSample
from inspect_ai.model import ModelOutput, get_model
from inspect_ai.solver import Solver
from inspect_ai.util import (
    ComposeConfig,
    ExecResult,
    LimitExceededError,
    SandboxEnvironment,
    SandboxTimeoutError,
    SandboxUnavailableError,
    SandboxUserUnsupportedError,
    sandboxenv,
)
from inspect_harbor._harbor.sandbox_utils import SandboxUserError, resolve_exec_user
from inspect_harbor._harbor.solver import oracle
from inspect_harbor._harbor.task import harbor

MODEL = "mockllm/model"

ROOT = ("0", "0", "root", "root")
AGENT = ("4242", "4242", "agent", "agent")
# ``agent`` running with a group that is not its primary group.
AGENT_IN_STAFF = ("4242", "50", "agent", "staff")
# A uid the image has no account for.
NO_ACCOUNT = ("5555", "0", "", "root")

SWITCH_TRIAL = ["bash", "--norc", "--posix", "-c", ":"]

SANDBOX_UTILS_LOGGER = "inspect_harbor._harbor.sandbox_utils"


class Call(NamedTuple):
    """One command given to the sandbox."""

    cmd: list[str]
    user: str | None
    timeout: int | None
    env: dict[str, str] | None


@sandboxenv(name="recording")
class RecordingSandbox(SandboxEnvironment):
    """A sandbox that records the user of each command and runs nothing."""

    identity: ClassVar[tuple[str, str, str, str]] = ROOT
    """The uid, gid, user name and group name commands run as by default."""

    switchable: ClassVar[frozenset[str]] = frozenset()
    """The ``user`` values a command may be run as."""

    missing: ClassVar[frozenset[str]] = frozenset()
    """Programs the image lacks."""

    off_path: ClassVar[frozenset[str]] = frozenset()
    """Programs found only by a command whose environment sets ``PATH``."""

    raising_once: ClassVar[dict[str, Exception]] = {}
    """What the first run of a program raises, by program. Later runs answer."""

    refusal: ClassVar[Exception | None] = None
    """What a switch to a user that is not switchable raises, if it raises."""

    raising: ClassVar[dict[str, Exception]] = {}
    """What running a program raises, by program."""

    calls: ClassVar[list[Call]] = []
    """Each command, with the user and time limit it was given."""

    async def exec(
        self,
        cmd: list[str],
        input: str | bytes | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        user: str | None = None,
        timeout: int | None = None,
        timeout_retry: bool = True,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        """Record the command and answer as the configured image would."""
        type(self).calls.append(Call(cmd, user, timeout, env))
        if cmd[0] in self.raising_once:
            raise type(self).raising_once.pop(cmd[0])
        if user is not None and user not in self.switchable:
            if self.refusal is not None:
                raise self.refusal
            return ExecResult(False, 127, "", "sudo: command not found")
        if cmd[0] in self.raising:
            raise self.raising[cmd[0]]
        if cmd[0] in self.missing or (
            cmd[0] in self.off_path and "PATH" not in (env or {})
        ):
            return ExecResult(False, 127, "", f"exec: {cmd[0]}: not found")
        if cmd[0] == "id":
            flags = ("-u", "-g", "-un", "-gn")
            answer = self.identity[flags.index(cmd[1])]
            if not answer:
                # As ``id`` does for a uid or gid that has no name.
                return ExecResult(False, 1, "", "id: cannot find name")
            return ExecResult(True, 0, answer + "\n", "")
        return ExecResult(True, 0, "", "")

    async def write_file(
        self, file: str, contents: str | bytes, *, user: str | None = None
    ) -> None:
        """Accept the file and keep nothing."""
        return None

    async def read_file(
        self, file: str, text: bool = True, *, user: str | None = None
    ) -> Any:
        """Hold no files."""
        raise FileNotFoundError(file)

    @classmethod
    async def sample_init(
        cls, task_name: str, config: Any, metadata: dict[str, str]
    ) -> dict[str, SandboxEnvironment]:
        """Give the sample one sandbox."""
        return {"default": cls()}

    @classmethod
    def config_deserialize(cls, config: dict[str, Any]) -> ComposeConfig:
        """Rebuild the compose config ``harbor()`` gives every sample."""
        return ComposeConfig(**config)

    @classmethod
    async def sample_cleanup(
        cls,
        task_name: str,
        config: Any,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        """Hold nothing to clean up."""
        return None


@pytest.fixture(autouse=True)
def recording_sandbox() -> Iterator[type[RecordingSandbox]]:
    """A root sandbox with every program and no other user, reset after each test.

    An eval leaves Inspect's log handler on the root logger. It is taken off
    again here, because it reads Inspect's per-sample state on every record
    and other test modules put a stand-in there.
    """
    RecordingSandbox.identity = ROOT
    RecordingSandbox.switchable = frozenset()
    RecordingSandbox.missing = frozenset()
    RecordingSandbox.off_path = frozenset()
    RecordingSandbox.raising_once = {}
    RecordingSandbox.refusal = None
    RecordingSandbox.raising = {}
    RecordingSandbox.calls = []
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    yield RecordingSandbox
    RecordingSandbox.calls = []
    for handler in list(root.handlers):
        if handler not in handlers and type(handler).__module__.startswith(
            "inspect_ai."
        ):
            root.removeHandler(handler)
    root.setLevel(level)


def _commands_as(marker: str) -> list[str | None]:
    """The user of each recorded command whose arguments mention ``marker``."""
    return [
        call.user for call in RecordingSandbox.calls if marker in " ".join(call.cmd)
    ]


def _run(
    tmp_path: Path,
    toml: str,
    *,
    tool: str | None = None,
    arguments: dict[str, Any] | None = None,
    solver: Solver | None = None,
) -> EvalSample:
    """Run one task on the recording sandbox, unscored, and return its sample."""
    task_dir = make_task(tmp_path, toml=toml)
    (task_dir / "solution").mkdir()
    (task_dir / "solution" / "solve.sh").write_text("#!/bin/bash\n", encoding="utf-8")
    outputs = []
    if tool is not None:
        outputs.append(ModelOutput.for_tool_call(MODEL, tool, arguments or {}))
    outputs.append(ModelOutput.for_tool_call(MODEL, "submit", {"answer": "done"}))
    log = inspect_eval(
        task_with(
            harbor(path=str(task_dir), sandbox_env_name="recording"), scorer=None
        ),
        model=get_model(MODEL, custom_outputs=outputs),
        solver=solver,
        display="none",
        log_dir=str(tmp_path / "logs"),
        fail_on_error=False,
    )[0]
    assert log.samples, f"eval produced no samples (status {log.status}: {log.error})"
    return log.samples[0]


@pytest.mark.parametrize(
    ("requested", "identity", "switchable", "expected"),
    [
        pytest.param("agent", ROOT, {"agent"}, "agent", id="other-user-by-name"),
        pytest.param("4242", ROOT, {"4242"}, "4242", id="other-user-by-uid"),
        pytest.param(
            "4242:4242", ROOT, {"4242:4242"}, "4242:4242", id="other-user-and-group"
        ),
        pytest.param("root", ROOT, {"root"}, "root", id="same-user-switch-works"),
        pytest.param(
            "agent",
            AGENT_IN_STAFF,
            {"agent"},
            "agent",
            id="same-user-not-primary-group-switch-works",
        ),
        pytest.param(
            "5555", NO_ACCOUNT, {"5555"}, "5555", id="uid-with-no-account-switch-works"
        ),
        pytest.param("root", ROOT, set(), None, id="same-user-by-name"),
        pytest.param("0", ROOT, set(), None, id="same-user-by-uid"),
        pytest.param("00", ROOT, set(), None, id="same-uid-zero-padded"),
        pytest.param("agent", AGENT, set(), None, id="same-non-root-user"),
        pytest.param("agent", AGENT_IN_STAFF, set(), None, id="same-user-any-group"),
        pytest.param("5555", NO_ACCOUNT, set(), None, id="same-uid-with-no-account"),
        pytest.param("0:0", ROOT, set(), None, id="same-user-and-group-by-id"),
        pytest.param("0:00", ROOT, set(), None, id="same-gid-zero-padded"),
        pytest.param("root:root", ROOT, set(), None, id="same-user-and-group-by-name"),
        pytest.param(
            "agent:staff", AGENT_IN_STAFF, set(), None, id="same-user-and-named-group"
        ),
    ],
)
async def test_resolve_exec_user_passes_the_user_on_only_when_the_switch_works(
    recording_sandbox: type[RecordingSandbox],
    requested: str,
    identity: tuple[str, str, str, str],
    switchable: set[str],
    expected: str | None,
) -> None:
    """A switch that works is used; one that fails is not needed for ``id``'s user."""
    recording_sandbox.identity = identity
    recording_sandbox.switchable = frozenset(switchable)

    with patch(
        "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=recording_sandbox()
    ):
        assert await resolve_exec_user(requested, setting="[agent].user") == expected


@pytest.mark.parametrize("requested", [None, ""], ids=["absent", "empty"])
async def test_resolve_exec_user_without_a_user_runs_nothing(
    recording_sandbox: type[RecordingSandbox], requested: str | None
) -> None:
    """A task that names no user costs no command in the sandbox."""
    with patch(
        "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=recording_sandbox()
    ):
        assert await resolve_exec_user(requested, setting="[agent].user") is None

    assert recording_sandbox.calls == []


async def test_resolve_exec_user_runs_one_command_when_the_switch_works(
    recording_sandbox: type[RecordingSandbox],
) -> None:
    """A switch that works costs one Bash command, in an image with only Bash."""
    recording_sandbox.switchable = frozenset({"agent"})
    recording_sandbox.missing = frozenset({"true", "id"})
    recording_sandbox.raising = {"sh": FileNotFoundError("sh")}

    with patch(
        "inspect_harbor._harbor.sandbox_utils.sandbox", return_value=recording_sandbox()
    ):
        assert await resolve_exec_user("agent", setting="[agent].user") == "agent"

    assert [(call.cmd, call.user) for call in recording_sandbox.calls] == [
        (SWITCH_TRIAL, "agent")
    ]


@pytest.mark.parametrize("requested", ["agent", "root", "root:root"])
async def test_resolve_exec_user_gives_each_of_its_commands_a_time_limit(
    recording_sandbox: type[RecordingSandbox], requested: str
) -> None:
    """Neither the trial nor an ``id`` call can wait without a bound."""
    with (
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=recording_sandbox(),
        ),
        contextlib.suppress(SandboxUserError),
    ):
        await resolve_exec_user(requested, setting="[agent].user")

    assert recording_sandbox.calls
    assert all(call.timeout for call in recording_sandbox.calls)


@pytest.mark.parametrize(
    ("requested", "identity", "missing", "raising"),
    [
        pytest.param("agent", ROOT, set(), {}, id="other-user"),
        pytest.param("root:staff", ROOT, set(), {}, id="same-user-other-group"),
        pytest.param("agent", NO_ACCOUNT, set(), {}, id="uid-with-no-account"),
        pytest.param("root", ROOT, {"id"}, {}, id="same-user-no-id"),
        pytest.param(
            "root",
            ROOT,
            set(),
            {"id": FileNotFoundError("id")},
            id="same-user-id-raises",
        ),
    ],
)
async def test_resolve_exec_user_raises_when_the_switch_fails(
    recording_sandbox: type[RecordingSandbox],
    requested: str,
    identity: tuple[str, str, str, str],
    missing: set[str],
    raising: dict[str, Exception],
) -> None:
    """A switch that fails where no switch works is an error that says why.

    Unless ``id`` shows that commands already run as that user.
    """
    recording_sandbox.identity = identity
    recording_sandbox.missing = frozenset(missing)
    recording_sandbox.raising = raising

    with (
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=recording_sandbox(),
        ),
        pytest.raises(SandboxUserError) as excinfo,
    ):
        await resolve_exec_user(requested, setting="[agent].user")

    message = str(excinfo.value)
    assert "[agent].user" in message
    assert repr(requested) in message
    assert "sudo: command not found" in message


async def test_resolve_exec_user_raises_when_the_provider_refuses_the_user(
    recording_sandbox: type[RecordingSandbox],
) -> None:
    """A provider that refuses the user by raising gives the same error."""
    refusal = SandboxUserUnsupportedError("cannot execute as 'agent'")
    recording_sandbox.refusal = refusal

    with (
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=recording_sandbox(),
        ),
        pytest.raises(SandboxUserError) as excinfo,
    ):
        await resolve_exec_user("agent", setting="[agent].user")

    message = str(excinfo.value)
    assert "[agent].user" in message
    assert str(refusal) in message
    assert excinfo.value.__cause__ is refusal


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(SandboxTimeoutError("no answer in 60 seconds"), id="timeout"),
        pytest.param(ConnectionError("connection reset"), id="lost-connection"),
        pytest.param(RuntimeError("the provider failed"), id="provider-error"),
    ],
)
@pytest.mark.parametrize("identity", [ROOT, AGENT], ids=["as-root", "as-the-user"])
@pytest.mark.parametrize("during", ["trial", "control"])
async def test_resolve_exec_user_keeps_the_user_when_the_sandbox_raises_another_error(
    recording_sandbox: type[RecordingSandbox],
    caplog: pytest.LogCaptureFixture,
    error: Exception,
    identity: tuple[str, str, str, str],
    during: str,
) -> None:
    """An error that is not a refusal leaves the user for the commands that follow.

    Whatever ``id`` would say: it is not asked. The error is logged, since
    nothing else records it.
    """
    recording_sandbox.identity = identity
    if during == "trial":
        recording_sandbox.raising_once = {"bash": error}
        recording_sandbox.switchable = frozenset({"agent"})
    else:
        recording_sandbox.raising = {"bash": error}

    with (
        caplog.at_level(logging.WARNING, logger=SANDBOX_UTILS_LOGGER),
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=recording_sandbox(),
        ),
    ):
        assert await resolve_exec_user("agent", setting="[agent].user") == "agent"

    assert [
        call.cmd[0] for call in recording_sandbox.calls if call.cmd[0] == "id"
    ] == []
    tried = "as 'agent'" if during == "trial" else "without a user"
    assert [record.getMessage() for record in caplog.records] == [
        "The sandbox raised an error for the command that tries a switch to the "
        f"task's user, run {tried}: {type(error).__name__}: {error}"
    ]


@pytest.mark.parametrize(
    ("switchable", "identity"),
    [
        pytest.param(set(), ROOT, id="no-switch-either"),
        pytest.param(set(), AGENT, id="no-switch-and-already-the-user"),
        pytest.param({"agent"}, ROOT, id="switch-would-work"),
    ],
)
async def test_resolve_exec_user_keeps_the_user_when_the_trial_fails_without_one_too(
    recording_sandbox: type[RecordingSandbox],
    caplog: pytest.LogCaptureFixture,
    switchable: set[str],
    identity: tuple[str, str, str, str],
) -> None:
    """In an image without Bash the trial's failure says nothing about the switch.

    A command that fails is in the eval log already, so nothing is logged.
    """
    recording_sandbox.missing = frozenset({"bash"})
    recording_sandbox.switchable = frozenset(switchable)
    recording_sandbox.identity = identity

    with (
        caplog.at_level(logging.WARNING, logger=SANDBOX_UTILS_LOGGER),
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=recording_sandbox(),
        ),
    ):
        assert await resolve_exec_user("agent", setting="[agent].user") == "agent"

    assert [(call.cmd, call.user) for call in recording_sandbox.calls] == [
        (SWITCH_TRIAL, "agent"),
        (SWITCH_TRIAL, None),
    ]
    assert caplog.records == []


@pytest.mark.parametrize("during", ["trial", "control", "id"])
@pytest.mark.parametrize(
    "error",
    [
        pytest.param(LimitExceededError("time", value=2, limit=1), id="sample-limit"),
        pytest.param(
            SandboxUnavailableError("the sandbox is not running"),
            id="sandbox-unavailable",
        ),
    ],
)
async def test_resolve_exec_user_lets_through_an_error_that_is_not_about_the_user(
    recording_sandbox: type[RecordingSandbox], during: str, error: Exception
) -> None:
    """A sample limit or a sandbox that runs no command stays what it is."""
    if during == "trial":
        recording_sandbox.refusal = error
    else:
        recording_sandbox.raising = {"bash" if during == "control" else "id": error}

    with (
        patch(
            "inspect_harbor._harbor.sandbox_utils.sandbox",
            return_value=recording_sandbox(),
        ),
        pytest.raises(type(error)) as excinfo,
    ):
        await resolve_exec_user("agent", setting="[agent].user")

    assert excinfo.value is error


@pytest.mark.parametrize(
    ("toml", "tool", "arguments", "marker", "expected"),
    [
        pytest.param(
            '[agent]\nuser = "agent"\n',
            "bash",
            {"command": "echo from-the-model"},
            "from-the-model",
            "agent",
            id="bash-agent-user",
        ),
        pytest.param(
            '[agent]\nuser = "agent"\n',
            "python",
            {"code": "print(1)"},
            "python3",
            "agent",
            id="python-agent-user",
        ),
        pytest.param(
            "[agent]\nuser = 4242\n",
            "bash",
            {"command": "echo from-the-model"},
            "from-the-model",
            "4242",
            id="bash-numeric-uid",
        ),
        pytest.param(
            '[agent]\nuser = "root"\n',
            "bash",
            {"command": "echo from-the-model"},
            "from-the-model",
            None,
            id="bash-user-the-sandbox-already-runs-as",
        ),
        pytest.param(
            "",
            "bash",
            {"command": "echo from-the-model"},
            "from-the-model",
            None,
            id="bash-no-user",
        ),
    ],
)
def test_default_agent_tool_call_runs_as_the_agent_user(
    recording_sandbox: type[RecordingSandbox],
    tmp_path: Path,
    toml: str,
    tool: str,
    arguments: dict[str, Any],
    marker: str,
    expected: str | None,
) -> None:
    """A tool call of the default agent is given ``[agent].user``."""
    recording_sandbox.switchable = frozenset({"agent", "4242"})

    sample = _run(tmp_path, toml, tool=tool, arguments=arguments)

    assert sample.error is None
    assert _commands_as(marker) == [expected]


def test_default_agent_without_an_agent_user_asks_the_sandbox_nothing(
    recording_sandbox: type[RecordingSandbox], tmp_path: Path
) -> None:
    """A task that names no agent user gets no command of ours in its sandbox."""
    _run(tmp_path, "", tool="bash", arguments={"command": "echo from-the-model"})

    probes = [
        call.cmd
        for call in recording_sandbox.calls
        if call.cmd == SWITCH_TRIAL or call.cmd[0] == "id"
    ]
    assert probes == []


@pytest.mark.parametrize(
    ("user", "identity", "expected"),
    [
        pytest.param("agent", ROOT, "agent", id="other-user"),
        pytest.param("agent", AGENT, "agent", id="same-user-switch-works"),
        pytest.param("root", ROOT, None, id="same-user-no-switch"),
    ],
)
def test_oracle_runs_the_solution_as_the_agent_user(
    recording_sandbox: type[RecordingSandbox],
    tmp_path: Path,
    user: str,
    identity: tuple[str, str, str, str],
    expected: str | None,
) -> None:
    """The oracle gives ``solve.sh`` the same user the default agent's tools get."""
    recording_sandbox.identity = identity
    recording_sandbox.switchable = frozenset({"agent"})

    sample = _run(tmp_path, f'[agent]\nuser = "{user}"\n', solver=oracle())

    assert sample.error is None
    assert _commands_as("solve.sh") == [expected]


def test_oracle_runs_when_only_the_solution_environment_finds_bash(
    recording_sandbox: type[RecordingSandbox], tmp_path: Path
) -> None:
    """The trial, given no environment, finds no Bash and does not end the sample."""
    recording_sandbox.switchable = frozenset({"agent"})
    recording_sandbox.off_path = frozenset({"bash"})

    sample = _run(
        tmp_path,
        '[agent]\nuser = "agent"\n\n[solution.env]\nPATH = "/opt/tools/bin"\n',
        solver=oracle(),
    )

    assert sample.error is None
    assert _commands_as("solve.sh") == ["agent"]
    trials = [call for call in recording_sandbox.calls if call.cmd == SWITCH_TRIAL]
    assert [(call.user, call.env) for call in trials] == [("agent", {}), (None, {})]


@pytest.mark.parametrize(
    ("solver", "marker"),
    [
        pytest.param(None, "from-the-model", id="default-agent"),
        pytest.param(oracle(), "solve.sh", id="oracle"),
    ],
)
@pytest.mark.parametrize(
    ("missing", "raising_once"),
    [
        pytest.param({"bash"}, {}, id="image-without-bash"),
        pytest.param(
            set(), {"bash": SandboxTimeoutError("no answer")}, id="trial-times-out"
        ),
    ],
)
def test_agent_user_trial_that_shows_no_refusal_lets_the_sample_run(
    recording_sandbox: type[RecordingSandbox],
    tmp_path: Path,
    solver: Solver | None,
    marker: str,
    missing: set[str],
    raising_once: dict[str, Exception],
) -> None:
    """The sample runs on, and its commands are still given the task's user."""
    recording_sandbox.switchable = frozenset({"agent"})
    recording_sandbox.missing = frozenset(missing)
    recording_sandbox.raising_once = dict(raising_once)

    sample = _run(
        tmp_path,
        '[agent]\nuser = "agent"\n',
        tool="bash",
        arguments={"command": "echo from-the-model"},
        solver=solver,
    )

    assert sample.error is None
    assert _commands_as(marker) == ["agent"]


@pytest.mark.parametrize(
    ("solver", "marker"),
    [
        pytest.param(None, "from-the-model", id="default-agent"),
        pytest.param(oracle(), "solve.sh", id="oracle"),
    ],
)
@pytest.mark.parametrize(
    "refusal",
    [
        pytest.param(None, id="failed-command"),
        pytest.param(
            SandboxUserUnsupportedError("cannot execute as 'agent'"), id="raised-error"
        ),
    ],
)
def test_agent_user_the_sandbox_cannot_switch_to_fails_the_sample(
    recording_sandbox: type[RecordingSandbox],
    tmp_path: Path,
    solver: Solver | None,
    marker: str,
    refusal: Exception | None,
) -> None:
    """The sample errors, and neither the model nor the solution runs."""
    recording_sandbox.refusal = refusal

    sample = _run(
        tmp_path,
        '[agent]\nuser = "agent"\n',
        tool="bash",
        arguments={"command": "echo from-the-model"},
        solver=solver,
    )

    assert sample.error is not None
    assert "[agent].user" in sample.error.message
    assert [event for event in sample.events if event.event == "model"] == []
    assert _commands_as(marker) == []


@pytest.mark.parametrize(
    ("fail_on_error", "status", "other_sample_ran"),
    [
        pytest.param(None, "error", False, id="inspect-default"),
        pytest.param(False, "success", True, id="no-fail-on-error"),
    ],
)
def test_agent_user_error_stops_the_eval_unless_errors_are_allowed(
    tmp_path: Path, fail_on_error: bool | None, status: str, other_sample_ran: bool
) -> None:
    """One sample's user error fails the eval unless errors are allowed."""
    dataset = tmp_path / "dataset"
    make_task(dataset, toml='[agent]\nuser = "agent"\n', dirname="a-cannot-switch")
    make_task(dataset, dirname="b-no-user")

    log = inspect_eval(
        task_with(harbor(path=str(dataset), sandbox_env_name="recording"), scorer=None),
        model=get_model(
            MODEL,
            custom_outputs=[
                ModelOutput.for_tool_call(MODEL, "submit", {"answer": "done"})
            ],
        ),
        display="none",
        log_dir=str(tmp_path / "logs"),
        fail_on_error=fail_on_error,
        max_samples=1,
    )[0]

    assert log.status == status
    ran = [s.id for s in log.samples or [] if s.error is None]
    assert ran == (["b-no-user"] if other_sample_ran else [])

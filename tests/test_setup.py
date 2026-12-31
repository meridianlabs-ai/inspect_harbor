"""Tests for the setup solver that runs before a Harbor task's solver."""

import logging
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, ClassVar, cast, override
from unittest.mock import Mock, patch

import pytest
from helpers import NEEDS_POSIX_HOST, RootedSandbox, make_task
from inspect_ai import Task, eval, task_with
from inspect_ai.scorer import Score, Scorer, Target, accuracy, scorer
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import (
    ComposeConfig,
    ExecResult,
    LimitExceededError,
    SandboxConnection,
    SandboxEnvironment,
    SandboxEnvironmentConfigType,
    SandboxUnavailableError,
    SandboxUserUnsupportedError,
    sandboxenv,
)
from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
from inspect_harbor._harbor.sandbox_utils import MissingTarError
from inspect_harbor._harbor.setup import (
    ENVIRONMENT_SERVICES_METADATA_KEY,
    harbor_setup,
)
from inspect_harbor._harbor.task import harbor

SETUP_LOGGER = "inspect_harbor._harbor.setup"

_SINGLE_SERVICE_COMPOSE = """\
services:
  default:
    image: python:3.12
"""

_TWO_SERVICE_COMPOSE = (
    _SINGLE_SERVICE_COMPOSE
    + """\
  database:
    image: postgres:16
"""
)


class _FakeSandbox(SandboxEnvironment):
    """A sandbox that accepts compose configs and never starts a container."""

    all_services = True

    @classmethod
    @override
    def config_files(cls) -> list[str]:
        # Marks the provider docker compatible, so Inspect carries a sample's
        # ComposeConfig across when this provider replaces the sample's own.
        return ["compose.yaml"]

    @classmethod
    @override
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        assert isinstance(config, ComposeConfig)
        if cls.all_services:
            return {name: cls() for name in config.services}
        return {"default": cls()}

    @classmethod
    @override
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        pass

    @override
    async def exec(self, *args: Any, **kwargs: Any) -> ExecResult[str]:
        # Every command succeeds: the setup step runs one in every sample.
        return ExecResult(True, 0, "", "")

    @override
    async def write_file(self, *args: Any, **kwargs: Any) -> None:
        raise NotImplementedError

    @override
    async def read_file(self, *args: Any, **kwargs: Any) -> Any:
        raise NotImplementedError


@sandboxenv(name="fake_all_services")
class _AllServicesSandbox(_FakeSandbox):
    """Starts one sandbox per service, as a compose-aware provider does."""


@sandboxenv(name="fake_one_service")
class _OneServiceSandbox(_FakeSandbox):
    """Starts a single sandbox, whatever the compose config declares."""

    all_services = False


@sandboxenv(name="fake_agent_only")
class _AgentOnlySandbox(_FakeSandbox):
    """Starts only the agent's service, under that service's own name."""

    @classmethod
    @override
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        assert isinstance(config, ComposeConfig)
        return {
            name: cls()
            for name, service in config.services.items()
            if service.x_default
        }


@sandboxenv(name="fake_agent_as_default")
class _AgentAsDefaultSandbox(_FakeSandbox):
    """Starts every service, calling the agent's sandbox ``default``."""

    @classmethod
    @override
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        assert isinstance(config, ComposeConfig)
        return {
            "default" if service.x_default else name: cls()
            for name, service in config.services.items()
        }


class _UnstartedDockerSandbox(DockerSandboxEnvironment):
    """Inspect's Docker sandbox, built for the default service without starting it.

    The setup step looks at the object's type alone, so no compose project is
    needed. Inspect asks every sandbox for its connection details when a
    sample starts; with no containers there are none to give. The class is
    not registered, so it keeps the Docker provider's registry name.
    """

    def __init__(self) -> None:
        # The parent constructor only stores its arguments.
        super().__init__("default", cast(Any, None), "/")

    @override
    async def connection(self, *, user: str | None = None) -> SandboxConnection:
        raise NotImplementedError

    @override
    async def exec(self, *args: Any, **kwargs: Any) -> ExecResult[str]:
        # There is no container to run the setup step's command in.
        return ExecResult(True, 0, "", "")


@sandboxenv(name="fake_docker_one_service")
class _DockerOneServiceSandbox(_FakeSandbox):
    """Starts only the default service, as a sandbox of Inspect's Docker class.

    This is what the Docker provider returns when the other service has run
    to completion with exit code 0.
    """

    @classmethod
    @override
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        return {"default": _UnstartedDockerSandbox()}


@sandboxenv(name="fake_docker_subclass")
class _DockerSubclassSandbox(_UnstartedDockerSandbox):
    """A Docker-based provider registered under its own name.

    It inherits the Docker provider's handling of services; the lifecycle
    methods are replaced so that nothing is started.
    """

    @classmethod
    @override
    async def task_init(
        cls, task_name: str, config: SandboxEnvironmentConfigType | None
    ) -> None:
        pass

    @classmethod
    @override
    async def task_init_environment(
        cls, config: SandboxEnvironmentConfigType | None, metadata: dict[str, str]
    ) -> dict[str, str]:
        return {}

    @classmethod
    @override
    async def sample_init(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        metadata: dict[str, str],
    ) -> dict[str, SandboxEnvironment]:
        return {"default": cls()}

    @classmethod
    @override
    async def sample_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        environments: dict[str, SandboxEnvironment],
        interrupted: bool,
    ) -> None:
        pass

    @classmethod
    @override
    async def task_cleanup(
        cls,
        task_name: str,
        config: SandboxEnvironmentConfigType | None,
        cleanup: bool,
    ) -> None:
        pass


def _compose_task(tmp_path: Path, compose: str, calls: list[str]) -> Task:
    """Load a compose task for a provider that starts every service.

    The scorer is replaced with one that records its call, since the fake
    sandbox cannot run a verifier.
    """
    task_dir = make_task(tmp_path, dirname="compose-task")
    (task_dir / "environment" / "docker-compose.yaml").write_text(
        compose, encoding="utf-8"
    )

    @scorer(metrics=[accuracy()])
    def recording_scorer() -> Scorer:
        async def score(state: TaskState, target: Target) -> Score:
            calls.append("scorer")
            return Score(value=1)

        return score

    return task_with(
        harbor(path=task_dir, sandbox_env_name="fake_all_services"),
        scorer=recording_scorer(),
    )


def _run(task: Task, tmp_path: Path, calls: list[str], **kwargs: Any) -> Any:
    """Evaluate ``task`` with its solver replaced by one that records its call."""

    @solver
    def recording_solver() -> Solver:
        async def solve(state: TaskState, generate: Generate) -> TaskState:
            calls.append("solver")
            return state

        return solve

    [log] = eval(
        task,
        model="mockllm/model",
        solver=recording_solver(),
        log_dir=str(tmp_path / "logs"),
        display="none",
        **kwargs,
    )
    return log


@pytest.mark.parametrize("override", ["eval", "task"])
def test_setup_fails_when_a_sandbox_override_drops_a_service(
    tmp_path: Path, override: str
) -> None:
    """A sandbox override that starts one of two services fails the sample in setup.

    The task loads for a provider that starts both services; the override
    replaces the provider after load and keeps the sample's compose config.
    The error names the missing service and the solver does not run; with
    Inspect's default options the scorer does not run either.
    """
    calls: list[str] = []
    task = _compose_task(tmp_path, _TWO_SERVICE_COMPOSE, calls)

    if override == "eval":
        log = _run(task, tmp_path, calls, sandbox="fake_one_service")
    else:
        log = _run(task_with(task, sandbox="fake_one_service"), tmp_path, calls)

    assert log.status == "error"
    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert "did not start ['database']" in error.message
    assert "started only ['default']" in error.message
    assert "compose-task" in error.message
    assert calls == []


def test_setup_fails_when_a_service_named_default_is_missing(tmp_path: Path) -> None:
    """A missing service called ``default`` is reported like any other.

    The agent runs in ``main`` here and ``default`` is a second service.
    ``sandbox("default")`` would return the agent's sandbox, so the check
    goes by the names of the sandboxes that started.
    """
    compose = """\
services:
  main:
    image: ${MAIN_IMAGE_NAME}
    x-default: true
  default:
    image: postgres:16
"""
    calls: list[str] = []
    task = _compose_task(tmp_path, compose, calls)

    log = _run(task, tmp_path, calls, sandbox="fake_agent_only")

    assert log.status == "error"
    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert "did not start ['default']" in error.message
    assert "started only ['main']" in error.message
    assert calls == []


_HELPER_FIRST_COMPOSE = """\
services:
  helper:
    image: postgres:16
  main:
    image: ${MAIN_IMAGE_NAME}
"""


@pytest.mark.parametrize(
    "services,expected",
    [
        (["helper", "main"], ["main", "helper"]),
        (["database", "default"], ["default", "database"]),
        (["db", "main", "web*"], ["web", "db", "main"]),
        # A flagged service is the agent's even beside one called default.
        (["default", "web*"], ["web", "default"]),
        (["default", "main*"], ["main", "default"]),
        # A file with no agent service gets a main.
        (["a", "b"], ["main", "a", "b"]),
    ],
)
def test_environment_services_lists_the_agents_service_first(
    tmp_path: Path, services: list[str], expected: list[str]
) -> None:
    """``*`` marks a service flagged ``x-default``."""
    compose = "services:\n" + "".join(
        f"  {name.rstrip('*')}:\n    image: ${{MAIN_IMAGE_NAME}}\n"
        + ("    x-default: true\n" if name.endswith("*") else "")
        for name in services
    )
    task = _compose_task(tmp_path, compose, [])
    assert task.dataset[0].metadata is not None
    assert task.dataset[0].metadata[ENVIRONMENT_SERVICES_METADATA_KEY] == expected


def test_setup_counts_a_sandbox_called_default_as_the_agents(tmp_path: Path) -> None:
    """A provider may call the agent's sandbox ``default``, not by its service.

    One that starts only that sandbox still fails the sample, and the error
    names the other service alone; one that starts every service passes.
    """
    calls: list[str] = []
    task = _compose_task(tmp_path, _HELPER_FIRST_COMPOSE, calls)
    assert task.dataset[0].metadata is not None
    assert task.dataset[0].metadata[ENVIRONMENT_SERVICES_METADATA_KEY] == [
        "main",
        "helper",
    ]

    log = _run(task, tmp_path, calls, sandbox="fake_one_service")
    assert log.samples is not None
    error = log.samples[0].error
    assert error is not None
    assert "did not start ['helper']" in error.message
    assert "started only ['default']" in error.message
    assert calls == []

    log = _run(task, tmp_path, calls, sandbox="fake_agent_as_default")
    assert log.status == "success"
    assert calls == ["solver", "scorer"]


@pytest.mark.parametrize(
    "compose,sandbox,declared",
    [
        (_TWO_SERVICE_COMPOSE, None, ["default", "database"]),
        # A single-service task declares no services to check, so a provider
        # that starts one sandbox runs it.
        (_SINGLE_SERVICE_COMPOSE, "fake_one_service", None),
    ],
    ids=["two_services_started", "one_service"],
)
def test_setup_passes_when_every_service_is_running(
    tmp_path: Path, compose: str, sandbox: str | None, declared: list[str] | None
) -> None:
    """The solver (here replacing the task's own) and the scorer run after setup."""
    calls: list[str] = []
    task = _compose_task(tmp_path, compose, calls)

    assert task.dataset[0].metadata is not None
    assert task.dataset[0].metadata.get(ENVIRONMENT_SERVICES_METADATA_KEY) == declared

    log = _run(task, tmp_path, calls, sandbox=sandbox)

    assert log.status == "success"
    assert calls == ["solver", "scorer"]
    # The setup step is part of the plan even though the solver was replaced.
    steps = [step.solver for step in log.plan.steps]
    assert "inspect_harbor/harbor_setup" in steps


@pytest.mark.parametrize("sandbox", ["fake_docker_one_service", "fake_docker_subclass"])
def test_setup_accepts_a_missing_service_on_a_docker_sandbox(
    tmp_path: Path, sandbox: str
) -> None:
    """A declared service without a sandbox does not fail the sample on Docker.

    Inspect's Docker provider checks the state of every service itself and
    gives no sandbox to one that ran to completion, such as a one-shot
    seeding service. This holds for the Docker sandbox class and for a
    provider that subclasses it under another name. The same environment on
    another provider fails in setup
    (``test_setup_fails_when_a_sandbox_override_drops_a_service``).
    """
    calls: list[str] = []
    task = _compose_task(tmp_path, _TWO_SERVICE_COMPOSE, calls)

    log = _run(task, tmp_path, calls, sandbox=sandbox)

    assert log.status == "success"
    assert calls == ["solver", "scorer"]


_OK = ExecResult(True, 0, "", "")
_DENIED = ExecResult(False, 1, "", "mkdir: cannot create directory: Permission denied")
_NO_SUDO = ExecResult(False, 127, "", "sudo: command not found")


@sandboxenv(name="fake_scripted")
class _ScriptedSandbox(_FakeSandbox):
    """Answers a command about ``/logs/agent`` as scripted for the user it is run as.

    Each such command is recorded in ``calls`` as ``exec as <user>``, so a
    test that shares the list with its solver and scorer sees the order.
    Every other command succeeds and is not recorded: Inspect runs commands
    of its own when a sample starts.
    """

    answers: ClassVar[dict[str | None, ExecResult[str] | Exception]] = {}
    calls: ClassVar[list[str]] = []
    timeouts: ClassVar[list[int | None]] = []

    @override
    async def exec(
        self, cmd: list[str], *args: Any, user: str | None = None, **kwargs: Any
    ) -> ExecResult[str]:
        if cmd[-1] != "/logs/agent":
            return _OK
        type(self).calls.append(f"exec as {user}")
        type(self).timeouts.append(kwargs.get("timeout"))
        answer = self.answers.get(user, _OK)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def scripted_sandbox() -> type[_ScriptedSandbox]:
    """The scripted sandbox with every command succeeding and nothing recorded."""
    _ScriptedSandbox.answers = {}
    _ScriptedSandbox.calls = []
    _ScriptedSandbox.timeouts = []
    return _ScriptedSandbox


def _state() -> TaskState:
    """A sample of a single-service task, as the setup solver is given it."""
    return cast(TaskState, Mock(metadata={"task_name": "my-task"}))


def _warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The warnings the setup module logged."""
    return [r.getMessage() for r in caplog.records if r.name == SETUP_LOGGER]


async def _setup(sandbox: SandboxEnvironment) -> None:
    """Run the setup solver against ``sandbox``."""
    with patch("inspect_harbor._harbor.setup.sandbox", return_value=sandbox):
        await harbor_setup()(_state(), Mock())


@pytest.mark.parametrize(
    "answers,expected",
    [
        pytest.param({}, ["exec as None", "solver", "scorer"], id="created"),
        pytest.param(
            {None: _DENIED, "root": _NO_SUDO},
            ["exec as None", "exec as root", "solver", "scorer"],
            id="not_created",
        ),
    ],
)
@pytest.mark.parametrize(
    "compose",
    [_SINGLE_SERVICE_COMPOSE, _TWO_SERVICE_COMPOSE],
    ids=["one_service", "two_services"],
)
def test_setup_runs_in_every_task_before_the_solver(
    scripted_sandbox: type[_ScriptedSandbox],
    tmp_path: Path,
    compose: str,
    answers: dict[str | None, ExecResult[str] | Exception],
    expected: list[str],
) -> None:
    """``/logs/agent`` is asked for before the solver, whatever the task's services.

    The solver here replaces the task's own. A sandbox that cannot create
    the directory still runs the solver and the scorer.
    """
    scripted_sandbox.answers = answers
    calls = scripted_sandbox.calls
    task = _compose_task(tmp_path, compose, calls)

    log = _run(task, tmp_path, calls, sandbox="fake_scripted")

    assert log.status == "success"
    assert calls == expected


@pytest.mark.parametrize(
    "answers,users,warned",
    [
        pytest.param({}, [None], [], id="default_user_creates_it"),
        pytest.param({None: _DENIED}, [None, "root"], [], id="root_creates_it"),
        pytest.param(
            {None: _DENIED, "root": _NO_SUDO},
            [None, "root"],
            ["Permission denied", "sudo: command not found"],
            id="neither_user_can",
        ),
        pytest.param(
            {
                None: ExecResult(False, 1, "", ""),
                "root": SandboxUserUnsupportedError("no user switch here"),
            },
            [None, "root"],
            ["exit code 1", "SandboxUserUnsupportedError: no user switch here"],
            id="provider_refuses_root",
        ),
        pytest.param(
            {None: TimeoutError("timed out"), "root": _NO_SUDO},
            [None, "root"],
            ["TimeoutError: timed out", "sudo: command not found"],
            id="default_user_times_out",
        ),
    ],
)
async def test_agent_log_dir_is_created_as_root_only_when_the_default_user_cannot(
    scripted_sandbox: type[_ScriptedSandbox],
    caplog: pytest.LogCaptureFixture,
    answers: dict[str | None, ExecResult[str] | Exception],
    users: list[str | None],
    warned: list[str],
) -> None:
    """A user switch is made only after the image's default user has failed.

    When neither user can create the directory the step logs one warning
    that carries both reasons, and returns. Each attempt has a time limit.
    """
    scripted_sandbox.answers = answers

    with caplog.at_level(logging.WARNING, logger=SETUP_LOGGER):
        await _setup(scripted_sandbox())

    assert scripted_sandbox.calls == [f"exec as {user}" for user in users]
    assert scripted_sandbox.timeouts == [60] * len(users)
    messages = _warnings(caplog)
    assert len(messages) == (1 if warned else 0)
    for reason in warned:
        assert reason in messages[0]
    if warned:
        assert "/logs/agent" in messages[0]


@pytest.mark.parametrize(
    "error",
    [
        LimitExceededError("time", value=2, limit=1),
        SandboxUnavailableError("the sandbox is gone"),
    ],
    ids=["sample_limit", "sandbox_unavailable"],
)
@pytest.mark.parametrize("failing_user", [None, "root"])
async def test_agent_log_dir_step_lets_a_limit_or_a_lost_sandbox_through(
    scripted_sandbox: type[_ScriptedSandbox], error: Exception, failing_user: str | None
) -> None:
    """A sample limit or a sandbox that runs no command is not turned into a warning."""
    scripted_sandbox.answers = {None: _DENIED, failing_user: error}

    with pytest.raises(type(error)) as excinfo:
        await _setup(scripted_sandbox())

    assert excinfo.value is error


class _HostShellSandbox(_FakeSandbox):
    """Runs the setup step's command with the host's ``sh``, under ``root``.

    ``/logs/agent``, the command's last argument, is placed under ``root``.
    ``commands`` counts the runs, and ``env`` is the environment they get.
    """

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.agent_dir = root / "logs" / "agent"
        self.commands = 0
        self.env = dict(os.environ)

    @override
    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        assert cmd[-1] == "/logs/agent"
        self.commands += 1
        done = subprocess.run(
            [*cmd[:-1], str(self.agent_dir)],
            capture_output=True,
            text=True,
            check=False,
            env=self.env,
        )
        return ExecResult(
            done.returncode == 0, done.returncode, done.stdout, done.stderr
        )


@pytest.mark.skipif(sys.platform == "win32", reason="runs the command with sh")
async def test_agent_log_dir_command_creates_a_missing_directory_with_mode_0777(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The command creates the directory and its parent."""
    sandbox = _HostShellSandbox(tmp_path)

    with caplog.at_level(logging.WARNING, logger=SETUP_LOGGER):
        await _setup(sandbox)

    # A setgid temporary directory hands that bit to the new one, so only the
    # permission bits are compared.
    assert stat.S_IMODE(sandbox.agent_dir.stat().st_mode) & 0o777 == 0o777
    assert list(sandbox.agent_dir.iterdir()) == []
    assert _warnings(caplog) == []


@pytest.mark.skipif(sys.platform == "win32", reason="runs the command with sh")
@pytest.mark.parametrize("linked", [False, True], ids=["directory", "link"])
async def test_agent_log_dir_command_leaves_a_directory_the_image_has(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, linked: bool
) -> None:
    """A directory at the path, or a link to one, keeps its mode and what it holds."""
    sandbox = _HostShellSandbox(tmp_path)
    shipped = tmp_path / "private" if linked else sandbox.agent_dir
    shipped.mkdir(parents=True)
    shipped.chmod(0o700)
    (shipped / "earlier.log").write_text("kept", encoding="utf-8")
    if linked:
        sandbox.agent_dir.parent.mkdir()
        sandbox.agent_dir.symlink_to(shipped)

    with caplog.at_level(logging.WARNING, logger=SETUP_LOGGER):
        await _setup(sandbox)

    assert stat.S_IMODE(shipped.stat().st_mode) == 0o700
    assert [p.name for p in shipped.iterdir()] == ["earlier.log"]
    assert sandbox.agent_dir.is_symlink() == linked
    assert _warnings(caplog) == []


@pytest.mark.skipif(sys.platform == "win32", reason="runs the command with sh")
@pytest.mark.parametrize("shipped", [True, False], ids=["directory", "missing"])
async def test_agent_log_dir_command_runs_no_mkdir_for_a_directory_the_image_has(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, shipped: bool
) -> None:
    """An image whose ``mkdir`` fails is told so only when the directory is missing."""
    failing = tmp_path / "bin" / "mkdir"
    failing.parent.mkdir()
    failing.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
    failing.chmod(0o755)
    sandbox = _HostShellSandbox(tmp_path)
    sandbox.env["PATH"] = f"{failing.parent}{os.pathsep}{sandbox.env['PATH']}"
    if shipped:
        sandbox.agent_dir.mkdir(parents=True)

    with caplog.at_level(logging.WARNING, logger=SETUP_LOGGER):
        await _setup(sandbox)

    assert sandbox.agent_dir.is_dir() == shipped
    assert sandbox.commands == (1 if shipped else 2)
    assert len(_warnings(caplog)) == (0 if shipped else 1)


async def test_agent_log_dir_warning_keeps_a_reason_short_and_on_one_line(
    scripted_sandbox: type[_ScriptedSandbox], caplog: pytest.LogCaptureFixture
) -> None:
    """A reason is cut to 200 characters, its line breaks and controls escaped."""
    head = "mkdir: no\nWARNING: a line of the image's own\n\x1b[2J"
    printed = head + "A" * 5000
    scripted_sandbox.answers = {
        None: ExecResult(False, 1, "", printed),
        "root": SandboxUserUnsupportedError(printed),
    }

    with caplog.at_level(logging.WARNING, logger=SETUP_LOGGER):
        await _setup(scripted_sandbox())

    [warning] = _warnings(caplog)
    assert warning.isprintable()
    assert warning.count("mkdir: no\\nWARNING: a line of the image's own") == 2
    # The default user's reason keeps the most: the other one starts with
    # the name of the error.
    kept = 200 - len(head)
    assert "A" * kept in warning
    assert "A" * (kept + 1) not in warning


@pytest.mark.skipif(sys.platform == "win32", reason="runs the command with sh")
@pytest.mark.parametrize("dangling", [False, True], ids=["file", "dangling_link"])
async def test_agent_log_dir_command_warns_when_the_path_is_no_directory(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, dangling: bool
) -> None:
    """A file at the path, or a link to nothing, is left there and reported."""
    sandbox = _HostShellSandbox(tmp_path)
    sandbox.agent_dir.parent.mkdir()
    if dangling:
        sandbox.agent_dir.symlink_to(tmp_path / "nowhere")
    else:
        sandbox.agent_dir.write_text("a file", encoding="utf-8")

    with caplog.at_level(logging.WARNING, logger=SETUP_LOGGER):
        await _setup(sandbox)

    assert not sandbox.agent_dir.is_dir()
    assert sandbox.agent_dir.is_symlink() == dangling
    [warning] = _warnings(caplog)
    assert "Could not create /logs/agent" in warning


async def _setup_separate(sandbox: RootedSandbox, *, separate: bool = True) -> None:
    """Run the setup solver for one sample in ``sandbox``."""
    state = Mock(spec=TaskState)
    state.metadata = {"task_name": "my-task"}
    if separate:
        state.metadata["verifier_plan"] = {"version": 1}
    # The provider check has its own tests, against a registered provider.
    with (
        patch("inspect_harbor._harbor.setup.sandbox", return_value=sandbox),
        patch("inspect_harbor._harbor.verifier_sandbox.check_sample_provider"),
    ):
        await harbor_setup()(state, Mock())


@NEEDS_POSIX_HOST
@pytest.mark.parametrize(
    ("failing", "tried", "created", "warned"),
    [
        pytest.param([], [None], True, False, id="default-user"),
        pytest.param([None], [None, "root"], True, False, id="root-after-default"),
        pytest.param([None, "root"], [None, "root"], False, True, id="neither"),
    ],
)
async def test_artifacts_directory_is_created_before_the_agent_runs(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    failing: list[str | None],
    tried: list[str | None],
    created: bool,
    warned: bool,
) -> None:
    """Default user first, root only if that fails, and a warning if neither works."""
    sandbox = RootedSandbox(tmp_path / "agent")
    denied = ExecResult(False, 1, "", "mkdir: Permission denied")

    def on_exec(cmd: list[str]) -> ExecResult[str] | None:
        if cmd[-1] != "/logs/artifacts":
            return None
        user = sandbox.calls[-1][1]
        return denied if user in failing else None

    sandbox.on_exec = on_exec

    with caplog.at_level(logging.WARNING, logger="inspect_harbor._harbor.setup"):
        await _setup_separate(sandbox)

    assert [u for cmd, u in sandbox.calls if cmd[-1] == "/logs/artifacts"] == tried
    artifacts = sandbox.path("/logs/artifacts")
    assert artifacts.is_dir() is created
    if created:
        assert stat.S_IMODE(artifacts.stat().st_mode) == 0o777
    assert ("Could not create /logs/artifacts" in caplog.text) is warned


@NEEDS_POSIX_HOST
async def test_setup_touches_only_separate_mode_samples(tmp_path: Path) -> None:
    """A shared-mode sample gets none of the separate-mode setup commands."""
    sandbox = RootedSandbox(tmp_path / "agent")
    await _setup_separate(sandbox, separate=False)
    assert [cmd[-1] for cmd, _ in sandbox.calls] == ["/logs/agent"]


@NEEDS_POSIX_HOST
async def test_agent_image_without_tar_fails_before_the_solver(tmp_path: Path) -> None:
    """Artifacts move with ``tar``, so its absence is reported up front."""
    sandbox = RootedSandbox(tmp_path / "agent")
    sandbox.on_exec = lambda cmd: (
        ExecResult(False, 1, "", "") if "command -v tar" in cmd[2] else None
    )

    with pytest.raises(MissingTarError, match="'my-task' has no `tar`"):
        await _setup_separate(sandbox)

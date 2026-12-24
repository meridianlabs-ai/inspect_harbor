"""Tests for the setup solver that runs before a Harbor task's solver."""

import logging
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any, ClassVar, cast, override
from unittest.mock import Mock, patch

import pytest
from helpers import make_task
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

    @override
    async def exec(
        self, cmd: list[str], *args: Any, user: str | None = None, **kwargs: Any
    ) -> ExecResult[str]:
        if cmd[-1] != "/logs/agent":
            return _OK
        type(self).calls.append(f"exec as {user}")
        answer = self.answers.get(user, _OK)
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def scripted_sandbox() -> type[_ScriptedSandbox]:
    """The scripted sandbox with every command succeeding and nothing recorded."""
    _ScriptedSandbox.answers = {}
    _ScriptedSandbox.calls = []
    return _ScriptedSandbox


def _state() -> TaskState:
    """A sample of a single-service task, as the setup solver is given it."""
    return cast(TaskState, Mock(metadata={"task_name": "my-task"}))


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
def test_setup_runs_in_every_task_before_the_solver(
    scripted_sandbox: type[_ScriptedSandbox],
    tmp_path: Path,
    answers: dict[str | None, ExecResult[str] | Exception],
    expected: list[str],
) -> None:
    """``/logs/agent`` is asked for before the solver of a single-service task.

    The solver here replaces the task's own. A sandbox that cannot create
    the directory still runs the solver and the scorer.
    """
    scripted_sandbox.answers = answers
    calls = scripted_sandbox.calls
    task = _compose_task(tmp_path, _SINGLE_SERVICE_COMPOSE, calls)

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
    that carries both reasons, and returns.
    """
    scripted_sandbox.answers = answers

    with caplog.at_level(logging.WARNING, logger=SETUP_LOGGER):
        await _setup(scripted_sandbox())

    assert scripted_sandbox.calls == [f"exec as {user}" for user in users]
    messages = [r.getMessage() for r in caplog.records if r.name == SETUP_LOGGER]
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
    """

    def __init__(self, root: Path) -> None:
        super().__init__()
        self.agent_dir = root / "logs" / "agent"

    @override
    async def exec(self, cmd: list[str], *args: Any, **kwargs: Any) -> ExecResult[str]:
        assert cmd[-1] == "/logs/agent"
        done = subprocess.run(
            [*cmd[:-1], str(self.agent_dir)],
            capture_output=True,
            text=True,
            check=False,
        )
        return ExecResult(
            done.returncode == 0, done.returncode, done.stdout, done.stderr
        )


@pytest.mark.skipif(sys.platform == "win32", reason="runs the command with sh")
@pytest.mark.parametrize("existing", [False, True], ids=["absent", "present"])
async def test_agent_log_dir_command_makes_a_directory_any_user_can_write(
    tmp_path: Path, existing: bool
) -> None:
    """The command creates the directory and its parent, and opens it to every user.

    A directory that is already there keeps what it holds.
    """
    sandbox = _HostShellSandbox(tmp_path)
    if existing:
        sandbox.agent_dir.mkdir(parents=True, mode=0o700)
        (sandbox.agent_dir / "earlier.log").write_text("kept", encoding="utf-8")

    await _setup(sandbox)

    assert stat.S_IMODE(sandbox.agent_dir.stat().st_mode) == 0o777
    assert [p.name for p in sandbox.agent_dir.iterdir()] == (
        ["earlier.log"] if existing else []
    )

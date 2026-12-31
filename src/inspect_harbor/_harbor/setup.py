"""Setup steps that run in a Harbor task's sandbox before the solver."""

import logging
from collections.abc import Awaitable, Callable

from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import (
    LimitExceededError,
    SandboxEnvironment,
    SandboxUnavailableError,
    sandbox,
)
from inspect_ai.util._sandbox.context import sandbox_environments_context_var
from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy

from inspect_harbor._harbor.paths import EnvironmentPaths
from inspect_harbor._harbor.sandbox_utils import exec_in_root_dir, probe_tar

logger = logging.getLogger(__name__)

# Creates the directory given as ``$1`` with mode 0777, unless a directory, or
# a link to one, is already there.
_CREATE_DIR_SCRIPT = '[ -d "$1" ] || mkdir -p -m 0777 -- "$1"'

# The time limit, in seconds, given to each run of that script.
_CREATE_DIR_TIMEOUT = 60

# The most characters of a failed run's reason that the warning carries.
_REASON_CHARS = 200

ENVIRONMENT_SERVICES_METADATA_KEY = "environment_services"
"""Sample metadata key listing the services of a multi-service environment.

Only set for an environment that runs more than one service; the value is
the list of service names, the agent's service first.
"""


class EnvironmentServicesError(RuntimeError):
    """Raised when services a task's environment declares have no sandbox."""


@solver
def harbor_setup() -> Solver:
    """Solver that prepares and checks a sample's sandbox before the agent runs.

    Attached to every task through ``Task(setup=...)``, so it runs ahead of
    the task's solver and of any solver that replaces it.
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:  # noqa: ARG001
        for step in _SETUP_STEPS:
            await step(state)
        return state

    return solve


async def _check_environment_services(state: TaskState) -> None:
    """Fail the sample unless every declared service has a sandbox.

    The sandbox that runs a sample can differ from the one the task was
    loaded for (``--sandbox`` or a task-level sandbox replaces it), so the
    load-time checks cannot vouch for it. Running the agent without
    services the task depends on would produce misleading scores.

    Services are matched by name against the sandboxes the sample started,
    not looked up with ``sandbox(name)``: that call resolves ``"default"`` to
    the sample's default sandbox whatever it is called, which would hide a
    missing service of that name. The exception is the agent's service: a
    provider may call its sandbox ``default`` rather than by the service's
    name, so a sandbox called ``default`` that is no declared service counts
    as the agent's.

    Inspect's Docker provider (and any provider that subclasses its sandbox
    class) checks the state of every service itself: it fails the sample
    when a service fails to start, and gives no sandbox to a service that
    ran to completion with exit code 0, such as a one-shot seeding or
    migration service. On such a sandbox a declared service without a
    sandbox is therefore not an error. Every other provider is checked in
    full.
    """
    services: list[str] = state.metadata.get(ENVIRONMENT_SERVICES_METADATA_KEY) or []
    started = list(sandbox_environments_context_var.get(None) or {})
    present = set(started)
    if services and "default" in present and "default" not in services:
        present.add(services[0])
    missing = [name for name in services if name not in present]
    if not missing:
        return

    task_name = state.metadata.get("task_name")
    try:
        checks_service_state = _is_docker_sandbox(sandbox())
    except ProcessLookupError:
        # No sandbox at all: always an error.
        checks_service_state = False
    if checks_service_state:
        logger.info(
            "Task %r declares services %s; %s have no sandbox. The Docker "
            "sandbox checks service state itself, so the sample continues.",
            task_name,
            services,
            missing,
        )
        return
    raise EnvironmentServicesError(
        f"The environment of task {task_name!r} declares "
        f"services {services}, but the sandbox did not start {missing} "
        f"(it started only {started}). "
        "Run the task on a sandbox that starts every service of a "
        "multi-service environment."
    )


async def _create_agent_logs_dir(state: TaskState) -> None:  # noqa: ARG001
    """Create ``/logs/agent`` with mode 0777 before the solver runs.

    Harbor gives a task this directory from the start, so an agent or a
    solution script may write its logs there. A directory the image already
    has at the path, or a link to one, is left as it is. A missing one is
    created as the image's default user. Root is tried only when that fails,
    because on some sandbox providers a user switch needs ``sudo`` or ``su``
    in the image. When both attempts fail, a warning is logged, with the
    start of each attempt's reason, and the sample runs. A sample limit or an
    unavailable sandbox is raised as it is.
    """
    agent_dir = str(EnvironmentPaths().agent_dir)
    command = ["sh", "-c", _CREATE_DIR_SCRIPT, "sh", agent_dir]
    failures: list[str] = []
    for user in (None, "root"):
        try:
            result = await sandbox().exec(
                command, user=user, timeout=_CREATE_DIR_TIMEOUT
            )
        except (LimitExceededError, SandboxUnavailableError):
            raise
        except Exception as e:  # a timeout, or a sandbox that cannot switch user
            failures.append(f"{type(e).__name__}: {e}")
            continue
        if result.success:
            return
        failures.append(result.stderr.strip() or f"exit code {result.returncode}")
    # Inspect puts the sample's id in front of the message. A reason can be
    # text the image printed, so it is cut and written with ``%r``, which
    # escapes its line breaks.
    logger.warning(
        "Could not create %s in the sandbox before the solver runs, as the "
        "image's default user (%r) or as root (%r)",
        agent_dir,
        *(reason[:_REASON_CHARS] for reason in failures),
    )


def _is_docker_sandbox(environment: SandboxEnvironment) -> bool:
    """Whether a live sandbox is an instance of Inspect's Docker sandbox class.

    Decided from the object's type, so no connection to the sandbox is made.
    """
    while isinstance(environment, SandboxEnvironmentProxy):
        environment = environment._sandbox  # pyright: ignore[reportPrivateUsage]
    return isinstance(environment, DockerSandboxEnvironment)


# Steps run in order for every sample; add further setup steps here.
_SETUP_STEPS: list[Callable[[TaskState], Awaitable[None]]] = [
    _check_environment_services,
    _create_agent_logs_dir,
]


async def _check_verifier_provider(state: TaskState) -> None:
    """Fail a separate-mode sample whose live provider cannot run its verifier.

    Loading checks the provider the task was loaded for. A sandbox given to
    the eval or the task replaces it, so the provider the sample is really
    running on is checked here, before the agent runs, and with the same
    error as at scoring.
    """
    if not _has_separate_verifier(state):
        return
    # Imported here because verifier_sandbox imports converters, which
    # imports this module.
    from inspect_harbor._harbor.verifier_sandbox import check_sample_provider

    check_sample_provider()


async def _check_agent_has_tar(state: TaskState) -> None:
    """Fail the sample when a separate-mode task's agent image has no ``tar``.

    Artifacts are moved to the verifier's sandbox with ``tar``. Checked
    before the agent starts, so that an image without it is reported as what
    it is: once the agent has run, a missing ``tar`` only means that
    artifacts are not transferred.
    """
    if not _has_separate_verifier(state):
        return
    await probe_tar(
        sandbox(), f"The agent's sandbox for task {state.metadata.get('task_name')!r}"
    )


async def _create_artifacts_dir(state: TaskState) -> None:
    """Create ``/logs/artifacts`` for a separate-mode task, before the agent runs."""
    if not _has_separate_verifier(state):
        return
    await create_artifacts_dir(state.metadata.get("task_name"))


async def create_artifacts_dir(task_name: object) -> None:
    """Make sure the agent's sandbox has a world-writable ``/logs/artifacts``.

    The directory is always collected for the verifier, and the agent and
    the collect hooks may write to it as any user, so it is world-writable.
    Created as the image's default user; as root only when that fails, since
    a user switch is not available in every sandbox. A sandbox where neither
    works still runs: a warning is logged and the directory is then missing
    unless the agent creates it, which the score reports. A symbolic link
    found at the path is left as it is, and what it points to is not opened
    up.

    Args:
        task_name: The task's name, for the warning.
    """
    artifacts_dir = str(EnvironmentPaths().artifacts_dir)
    command = [
        "sh",
        "-c",
        '[ -L "$1" ] || { mkdir -p -- "$1" && chmod 0777 -- "$1"; }',
        "sh",
        artifacts_dir,
    ]
    failures: list[str] = []
    for user in (None, "root"):
        try:
            # Run again at scoring, when the agent may have removed the
            # image's working directory.
            result = await exec_in_root_dir(sandbox(), command, user=user, timeout=60)
        except LimitExceededError:
            raise
        except Exception as exc:  # e.g. the sandbox cannot switch user
            failures.append(f"{type(exc).__name__}: {exc}")
            continue
        if result.returncode == 0:
            return
        failures.append(result.stderr.strip() or f"exit {result.returncode}")
    logger.warning(
        "Could not create %s in the agent's sandbox for task %r, as the default "
        "user or as root: %s",
        artifacts_dir,
        task_name,
        "; ".join(failures),
    )


def _has_separate_verifier(state: TaskState) -> bool:
    """Whether the sample carries a plan for a separate verifier."""
    # Imported here because verifier_plan imports converters, which imports
    # this module.
    from inspect_harbor._harbor.verifier_plan import VERIFIER_PLAN_METADATA_KEY

    return VERIFIER_PLAN_METADATA_KEY in state.metadata


# Steps for tasks with a separate verifier; each is a no-op for other tasks.
_SETUP_STEPS.extend(
    [_check_verifier_provider, _check_agent_has_tar, _create_artifacts_dir]
)

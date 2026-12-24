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

"""Solvers for Harbor tasks in Inspect AI."""

import logging
from pathlib import Path

from inspect_ai.agent import as_solver, react
from inspect_ai.model import CompactionEdit
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.tool import bash, python, update_plan
from inspect_ai.util import sandbox

from inspect_harbor._harbor.sandbox_utils import (
    copy_directory_to_sandbox,
    host_env_allow_from_metadata,
    resolve_env_vars,
    resolve_exec_user,
)

logger = logging.getLogger(__name__)

# The ``task.toml`` setting both solvers take their user from.
_AGENT_USER_SETTING = "[agent].user"


class CopySolutionDirError(Exception):
    """Raised when failing to copy the solution directory to the sandbox."""


@solver
def default_agent() -> Solver:
    """Solver ``harbor()`` uses when the eval names none: a ReAct agent.

    The agent has ``bash``, ``python`` and ``update_plan``. A task can name the
    user its agent runs as (``[agent].user``), and that differs from sample to
    sample, so the agent is built for each sample and its ``bash`` and
    ``python`` tools run their commands as that user. The user is tried in
    the sandbox before the model is called (see ``resolve_exec_user``).
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        user = await resolve_exec_user(
            state.metadata.get("agent_user"), setting=_AGENT_USER_SETTING
        )
        agent = react(
            tools=[
                bash(timeout=300, user=user),
                python(timeout=300, user=user),
                update_plan(),
            ],
            compaction=CompactionEdit(),
        )
        return await as_solver(agent)(state, generate)

    return solve


@solver
def oracle() -> Solver:
    """Solver that runs the reference solution script instead of using an LLM.

    A script that exits with a non-zero code is logged as a warning, and the
    sample goes on to scoring: Harbor records such an exit and still counts
    the reward.
    """

    async def solve(state: TaskState, generate: Generate) -> TaskState:  # noqa: ARG001
        solution_dir = state.metadata.get("solution_dir")
        solve_path = state.metadata.get("solve_path")

        if not solution_dir:
            raise CopySolutionDirError("solution_dir not found in metadata")
        if not solve_path:
            raise CopySolutionDirError("solve_path not found in metadata")

        solution_dir = Path(solution_dir)
        solve_path = Path(solve_path)

        # Only the host variables the person running the eval allowed are read.
        solution_env_raw = state.metadata.get("solution_env", {})
        solution_env = (
            resolve_env_vars(
                solution_env_raw,
                allow=host_env_allow_from_metadata(state.metadata),
                table="`[solution].env`",
                task_name=state.metadata.get("task_name"),
            )
            if solution_env_raw
            else None
        )

        # Before anything is copied in: the task's user is tried here, as it
        # is for the default agent.
        user = await resolve_exec_user(
            state.metadata.get("agent_user"), setting=_AGENT_USER_SETTING
        )

        if not solution_dir.exists():
            raise CopySolutionDirError(f"Solution directory not found: {solution_dir}")

        try:
            await copy_directory_to_sandbox(solution_dir, "/solution")
        except Exception as e:
            raise CopySolutionDirError(
                f"Failed to copy solution to sandbox: {e}"
            ) from e

        try:
            relative_solve = solve_path.relative_to(solution_dir)
            container_solve_path = f"/solution/{relative_solve}".replace("\\", "/")
        except ValueError as e:
            raise CopySolutionDirError(
                f"Solve path {solve_path} is not relative to solution directory {solution_dir}"
            ) from e

        result = await sandbox().exec(
            ["bash", "-l", container_solve_path],
            env=solution_env,
            user=user,
        )
        if result.returncode != 0:
            # Inspect puts the sample's id in front of the message. The
            # script's output is left out: it can hold [solution].env values.
            logger.warning(
                "The oracle's solution script exited with code %s", result.returncode
            )

        # We don't cleanup /solution directory: some tasks require the scorer to access
        # files written by the oracle to this directory (e.g., harbor-datasets/ds1000).
        # Reference: https://github.com/laude-institute/harbor-datasets/blob/2f82ff5/datasets/ds1000/0/solution/solve.sh
        return state

    return solve

"""Scorer for Harbor tasks in Inspect AI."""

import json
import logging
import math
import os
import re
import shlex
from contextlib import AbstractContextManager, nullcontext
from pathlib import Path
from typing import Any, Literal

import anyio
from inspect_ai.log import transcript
from inspect_ai.scorer import Score, Scorer, Target, accuracy, scorer, stderr
from inspect_ai.solver import TaskState
from inspect_ai.util import (
    ExecResult,
    LimitExceededError,
    SandboxEnvironment,
    sandbox,
    span,
)
from inspect_ai.util._sandbox import SandboxTimeoutError

from inspect_harbor._harbor.converters import _user_to_str
from inspect_harbor._harbor.models import MAIN_SERVICE_NAME, TaskConfig
from inspect_harbor._harbor.paths import EnvironmentPaths
from inspect_harbor._harbor.sandbox_utils import (
    cleanup_sandbox_directories,
    copy_directory_to_sandbox,
    host_env_allow_from_metadata,
    live_provider_name,
    resolve_env_vars_with_sources,
    sample_sandbox_count,
    unwrap_sandbox,
)

logger = logging.getLogger(__name__)

# ``TEST_DIR`` is a Terminal-Bench convention some verifier scripts rely on.
_DEFAULT_VERIFIER_ENV: dict[str, str] = {
    "TEST_DIR": str(EnvironmentPaths().tests_dir),
}

# A host value shorter than this is not scrubbed from verifier output:
# replacing short strings would mangle output that only happens to contain them.
_MIN_SECRET_LENGTH = 8

# The test script's transcript record keeps the tail of each output stream;
# the whole (scrubbed) output is in ``Score.explanation``.
_RECORD_OUTPUT_LINES = 20
_RECORD_OUTPUT_CHARS = 4000

# How much of a reward file an error message may quote.
_ERROR_EXCERPT_CHARS = 200

# Clean-up after a failed or cancelled scoring run is bounded, so the run's
# error is reported even when the sandbox has stopped answering.
_CLEANUP_TIMEOUT_SEC = 30
_SCORING_DIRS = ("/tests", "/logs/verifier", "/logs/artifacts")

_SOURCE = "harbor_scorer"

# How a [verifier].env value read from the host environment reaches the test
# script depends on the sandbox provider (maintainer decision, 2026-12-15):
#
# - exec standard input, as ``export`` lines read by the script's shell, on
#   providers that hand exec input to the process as a stream. The value is
#   then on no command line and in no exec environment.
# - the exec environment, on providers where exec input is staged as a file
#   in the sandbox and the exec environment is sent with the exec request.
# - not at all, on those providers' multi-service environments, where exec
#   input is staged as a file and the exec environment is part of a command
#   line inside the sandbox's host machine: the test script is not run unless
#   ``_ALLOW_EXPOSED_ENV`` is set.
#
# A provider that is not known here gets standard input and a warning.
_STDIN_PROVIDERS = frozenset({"docker", "modal"})
_STAGED_INPUT_PROVIDERS = frozenset({"daytona", "e2b"})
_ALLOW_EXPOSED_ENV = "INSPECT_HARBOR_ALLOW_EXPOSED_VERIFIER_ENV"
# The sandbox classes of the staged-input providers are found by where they
# are defined, since their package is not a dependency and is not imported.
_STAGED_INPUT_PACKAGE = "inspect_sandboxes"
_MULTI_SERVICE_MARKER = "dind"

# Warnings given once per eval run, as (run id, warning) pairs.
_warned: set[tuple[str | None, str]] = set()

# On the standard-input route the last line sets a marker: a script must not
# be graded without the variables its task asked for.
_SHELL_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ENV_MARKER = "_INSPECT_HARBOR_VERIFIER_ENV"
_ENV_NOT_RECEIVED = "verifier environment was not received on standard input"
_ENV_NOT_RECEIVED_EXIT = 97
_READ_ENV_FROM_STDIN = (
    'eval "$(cat)"\n'
    f'if [ "${{{_ENV_MARKER}:-}}" != 1 ]; then '
    f'echo "{_ENV_NOT_RECEIVED}" >&2; exit {_ENV_NOT_RECEIVED_EXIT}; fi\n'
    f"unset {_ENV_MARKER}\n"
    "exec </dev/null\n"
)


class CopyTestsDirError(Exception):
    """Raised when failing to copy the tests directory to the sandbox."""


class VerifierOutputParseError(Exception):
    """Raised when parsing rewards from output files (text or JSON) fails."""


class RewardFileNotFoundError(FileNotFoundError):
    """Raised when neither a text nor JSON reward file exists at expected locations."""


class RewardFileEmptyError(Exception):
    """Raised when a reward file exists but contains no data."""


class VerifierExecError(Exception):
    """Raised when the test script could not be run with its host variables."""


@scorer(metrics=[accuracy(), stderr()])
def harbor_scorer(
    default_verifier_timeout_sec: int = 600,
) -> Scorer:
    """Scorer for Harbor tasks.

    Copies test files to the sandbox at scoring time (after agent submission),
    runs the test script, reads the reward file to determine the score, and
    cleans up scoring files to ensure a clean state for subsequent attempts.

    Args:
        default_verifier_timeout_sec: Default timeout if not in metadata. Defaults to 600s.

    Returns:
        Scorer that copies tests, runs them, returns the score, and cleans up.
    """

    async def score(state: TaskState, target: Target) -> Score:  # noqa: ARG001
        tests_dir = state.metadata.get("tests_dir")
        test_path = state.metadata.get("test_path")

        if not tests_dir:
            raise CopyTestsDirError("tests_dir not found in metadata")
        if not test_path:
            raise CopyTestsDirError("test_path not found in metadata")

        tests_dir = Path(tests_dir)
        test_path = Path(test_path)
        verifier_timeout_sec = state.metadata.get(
            "verifier_timeout_sec", default_verifier_timeout_sec
        )

        if not tests_dir.exists():
            raise CopyTestsDirError(f"Tests directory not found: {tests_dir}")

        # Clean-up sits in a ``finally`` so a failed or cancelled grading run
        # (a scoring timeout, say) still leaves a clean state for the next
        # attempt.
        async with span("verifier"):
            graded = False
            try:
                result = await _run_verifier(
                    state, tests_dir, test_path, int(verifier_timeout_sec)
                )
                graded = True
                return result
            finally:
                await _cleanup_verifier_files(graded=graded)

    return score


async def _run_verifier(
    state: TaskState, tests_dir: Path, test_path: Path, timeout: int
) -> Score:
    """Upload the tests, run the test script and read the reward.

    Args:
        state: Task state whose metadata holds the task's verifier settings.
        tests_dir: Local tests directory, uploaded to ``/tests``.
        test_path: Local path of the test script inside ``tests_dir``.
        timeout: Time limit for the test script, in seconds.

    Returns:
        The score, with the test script's scrubbed output as its explanation.

    Raises:
        CopyTestsDirError: When the tests cannot be uploaded.
    """
    try:
        await copy_directory_to_sandbox(tests_dir, "/tests")
    except Exception as e:
        raise CopyTestsDirError(f"Failed to copy tests to sandbox: {e}") from e

    try:
        relative_test_path = test_path.relative_to(tests_dir)
        container_test_path = f"/tests/{relative_test_path}".replace("\\", "/")
    except ValueError as e:
        raise CopyTestsDirError(
            f"Test path {test_path} is not relative to tests directory {tests_dir}"
        ) from e

    # Create Harbor's standard log directories. Harbor bind-mounts
    # /logs/artifacts and chmods it world-writable so collect hooks running
    # as a non-root user can write there; mirror that here.
    await sandbox().exec(["mkdir", "-p", "/logs/agent"])
    await sandbox().exec(["mkdir", "-p", "/logs/verifier"])
    await sandbox().exec(
        ["sh", "-c", "mkdir -p /logs/artifacts && chmod 0777 /logs/artifacts"]
    )

    # Run [[verifier.collect]] hooks to gather artifacts (e.g. model.patch)
    harbor_config = state.metadata.get("harbor_config")
    if harbor_config:
        await _run_verifier_collect(harbor_config)

    # Like Harbor, only score a reward written by this run of test.sh: the
    # agent shares this container and could have left a reward file behind.
    await _remove_reward_files()

    # Only the host variables the person running the eval allowed are read.
    resolved_user_env, host_names = resolve_env_vars_with_sources(
        state.metadata.get("verifier_env") or {},
        allow=host_env_allow_from_metadata(state.metadata),
        table="`[verifier].env`",
        task_name=state.metadata.get("task_name"),
    )
    verifier_env = {**_DEFAULT_VERIFIER_ENV, **resolved_user_env}
    host_env = {name: verifier_env[name] for name in sorted(host_names)}
    secrets = {
        name: value
        for name, value in host_env.items()
        if len(value) >= _MIN_SECRET_LENGTH
    }
    verifier_user = state.metadata.get("verifier_user")
    # Decided before anything of the test script's is run, so a refusal
    # leaves it unrun.
    route = _host_env_route(sandbox()) if host_env else "stdin"

    # Exec the script directly, as Harbor's verifier does, so its shebang
    # picks the interpreter. Harbor chmods as root; we only switch user when
    # the task sets [verifier].user, because on some Inspect sandbox
    # providers a user switch needs sudo or su in the image, and a task
    # without a verifier user never needed either. A script that still is
    # not executable runs under bash, as it always did here, and so does
    # one the kernel cannot exec where the image has bash (see
    # ``_run_command``).
    script = shlex.quote(container_test_path)
    run = _run_command(container_test_path)
    if verifier_user is None:
        command = f"chmod +x {script} 2>/dev/null; {run}"
    else:
        await sandbox().exec(["chmod", "+x", container_test_path], user="root")
        command = run
    result = await _run_test_script(
        sandbox(),
        command,
        env_vars={k: v for k, v in verifier_env.items() if k not in host_env},
        host_env=host_env,
        route=route,
        user=verifier_user,
        timeout=timeout,
        secrets=secrets,
    )

    reward_value, reward_dict = await _parse_reward_file(result.returncode, secrets)
    passed = reward_value > 0

    return Score(
        value=reward_value,
        answer="PASS" if passed else "FAIL",
        explanation=(
            f"Test exit code: {result.returncode}\n\n"
            f"stdout:\n{_scrub(result.stdout, secrets)}\n\n"
            f"stderr:\n{_scrub(result.stderr, secrets)}"
        ),
        metadata={"reward_dict": reward_dict} if reward_dict else None,
    )


def _run_command(container_test_path: str) -> str:
    """Build the shell command that runs a task's test script.

    The script is exec'd directly when its first line is a shebang, so the
    shebang picks the interpreter. The kernel cannot exec a script without
    one, and the shell that called it then runs the file itself. Under Harbor
    that shell is bash (its environments wrap a command in ``bash -c``); here
    it is ``sh``, which is dash on Debian and Ubuntu images. Such a script is
    handed to bash as a command, which does what Harbor's shell does: bash
    runs a script and execs a binary. An image without bash keeps what it
    had before: ``sh`` runs the script. A script that is not executable
    runs under bash, as it always did.

    Args:
        container_test_path: Path of the test script in the sandbox.

    Returns:
        A command line for ``sh -c``.
    """
    script = shlex.quote(container_test_path)
    # ``read`` assigns to a variable the script would inherit if the task had
    # exported one of the same name, so the name is one no task uses.
    first = "_inspect_harbor_first_line"
    return (
        f"if [ -x {script} ]; then IFS= read -r {first} < {script}; "
        f"case \"${first}\" in '#!'*) {script} ;; "
        f"*) if command -v bash >/dev/null 2>&1; "
        f"then bash -c '\"$0\"' {script}; else {script}; fi ;; esac; "
        f"else bash {script}; fi"
    )


async def _run_test_script(
    env: SandboxEnvironment,
    command: str,
    *,
    env_vars: dict[str, str],
    host_env: dict[str, str],
    route: Literal["stdin", "env"] = "stdin",
    user: str | None,
    timeout: int,
    secrets: dict[str, str],
) -> ExecResult[str]:
    """Run the test script, keeping host values out of logs and the transcript.

    On the ``"stdin"`` route, values read from the host environment are not
    passed as exec environment: the script's shell reads them as ``export``
    lines from standard input, and the script itself then runs with standard
    input closed. On the ``"env"`` route they are passed as exec environment
    with the others. Either way the exec's own sandbox event is switched off
    and one record is written in its place: the command, user, timeout and
    exit code, the environment variable names with their values redacted, and
    the tail of the scrubbed output.

    Args:
        env: Sandbox to run in.
        command: Shell command that runs the test script.
        env_vars: Variables whose values are written in the task, passed as
            exec environment.
        host_env: Variables whose values were read from the host environment.
        route: How ``host_env`` reaches the script; see ``_host_env_route``.
        user: User to run as, or None for the sandbox's default user.
        timeout: Time limit in seconds.
        secrets: Values to scrub from recorded output and error messages, by
            variable name.

    Returns:
        The command's result, with its output as the script wrote it.

    Raises:
        ValueError: When a host variable's name cannot be exported by a
            shell, on the ``"stdin"`` route.
        TimeoutError: When the exec times out and ``host_env`` is not empty.
            The error keeps its type (Inspect's ``SandboxTimeoutError``, with
            its ``reason``, when that is what the exec raised); its message
            is scrubbed and it carries no partial output.
        VerifierExecError: When the exec fails in any other way and
            ``host_env`` is not empty (the message is scrubbed), when the
            script's shell did not receive the host variables, or when
            ``host_env`` is not empty and sandbox events cannot be switched
            off.
    """
    stdin: str | None = None
    via_stdin = bool(host_env) and route == "stdin"
    if host_env and not via_stdin:
        env_vars = {**env_vars, **host_env}
    if via_stdin:
        for name in host_env:
            if not _SHELL_NAME.fullmatch(name):
                raise ValueError(
                    f"[verifier].env variable {name!r} takes its value from the "
                    "host environment, so its name must be a valid shell "
                    "variable name"
                )
        command = _READ_ENV_FROM_STDIN + command
        stdin = "".join(
            f"export {name}={shlex.quote(value)}\n" for name, value in host_env.items()
        )
        stdin += f"{_ENV_MARKER}=1\n"
    cmd = ["sh", "-c", command]

    record: dict[str, Any] = {
        "action": "exec",
        "cmd": shlex.join(cmd),
        "user": user,
        "timeout": timeout,
        "env": dict.fromkeys(sorted({*env_vars, *host_env}), "[redacted]"),
    }
    # A failure is raised after the ``except`` block has ended, so the new
    # exception does not carry the original one as its context.
    outcome: ExecResult[str] | Exception
    no_events = _without_sandbox_events(env, required=bool(host_env))
    try:
        with no_events:
            outcome = await env.exec(
                cmd, input=stdin, env=env_vars, user=user, timeout=timeout
            )
    except Exception as exc:
        transcript().info({**record, "error": type(exc).__name__}, source=_SOURCE)
        if not host_env or isinstance(exc, LimitExceededError):
            raise
        message = _scrub(str(exc), secrets)
        if isinstance(exc, SandboxTimeoutError):
            # Sample handling tells a sandbox timeout from any other, so the
            # type and the provider's ``reason`` are kept. The partial output
            # is not: it may end part-way through a value.
            outcome = SandboxTimeoutError(message)
            outcome.reason = getattr(exc, "reason", None)
        elif isinstance(exc, TimeoutError):
            outcome = TimeoutError(message)
        else:
            outcome = VerifierExecError(f"{type(exc).__name__}: {message}")
    if isinstance(outcome, Exception):
        raise outcome
    result = outcome

    transcript().info(
        {
            **record,
            "returncode": result.returncode,
            "stdout": _tail(_scrub(result.stdout, secrets)),
            "stderr": _tail(_scrub(result.stderr, secrets)),
        },
        source=_SOURCE,
    )
    if (
        via_stdin
        and result.returncode == _ENV_NOT_RECEIVED_EXIT
        and _ENV_NOT_RECEIVED in result.stderr
    ):
        raise VerifierExecError(
            f"The test script was not run: its {_ENV_NOT_RECEIVED}."
        )
    return result


async def _cleanup_verifier_files(*, graded: bool) -> None:
    """Remove the scoring directories, however scoring ended.

    After a graded run the clean-up has no time limit: the next attempt must
    not find this one's tests or reward files. After a run that failed or was
    cancelled, and when the clean-up itself is cancelled, it is bounded, so a
    sandbox that has stopped answering cannot keep the run's error from being
    reported, and shielded, because a cancelled scope would otherwise cancel
    its sandbox calls. A clean-up failure is logged and never raised, so it
    cannot replace the error that ended scoring.

    Args:
        graded: Whether the test script ran and its reward was read.
    """
    if graded:
        try:
            await cleanup_sandbox_directories(*_SCORING_DIRS)
            return
        except anyio.get_cancelled_exc_class():
            await _cleanup_shielded()
            raise
    await _cleanup_shielded()


async def _cleanup_shielded() -> None:
    """Remove the scoring directories within a bound, shielded from cancellation."""
    with anyio.move_on_after(_CLEANUP_TIMEOUT_SEC, shield=True) as scope:
        await cleanup_sandbox_directories(*_SCORING_DIRS)
    if scope.cancelled_caught:
        logger.warning(
            "Verifier clean-up did not finish within %d seconds", _CLEANUP_TIMEOUT_SEC
        )


def _host_env_route(env: SandboxEnvironment) -> Literal["stdin", "env"]:
    """Choose how host-resolved [verifier].env values reach the test script.

    The provider is told from the running sandbox: Inspect's Docker sandbox
    by its class, any other by ``live_provider_name``. A sandbox class
    defined in the staged-input providers' package counts as theirs even
    when it has no registered name and no stored connection, which is the
    case for their multi-service environments. Such an environment is told
    from a single-sandbox one by its class (its module or name says so) or,
    failing that, by the sample having more than one sandbox environment.

    Args:
        env: The sample's default sandbox.

    Returns:
        ``"stdin"`` or ``"env"``.

    Raises:
        VerifierExecError: On a multi-service environment of a staged-input
            provider, unless ``INSPECT_HARBOR_ALLOW_EXPOSED_VERIFIER_ENV=1``.
    """
    provider = unwrap_sandbox(env)
    if _is_docker_sandbox(provider):
        return "stdin"
    name = live_provider_name(env)
    if name in _STDIN_PROVIDERS:
        return "stdin"

    provider_class = type(provider)
    module = provider_class.__module__.split(".")
    if name is None and module[0] == _STAGED_INPUT_PACKAGE and len(module) > 1:
        name = module[1]
    if name not in _STAGED_INPUT_PROVIDERS:
        _warn_once(
            f"stdin:{name}",
            "The sandbox provider "
            + (f"{name!r}" if name else f"of {provider_class.__name__}")
            + " is not one inspect_harbor knows how to pass [verifier].env "
            "values read from the host environment to, so they are sent on "
            "the test script's standard input. Check where that provider "
            "keeps or records exec input.",
        )
        return "stdin"

    described = f"{provider_class.__module__}.{provider_class.__qualname__}".lower()
    multi_service = (
        _MULTI_SERVICE_MARKER in described or (sample_sandbox_count() or 1) > 1
    )
    if not multi_service:
        return "env"
    if os.environ.get(_ALLOW_EXPOSED_ENV) != "1":
        raise VerifierExecError(
            "The test script was not run: the task's [verifier].env takes "
            f"values from the host environment, and on a multi-service {name} "
            "sandbox inspect_harbor can pass them only on a command line or "
            "in a file inside the sandbox's host machine. Run the task on "
            f"another sandbox provider, or set {_ALLOW_EXPOSED_ENV}=1 to "
            "pass them through the exec environment anyway."
        )
    _warn_once(
        f"exposed:{name}",
        f"{_ALLOW_EXPOSED_ENV}=1: [verifier].env values read from the host "
        f"environment are passed through the exec environment of a "
        f"multi-service {name} sandbox, where they are on a command line "
        "inside the sandbox's host machine.",
    )
    return "env"


def _is_docker_sandbox(provider: SandboxEnvironment) -> bool:
    """Whether ``provider`` is Inspect's Docker sandbox or a subclass of it."""
    try:
        from inspect_ai.util._sandbox.docker.docker import DockerSandboxEnvironment
    except ImportError:
        return False
    return isinstance(provider, DockerSandboxEnvironment)


def _warn_once(key: str, message: str) -> None:
    """Log ``message`` as a warning once per eval run, not once per sample."""
    run_id: str | None = None
    try:
        from inspect_ai.log._samples import sample_active

        run_id = getattr(sample_active(), "run_id", None)
    except ImportError:
        pass
    if (run_id, key) not in _warned:
        _warned.add((run_id, key))
        logger.warning(message)


def _without_sandbox_events(
    env: SandboxEnvironment, *, required: bool
) -> AbstractContextManager[None]:
    """Switch off ``env``'s transcript events for calls made inside the block.

    The one place that touches Inspect's event-recording wrapper, which is
    what ``sandbox()`` returns inside a sample. Any other object is used as
    it is, with a warning: we cannot tell whether it records events.

    Args:
        env: Sandbox whose events to switch off.
        required: Whether the calls involve values read from the host
            environment, so that they must not run with events on.

    Raises:
        VerifierExecError: When ``required`` and the wrapper's switch cannot
            be found in the installed Inspect.
    """
    try:
        from inspect_ai.util._sandbox.events import SandboxEnvironmentProxy

        if isinstance(env, SandboxEnvironmentProxy):
            return env.no_events()
    except (ImportError, AttributeError) as exc:
        if required:
            raise VerifierExecError(
                "Sandbox event suppression is unavailable in the installed "
                f"inspect_ai ({type(exc).__name__}), so the verifier was not "
                "run: its sandbox events could hold [verifier].env values "
                "read from the host environment."
            ) from None
        logger.warning(
            "Sandbox event suppression is unavailable in the installed "
            "inspect_ai (%s), so the verifier's sandbox events are recorded.",
            type(exc).__name__,
        )
        return nullcontext()
    logger.warning(
        "Sandbox %s is not Inspect's event-recording wrapper, so its events "
        "cannot be switched off for the verifier. If it records events, they "
        "may hold [verifier].env values.",
        type(env).__name__,
    )
    return nullcontext()


def _scrub(text: str, secrets: dict[str, str]) -> str:
    """Replace each secret value in ``text`` with ``[redacted: NAME]``.

    Longer values go first, so a value that contains another is replaced whole.
    Only exact occurrences are caught: a value the script encodes or splits
    across lines is not.
    """
    for name, value in sorted(
        secrets.items(), key=lambda item: len(item[1]), reverse=True
    ):
        text = text.replace(value, f"[redacted: {name}]")
    return text


def _excerpt(text: str, secrets: dict[str, str]) -> str:
    """The scrubbed start of ``text``, short enough for an error message."""
    return _scrub(text, secrets)[:_ERROR_EXCERPT_CHARS]


def _value_excerpt(value: Any, secrets: dict[str, str]) -> str:
    """The start of the ``repr`` of a parsed JSON value, scrubbed first.

    The strings are scrubbed before ``repr`` escapes them: a value holding a
    quote or a backslash no longer matches once it is escaped.
    """
    return repr(_scrub_value(value, secrets))[:_ERROR_EXCERPT_CHARS]


def _scrub_value(value: Any, secrets: dict[str, str]) -> Any:
    """Scrub every string, dict keys included, in a parsed JSON value."""
    if isinstance(value, str):
        return _scrub(value, secrets)
    if isinstance(value, list):
        return [_scrub_value(item, secrets) for item in value]
    if isinstance(value, dict):
        return {
            _scrub(str(key), secrets): _scrub_value(item, secrets)
            for key, item in value.items()
        }
    return value


def _tail(text: str) -> str:
    """Keep the last lines of ``text``, noting how many lines were dropped."""
    lines = text.splitlines()
    kept = "\n".join(lines[-_RECORD_OUTPUT_LINES:])[-_RECORD_OUTPUT_CHARS:]
    dropped = len(lines) - _RECORD_OUTPUT_LINES
    if dropped > 0:
        return f"[{dropped} earlier lines omitted]\n{kept}"
    return kept


async def _run_verifier_collect(harbor_config: dict[str, Any]) -> None:
    """Run ``[[verifier.collect]]`` hooks, then reset the repo in separate mode.

    Mirrors Harbor: hooks run in the main service after the agent phase and are
    best-effort (failures are logged, scoring continues). In ``separate``
    verifier mode Harbor then verifies in a fresh container at the base commit;
    everything here shares the agent's container, so we approximate that with
    ``git checkout -f <base_commit_hash> && git clean -fd``. Without it, graders
    such as DeepSWE's fail to apply ``model.patch`` over files the agent created.
    Limits: build-time edits to tracked files survive only if the agent committed
    them, and a multi-attempt solver sees the reset tree on its next attempt.
    """
    try:
        task_cfg = TaskConfig.from_metadata(harbor_config)
    except ValueError as exc:  # pydantic.ValidationError
        logger.warning(
            "Skipping verifier.collect hooks: harbor_config failed validation: %s",
            exc,
        )
        return

    # None -> the container's WORKDIR, matching Harbor's exec default.
    workdir = task_cfg.environment.workdir

    for step in task_cfg.verifier.collect:
        # ``sandbox()`` only addresses the default (main) compose service, so
        # hooks targeting a sidecar can't be honored here.
        if step.service != MAIN_SERVICE_NAME:
            logger.warning(
                "Skipping verifier.collect hook targeting non-main service %r: %r",
                step.service,
                step.command,
            )
            continue

        # Harbor runs collect hooks as ``hook.user`` (falling back to the
        # container's default user), not the agent user.
        try:
            result = await sandbox().exec(
                ["bash", "-c", step.command],
                timeout=int(step.timeout_sec),
                user=_user_to_str(step.user),
                cwd=workdir,
            )
        except Exception as exc:
            # e.g. TimeoutError raised by the sandbox when the hook overruns
            logger.warning(
                "verifier.collect hook failed to run (%s): %r", exc, step.command
            )
            continue
        if result.returncode != 0:
            logger.warning(
                "verifier.collect hook exited %d: %r\nstdout:\n%s\nstderr:\n%s",
                result.returncode,
                step.command,
                result.stdout,
                result.stderr,
            )

    # Only reset in separate mode; in shared mode Harbor verifies against the
    # agent's environment, so wiping its work would grade the pristine base.
    if not task_cfg.verifier_runs_separately():
        return

    base_commit = task_cfg.metadata.get("base_commit_hash")
    if not base_commit:
        return

    # The agent may have committed as a non-root user, so mark the repo safe to
    # avoid git's "dubious ownership" error when resetting as the default user.
    reset_cmd = (
        f"cd {shlex.quote(workdir or '/app')} && "
        "git config --global --add safe.directory '*' && "
        f"git checkout -f {shlex.quote(str(base_commit))} && git clean -fd"
    )
    try:
        result = await sandbox().exec(["bash", "-c", reset_cmd], timeout=60)
    except Exception as exc:
        logger.warning(
            "repo reset to base commit %r failed to run: %s", base_commit, exc
        )
        return
    if result.returncode != 0:
        logger.warning(
            "repo reset to base commit %r exited %d\nstdout:\n%s\nstderr:\n%s",
            base_commit,
            result.returncode,
            result.stdout,
            result.stderr,
        )


async def _remove_reward_files() -> None:
    """Delete ``reward.txt`` and ``reward.json`` before the verifier runs.

    Raises:
        RuntimeError: When the files cannot be removed, so a stale reward is
            never scored (Harbor aborts verification in the same case).
    """
    paths = EnvironmentPaths()
    result = await sandbox().exec(
        ["rm", "-f", "--", str(paths.reward_text_path), str(paths.reward_json_path)]
    )
    if result.returncode != 0:
        raise RuntimeError(f"Failed to remove stale reward files: {result.stderr}")


async def _parse_reward_file(
    exit_code: int, secrets: dict[str, str] | None = None
) -> tuple[float, dict[str, Any] | None]:
    """Parse the reward from ``reward.json`` or, failing that, ``reward.txt``.

    Like Harbor, ``reward.json`` takes precedence when both exist. The files
    are read with sandbox events switched off, and one transcript record says
    which file was read, its size and whether it parsed: the test script
    writes these files, so their content is scrubbed like its output.

    Args:
        exit_code: Test script exit code, for the not-found message.
        secrets: Values to scrub from error messages and metric names, by
            variable name.

    Returns:
        Tuple of (reward value as float, reward dict if from JSON else None).
        A metric name that holds a secret value is returned scrubbed.

    Raises:
        RewardFileEmptyError: When a reward file exists but is empty.
        VerifierOutputParseError: When a reward file cannot be parsed, or holds
            a non-numeric or non-finite value.
        RewardFileNotFoundError: When neither reward file exists.
    """
    secrets = secrets or {}
    reward_text_path = str(EnvironmentPaths().reward_text_path)
    reward_json_path = str(EnvironmentPaths().reward_json_path)
    env = sandbox()

    record: dict[str, Any] = {"action": "read_reward", "file": None, "parsed": False}
    try:
        with _without_sandbox_events(env, required=bool(secrets)):
            path, content = (
                reward_json_path,
                await _read_if_exists(env, reward_json_path),
            )
            if content is None:
                path, content = (
                    reward_text_path,
                    await _read_if_exists(env, reward_text_path),
                )
        if content is None:
            raise RewardFileNotFoundError(
                f"No reward file found at {reward_json_path} or {reward_text_path}. "
                f"Test script exit code was {exit_code}."
            )
        record.update(file=path, size=len(content))
        if not content.strip():
            raise RewardFileEmptyError(f"Reward file is empty: {path}")
        if path == reward_json_path:
            reward = _parse_reward_json(content, secrets)
        else:
            reward = _parse_reward_text(content, secrets), None
        record["parsed"] = True
        return reward
    finally:
        transcript().info(record, source=_SOURCE)


async def _read_if_exists(env: SandboxEnvironment, path: str) -> str | None:
    """Read a text file from the sandbox, or return None when it is missing."""
    try:
        return await env.read_file(path)
    except FileNotFoundError:
        return None


def _parse_reward_json(
    content: str, secrets: dict[str, str]
) -> tuple[float, dict[str, Any]]:
    """Parse ``reward.json`` content into (reward value, scrubbed reward dict).

    Errors quote a short scrubbed excerpt and do not chain the parser's own
    exception, which holds the whole content.
    """
    try:
        reward_dict = json.loads(content)
    except json.JSONDecodeError:
        raise VerifierOutputParseError(
            f"Failed to parse reward.json: {_excerpt(content, secrets)}"
        ) from None
    if not isinstance(reward_dict, dict) or not reward_dict:
        raise VerifierOutputParseError(
            "Reward JSON is not a valid dict or is empty: "
            f"{_value_excerpt(reward_dict, secrets)}"
        )
    # Like Harbor, require real finite numbers: json.loads accepts
    # NaN/Infinity tokens and overflows like 1e309.
    for key, value in reward_dict.items():
        if not isinstance(value, (int, float)) or (
            isinstance(value, float) and not math.isfinite(value)
        ):
            raise VerifierOutputParseError(
                "Non-numeric or non-finite reward "
                f"{_value_excerpt(value, secrets)} for "
                f"{_value_excerpt(key, secrets)} in reward.json"
            )
    value = (
        reward_dict["reward"]
        if "reward" in reward_dict
        else next(iter(reward_dict.values()))
    )
    # Every value is a number by now, so only the names can hold a secret.
    return float(value), {
        _scrub(name, secrets): metric for name, metric in reward_dict.items()
    }


def _parse_reward_text(content: str, secrets: dict[str, str]) -> float:
    """Parse ``reward.txt`` content as one finite float."""
    try:
        value = float(content.strip())
    except ValueError:
        raise VerifierOutputParseError(
            f"Failed to parse reward.txt as float: {_excerpt(content, secrets)}"
        ) from None
    if not math.isfinite(value):
        raise VerifierOutputParseError(f"Non-finite reward in reward.txt: {value!r}")
    return value
